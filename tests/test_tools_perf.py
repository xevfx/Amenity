from __future__ import annotations

import asyncio
import glob
import io
import os
import tempfile
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from discord import app_commands
from discord.ext import commands
from PIL import Image

import cogs.tools as tools_module
from core.cache import cache

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import discord


def _make_png_bytes(color: tuple[int, int, int, int] = (10, 20, 30, 255)) -> bytes:
    buf = io.BytesIO()
    with Image.new("RGBA", (32, 32), color) as img:
        img.save(buf, "PNG")
    return buf.getvalue()


class _FakeContent:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        for offset in range(0, len(self._body), size):
            yield self._body[offset : offset + size]


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        json_data: object = None,
        body: bytes = b"",
        content_length: int | None = None,
        delay: float = 0.0,
    ) -> None:
        self.status = status
        self._json = json_data
        self._body = body
        self.content_length = len(body) if content_length is None else content_length
        self._delay = delay
        self.content = _FakeContent(body)

    async def __aenter__(self) -> _FakeResponse:
        if self._delay:
            await asyncio.sleep(self._delay)
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def json(self, content_type: str | None = None) -> object:
        return self._json

    async def read(self) -> bytes:
        return self._body

    async def text(self) -> str:
        return self._body.decode("utf-8")


def _make_tools_cog() -> tuple[tools_module.Tools, MagicMock]:
    bot = MagicMock()
    bot.tree = MagicMock()
    session = MagicMock()
    session.closed = False
    session.close = AsyncMock()
    with patch("cogs.tools.create_http_session", return_value=session):
        cog = tools_module.Tools(bot)
    return cog, session


def _make_ctx(author_id: int = 12345, defer_exc: Exception | None = None) -> MagicMock:
    ctx = MagicMock()
    ctx.author = MagicMock()
    ctx.author.id = author_id
    ctx.author.__str__ = lambda _self: "tester#0001"
    ctx.author.display_avatar = MagicMock()
    ctx.author.display_avatar.url = "https://cdn.example/avatar.png"
    ctx.author.display_avatar.with_format.return_value.with_size.return_value = "https://cdn.example/avatar.png"
    ctx.defer = AsyncMock(side_effect=defer_exc)
    ctx.send = AsyncMock()
    ctx.reply = AsyncMock()
    return ctx


def _make_interaction(user_id: int = 12345) -> MagicMock:
    interaction = MagicMock()
    interaction.user = MagicMock()
    interaction.user.id = user_id
    interaction.created_at = datetime.now(UTC)
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_attachment(
    *,
    filename: str = "image.png",
    data: bytes | None = None,
    size: int | None = None,
    content_type: str | None = "image/png",
) -> MagicMock:
    payload = _make_png_bytes() if data is None else data
    attachment = MagicMock()
    attachment.filename = filename
    attachment.size = len(payload) if size is None else size
    attachment.content_type = content_type
    attachment.read = AsyncMock(return_value=payload)
    return attachment


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()
    yield
    cache.clear()


