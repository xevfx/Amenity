from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import discord
import pytest

import cogs.reminder as reminder_module
from cogs.reminder import (
    _BACKOFF_FAILURE_THRESHOLD,
    _BACKOFF_STEPS_SECONDS,
    _DUE_BATCH_SIZE,
    _SQLITE_MAX_VARS,
    Reminder,
)

if TYPE_CHECKING:
    from pathlib import Path


class _DummyResponse:
    def __init__(self, status: int) -> None:
        self.status = status
        self.reason = f"HTTP {status}"


def _make_http_error(status: int) -> discord.HTTPException:
    return discord.HTTPException(_DummyResponse(status), f"status {status}")  # type: ignore[arg-type]


class _LogCounter(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.tracebacks = 0
        self.warnings = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.exc_info:
            self.tracebacks += 1
        elif record.levelno == logging.WARNING:
            self.warnings += 1


def _make_cog(tmp_path: Path) -> tuple[Reminder, MagicMock]:
    bot = MagicMock()
    cog = Reminder(bot, db_path=tmp_path / "reminders.db")
    cog._init_db()
    return cog, bot


@pytest.mark.asyncio
async def test_delete_preserves_poll_at_bumps_version_and_skips_next_due_query(tmp_path: Path) -> None:
    cog, _bot = _make_cog(tmp_path)
    now = 1_700_000_000

    with patch.object(reminder_module.tm, "time", return_value=now):
        cog._insert_reminder(1, "soon", now + 200, now)
        cog._insert_reminder(1, "later", now + 1000, now)
        await cog._deliver_due_reminders()
        schedule_before = cog._schedule
        assert schedule_before.poll_at == now + 200

        deleted = cog._delete_user_reminder(1, "later")
        assert deleted == 1

    assert cog._schedule.poll_at == schedule_before.poll_at
    assert cog._schedule.version == schedule_before.version + 1

    queries = 0
    original_fetch = cog._fetch_due_reminders

    def counting_fetch(ts: int) -> list[dict]:
        nonlocal queries
        queries += 1
        return original_fetch(ts)

    cog._fetch_due_reminders = counting_fetch  # type: ignore[method-assign]
    with patch.object(reminder_module.tm, "time", return_value=now + 30):
        await cog._deliver_due_reminders()

    assert queries == 0


def test_delete_all_preserves_poll_at_and_prevents_stale_refresh(tmp_path: Path) -> None:
    cog, _bot = _make_cog(tmp_path)
    now = 1_700_000_000

    with patch.object(reminder_module.tm, "time", return_value=now):
        cog._insert_reminder(1, "a", now + 120, now)
        cog._insert_reminder(2, "b", now + 240, now)
        cog._fetch_due_reminders(now)
        stale_version = cog._schedule.version
        poll_before = cog._schedule.poll_at
        assert poll_before == now + 120

        deleted = cog._delete_user_reminders(1)
        assert deleted == 1
        assert cog._schedule.poll_at == poll_before
        assert cog._schedule.version == stale_version + 1

        # An in-flight refresh using the old version must not overwrite the schedule.
        with reminder_module.database(cog.db_path) as conn:
            cog._refresh_schedule(conn, stale_version, now=now + 10)
        assert cog._schedule.version == stale_version + 1
        assert cog._schedule.poll_at == poll_before


def test_delete_keeps_poll_at_zero_before_first_refresh(tmp_path: Path) -> None:
    cog, _bot = _make_cog(tmp_path)
    now = 1_700_000_000

    cog._insert_reminder(1, "a", now + 120, now)
    assert cog._schedule.poll_at == 0
    version_before = cog._schedule.version

    deleted = cog._delete_user_reminder(1, "a")
    assert deleted == 1
    assert cog._schedule.poll_at == 0
    assert cog._schedule.version == version_before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 429, 503])
async def test_first_transient_failure_retries_immediately_and_skips_finalize(
    tmp_path: Path,
    status: int,
) -> None:
    cog, bot = _make_cog(tmp_path)
    attempts = 0

    class FakeUser:
        async def send(self, *, embed: discord.Embed) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise _make_http_error(status)

    bot.get_user.return_value = FakeUser()
    base = 1_700_000_000
    cog._insert_reminder(1, "transient", base, base - 60)

    finalize_calls = 0
    original_finalize = cog._finalize_sent_reminders

    def tracking_finalize(*args: object, **kwargs: object) -> None:
        nonlocal finalize_calls
        finalize_calls += 1
        original_finalize(*args, **kwargs)  # type: ignore[arg-type]

    cog._finalize_sent_reminders = tracking_finalize  # type: ignore[method-assign]

    with patch.object(reminder_module.tm, "time", return_value=base):
        rows = cog._fetch_due_reminders(base)
        sent, failed = await cog._send_due_batch(rows, refresh_next=True)

    assert (sent, failed) == (0, 1)
    assert finalize_calls == 0
    assert attempts == 1

    # Very next tick (30s later) must still retry immediately and clear backoff state on success.
    with patch.object(reminder_module.tm, "time", return_value=base + 30):
        await cog._deliver_due_reminders()

    assert attempts == 2
    assert finalize_calls == 1
    assert cog._delivery_failures == {}
    assert cog._fetch_due_reminders(base + 60) == []


