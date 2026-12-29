import asyncio
import time
from contextlib import suppress

import aiohttp
import pytest

from api import log


@pytest.mark.asyncio
async def test_webhook_session_uses_30s_timeout_and_closes() -> None:
    assert log.WEBHOOK_TIMEOUT.total == 30

    try:
        session = log._get_webhook_session()
        assert session.timeout.total == 30
        assert session.timeout == log.WEBHOOK_TIMEOUT
        assert log._get_webhook_session() is session
        assert not session.closed

        await log.close_webhook_sessions()
        assert session.closed
        assert asyncio.get_running_loop() not in log._webhook_sessions

        recreated = log._get_webhook_session()
        assert recreated is not session
        assert not recreated.closed
        assert recreated.timeout.total == 30
    finally:
        await log.close_webhook_sessions()


@pytest.mark.asyncio
async def test_webhook_session_times_out_against_hung_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(log, "WEBHOOK_TIMEOUT", aiohttp.ClientTimeout(total=0.15))

    handler_tasks: set[asyncio.Task[None]] = set()
    request_received = asyncio.Event()

    async def stall_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            handler_tasks.add(task)
        try:
            await reader.read(1024)
            request_received.set()
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            pass
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
            if task is not None:
                handler_tasks.discard(task)

    server = await asyncio.start_server(stall_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    try:
        session = log._get_webhook_session()
        assert session.timeout.total == 0.15

        started = time.monotonic()
        with pytest.raises(TimeoutError):
            async with session.post(f"http://127.0.0.1:{port}/webhook", json={"content": "test"}):
                pass
        elapsed = time.monotonic() - started

        assert request_received.is_set()
        assert elapsed < 2.0
    finally:
        await log.close_webhook_sessions()
        for task in list(handler_tasks):
            task.cancel()
        if handler_tasks:
            await asyncio.gather(*handler_tasks, return_exceptions=True)
        server.close()
        await server.wait_closed()
