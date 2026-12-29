from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time as tm
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from api.buttons import confirm_action
from api.choices import named_choices
from api.emojis import Emoji
from api.log import log_command_error
from api.paginator import EmbedPaginator, PaginatorHelper
from api.parser import StringToTime
from api.users import fetch_user_cached
from core.cache import cache
from core.database import DATA_DIR, MAX_SQLITE_INT, database, parse_record_reference

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from core.amenity import Amenity

logger = logging.getLogger(__name__)

_MAX_NAME_LENGTH = 120
_DEDUPE_MAX_LENGTH = _MAX_NAME_LENGTH - 5  # reserve space for suffix
_MIN_REMINDER_SECONDS = 30
_DUE_BATCH_SIZE = 50
_MAX_BATCHES_PER_TICK = 10
_SQLITE_MAX_VARS = 500
_IDLE_RECHECK_SECONDS = 300
_BACKOFF_FAILURE_THRESHOLD = 3
_BACKOFF_STEPS_SECONDS = (60, 120, 300, 600, 1200, 1800)


def _dedupe_name(name: str, existing: set[str]) -> str:
    """Return `name` if unused, otherwise append the first free ` (n)` suffix."""
    if name not in existing:
        return name

    counter = 1
    while True:
        suffix = f" ({counter})"
        base_len = max(1, _DEDUPE_MAX_LENGTH - len(suffix))
        candidate = f"{name[:base_len]}{suffix}"
        if len(candidate) > _DEDUPE_MAX_LENGTH:
            candidate = candidate[:_DEDUPE_MAX_LENGTH]
        if candidate not in existing:
            return candidate
        counter += 1


@dataclass(frozen=True, slots=True)
class _Schedule:
    """Immutable snapshot for the gateway. Only writes need to take the lock."""

    version: int = 0
    poll_at: int = 0


@dataclass(frozen=True, slots=True)
class _DeliveryFailure:
    """In-memory retry state for a transiently failing reminder."""

    attempts: int
    retry_at: int = 0