@pytest.mark.asyncio
async def test_repeated_503_applies_bounded_backoff_logs_warnings_and_clears_hol(tmp_path: Path) -> None:
    cog, bot = _make_cog(tmp_path)
    attempts: dict[int, int] = {}
    delivered: list[int] = []

    class FakeUser:
        async def send(self, *, embed: discord.Embed) -> None:
            name = (embed.description or "").split("> ", 1)[1]
            rid = int(name.removeprefix("r"))
            attempts[rid] = attempts.get(rid, 0) + 1
            if rid <= _DUE_BATCH_SIZE:
                raise _make_http_error(503)
            delivered.append(rid)

    bot.get_user.return_value = FakeUser()
    base = 1_700_000_000
    for i in range(1, _DUE_BATCH_SIZE + 2):
        cog._insert_reminder(i, f"r{i}", base, base - 60)

    handler = _LogCounter()
    logger = logging.getLogger("cogs.reminder")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    prev_propagate = logger.propagate
    logger.propagate = False
    try:
        for tick in range(10):
            with patch.object(reminder_module.tm, "time", return_value=base + tick * 30):
                await cog._deliver_due_reminders()
    finally:
        logger.removeHandler(handler)
        logger.propagate = prev_propagate

    # Reminder #51 behind a full batch of 50 persistently failing rows is delivered once they back off.
    assert delivered == [_DUE_BATCH_SIZE + 1]
    assert attempts[1] == 5
    # Only the very first failure per reminder logs a traceback; repeats log warnings.
    assert handler.tracebacks == _DUE_BATCH_SIZE
    assert handler.warnings == _DUE_BATCH_SIZE * 4


@pytest.mark.asyncio
async def test_backoff_steps_are_bounded_and_schedule_wakes_at_retry_at(tmp_path: Path) -> None:
    cog, _bot = _make_cog(tmp_path)
    base = 1_700_000_000
    cog._insert_reminder(1, "flaky", base, base - 60)
    rid = cog._fetch_due_reminders(base)[0]["id"]
    err = _make_http_error(503)

    # First two failures do not back off.
    for _ in range(_BACKOFF_FAILURE_THRESHOLD - 1):
        cog._record_delivery_failure(rid, base, err)
        assert cog._delivery_failures[rid].retry_at == 0

    now = base
    expected_steps = (*_BACKOFF_STEPS_SECONDS, _BACKOFF_STEPS_SECONDS[-1], _BACKOFF_STEPS_SECONDS[-1])
    for step in expected_steps:
        cog._record_delivery_failure(rid, now, err)
        assert cog._delivery_failures[rid].retry_at == now + step
        now += step

    # Verify _fetch_due_reminders skips the backed-off row and sets poll_at to retry_at (capped by idle recheck).
    check_time = now - _BACKOFF_STEPS_SECONDS[-1] + 30
    with patch.object(reminder_module.tm, "time", return_value=check_time):
        assert cog._fetch_due_reminders(check_time) == []
    assert cog._schedule.poll_at == check_time + reminder_module._IDLE_RECHECK_SECONDS

    # With a shorter backoff (60s), poll_at wakes right at retry_at instead of polling every 30s.
    cog._clear_delivery_failures([rid])
    for _ in range(_BACKOFF_FAILURE_THRESHOLD):
        cog._record_delivery_failure(rid, base, err)
    assert cog._delivery_failures[rid].retry_at == base + _BACKOFF_STEPS_SECONDS[0]
    assert cog._fetch_due_reminders(base + 30) == []
    assert cog._schedule.poll_at == base + _BACKOFF_STEPS_SECONDS[0]


