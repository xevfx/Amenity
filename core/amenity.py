import asyncio
import faulthandler
import logging
import os
import pkgutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from api.buttons import Links
from api.log import (
    close_webhook_sessions,
    log_app_command_error,
    log_app_command_usage,
    log_command_error,
    log_command_usage,
)
from core.app_commands import (
    APP_COMMAND_IDS_CACHE_KEY,
    APP_COMMAND_IDS_CACHE_TTL,
    command_mention,
    load_persisted_command_ids,
    save_persisted_command_ids,
)
from core.cache import cache
from core.checks import (
    CommandDisabled,
    PremiumRequired,
    UserBlacklisted,
    cleanup_expired_premium,
    command_enabled_predicate,
    initialize_checks,
    user_not_blacklisted_predicate,
)
from core.help import AmenityHelpCommand
from core.installed_users import (
    flush_installed_users as flush_pending_installed_users,
)
from core.installed_users import init_installed_users_db, track_installed_user
from core.resource_monitor import ResourceMonitor
from core.workers import prewarm_cpu_executor, shutdown_cpu_executor

logger = logging.getLogger(__name__)

# The gateway reports a missed heartbeat only after the event loop has already
# stopped for ten seconds.  Start maintenance slightly later so a fresh gateway
# connection has time to settle, and use a watchdog thread to capture the
# *actual* Python stack if the loop ever stops making progress again.
STARTUP_MAINTENANCE_DELAY_SECONDS = 30
EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS = 1
EVENT_LOOP_STALL_SECONDS = 10
# ``asyncio.to_thread`` normally grows its executor the first time a new worker
# is needed.  ``Thread.start()`` waits synchronously for that worker to boot,
# which is exactly where the gateway loop stalled in production.  A fixed,
# pre-warmed pool moves that work to setup, before the gateway is connected.
BLOCKING_WORKER_COUNT = 4
FETCHED_USER_CACHE_TTL = 60

USER_ONLY_INSTALL_MESSAGE = (
    "Amenity is a user-only app and cannot be installed to servers. Please install it to your Discord account instead."
)


def _application_command_name(data: object) -> str:
    if not isinstance(data, dict):
        return "unknown app command"

    command_names = [str(data.get("name", "unknown"))]
    options = data.get("options", [])
    while isinstance(options, list):
        subcommand = next(
            (option for option in options if isinstance(option, dict) and option.get("type") in (1, 2)),
            None,
        )
        if subcommand is None:
            break
        command_names.append(str(subcommand.get("name", "unknown")))
        options = subcommand.get("options", [])
    return "/" + " ".join(command_names)


os.environ["JISHAKU_HIDE"] = "True"
os.environ["JISHAKU_NO_UNDERSCORE"] = "True"
os.environ["JISHAKU_FORCE_PAGINATOR"] = "True"


