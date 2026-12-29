from __future__ import annotations

import io
import os
import tempfile
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import aiohttp
import discord
import pytest
from PIL import Image

from cogs import user_utility

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


class _FakeChunkStream:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        if self._payload:
            yield self._payload


class _FakeResponse:
    def __init__(self, status: int, payload: bytes = b"", *, content_length: int | None = None) -> None:
        self.status = status
        self.content = _FakeChunkStream(payload)
        self.content_length = len(payload) if content_length is None else content_length

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _ScriptedSession:
    def __init__(self, outcomes: list[_FakeResponse | BaseException]) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def get(self, _url: str) -> _FakeResponse:
        self.calls += 1
        outcome = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def close(self) -> None:
        return None


class _FakeCtx:
    def __init__(self, *, fail_send: Exception | None = None) -> None:
        self.author = SimpleNamespace(
            id=424242,
            display_avatar=SimpleNamespace(url="https://example.com/avatar.png"),
        )
        self._fail_send = fail_send
        self.sent: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def send(self, *args: object, **kwargs: object) -> None:
        if self._fail_send is not None:
            raise self._fail_send
        self.sent.append((args, kwargs))


def _make_png_bytes(size: tuple[int, int] = (4, 4), color: tuple[int, int, int, int] = (10, 20, 30, 255)) -> bytes:
    buf = io.BytesIO()
    with Image.new("RGBA", size, color) as img:
        img.save(buf, format="PNG")
    return buf.getvalue()


def _make_cog(monkeypatch: pytest.MonkeyPatch, session: object | None = None) -> user_utility.UserUtility:
    monkeypatch.setattr(user_utility, "create_http_session", lambda: session or _ScriptedSession([]))
    return user_utility.UserUtility(Mock())


def test_generate_qr_bytes_and_legacy_file_helper(tmp_path: Path) -> None:
    assert user_utility.generate_qr_bytes("") is None

    png_bytes = user_utility.generate_qr_bytes("https://example.com", fill_gradient=user_utility.QR_GRADIENT)
    assert isinstance(png_bytes, bytes)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    with Image.open(io.BytesIO(png_bytes)) as img:
        assert img.format == "PNG"
        assert img.width > 0 and img.height > 0

    out_file = tmp_path / "nested" / "legacy.png"
    assert user_utility.generate_qr("hello", str(out_file)) is True
    assert out_file.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_qr_upload_uses_bytesio_and_leaks_no_temp_files(monkeypatch: pytest.MonkeyPatch) -> None:
    cog = _make_cog(monkeypatch)
    orig_tempdir = tempfile.tempdir
    with tempfile.TemporaryDirectory() as bench_tmp:
        tempfile.tempdir = bench_tmp
        try:
            ok_ctx = _FakeCtx()
            await cog.qr_text.callback(cog, ok_ctx, txt="hello world")
            assert os.listdir(bench_tmp) == []
            assert len(ok_ctx.sent) == 1
            uploaded = ok_ctx.sent[0][1]["file"]
            assert isinstance(uploaded, discord.File)
            assert isinstance(uploaded.fp, io.BytesIO)
            assert uploaded.filename == f"textqr_{ok_ctx.author.id}.png"
            assert uploaded.fp.getvalue().startswith(b"\x89PNG\r\n\x1a\n")

            fail_ctx = _FakeCtx(fail_send=RuntimeError("discord send failed"))
            with pytest.raises(RuntimeError, match="discord send failed"):
                await cog.qr_text.callback(cog, fail_ctx, txt="hello world")
            assert os.listdir(bench_tmp) == []
        finally:
            tempfile.tempdir = orig_tempdir


@pytest.mark.asyncio
async def test_qr_generate_timeout_sends_busy_message(monkeypatch: pytest.MonkeyPatch) -> None:
    cog = _make_cog(monkeypatch)

    async def _timeout(*_args: object, **_kwargs: object) -> bytes | None:
        raise TimeoutError("queue full")

    monkeypatch.setattr(user_utility, "run_cpu", _timeout)
    ctx = _FakeCtx()
    result = await cog._generate_qr_for_command(ctx, "hello")
    assert result is None
    assert len(ctx.sent) == 1
    assert "busy" in ctx.sent[0][0][0].lower()
    assert ctx.sent[0][1]["ephemeral"] is True


