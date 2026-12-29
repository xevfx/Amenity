from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw, ImageFont

import cogs.fun as fun
from core.cache import cache

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def _make_avatar_bytes(color: tuple[int, int, int, int] = (20, 120, 220, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (128, 128), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_fun_cog() -> fun.Fun:
    return fun.Fun.__new__(fun.Fun)


def _clear_fun_caches() -> None:
    with fun._font_cache_lock:
        fun._font_cache.clear()
    with fun._template_cache_lock:
        fun._template_cache.clear()
    with fun._faker_cache_lock:
        fun._faker_cache.clear()


@pytest.fixture(autouse=True)
def isolate_fun_caches() -> Iterator[None]:
    _clear_fun_caches()
    yield
    _clear_fun_caches()


def test_template_cache_returns_independent_copies_and_loads_once(monkeypatch: pytest.MonkeyPatch) -> None:
    open_calls = 0
    real_open = Image.open

    def counting_open(path: Path | str, *args: object, **kwargs: object) -> Image.Image:
        nonlocal open_calls
        open_calls += 1
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Image, "open", counting_open)

    first = fun._cached_template("whiteboard.png")
    baseline_pixel = first.getpixel((0, 0))
    mutated_color = (255, 0, 255, 255) if baseline_pixel != (255, 0, 255, 255) else (0, 255, 0, 255)
    ImageDraw.Draw(first).rectangle((0, 0, 40, 40), fill=mutated_color)

    second = fun._cached_template("whiteboard.png")
    assert second is not first
    assert second.getpixel((0, 0)) == baseline_pixel
    assert open_calls == 1


def test_template_cache_concurrent_meme_generation_is_isolated(tmp_path: Path) -> None:
    avatar_bytes = _make_avatar_bytes()

    def render(index: int) -> tuple[str, bytes]:
        kind = index % 3
        output = tmp_path / f"meme_{index}.png"
        if kind == 0:
            ok = fun._generate_rip(avatar_bytes, str(output), f"User {index}")
            label = "rip"
        elif kind == 1:
            ok = fun._generate_waiting(str(output), f"Waiting #{index}")
            label = "waiting"
        else:
            ok = fun._generate_whiteboard(str(output), f"Whiteboard note {index}")
            label = "whiteboard"
        assert ok is True
        return label, output.read_bytes()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(render, range(16)))

    assert len(results) == 16
    assert {label for label, _ in results} == {"rip", "waiting", "whiteboard"}
    assert all(data.startswith(b"\x89PNG") for _, data in results)

    # Cached templates must still match freshly decoded originals pixel-for-pixel.
    for filename in ("rip.jpg", "waiting.jpg", "whiteboard.png"):
        with Image.open(fun.MEME_ASSETS_DIR / filename) as expected_raw:
            expected = expected_raw.convert("RGBA")
            cached = fun._cached_template(filename)
            assert cached.tobytes() == expected.tobytes()


def test_generate_rip_reuses_font_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    truetype_calls = 0
    real_truetype = ImageFont.truetype

    def counting_truetype(font: str, size: int, *args: object, **kwargs: object) -> ImageFont.FreeTypeFont:
        nonlocal truetype_calls
        truetype_calls += 1
        return real_truetype(font, size, *args, **kwargs)

    monkeypatch.setattr(ImageFont, "truetype", counting_truetype)

    avatar_bytes = _make_avatar_bytes()
    out1 = tmp_path / "rip1.png"
    out2 = tmp_path / "rip2.png"

    assert fun._generate_rip(avatar_bytes, str(out1), "A Very Long Display Name Here") is True
    calls_after_first = truetype_calls
    assert calls_after_first > 0

    assert fun._generate_rip(avatar_bytes, str(out2), "A Very Long Display Name Here") is True
    assert truetype_calls == calls_after_first