class Amenity(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.guilds = True
        intents.messages = True
        intents.dm_messages = True
        super().__init__(
            # Public application commands are registered through the hybrid
            # decorators below. Keep message-command compatibility only for
            # an explicit mention of the bot; ordinary text prefixes are off.
            command_prefix=commands.when_mentioned,
            intents=intents,
            case_insensitive=True,
            help_command=AmenityHelpCommand(),
            strip_after_prefix=True,
            allowed_mentions=discord.AllowedMentions(everyone=False, users=True, roles=False, replied_user=True),
        )
        self.app_command_ids = load_persisted_command_ids()
        cache.set(APP_COMMAND_IDS_CACHE_KEY, self.app_command_ids, ttl=APP_COMMAND_IDS_CACHE_TTL)
        self._close_lock = asyncio.Lock()
        self._event_loop_last_tick = time.monotonic()
        self._event_loop_watchdog_stop = threading.Event()
        self._event_loop_watchdog_thread: threading.Thread | None = None
        self._event_loop_watchdog_task: asyncio.Task[None] | None = None
        self._blocking_executor = ThreadPoolExecutor(
            max_workers=BLOCKING_WORKER_COUNT,
            thread_name_prefix="amenity-worker",
        )
        self._blocking_executor_ready = False
        self._resource_monitor = ResourceMonitor(Path(__file__).resolve().parents[1])

    @staticmethod
    def _guild_object() -> discord.Object | None:
        """Return the optional development guild configured through ``GUILD_ID``."""
        guild_id = (os.getenv("GUILD_ID") or "").strip()
        if guild_id.isdigit():
            return discord.Object(id=int(guild_id))
        return None

    async def _sync_app_commands(self) -> None:
        guild = self._guild_object()
        synced = None
        try:
            if guild is not None:
                self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            scope = f"guild {guild.id}" if guild is not None else "global"
            logger.info("Synced %d application command(s) (%s).", len(synced), scope)
        except Exception:
            logger.warning("Failed to sync application commands. Fetching existing registrations.", exc_info=True)

        await self.fetch_app_commands(synced=synced)

    async def fetch_app_commands(self, *, synced: list[app_commands.AppCommand] | None = None) -> dict[str, int]:
        """Reuse sync results for that scope. Development guild IDs take precedence."""
        guild = self._guild_object()
        scopes = [(None, None), (guild, synced)] if guild is not None else [(None, synced)]
        fetched: dict[str, int] = {}
        for scope, registered in scopes:
            if registered is None:
                try:
                    registered = await self.tree.fetch_commands(guild=scope)
                except Exception:
                    logger.warning("Failed to fetch slash commands for %s.", scope or "global", exc_info=True)
                    continue
            fetched.update({cmd.name: cmd.id for cmd in registered})

        if fetched:
            self.app_command_ids.update(fetched)
            cache.set(APP_COMMAND_IDS_CACHE_KEY, self.app_command_ids, ttl=APP_COMMAND_IDS_CACHE_TTL)
            await asyncio.to_thread(save_persisted_command_ids, self.app_command_ids.copy())
        return self.app_command_ids

    def get_app_command_mention(self, command_name: str, *, prefix: str = "/") -> str:
        return command_mention(command_name, self.app_command_ids, prefix=prefix)

    async def invoke(self, context: commands.Context) -> None:
        command = context.command
        if command is None:
            await super().invoke(context)
            return

        with self._resource_monitor.track_command(f"prefix: {command.qualified_name}"):
            await super().invoke(context)

    async def fetch_user_cached(self, user_id: int) -> discord.User:
        user_id = int(user_id)
        return await cache.get_or_set_async(
            f"discord:user:{user_id}",
            lambda: self.fetch_user(user_id),
            ttl=FETCHED_USER_CACHE_TTL,
        )  # type: ignore[return-value]

    async def on_connect(self) -> None:
        """Called when bot connects to Discord gateway."""
        await self.change_presence(
            status=discord.Status.idle,
            activity=discord.Activity(type=discord.ActivityType.listening, name="/help"),
        )

    async def setup_hook(self) -> None:
        self.tree.on_error = self.on_app_command_error
        await self._prepare_blocking_executor()
        await prewarm_cpu_executor()
        self._start_event_loop_watchdog()
        await initialize_checks()
        await asyncio.to_thread(init_installed_users_db)
        self.add_check(user_not_blacklisted_predicate)
        self.add_check(command_enabled_predicate)
        self.check_premium_expiry.start()
        self.flush_installed_users.start()
        cogs_path = Path(__file__).resolve().parents[1] / "cogs"
        extensions = ["jishaku", "core.help"]
        extensions.extend(
            f"cogs.{module.name}" for module in pkgutil.iter_modules([str(cogs_path)]) if not module.ispkg
        )
        failed_extensions: list[str] = []
        for extension in extensions:
            try:
                await self.load_extension(extension)
                logger.info("Loaded extension %s.", extension)
            except Exception:
                failed_extensions.append(extension)
                logger.exception("Failed to load extension %s.", extension)

        if failed_extensions:
            failed = ", ".join(failed_extensions)
            raise RuntimeError(f"Failed to load required extension(s): {failed}")

        self._instrument_app_command_dispatch()
        self._resource_monitor.start(asyncio.get_running_loop())

        await self._sync_app_commands()

    async def close(self) -> None:
        async with self._close_lock:
            if self.is_closed():
                return
            self.check_premium_expiry.cancel()
            self.flush_installed_users.cancel()
            # Unwind in reverse order, even if a cog or the Discord client fails to close.
            async with AsyncExitStack() as cleanup:
                cleanup.callback(self._blocking_executor.shutdown, wait=False, cancel_futures=True)
                cleanup.callback(shutdown_cpu_executor, wait=False)
                cleanup.push_async_callback(close_webhook_sessions)
                cleanup.push_async_callback(asyncio.to_thread, flush_pending_installed_users)
                cleanup.push_async_callback(super().close)
                cleanup.push_async_callback(self._stop_event_loop_watchdog)
                await self._resource_monitor.stop()

    def _instrument_app_command_dispatch(self) -> None:
        original_dispatch = self.tree._call

        async def monitored_dispatch(interaction: discord.Interaction) -> None:
            command_name = _application_command_name(interaction.data)
            with self._resource_monitor.track_command(f"slash: {command_name}"):
                await original_dispatch(interaction)

        self.tree._call = monitored_dispatch  # type: ignore[method-assign]

    @staticmethod
    def _wait_for_worker_pool(barrier: threading.Barrier) -> None:
        barrier.wait(timeout=10)

    async def _prepare_blocking_executor(self) -> None:
        if self._blocking_executor_ready:
            return

        loop = asyncio.get_running_loop()
        loop.set_default_executor(self._blocking_executor)
        barrier = threading.Barrier(BLOCKING_WORKER_COUNT)
        try:
            await asyncio.gather(
                *(loop.run_in_executor(None, self._wait_for_worker_pool, barrier) for _ in range(BLOCKING_WORKER_COUNT))
            )
        except threading.BrokenBarrierError as exc:
            raise RuntimeError("Could not start blocking workers before opening the Discord gateway.") from exc
        self._blocking_executor_ready = True

    def _start_event_loop_watchdog(self) -> None:
        if self._event_loop_watchdog_thread is not None:
            return

        self._event_loop_watchdog_stop.clear()
        self._event_loop_last_tick = time.monotonic()
        self._event_loop_watchdog_task = asyncio.create_task(
            self._pulse_event_loop_watchdog(),
            name="amenity-event-loop-watchdog-pulse",
        )
        self._event_loop_watchdog_thread = threading.Thread(
            target=self._watch_event_loop,
            name="amenity-event-loop-watchdog",
            daemon=True,
        )
        self._event_loop_watchdog_thread.start()

    async def _stop_event_loop_watchdog(self) -> None:
        self._event_loop_watchdog_stop.set()

        task = self._event_loop_watchdog_task
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            self._event_loop_watchdog_task = None

        thread = self._event_loop_watchdog_thread
        if thread is not None:
            await asyncio.to_thread(thread.join, EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS + 1)
            self._event_loop_watchdog_thread = None

    async def _pulse_event_loop_watchdog(self) -> None:
        try:
            while True:
                self._event_loop_last_tick = time.monotonic()
                await asyncio.sleep(EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS)
        finally:
            self._event_loop_last_tick = time.monotonic()

    def _watch_event_loop(self) -> None:
        reported_stall = False
        while not self._event_loop_watchdog_stop.wait(EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS):
            stalled_for = time.monotonic() - self._event_loop_last_tick
            if stalled_for < EVENT_LOOP_STALL_SECONDS:
                reported_stall = False
                continue
            if reported_stall:
                continue

            reported_stall = True
            logger.critical(
                "Event loop made no progress for %.1f seconds; dumping all Python thread stacks.",
                stalled_for,
            )
            try:
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            except OSError:
                logger.exception("Could not dump Python stacks for the stalled event loop.")

    async def _wait_for_startup_maintenance(self) -> None:
        await self.wait_until_ready()
        await asyncio.sleep(STARTUP_MAINTENANCE_DELAY_SECONDS)

    @tasks.loop(hours=1)
    async def check_premium_expiry(self) -> None:
        try:
            removed = await asyncio.to_thread(cleanup_expired_premium)
        except sqlite3.Error:
            logger.exception("Premium cleanup failed. Will retry on the next pass.")
            return
        if removed:
            logger.info("Removed %s expired premium subscription(s).", removed)

    @check_premium_expiry.before_loop
    async def before_check_premium_expiry(self) -> None:
        await self._wait_for_startup_maintenance()

    @tasks.loop(minutes=30)
    async def flush_installed_users(self) -> None:
        try:
            flushed = await asyncio.to_thread(flush_pending_installed_users)
        except sqlite3.Error:
            logger.exception("User flush failed. Pending counts will be retried on the next pass.")
            return
        if flushed:
            logger.info("Flushed %s tracked command user(s).", flushed)

    @flush_installed_users.before_loop
    async def before_flush_installed_users(self) -> None:
        await self._wait_for_startup_maintenance()

    async def on_ready(self) -> None:
        logger.info("Logged in as %s.", self.user)
        if not self.app_command_ids:
            await self.fetch_app_commands()

    async def _find_guild_inviter(self, guild: discord.Guild) -> discord.User | discord.Member | None:
        if self.user is None:
            return None

        try:
            async for entry in guild.audit_logs(
                limit=5,
                action=discord.AuditLogAction.bot_add,
            ):
                if entry.target and entry.target.id == self.user.id:
                    return entry.user
        except discord.Forbidden:
            logger.warning("Missing audit log permissions in guild %s (%s).", guild.name, guild.id)
        except discord.HTTPException as exc:
            logger.warning("Failed to fetch audit logs for guild %s (%s): %s", guild.name, guild.id, exc)

        return None

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await asyncio.sleep(2)

        inviter = await self._find_guild_inviter(guild)
        if inviter is not None and inviter.id == self.owner_id:
            logger.info("Allowed owner-installed guild %s (%s).", guild.name, guild.id)
            return

        if inviter is not None:
            try:
                await inviter.send(USER_ONLY_INSTALL_MESSAGE)
            except discord.Forbidden:
                logger.warning("Could not DM inviter %s after joining guild %s (%s).", inviter, guild.name, guild.id)
            except discord.HTTPException as exc:
                logger.warning(
                    "Failed to DM inviter %s after joining guild %s (%s): %s",
                    inviter,
                    guild.name,
                    guild.id,
                    exc,
                )
        else:
            logger.warning("Could not determine inviter for guild %s (%s).", guild.name, guild.id)

        try:
            await guild.leave()
            logger.info("Left guild %s (%s) because Amenity is user-only.", guild.name, guild.id)
        except discord.HTTPException as exc:
            logger.error("Failed to leave guild %s (%s): %s", guild.name, guild.id, exc)

    async def on_command_error(
        self,
        context: commands.Context,
        exception: Exception,
    ) -> None:
        if isinstance(exception, commands.CommandNotFound):
            return

        original = getattr(exception, "original", exception)
        if isinstance(original, discord.NotFound) and getattr(original, "code", None) in (10062, 10008):
            return

        if isinstance(exception, commands.CommandOnCooldown):
            await context.reply(
                f"Command on cooldown. Try again after {exception.retry_after:.2f} seconds.",
                ephemeral=True,
                mention_author=False,
                delete_after=5,
            )
            return

        if isinstance(exception, commands.BadArgument):
            await context.send_help(context.command)
            return

        if isinstance(exception, commands.NoPrivateMessage):
            await context.reply(
                "This command can only be used in a server.",
                ephemeral=True,
                mention_author=False,
                delete_after=5,
            )
            return
        if isinstance(exception, commands.MissingRequiredArgument):
            await context.send_help(context.command)
            return

        if isinstance(exception, UserBlacklisted | CommandDisabled | PremiumRequired):
            await context.reply(
                str(exception),
                ephemeral=True,
                mention_author=False,
                delete_after=5,
            )
            return

        if isinstance(exception, commands.CheckFailure):
            await context.reply(
                "You don't have permission to use this command.",
                ephemeral=True,
                mention_author=False,
                delete_after=5,
            )
            return

        if isinstance(exception, commands.UserInputError):
            await context.send_help(context.command)
            return

        if isinstance(exception, commands.MaxConcurrencyReached):
            await context.reply(
                "This command is currently being used by too many people. Please try again later.",
                ephemeral=True,
                mention_author=False,
                delete_after=5,
            )
            return
        await log_command_error(context, exception)
        raise exception

    async def on_command_completion(self, context: commands.Context) -> None:
        # Interaction-sourced invocations (slash-used hybrids) also dispatch
        # `command_completion`; `on_app_command_completion` owns their
        # tracking and usage log, so stay silent here (exactly-once).
        if context.interaction is not None:
            return
        track_installed_user(context.author)
        await log_command_usage(context)

    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: app_commands.Command,
    ) -> None:
        track_installed_user(interaction.user)
        await log_app_command_usage(interaction, command)

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        exception: app_commands.AppCommandError,
    ) -> None:
        original = getattr(exception, "original", exception)
        if isinstance(original, discord.NotFound) and getattr(original, "code", None) in (10062, 10008):
            return

        async def send_error(message: str, *, view: discord.ui.LayoutView | discord.ui.View | None = None) -> None:
            try:
                kwargs: dict[str, Any] = {"ephemeral": True}
                if view is not None:
                    kwargs["view"] = view
                if interaction.response.is_done():
                    await interaction.followup.send(message, **kwargs)
                    return
                await interaction.response.send_message(message, **kwargs)
            except discord.HTTPException:
                return

        if isinstance(exception, app_commands.CommandOnCooldown) or isinstance(original, commands.CommandOnCooldown):
            retry_after = getattr(exception, "retry_after", getattr(original, "retry_after", 0.0))
            await send_error(f"Command on cooldown. Try again after {retry_after:.2f} seconds.")
            return

        if isinstance(exception, app_commands.TransformerError | app_commands.CommandSignatureMismatch):
            await send_error("Invalid argument provided. Please check your input.")
            return

        if isinstance(exception, app_commands.NoPrivateMessage) or isinstance(original, commands.NoPrivateMessage):
            await send_error("This command can only be used in a server.")
            return

        if isinstance(original, UserBlacklisted | CommandDisabled | PremiumRequired):
            await send_error(str(original))
            return

        if isinstance(exception, app_commands.CheckFailure) or isinstance(original, commands.CheckFailure):
            await send_error("You don't have permission to use this command.")
            return

        await send_error(
            "An unexpected error occurred. Please try again later.\n"
            "#- If the issue persists, report it via </report:1560593447474167905>",
            view=Links.view("Support", "https://amenityy.site/support"),
        )
        await log_app_command_error(interaction, exception)
        raise exception
