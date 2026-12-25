"""Run with python -m benchmarks.hot_paths. All files are temporary."""

from __future__ import annotations

import asyncio
import json
import statistics
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

from cogs.template import Template
from core import app_commands
from core.cache import cache
from core.database import database
from core.templates import TemplateStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


async def measure(operation: Callable[[], Awaitable[None]]) -> float:
    samples = []
    for _ in range(7):
        cache.clear()
        start = time.perf_counter()
        await operation()
        samples.append((time.perf_counter() - start) * 1000)
    return round(statistics.median(samples), 3)


async def cache_hits() -> None:
    cache.set("hot", 1)
    for _ in range(100_000):
        await cache.get_or_set_async("hot", int)


async def missing_mentions() -> None:
    for _ in range(1000):
        app_commands.command_mention("missing", {})


async def failed_requests() -> int:
    calls = 0

    async def unavailable() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return 503

    results = await asyncio.gather(
        *(cache.get_or_set_async("upstream", unavailable, cache_if=lambda value: value == 200) for _ in range(30))
    )
    assert results == [503] * 30
    return calls


async def benchmark(root: Path) -> None:
    store = TemplateStore(root / "templates.db")
    store.initialize()
    cog = Template(Mock(), store=store)
    with database(store.path) as conn:
        payload = json.dumps({"description": "z" * 2000})
        conn.executemany(
            "INSERT INTO templates(user_id, name, content, embed_json, created_at, updated_at) "
            "VALUES (1, ?, ?, ?, 1, 1)",
            ((f"name{i:04}", "c" * 1500, payload) for i in range(1000)),
        )

    async def autocomplete() -> None:
        choices = await cog._template_choices(1, "99")
        assert len(choices) == 19

    with patch.object(app_commands, "APP_COMMAND_IDS_PATH", root / "commands.json"):
        app_commands.save_persisted_command_ids({f"cmd_{i}": i for i in range(120)})
        results = {
            "cache_hits_100k_ms": await measure(cache_hits),
            "unknown_mentions_1k_ms": await measure(missing_mentions),
            "cold_autocomplete_1k_templates_ms": await measure(autocomplete),
            "upstream_calls_for_30_waiters": await failed_requests(),
        }
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(benchmark(Path(directory)))