class Reminder(commands.Cog):
    display_name = "Reminders"
    group_name = "Reminders"
    _schedule = _Schedule()

    def __init__(self, bot: commands.Bot, *, db_path: Path = DATA_DIR / "reminders.db") -> None:
        self.bot = bot
        self.db_path = db_path
        self._schedule_lock = threading.Lock()
        self._resume_after: tuple[int, int] | None = None
        self._failure_lock = threading.Lock()
        self._delivery_failures: dict[int, _DeliveryFailure] = {}
        self.remind_me_about_menu = app_commands.ContextMenu(
            name="Remind me about it",
            callback=self.remind_me_about,
            type=discord.AppCommandType.message,
            allowed_installs=app_commands.AppInstallationType(guild=False, user=True),
            allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        )
        self.bot.tree.add_command(self.remind_me_about_menu)

    async def cog_unload(self) -> None:
        self.check_reminders.cancel()
        task = self.check_reminders.get_task()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        self.bot.tree.remove_command(
            self.remind_me_about_menu.name,
            type=self.remind_me_about_menu.type,
        )

    def _should_poll_due(self, now: int) -> bool:
        return now >= self._schedule.poll_at

    def _schedule_changed(self, remind_at: int = 0) -> None:
        with self._schedule_lock:
            current = self._schedule
            self._schedule = _Schedule(current.version + 1, min(current.poll_at, remind_at))

    def _schedule_deleted(self) -> None:
        # Deleting a reminder can never create an earlier due deadline; bump
        # version so an in-flight refresh cannot restore a stale snapshot.
        with self._schedule_lock:
            current = self._schedule
            self._schedule = _Schedule(current.version + 1, current.poll_at)

    def _ensure_failure_state(self) -> tuple[threading.Lock, dict[int, _DeliveryFailure]]:
        lock = getattr(self, "_failure_lock", None)
        failures = getattr(self, "_delivery_failures", None)
        if lock is None or failures is None:
            lock = threading.Lock()
            failures = {}
            self._failure_lock = lock
            self._delivery_failures = failures
        return lock, failures

    def _backoff_snapshot(self, now: int) -> tuple[set[int], int | None]:
        lock, failures = self._ensure_failure_state()
        with lock:
            backed_off = {rid for rid, state in failures.items() if state.retry_at > now}
            earliest_retry = min((failures[rid].retry_at for rid in backed_off), default=None)
        return backed_off, earliest_retry

    def _record_delivery_failure(self, reminder_id: int | None, now: int, exc: Exception) -> None:
        if reminder_id is None:
            logger.exception("Failed to send reminder %s. Will retry next tick.", reminder_id, exc_info=exc)
            return
        lock, failures = self._ensure_failure_state()
        with lock:
            previous = failures.get(reminder_id)
            attempts = (previous.attempts if previous is not None else 0) + 1
            if attempts >= _BACKOFF_FAILURE_THRESHOLD:
                step_index = min(attempts - _BACKOFF_FAILURE_THRESHOLD, len(_BACKOFF_STEPS_SECONDS) - 1)
                backoff_seconds = _BACKOFF_STEPS_SECONDS[step_index]
                retry_at = now + backoff_seconds
            else:
                backoff_seconds = 0
                retry_at = 0
            failures[reminder_id] = _DeliveryFailure(attempts=attempts, retry_at=retry_at)
        if attempts == 1:
            logger.exception("Failed to send reminder %s. Will retry next tick.", reminder_id, exc_info=exc)
            return
        reason = f"HTTP {exc.status}" if isinstance(exc, discord.HTTPException) else type(exc).__name__
        if backoff_seconds > 0:
            logger.warning(
                "Failed to send reminder %s (attempt %d, %s). Backing off for %ds.",
                reminder_id,
                attempts,
                reason,
                backoff_seconds,
            )
        else:
            logger.warning(
                "Failed to send reminder %s (attempt %d, %s). Will retry next tick.",
                reminder_id,
                attempts,
                reason,
            )

    def _clear_delivery_failures(self, reminder_ids: Iterable[int]) -> None:
        ids = list(reminder_ids)
        if not ids:
            return
        lock, failures = self._ensure_failure_state()
        with lock:
            for reminder_id in ids:
                failures.pop(reminder_id, None)

    @staticmethod
    def _min_remind_at_excluding(conn: sqlite3.Connection, backed_off: set[int]) -> int | None:
        cursor = conn.execute("SELECT id, remind_at FROM reminders ORDER BY remind_at, id")
        for row in cursor:
            if row["id"] not in backed_off:
                return int(row["remind_at"])
        return None

    def _refresh_schedule(
        self,
        conn: sqlite3.Connection,
        version: int,
        *,
        now: int | None = None,
    ) -> None:
        # Periodically rediscover out-of-process writes even on an idle bot.
        current_time = int(tm.time()) if now is None else now
        backed_off, earliest_retry = self._backoff_snapshot(current_time)
        if not backed_off:
            next_due = conn.execute("SELECT MIN(remind_at) FROM reminders").fetchone()[0]
        elif len(backed_off) <= _SQLITE_MAX_VARS:
            placeholders = ",".join("?" for _ in backed_off)
            next_due = conn.execute(
                f"SELECT MIN(remind_at) FROM reminders WHERE id NOT IN ({placeholders})",
                tuple(backed_off),
            ).fetchone()[0]
        else:
            next_due = self._min_remind_at_excluding(conn, backed_off)
        recheck = current_time + _IDLE_RECHECK_SECONDS
        candidates = [recheck]
        if next_due is not None:
            candidates.append(next_due)
        if earliest_retry is not None:
            candidates.append(earliest_retry)
        with self._schedule_lock:
            if self._schedule.version == version:
                self._schedule = _Schedule(version, min(candidates))

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with database(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    remind_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS reminders_remind_at ON reminders (remind_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS reminders_user_id_remind_at ON reminders (user_id, remind_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS reminders_user_id_name ON reminders (user_id, name)")

    def _cache_key(self, user_id: int) -> str:
        return f"reminders:{self.db_path}:{user_id}"

    def _fetch_user_reminders(self, user_id: int) -> list[dict]:
        with database(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, name, remind_at, created_at FROM reminders WHERE user_id = ? ORDER BY remind_at, id",
                (user_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _get_user_reminders(self, user_id: int) -> list[dict]:
        return cache.get_or_set(self._cache_key(user_id), lambda: self._fetch_user_reminders(user_id), ttl=60)

    def _invalidate_user_cache(self, user_id: int) -> None:
        cache.delete(self._cache_key(user_id))

    def _insert_reminder(
        self,
        user_id: int,
        name: str,
        remind_at: int,
        created_at: int | None = None,
    ) -> str:
        if created_at is None:
            created_at = int(tm.time())
        with database(self.db_path, immediate=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM reminders WHERE user_id = ? AND name = ? LIMIT 1",
                (user_id, name),
            ).fetchone()
            if exists is not None:
                rows = conn.execute(
                    "SELECT name FROM reminders WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
                name = _dedupe_name(name, {row["name"] for row in rows})
            conn.execute(
                "INSERT INTO reminders (user_id, name, remind_at, created_at) VALUES (?, ?, ?, ?)",
                (user_id, name, remind_at, created_at),
            )
        self._invalidate_user_cache(user_id)
        self._schedule_changed(remind_at)
        return name

    def _fetch_due_rows_filtering_backoff(
        self,
        conn: sqlite3.Connection,
        now: int,
        backed_off: set[int],
        resume: tuple[int, int] | None = None,
    ) -> list[sqlite3.Row]:
        selected: list[sqlite3.Row] = []
        query = "SELECT id, user_id, name, remind_at FROM reminders WHERE remind_at <= ?"
        if resume is not None:
            query += " AND (remind_at, id) > (?, ?)"
        cursor = conn.execute(query + " ORDER BY remind_at, id", (now, *(resume or ())))
        for row in cursor:
            if row["id"] not in backed_off:
                selected.append(row)
                if len(selected) == _DUE_BATCH_SIZE:
                    break
        return selected

    def _fetch_due_reminders(self, now: int) -> list[dict]:
        backed_off, _ = self._backoff_snapshot(now)
        version = self._schedule.version
        with database(self.db_path) as conn:
            # After a failed full batch, give later rows a turn before retrying
            # the oldest rows, even if their backoff has already expired.
            resume = getattr(self, "_resume_after", None)
            if resume is not None:
                self._resume_after = None
                pending = self._fetch_due_rows_filtering_backoff(conn, now, backed_off, resume)
                if pending:
                    return [dict(row) for row in pending]
            if not backed_off:
                rows = conn.execute(
                    "SELECT id, user_id, name, remind_at FROM reminders WHERE remind_at <= ? "
                    "ORDER BY remind_at, id LIMIT ?",
                    (now, _DUE_BATCH_SIZE),
                ).fetchall()
            elif len(backed_off) <= _SQLITE_MAX_VARS - 2:
                placeholders = ",".join("?" for _ in backed_off)
                rows = conn.execute(
                    f"SELECT id, user_id, name, remind_at FROM reminders "
                    f"WHERE remind_at <= ? AND id NOT IN ({placeholders}) "
                    f"ORDER BY remind_at, id LIMIT ?",
                    (now, *backed_off, _DUE_BATCH_SIZE),
                ).fetchall()
            else:
                rows = self._fetch_due_rows_filtering_backoff(conn, now, backed_off)
            if not rows:
                self._refresh_schedule(conn, version, now=now)
        return [dict(row) for row in rows]

    def _finalize_sent_reminders(
        self,
        reminder_ids: list[int],
        user_ids: Iterable[int],
        *,
        refresh_next: bool = False,
    ) -> None:
        if not reminder_ids:
            return
        version = self._schedule.version
        with database(self.db_path) as conn:
            for start in range(0, len(reminder_ids), _SQLITE_MAX_VARS):
                chunk = reminder_ids[start : start + _SQLITE_MAX_VARS]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM reminders WHERE id IN ({placeholders})", chunk)
            conn.commit()
            for user_id in user_ids:
                self._invalidate_user_cache(user_id)
            self._clear_delivery_failures(reminder_ids)
            if refresh_next:
                self._refresh_schedule(conn, version)

    def _delete_user_reminder(self, user_id: int, name: str) -> int:
        reference = parse_record_reference(name)
        if reference is None:
            return 0
        with database(self.db_path) as conn:
            if isinstance(reference, int):
                query = "DELETE FROM reminders WHERE id = ? AND user_id = ? RETURNING id"
            else:
                query = "DELETE FROM reminders WHERE name = ? AND user_id = ? RETURNING id"
            deleted_ids = [row[0] for row in conn.execute(query, (reference, user_id)).fetchall()]
        if deleted_ids:
            self._invalidate_user_cache(user_id)
            self._clear_delivery_failures(deleted_ids)
            self._schedule_deleted()
        return len(deleted_ids)

    def _delete_user_reminders(self, user_id: int) -> int:
        with database(self.db_path) as conn:
            deleted_ids = [
                row[0]
                for row in conn.execute("DELETE FROM reminders WHERE user_id = ? RETURNING id", (user_id,)).fetchall()
            ]
        if deleted_ids:
            self._invalidate_user_cache(user_id)
            self._clear_delivery_failures(deleted_ids)
            self._schedule_deleted()
        return len(deleted_ids)

    async def _deliver_reminder(self, user_id: int, name: str, users: dict[int, discord.User | None]) -> None:
        try:
            if user_id not in users:
                users[user_id] = self.bot.get_user(user_id) or await fetch_user_cached(self.bot, user_id)
            user = users[user_id]
            if user is not None:
                await user.send(
                    embed=discord.Embed(
                        title=f"{Emoji.TIME.value} Reminder",
                        description=f"Reminding you about:\n> {name}",
                        timestamp=discord.utils.utcnow(),
                    )
                )
        except discord.HTTPException as exc:
            # Preserve reminders for service, authentication, timeout and rate-limit failures.
            if not 400 <= exc.status < 500 or exc.status in (401, 408, 409, 425, 429):
                raise
            if exc.status in (403, 404):
                # Only closed DMs and missing users affect subsequent messages to this user.
                users[user_id] = None
            else:
                logger.warning("Discord rejected a reminder permanently (HTTP %s, code %s).", exc.status, exc.code)

    async def _send_due_batch(
        self,
        rows: Iterable[dict],
        *,
        refresh_next: bool = False,
    ) -> tuple[int, int]:
        now = int(tm.time())
        backed_off, _ = self._backoff_snapshot(now)
        sent_ids: list[int] = []
        notified_users: set[int] = set()
        resolved_users: dict[int, discord.User | None] = {}
        failed_count = 0
        try:
            for row in rows:
                raw_id = row.get("id")
                reminder_id: int | None = None
                try:
                    if raw_id is not None:
                        reminder_id = int(raw_id)
                    if reminder_id is not None and reminder_id in backed_off:
                        continue
                    user_id = int(row["user_id"])
                    if reminder_id is None:
                        reminder_id = int(row["id"])
                    await self._deliver_reminder(user_id, row["name"], resolved_users)
                except Exception as exc:
                    # One bad row must not abort the batch: successfully sent
                    # reminders are still deleted below, the failed row is
                    # retried with backoff after repeated failures.
                    failed_count += 1
                    self._record_delivery_failure(reminder_id, int(tm.time()), exc)
                    continue
                sent_ids.append(reminder_id)
                notified_users.add(user_id)
        finally:
            if sent_ids:
                # One thread hop and one connection for the whole batch.
                # Deleting in `finally` guarantees already-sent reminders are not
                # re-sent when a later row fails.
                await asyncio.to_thread(
                    self._finalize_sent_reminders,
                    sent_ids,
                    notified_users,
                    refresh_next=refresh_next and failed_count == 0,
                )
        return len(sent_ids), failed_count

    @tasks.loop(seconds=30)
    async def check_reminders(self) -> None:
        try:
            await self._deliver_due_reminders()
        except sqlite3.Error:
            logger.exception("Reminder database unavailable. Will retry next tick.")

    async def _deliver_due_reminders(self) -> None:
        now = int(tm.time())
        if not self._should_poll_due(now):
            return
        for _ in range(_MAX_BATCHES_PER_TICK):
            rows = await asyncio.to_thread(self._fetch_due_reminders, now)
            if not rows:
                break
            sent_count, failed_count = await self._send_due_batch(
                rows,
                refresh_next=len(rows) < _DUE_BATCH_SIZE,
            )
            if failed_count and len(rows) == _DUE_BATCH_SIZE and "remind_at" in rows[-1]:
                self._resume_after = (rows[-1]["remind_at"], rows[-1]["id"])
            if len(rows) < _DUE_BATCH_SIZE or failed_count > 0 or sent_count == 0:
                break
            now = int(tm.time())

    @check_reminders.before_loop
    async def check_reminders_before_loop(self) -> None:
        await self.bot._wait_for_startup_maintenance()

    async def _send_embed(
        self,
        ctx: commands.Context,
        description: str,
        title: str | None = None,
        ephemeral: bool = False,
    ) -> None:
        embed = discord.Embed(description=description)
        if title:
            embed.title = title
        if ctx.interaction:
            if ctx.interaction.response.is_done():
                await ctx.interaction.followup.send(embed=embed, ephemeral=ephemeral)
            else:
                await ctx.interaction.response.send_message(embed=embed, ephemeral=ephemeral)
            return
        await ctx.send(embed=embed)

    @commands.hybrid_group(name="reminder", description="Manage reminders", aliases=["re"])
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await self._send_embed(
                ctx,
                "Use `/reminder create`, `/reminder list`, `/reminder delete`, or `/reminder nuke`.",
                ephemeral=True,
            )
            return

    @reminder.command(name="create", description="Create a new reminder", aliases=["c"])
    @app_commands.describe(
        time="When to be reminded (e.g. 1h30m, 2:25am UTC, 14:25 UTC+5:45, <t:1778847300:t>)",
        name="The reminder message",
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(10, commands.BucketType.default, wait=True)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_create(self, ctx: commands.Context, time: str, *, name: str) -> None:
        time = time.strip()
        name = name.strip()
        if not time:
            await self._send_embed(
                ctx,
                "Please specify a time for the reminder.",
                ephemeral=True,
            )
            return
        if not name:
            await self._send_embed(
                ctx,
                "Please specify a name for the reminder.",
                ephemeral=True,
            )
            return
        if len(name) > _MAX_NAME_LENGTH:
            await self._send_embed(
                ctx,
                "Reminder name is too long (max 120 characters).",
                ephemeral=True,
            )
            return

        try:
            sec = StringToTime(time)
            if sec < _MIN_REMINDER_SECONDS:
                await self._send_embed(
                    ctx,
                    "Please specify a time of at least 30 seconds.",
                    ephemeral=True,
                )
                return

            now = int(tm.time())
            remind_at = now + sec
            if remind_at > MAX_SQLITE_INT:
                raise ValueError("Reminder timestamp exceeds supported range.")
            name = await asyncio.to_thread(
                self._insert_reminder,
                ctx.author.id,
                name,
                remind_at,
                now,
            )

            await self._send_embed(
                ctx,
                f"You will be reminded about '{name}' in <t:{remind_at}:R>.",
                ephemeral=True,
            )
        except Exception as exc:
            await self._send_embed(ctx, "Error creating reminder", ephemeral=True)
            await log_command_error(ctx, exc)

    @reminder.command(name="list", description="List your reminders", aliases=["ls"])
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(10, commands.BucketType.default, wait=True)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_list(self, ctx: commands.Context) -> None:
        reminders = await asyncio.to_thread(self._get_user_reminders, ctx.author.id)
        if not reminders:
            await self._send_embed(ctx, "You have no reminders.", ephemeral=True)
            return

        lines = [f"{reminder['name']} | <t:{reminder['remind_at']}:R>" for reminder in reminders]
        embeds = PaginatorHelper.create_adaptive_embeds(
            lines,
            title=f"{Emoji.TIME.value} Your reminders",
            items_per_page=10,
            max_chars=1000,
        )

        if ctx.interaction:
            view = EmbedPaginator(embeds, author_id=ctx.author.id)
            await ctx.interaction.response.send_message(
                view=view,
                ephemeral=True,
            )
            with suppress(discord.HTTPException):
                view.message = await ctx.interaction.original_response()
            return

        view = EmbedPaginator(embeds, author_id=ctx.author.id)
        view.message = await ctx.send(view=view)

    async def remind_me_about(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        modal = ReminderContextModal(self, message)
        await interaction.response.send_modal(modal)

    @reminder.command(name="delete", description="Delete a reminder", aliases=["del"])
    @app_commands.describe(name="The name of the reminder to delete")
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(10, commands.BucketType.default, wait=True)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_delete(self, ctx: commands.Context, name: str) -> None:
        name = name.strip()
        if not name:
            await self._send_embed(ctx, "Reminder name is required.", ephemeral=True)
            return

        if len(name) > _MAX_NAME_LENGTH:
            await self._send_embed(ctx, "Reminder name is too long (max 120 characters).", ephemeral=True)
            return
        deleted = await asyncio.to_thread(self._delete_user_reminder, ctx.author.id, name)
        if deleted == 0:
            await self._send_embed(ctx, "Reminder not found.", ephemeral=True)
            return
        await self._send_embed(
            ctx,
            f"Deleted reminder named `{name}`.",
            ephemeral=True,
        )

    @reminder_delete.autocomplete("name")
    async def reminder_delete_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        reminders = await asyncio.to_thread(self._get_user_reminders, interaction.user.id)
        return named_choices(((row["id"], row["name"]) for row in reminders), current)

    @reminder.command(name="nuke", description="Nuke all your reminders")
    @commands.cooldown(1, 5, commands.BucketType.user)
    @commands.max_concurrency(10, commands.BucketType.default, wait=True)
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_nuke(self, ctx: commands.Context) -> None:
        confirmed = await confirm_action(
            ctx,
            "This will delete all of your reminders. Continue?",
            confirm_label="Delete",
            cancel_label="Cancel",
            confirm_style=discord.ButtonStyle.danger,
            cancel_style=discord.ButtonStyle.secondary,
            timeout=20.0,
            ephemeral=True,
            confirm_message="Deleting reminders...",
            cancel_message="Canceled.",
            timeout_message="Timed out.",
        )
        if not confirmed:
            return

        try:
            deleted = await asyncio.to_thread(self._delete_user_reminders, ctx.author.id)
            await self._send_embed(ctx, f"Deleted {deleted} reminders.", ephemeral=True)
        except Exception as exc:
            await self._send_embed(ctx, "Error deleting reminders.", ephemeral=True)
            await log_command_error(ctx, exc)


async def setup(bot: Amenity) -> None:
    cog = Reminder(bot)
    await asyncio.to_thread(cog._init_db)
    await bot.add_cog(cog)
    cog.check_reminders.start()


class ReminderContextModal(discord.ui.Modal):
    def __init__(self, reminder_cog: Reminder, message: discord.Message) -> None:
        super().__init__(title=f"{Emoji.TIME.value} Create reminder")
        self.reminder_cog = reminder_cog
        self.message = message
        self.time_input = discord.ui.TextInput(
            label="When should I remind you?",
            placeholder="e.g. 1h30m, 2:25am UTC, 14:25 UTC+5:45",
            max_length=50,
        )
        self.name_input = discord.ui.TextInput(
            label="Reminder name",
            placeholder="e.g. giveaway of ps5",
            max_length=120,
        )
        self.add_item(self.time_input)
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        time_value = self.time_input.value.strip()
        name_value = self.name_input.value.strip()

        if not time_value:
            await interaction.response.send_message(
                "Please specify a time for the reminder.",
                ephemeral=True,
            )
            return

        if not name_value:
            await interaction.response.send_message(
                "Please specify a name for the reminder.",
                ephemeral=True,
            )
            return

        try:
            sec = StringToTime(time_value)
        except Exception:
            await interaction.response.send_message(
                "Please specify a valid time for the reminder.",
                ephemeral=True,
            )
            return

        if sec < _MIN_REMINDER_SECONDS:
            await interaction.response.send_message(
                "Please specify a time of at least 30 seconds.",
                ephemeral=True,
            )
            return

        message_link = self.message.jump_url
        suffix = f" • {message_link}"
        if len(suffix) >= _MAX_NAME_LENGTH:
            await interaction.response.send_message(
                "Message link is too long to store in a reminder.",
                ephemeral=True,
            )
            return

        base_max = max(1, _MAX_NAME_LENGTH - len(suffix))
        trimmed_name = name_value[:base_max].rstrip()
        full_name = f"{trimmed_name}{suffix}"

        now = int(tm.time())
        remind_at = now + sec
        if remind_at > MAX_SQLITE_INT:
            await interaction.response.send_message(
                "Please specify a valid time for the reminder.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        full_name = await asyncio.to_thread(
            self.reminder_cog._insert_reminder,
            interaction.user.id,
            full_name,
            remind_at,
            now,
        )

        await interaction.edit_original_response(
            content=f"You will be reminded about '{full_name}' in <t:{remind_at}:R>."
        )