@pytest.mark.asyncio
async def test_wikipedia_uses_single_generator_request_and_sorts_by_index() -> None:
    cog, session = _make_tools_cog()
    calls: list[dict[str, object]] = []

    def fake_get(
        url: str,
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _FakeResponse:
        calls.append({"url": url, "params": params, "headers": headers})
        return _FakeResponse(
            json_data={
                "query": {
                    "pages": {
                        "20": {"index": 3, "title": "Third", "extract": "Third article extract."},
                        "10": {
                            "index": 1,
                            "title": "First",
                            "extract": "First article lead extract.",
                            "fullurl": "https://en.wikipedia.org/wiki/First",
                            "thumbnail": {"source": "https://upload.wikimedia.org/first.png"},
                        },
                        "30": {"index": 2, "title": "Second", "extract": "Second fallback extract."},
                        "40": {"title": "NoIndex"},
                    }
                }
            }
        )

    session.get = fake_get
    try:
        results, top_page = await cog._search_wikipedia("python")
        assert len(calls) == 1
        params = calls[0]["params"]
        assert isinstance(params, dict)
        assert params["generator"] == "search"
        assert params["gsrsearch"] == "python"
        assert params["gsrlimit"] == 5
        assert params["pilimit"] == 5
        assert params["exlimit"] == 5
        assert params["exintro"] == 1
        assert params["explaintext"] == 1
        assert params["exchars"] == 320
        assert [item["title"] for item in results] == ["First", "Second", "Third", "NoIndex"]
        assert top_page is not None and top_page["title"] == "First"

        ctx = _make_ctx()
        await cog.wikipedia.callback(cog, ctx, query="python")
        assert len(calls) == 1  # served from cache
        embed = ctx.send.call_args.kwargs["embed"]
        more_field = next(field for field in embed.fields if field.name == "More Results")
        assert "Second fallback extract." in more_field.value
        assert "Third article extract." in more_field.value
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_wikipedia_handles_non_200_and_missing_query() -> None:
    cog, session = _make_tools_cog()
    try:
        session.get = lambda *args, **kwargs: _FakeResponse(status=503, json_data={})
        assert await cog._fetch_wikipedia("down") == ([], None)

        session.get = lambda *args, **kwargs: _FakeResponse(status=200, json_data={})
        assert await cog._fetch_wikipedia("empty") == ([], None)
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_tavily_usage_sync_is_decoupled_and_tracked_until_unload() -> None:
    cog, session = _make_tools_cog()
    usage_started = asyncio.Event()
    usage_finished = asyncio.Event()

    session.post = lambda *args, **kwargs: _FakeResponse(
        json_data={
            "results": [{"title": "Example", "url": "https://example.com", "content": "Hello"}],
            "usage": {"credits": 1},
        }
    )

    def slow_usage_get(*args: object, **kwargs: object) -> _FakeResponse:
        usage_started.set()
        return _FakeResponse(
            json_data={"account": {"plan_usage": 5, "plan_limit": 1000}},
            delay=0.2,
        )

    session.get = slow_usage_get
    assert tools_module.TAVILY_SEARCH_CACHE_TTL == 300
    assert cog.web_search._max_concurrency is not None
    assert cog.web_search._max_concurrency.number == 5
    assert cog.web_search._max_concurrency.per == commands.BucketType.default
    assert cog.web_search._max_concurrency.wait is True

    ctx = _make_ctx()
    with (
        patch.dict(os.environ, {"TAVILY_API_KEY": "test-key"}),
        patch.object(
            tools_module.Tools,
            "_write_tavily_usage",
            staticmethod(lambda _data: usage_finished.set()),
        ),
    ):
        t0 = time.perf_counter()
        await cog.web_search.callback(cog, ctx, query="fast search")
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.15
        assert len(cog._pending_usage_tasks) == 1

        # Second call hits cache and must not spawn another usage sync task.
        await cog.web_search.callback(cog, ctx, query="fast search")
        assert len(cog._pending_usage_tasks) == 1

        await cog.cog_unload()

    assert usage_started.is_set()
    assert usage_finished.is_set()
    assert len(cog._pending_usage_tasks) == 0


@pytest.mark.asyncio
async def test_image_commands_use_bytesio_and_never_leak_temp_files() -> None:
    cog, session = _make_tools_cog()
    png = _make_png_bytes()
    tmpdir = tempfile.gettempdir()
    before = set(
        glob.glob(os.path.join(tmpdir, "stroke_12345*.png"))
        + glob.glob(os.path.join(tmpdir, "invert_12345*.png"))
    )
    try:
        ctx_fail = _make_ctx(defer_exc=RuntimeError("defer failed"))
        with pytest.raises(RuntimeError, match="defer failed"):
            await cog._process_avatar(ctx_fail, None, tools_module.add_stroke_to_avatar, "stroke", "Stroked Avatar")
        with pytest.raises(RuntimeError, match="defer failed"):
            await cog.image_invert.callback(cog, ctx_fail, image=_make_attachment(data=png))

        after_fail = set(
            glob.glob(os.path.join(tmpdir, "stroke_12345*.png"))
            + glob.glob(os.path.join(tmpdir, "invert_12345*.png"))
        )
        assert after_fail == before

        # Successful _process_avatar sends BytesIO matching attachment:// URL.
        session.get = lambda *args, **kwargs: _FakeResponse(status=200, body=png)
        ctx_ok = _make_ctx()
        await cog._process_avatar(ctx_ok, None, tools_module.add_stroke_to_avatar, "stroke", "Stroked Avatar")
        send_kwargs = ctx_ok.send.call_args.kwargs
        file_obj: discord.File = send_kwargs["file"]
        embed: discord.Embed = send_kwargs["embed"]
        assert isinstance(file_obj.fp, io.BytesIO)
        assert embed.image.url == f"attachment://{file_obj.filename}"
        file_obj.close()

        # Oversized avatar rejected when read_limited returns None.
        session.get = lambda *args, **kwargs: _FakeResponse(
            status=200,
            body=b"x",
            content_length=tools_module.MAX_IMAGE_BYTES + 1,
        )
        ctx_big = _make_ctx()
        await cog._process_avatar(ctx_big, None, tools_module.add_stroke_to_avatar, "stroke", "Stroked Avatar")
        assert ctx_big.send.call_args.args[0] == "Avatar image is too large to process."

        # Successful image_invert sends BytesIO matching attachment:// URL.
        ctx_inv = _make_ctx()
        await cog.image_invert.callback(cog, ctx_inv, image=_make_attachment(data=png))
        inv_kwargs = ctx_inv.send.call_args.kwargs
        inv_file: discord.File = inv_kwargs["file"]
        inv_embed: discord.Embed = inv_kwargs["embed"]
        assert isinstance(inv_file.fp, io.BytesIO)
        assert inv_embed.image.url == f"attachment://{inv_file.filename}"
        inv_file.close()
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_image_invert_validates_size_and_content_type_with_none_fallback() -> None:
    cog, _ = _make_tools_cog()
    png = _make_png_bytes()
    try:
        # Size cap via metadata before defer().
        ctx_over = _make_ctx()
        await cog.image_invert.callback(
            cog,
            ctx_over,
            image=_make_attachment(size=tools_module.MAX_IMAGE_BYTES + 1, data=b"small"),
        )
        ctx_over.defer.assert_not_awaited()
        assert "8 MB" in ctx_over.send.call_args.args[0]

        # Size cap after read() if attachment.size lied.
        ctx_lie = _make_ctx()
        await cog.image_invert.callback(
            cog,
            ctx_lie,
            image=_make_attachment(size=10, data=b"0" * (tools_module.MAX_IMAGE_BYTES + 1)),
        )
        assert "8 MB" in ctx_lie.send.call_args.args[0]

        # Non-image content_type rejected before defer().
        ctx_bad_ct = _make_ctx()
        await cog.image_invert.callback(
            cog,
            ctx_bad_ct,
            image=_make_attachment(filename="notes.txt", content_type="text/plain", data=b"hi"),
        )
        ctx_bad_ct.defer.assert_not_awaited()
        assert "valid image" in ctx_bad_ct.send.call_args.args[0]

        # content_type=None with non-image extension rejected before defer().
        ctx_bad_ext = _make_ctx()
        await cog.image_invert.callback(
            cog,
            ctx_bad_ext,
            image=_make_attachment(filename="notes.txt", content_type=None, data=b"hi"),
        )
        ctx_bad_ext.defer.assert_not_awaited()
        assert "valid image" in ctx_bad_ext.send.call_args.args[0]

        # content_type=None with valid image extension accepted.
        ctx_none_png = _make_ctx()
        await cog.image_invert.callback(
            cog,
            ctx_none_png,
            image=_make_attachment(filename="photo.png", content_type=None, data=png),
        )
        inv_file: discord.File = ctx_none_png.send.call_args.kwargs["file"]
        assert isinstance(inv_file.fp, io.BytesIO)
        inv_file.close()

        # content_type=None with no extension falls back to Pillow validation.
        ctx_no_ext_ok = _make_ctx()
        await cog.image_invert.callback(
            cog,
            ctx_no_ext_ok,
            image=_make_attachment(filename="upload", content_type=None, data=png),
        )
        ok_file: discord.File = ctx_no_ext_ok.send.call_args.kwargs["file"]
        assert isinstance(ok_file.fp, io.BytesIO)
        ok_file.close()

        ctx_no_ext_bad = _make_ctx()
        await cog.image_invert.callback(
            cog,
            ctx_no_ext_bad,
            image=_make_attachment(filename="upload", content_type=None, data=b"not an image"),
        )
        assert ctx_no_ext_bad.send.call_args.args[0] == "Failed to process the image."
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_tinyurl_caches_valid_200_and_handles_read_limited_none() -> None:
    cog, session = _make_tools_cog()
    calls = 0

    def valid_get(url: str, **kwargs: object) -> _FakeResponse:
        nonlocal calls
        calls += 1
        return _FakeResponse(status=200, body=b"https://tinyurl.com/abc123")

    try:
        session.get = valid_get
        await cog.shorten.callback(cog, _make_ctx(), url="https://example.com")
        await cog.shorten.callback(cog, _make_ctx(), url="https://example.com")
        assert calls == 1

        # Invalid HTTP 200 body must not be cached.
        bad_calls = 0

        def bad_body_get(url: str, **kwargs: object) -> _FakeResponse:
            nonlocal bad_calls
            bad_calls += 1
            return _FakeResponse(status=200, body=b"Error")

        session.get = bad_body_get
        ctx_err = _make_ctx()
        await cog.shorten.callback(cog, ctx_err, url="https://bad.example")
        await cog.shorten.callback(cog, ctx_err, url="https://bad.example")
        assert bad_calls == 2
        assert ctx_err.reply.call_args.args[0] == "Failed to shorten the URL."

        # Oversized response (read_limited returns None) must fail cleanly and not cache.
        big_calls = 0

        def oversized_get(url: str, **kwargs: object) -> _FakeResponse:
            nonlocal big_calls
            big_calls += 1
            return _FakeResponse(
                status=200,
                body=b"x",
                content_length=tools_module.MAX_TINYURL_RESPONSE_BYTES + 1,
            )

        session.get = oversized_get
        ctx_big = _make_ctx()
        await cog.shorten.callback(cog, ctx_big, url="https://big.example")
        await cog.shorten.callback(cog, ctx_big, url="https://big.example")
        assert big_calls == 2
        assert ctx_big.reply.call_args.args[0] == "Failed to shorten the URL."
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_translate_caches_across_command_and_menu_and_caps_concurrency() -> None:
    cog, _ = _make_tools_cog()
    calls = 0
    active = 0
    max_active = 0

    class FakeTranslator:
        async def translate(self, text: str, dest: str = "en") -> SimpleNamespace:
            nonlocal calls, active, max_active
            calls += 1
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.03)
                return SimpleNamespace(src="fr", text=f"{dest}:{text}")
            finally:
                active -= 1

        async def __aenter__(self) -> FakeTranslator:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    cog._translator = FakeTranslator()  # type: ignore[assignment]
    try:
        assert len(cog.translate_to_english_menu.checks) == 1

        # /translate and translate_to_english share the (dest_code, sha256(text)) cache.
        await cog.translate.callback(cog, _make_ctx(), to="en", text="bonjour")
        msg = MagicMock()
        msg.content = "bonjour"
        await cog.translate_to_english(_make_interaction(), msg)
        assert calls == 1

        # Different target language misses cache.
        await cog.translate.callback(cog, _make_ctx(), to="es", text="bonjour")
        assert calls == 2

        # Semaphore caps concurrent context-menu translations to 4.
        distinct_msgs = []
        for idx in range(7):
            m = MagicMock()
            m.content = f"phrase-{idx}"
            distinct_msgs.append(m)
        max_active = 0
        await asyncio.gather(
            *(cog.translate_to_english(_make_interaction(idx), m) for idx, m in enumerate(distinct_msgs))
        )
        assert max_active == 4
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_preview_html_file_deduplicates_single_flight_and_caps_concurrency() -> None:
    cog, session = _make_tools_cog()
    posts = 0
    active = 0
    max_active = 0

    def fake_post(
        url: str,
        json: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        **kwargs: object,
    ) -> _FakeResponse:
        nonlocal posts, active, max_active
        posts += 1
        files = json["files"] if isinstance(json, dict) and isinstance(json.get("files"), dict) else {}
        fname = next(iter(files.keys()), "index.html")

        class _DelayedPost(_FakeResponse):
            async def __aenter__(self) -> _FakeResponse:
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                await asyncio.sleep(0.03)
                return self

            async def __aexit__(self, *args: object) -> bool:
                nonlocal active
                active -= 1
                return False

        return _DelayedPost(
            status=201,
            json_data={
                "html_url": f"https://gist.github.com/{posts}",
                "files": {fname: {"raw_url": f"https://gist.githubusercontent.com/{posts}/raw/{fname}"}},
            },
        )

    session.post = fake_post
    try:
        assert len(cog.html_preview_menu.checks) == 1

        def make_html_msg(filename: str, body: bytes) -> MagicMock:
            msg = MagicMock()
            att = MagicMock()
            att.filename = filename
            att.size = len(body)
            att.read = AsyncMock(return_value=body)
            msg.attachments = [att]
            return msg

        with patch.dict(os.environ, {"GITHUB_TOKEN": "gh-test"}):
            # Concurrent identical uploads share one single-flight POST.
            same_msgs = [make_html_msg("index.html", b"<h1>Hello</h1>") for _ in range(4)]
            await asyncio.gather(*(cog.preview_html_file(_make_interaction(i), m) for i, m in enumerate(same_msgs)))
            assert posts == 1

            # Subsequent identical upload hits cache.
            await cog.preview_html_file(_make_interaction(99), make_html_msg("index.html", b"<h1>Hello</h1>"))
            assert posts == 1

            # Distinct files run with semaphore cap of 2.
            max_active = 0
            distinct_msgs = [make_html_msg(f"page{i}.html", f"<p>{i}</p>".encode()) for i in range(5)]
            await asyncio.gather(
                *(cog.preview_html_file(_make_interaction(i), m) for i, m in enumerate(distinct_msgs))
            )
            assert max_active == 2
            assert posts == 6

            # Failed upload must not be cached and can be retried.
            fail_calls = 0

            def flaky_post(
                url: str,
                json: dict[str, object] | None = None,
                headers: dict[str, str] | None = None,
                **kwargs: object,
            ) -> _FakeResponse:
                nonlocal fail_calls
                fail_calls += 1
                if fail_calls == 1:
                    return _FakeResponse(status=500, json_data={"message": "boom"})
                return _FakeResponse(
                    status=201,
                    json_data={
                        "html_url": "https://gist.github.com/retry",
                        "files": {"retry.html": {"raw_url": "https://gist.githubusercontent.com/retry/raw/retry.html"}},
                    },
                )

            session.post = flaky_post
            retry_msg = make_html_msg("retry.html", b"<p>retry</p>")
            await cog.preview_html_file(_make_interaction(100), retry_msg)
            await cog.preview_html_file(_make_interaction(101), retry_msg)
            assert fail_calls == 2
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_context_menu_cooldowns_are_independent_per_tools_instance() -> None:
    cog1, _ = _make_tools_cog()
    cog2, _ = _make_tools_cog()
    try:
        for menu_attr in ("html_preview_menu", "translate_to_english_menu"):
            menu1 = getattr(cog1, menu_attr)
            menu2 = getattr(cog2, menu_attr)
            assert len(menu1.checks) == 1
            assert len(menu2.checks) == 1
            assert menu1.checks is not menu2.checks
            assert menu1.checks[0] is not menu2.checks[0]

            interaction = _make_interaction(user_id=777)
            assert await menu1.checks[0](interaction) is True
            with pytest.raises(app_commands.CommandOnCooldown):
                await menu1.checks[0](interaction)
            # Second Tools instance has its own cooldown bucket.
            assert await menu2.checks[0](interaction) is True
            with pytest.raises(app_commands.CommandOnCooldown):
                await menu2.checks[0](interaction)
    finally:
        await cog1.cog_unload()
        await cog2.cog_unload()