@pytest.mark.asyncio
async def test_qr_crypto_length_cap_allows_long_addresses_and_rejects_oversized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog = _make_cog(monkeypatch)
    gen_calls = 0

    def _fake_gen(data: str, **_kwargs: object) -> bytes:
        nonlocal gen_calls
        gen_calls += 1
        assert data
        return b"\x89PNG-fake"

    monkeypatch.setattr(user_utility, "generate_qr_bytes", _fake_gen)

    # Cardano Shelley / Monero addresses are typically ~95-108 chars.
    valid_ctx = _FakeCtx()
    await cog.qr_crypto.callback(cog, valid_ctx, "xmr", addy="4" + "a" * 107)
    assert gen_calls == 1
    assert "file" in valid_ctx.sent[0][1]

    too_long_ctx = _FakeCtx()
    await cog.qr_crypto.callback(cog, too_long_ctx, "btc", addy="a" * (user_utility.MAX_QR_CRYPTO_LENGTH + 1))
    assert gen_calls == 1
    assert "file" not in too_long_ctx.sent[0][1]
    assert too_long_ctx.sent[0][1]["ephemeral"] is True
    assert too_long_ctx.sent[0][1]["delete_after"] == 5
    assert str(user_utility.MAX_QR_CRYPTO_LENGTH) in too_long_ctx.sent[0][1]["embed"].description


@pytest.mark.asyncio
async def test_qr_url_and_esewa_length_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    cog = _make_cog(monkeypatch)
    gen_calls = 0

    def _fake_gen(data: str, **_kwargs: object) -> bytes:
        nonlocal gen_calls
        gen_calls += 1
        assert data
        return b"\x89PNG-fake"

    monkeypatch.setattr(user_utility, "generate_qr_bytes", _fake_gen)

    # URL at boundary succeeds, over boundary fails before generation.
    boundary_url = "https://example.com/" + "u" * (user_utility.MAX_QR_URL_LENGTH - len("https://example.com/"))
    ok_url_ctx = _FakeCtx()
    await cog.qr_url.callback(cog, ok_url_ctx, url=boundary_url)
    assert gen_calls == 1
    assert "file" in ok_url_ctx.sent[0][1]

    bad_url_ctx = _FakeCtx()
    await cog.qr_url.callback(cog, bad_url_ctx, url=boundary_url + "x")
    assert gen_calls == 1
    assert bad_url_ctx.sent[0][1]["ephemeral"] is True
    assert bad_url_ctx.sent[0][1]["delete_after"] == 5
    assert str(user_utility.MAX_QR_URL_LENGTH) in bad_url_ctx.sent[0][1]["embed"].description

    # eSewa at boundary succeeds; oversized number or fullname fails before generation.
    ok_esewa_ctx = _FakeCtx()
    await cog.qr_esewa.callback(
        cog,
        ok_esewa_ctx,
        "9" * user_utility.MAX_QR_ESEWA_NUMBER_LENGTH,
        fullname="N" * user_utility.MAX_QR_ESEWA_NAME_LENGTH,
    )
    assert gen_calls == 2
    assert "file" in ok_esewa_ctx.sent[0][1]

    bad_num_ctx = _FakeCtx()
    await cog.qr_esewa.callback(cog, bad_num_ctx, "9" * (user_utility.MAX_QR_ESEWA_NUMBER_LENGTH + 1), fullname="Alice")
    assert gen_calls == 2
    assert bad_num_ctx.sent[0][1]["ephemeral"] is True
    assert bad_num_ctx.sent[0][1]["delete_after"] == 5
    assert str(user_utility.MAX_QR_ESEWA_NUMBER_LENGTH) in bad_num_ctx.sent[0][1]["embed"].description

    bad_name_ctx = _FakeCtx()
    await cog.qr_esewa.callback(
        cog,
        bad_name_ctx,
        "9800000000",
        fullname="N" * (user_utility.MAX_QR_ESEWA_NAME_LENGTH + 1),
    )
    assert gen_calls == 2
    assert bad_name_ctx.sent[0][1]["ephemeral"] is True
    assert bad_name_ctx.sent[0][1]["delete_after"] == 5
    assert str(user_utility.MAX_QR_ESEWA_NAME_LENGTH) in bad_name_ctx.sent[0][1]["embed"].description