def test_generate_rip_concurrent_font_cache_init(tmp_path: Path) -> None:
    avatar_bytes = _make_avatar_bytes()

    def render(index: int) -> bool:
        return fun._generate_rip(avatar_bytes, str(tmp_path / f"rip_{index}.png"), f"Long Concurrent Name {index}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(render, range(8)))


def test_faker_cache_is_bounded_lru_and_generates_varied_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    created_locales: list[str] = []

    class FakeLocaleGenerator:
        def __init__(self, locale: str) -> None:
            created_locales.append(locale)
            self.locale = locale

    monkeypatch.setattr(fun, "Faker", FakeLocaleGenerator)

    for i in range(fun._FAKER_CACHE_MAXSIZE):
        fun._cached_faker(f"loc_{i}")
    assert len(fun._faker_cache) == fun._FAKER_CACHE_MAXSIZE

    # Touch loc_0 so loc_1 becomes the least recently used entry.
    first_again = fun._cached_faker("loc_0")
    assert len(created_locales) == fun._FAKER_CACHE_MAXSIZE

    fun._cached_faker("loc_new")
    assert len(fun._faker_cache) == fun._FAKER_CACHE_MAXSIZE
    assert "loc_1" not in fun._faker_cache
    assert "loc_0" in fun._faker_cache
    assert fun._cached_faker("loc_0") is first_again

    # Restore real Faker and verify cached instances still return varied addresses.
    monkeypatch.undo()
    _clear_fun_caches()
    locales = {"US": "en_US"}
    addresses = {fun._generate_address("US", locales)[0] for _ in range(6)}
    assert len(addresses) > 1
    assert len(fun._faker_cache) == 1


@pytest.mark.asyncio
async def test_dictionary_query_length_cap() -> None:
    cog = _make_fun_cog()
    fetch_mock = AsyncMock(return_value=([{"word": "a" * 100, "meanings": []}], 200))
    cog._fetch_json = fetch_mock  # type: ignore[method-assign]
    ctx = AsyncMock()

    await cog.dictionary.callback(cog, ctx, word="a" * (fun._MAX_DICTIONARY_QUERY_LENGTH + 1))
    fetch_mock.assert_not_awaited()
    ctx.send.assert_awaited_once_with(f"Word must be {fun._MAX_DICTIONARY_QUERY_LENGTH} characters or less.")

    ctx.send.reset_mock()
    await cog.dictionary.callback(cog, ctx, word="a" * fun._MAX_DICTIONARY_QUERY_LENGTH)
    fetch_mock.assert_awaited_once()
    assert ctx.send.await_args.kwargs.get("embed") is not None


@pytest.mark.asyncio
async def test_dictionary_caches_404_with_short_ttl_without_extending(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_000.0
    monkeypatch.setattr("core.cache.time.monotonic", lambda: now)

    cog = _make_fun_cog()
    calls = 0

    async def fake_fetch(url: str, *, headers: dict[str, str] | None = None) -> tuple[object, int]:
        nonlocal calls
        calls += 1
        return ({"title": "No Definitions Found"}, 404)

    cog._fetch_json = fake_fetch  # type: ignore[method-assign]
    ctx = AsyncMock()

    for _ in range(5):
        await cog.dictionary.callback(cog, ctx, word="NoSuchWord")
    assert calls == 1

    # Advance past half the negative TTL; hit must NOT extend expiry.
    now += 200.0
    await cog.dictionary.callback(cog, ctx, word="nosuchword")
    assert calls == 1

    # Advance past the original 300s expiry (total 301s, far below the 6h hit TTL).
    now += 101.0
    await cog.dictionary.callback(cog, ctx, word="nosuchword")
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        ({"error": "rate limited"}, 429),
        ({"error": "unavailable"}, 503),
        (None, None),
        ({"unexpected": "object"}, 200),
        (None, 200),
    ],
)
async def test_dictionary_does_not_cache_transient_or_malformed_responses(response: tuple[object, int | None]) -> None:
    cog = _make_fun_cog()
    fetch_mock = AsyncMock(return_value=response)
    cog._fetch_json = fetch_mock  # type: ignore[method-assign]
    ctx = AsyncMock()

    await cog.dictionary.callback(cog, ctx, word="transientword")
    await cog.dictionary.callback(cog, ctx, word="transientword")
    assert fetch_mock.await_count == 2


@pytest.mark.asyncio
async def test_dictionary_caches_valid_200_list_for_six_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_000.0
    monkeypatch.setattr("core.cache.time.monotonic", lambda: now)

    cog = _make_fun_cog()
    payload = [{"word": "cache", "meanings": [{"partOfSpeech": "noun", "definitions": [{"definition": "A store."}]}]}]
    fetch_mock = AsyncMock(return_value=(payload, 200))
    cog._fetch_json = fetch_mock  # type: ignore[method-assign]
    ctx = AsyncMock()

    await cog.dictionary.callback(cog, ctx, word="cache")
    now += 21_599.0
    await cog.dictionary.callback(cog, ctx, word="CACHE")
    assert fetch_mock.await_count == 1
    assert cache.has("dictionary:cache")

    now += 2.0
    await cog.dictionary.callback(cog, ctx, word="cache")
    assert fetch_mock.await_count == 2