@pytest.mark.asyncio
async def test_tavily_usage_sync_catches_exception_leaves_cancelled_and_skips_when_closed() -> None:
    cog, session = _make_tools_cog()
    try:
        with (
            patch.object(cog, "_refresh_tavily_usage", AsyncMock(side_effect=RuntimeError("boom"))),
            patch("cogs.tools.log_exception") as mock_log,
        ):
            await cog._sync_tavily_usage("test-key", 1)
            mock_log.assert_called_once()

        with (
            patch.object(cog, "_refresh_tavily_usage", AsyncMock(side_effect=asyncio.CancelledError())),
            pytest.raises(asyncio.CancelledError),
        ):
            await cog._sync_tavily_usage("test-key", 1)

        session.closed = True
        assert cog._schedule_tavily_usage_sync("test-key", 1) is None
        with patch.object(cog, "_read_tavily_usage", return_value={"used": 1}):
            session.get = MagicMock(side_effect=AssertionError("should not fetch when closed"))
            snapshot, status = await cog._refresh_tavily_usage("test-key")
            assert snapshot == {"used": 1}
            assert status is None
        with patch.object(cog, "_refresh_tavily_usage", AsyncMock()) as mock_refresh:
            await cog._sync_tavily_usage("test-key", 1)
            mock_refresh.assert_not_awaited()
    finally:
        await cog.cog_unload()