def test_backoff_state_cleared_on_delete_and_nuke(tmp_path: Path) -> None:
    cog, _bot = _make_cog(tmp_path)
    base = 1_700_000_000
    cog._insert_reminder(1, "one", base, base - 60)
    cog._insert_reminder(2, "two", base, base - 60)
    cog._insert_reminder(2, "three", base, base - 60)
    rows = cog._fetch_due_reminders(base)
    err = _make_http_error(503)

    for row in rows:
        for _ in range(_BACKOFF_FAILURE_THRESHOLD):
            cog._record_delivery_failure(row["id"], base, err)

    assert len(cog._delivery_failures) == 3

    assert cog._delete_user_reminder(1, "one") == 1
    assert rows[0]["id"] not in cog._delivery_failures
    assert len(cog._delivery_failures) == 2

    assert cog._delete_user_reminders(2) == 2
    assert cog._delivery_failures == {}


@pytest.mark.asyncio
async def test_send_due_batch_skips_backed_off_rows_even_when_fetch_mocked(tmp_path: Path) -> None:
    cog, bot = _make_cog(tmp_path)
    sent_names: list[str] = []

    class FakeUser:
        async def send(self, *, embed: discord.Embed) -> None:
            sent_names.append((embed.description or "").split("> ", 1)[1])

    bot.get_user.return_value = FakeUser()
    base = 1_700_000_000
    err = _make_http_error(503)
    for _ in range(_BACKOFF_FAILURE_THRESHOLD):
        cog._record_delivery_failure(1, base, err)

    rows = [
        {"id": 1, "user_id": 1, "name": "backed-off"},
        {"id": 2, "user_id": 2, "name": "ready"},
    ]
    cog._finalize_sent_reminders = MagicMock()  # type: ignore[method-assign]

    with patch.object(reminder_module.tm, "time", return_value=base + 30):
        sent_count, failed_count = await cog._send_due_batch(rows, refresh_next=True)

    assert (sent_count, failed_count) == (1, 0)
    assert sent_names == ["ready"]
    cog._finalize_sent_reminders.assert_called_once_with([2], {2}, refresh_next=True)


def test_fetch_due_reminders_handles_more_backed_off_than_sqlite_max_vars(tmp_path: Path) -> None:
    cog, _bot = _make_cog(tmp_path)
    base = 1_700_000_000
    count = _SQLITE_MAX_VARS + 10
    for i in range(1, count + 2):
        cog._insert_reminder(i, f"r{i}", base, base - 60)

    err = _make_http_error(503)
    for rid in range(1, count + 1):
        for _ in range(_BACKOFF_FAILURE_THRESHOLD):
            cog._record_delivery_failure(rid, base, err)

    rows = cog._fetch_due_reminders(base + 10)
    assert [row["name"] for row in rows] == [f"r{count + 1}"]


@pytest.mark.asyncio
async def test_send_due_batch_computes_retry_at_from_failure_timestamp(tmp_path: Path) -> None:
    cog, bot = _make_cog(tmp_path)
    base = 1_700_000_000
    failure_time = base + 45
    clock = {"now": base}
    err = _make_http_error(503)

    for _ in range(_BACKOFF_FAILURE_THRESHOLD - 1):
        cog._record_delivery_failure(1, base, err)

    class SlowFailingUser:
        async def send(self, *, embed: discord.Embed) -> None:
            clock["now"] = failure_time
            raise _make_http_error(503)

    bot.get_user.return_value = SlowFailingUser()
    rows = [{"id": 1, "user_id": 1, "name": "slow"}]

    with patch.object(reminder_module.tm, "time", side_effect=lambda: clock["now"]):
        sent_count, failed_count = await cog._send_due_batch(rows)

    assert (sent_count, failed_count) == (0, 1)
    assert cog._delivery_failures[1].retry_at == failure_time + _BACKOFF_STEPS_SECONDS[0]


@pytest.mark.asyncio
async def test_expired_retries_cannot_starve_later_rows(tmp_path: Path) -> None:
    cog, _ = _make_cog(tmp_path)
    base = 1_700_000_000
    with reminder_module.database(cog.db_path) as conn:
        conn.executemany(
            "INSERT INTO reminders(user_id, name, remind_at, created_at) VALUES (?, 'test', ?, ?)",
            ((i, base, base) for i in range(1, 3002)),
        )
    batches = []

    async def fail_batch(rows: list[dict], **kwargs: bool) -> tuple[int, int]:
        batches.append(rows[0]["id"])
        return 0, len(rows)

    with patch.object(cog, "_send_due_batch", side_effect=fail_batch):
        for tick in range(62):
            with patch.object(reminder_module.tm, "time", return_value=base + tick * 30):
                await cog._deliver_due_reminders()
    assert batches == [*range(1, 3002, _DUE_BATCH_SIZE), 1]