@pytest.mark.asyncio
async def test_deco_preview_negative_caches_corrupt_and_oversized_http_200(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ScriptedSession([_FakeResponse(200, b"not-a-valid-image")])
    cog = _make_cog(monkeypatch, session)
    assert cog._preview_failures.default_ttl == 300.0
    assert cog._preview_failures._max_entries == 128

    for _ in range(5):
        assert await cog._fetch_deco_preview("https://cdn.example.test/corrupt.png", "sku-corrupt") is None
    assert session.calls == 1
    assert not cog._previews.has("sku-corrupt")
    assert cog._preview_failures.has("sku-corrupt")

    oversized_session = _ScriptedSession(
        [_FakeResponse(200, b"x", content_length=user_utility.MAX_DECO_PREVIEW_BYTES + 1)]
    )
    cog.aiohttp = oversized_session
    for _ in range(3):
        assert await cog._fetch_deco_preview("https://cdn.example.test/huge.png", "sku-huge") is None
    assert oversized_session.calls == 1
    assert not cog._previews.has("sku-huge")
    assert cog._preview_failures.has("sku-huge")

    empty_session = _ScriptedSession([_FakeResponse(200, b"")])
    cog.aiohttp = empty_session
    for _ in range(3):
        assert await cog._fetch_deco_preview("https://cdn.example.test/empty.png", "sku-empty") is None
    assert empty_session.calls == 1
    assert cog._preview_failures.has("sku-empty")


@pytest.mark.asyncio
async def test_deco_preview_failures_do_not_evict_valid_previews(monkeypatch: pytest.MonkeyPatch) -> None:
    cog = _make_cog(monkeypatch, _ScriptedSession([_FakeResponse(200, b"corrupt")]))

    for idx in range(user_utility.DECO_PREVIEW_CACHE_ENTRIES):
        cog._previews.set(f"valid-{idx}", b"valid-png")
    assert len(cog._previews) == user_utility.DECO_PREVIEW_CACHE_ENTRIES

    for idx in range(100):
        assert await cog._fetch_deco_preview(f"https://cdn.example.test/bad-{idx}.png", f"bad-{idx}") is None

    assert len(cog._previews) == user_utility.DECO_PREVIEW_CACHE_ENTRIES
    for idx in range(user_utility.DECO_PREVIEW_CACHE_ENTRIES):
        assert cog._previews.get(f"valid-{idx}") == b"valid-png"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sku", "failure"),
    [
        ("sku-timeout", TimeoutError("timed out")),
        ("sku-client-err", aiohttp.ClientConnectionError("reset")),
        ("sku-429", _FakeResponse(429, b"rate limited")),
        ("sku-500", _FakeResponse(500, b"server error")),
        ("sku-503", _FakeResponse(503, b"unavailable")),
    ],
)
async def test_deco_preview_does_not_negative_cache_transient_errors(
    monkeypatch: pytest.MonkeyPatch,
    sku: str,
    failure: _FakeResponse | BaseException,
) -> None:
    valid_png = _make_png_bytes()
    session = _ScriptedSession([failure, _FakeResponse(200, valid_png)])
    cog = _make_cog(monkeypatch, session)

    first = await cog._fetch_deco_preview("https://cdn.example.test/item.png", sku)
    assert first is None
    assert not cog._preview_failures.has(sku)

    second = await cog._fetch_deco_preview("https://cdn.example.test/item.png", sku)
    assert isinstance(second, bytes) and second.startswith(b"\x89PNG\r\n\x1a\n")
    assert session.calls == 2
    assert cog._previews.has(sku)