def test_is_valid_image_attachment_empty_or_whitespace_content_type_falls_back() -> None:
    assert tools_module._is_valid_image_attachment(_make_attachment(filename="pic.png", content_type="")) is True
    assert tools_module._is_valid_image_attachment(_make_attachment(filename="pic.png", content_type="   ")) is True
    assert tools_module._is_valid_image_attachment(_make_attachment(filename="notes.txt", content_type="")) is False
    assert tools_module._is_valid_image_attachment(_make_attachment(filename="notes.txt", content_type="   ")) is False


@pytest.mark.asyncio
async def test_shorten_url_quotes_param_and_rejects_whitespace_short_url() -> None:
    cog, session = _make_tools_cog()
    requested_urls: list[str] = []

    def fake_get(url: str, **kwargs: object) -> _FakeResponse:
        requested_urls.append(url)
        return _FakeResponse(status=200, body=b"https://tinyurl.com/abc123")

    try:
        session.get = fake_get
        raw = "https://example.com/a?x=1&y=2#frag"
        result = await cog._shorten_url(raw)
        assert result == "https://tinyurl.com/abc123"
        assert requested_urls == ["https://tinyurl.com/api-create.php?url=https%3A%2F%2Fexample.com%2Fa%3Fx%3D1%26y%3D2%23frag"]

        assert tools_module.Tools._is_valid_short_url("https://tinyurl.com/abc 123") is False
        assert tools_module.Tools._is_valid_short_url("https://tinyurl.com/abc\n123") is False
        assert tools_module.Tools._is_valid_short_url("https://tinyurl.com/abc\t123") is False
        assert tools_module.Tools._is_valid_short_url("https://tinyurl.com/abc123") is True
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_wikipedia_sort_handles_non_int_index() -> None:
    cog, session = _make_tools_cog()
    try:
        session.get = lambda *args, **kwargs: _FakeResponse(
            json_data={
                "query": {
                    "pages": {
                        "1": {"index": "2", "title": "StrIndex"},
                        "2": {"index": None, "title": "NoneIndex"},
                        "3": {"index": 1, "title": "IntOne"},
                        "4": {"index": 3, "title": "IntThree"},
                    }
                }
            }
        )
        results, top_page = await cog._fetch_wikipedia("mixed")
        assert [item["title"] for item in results] == ["IntOne", "IntThree", "StrIndex", "NoneIndex"]
        assert top_page is not None and top_page["title"] == "IntOne"
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_translate_rejects_whitespace_input_and_does_not_cache_whitespace_output() -> None:
    cog, _ = _make_tools_cog()
    calls = 0

    class BlankTranslator:
        async def translate(self, text: str, dest: str = "en") -> SimpleNamespace:
            nonlocal calls
            calls += 1
            return SimpleNamespace(src="fr", text="   ")

        async def __aenter__(self) -> BlankTranslator:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    cog._translator = BlankTranslator()  # type: ignore[assignment]
    try:
        ctx_blank = _make_ctx()
        await cog.translate.callback(cog, ctx_blank, to="en", text="   \t  ")
        ctx_blank.defer.assert_not_awaited()
        ctx_blank.send.assert_awaited_once_with("Please provide text to translate.")
        assert calls == 0

        await cog._translate_cached("bonjour", "en")
        await cog._translate_cached("bonjour", "en")
        assert calls == 2
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_preview_html_file_rejects_oversized_body_after_read() -> None:
    cog, session = _make_tools_cog()
    session.post = MagicMock(side_effect=AssertionError("should not upload oversized HTML"))
    try:
        msg = MagicMock()
        att = MagicMock()
        att.filename = "big.html"
        att.size = 10  # lies about real size
        att.read = AsyncMock(return_value=b"a" * (tools_module.MAX_HTML_PREVIEW_BYTES + 1))
        msg.attachments = [att]

        interaction = _make_interaction(55)
        await cog.preview_html_file(interaction, msg)
        interaction.followup.send.assert_awaited_once_with(
            "HTML file must be 1 MB or smaller for preview upload.",
            ephemeral=True,
        )
    finally:
        await cog.cog_unload()
