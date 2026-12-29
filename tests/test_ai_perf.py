from __future__ import annotations

import asyncio
import json
import time
import types
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import discord
import pytest
from discord import app_commands

import cogs.ai as ai_mod

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable


class FakeContent:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        for offset in range(0, len(self._data), size):
            yield self._data[offset : offset + size]


class FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes | str | dict[str, Any],
        *,
        content_length: int | None = None,
        omit_content_length: bool = False,
        content_type: str = "",
    ) -> None:
        self.status = status
        self.content_type = content_type
        if isinstance(body, dict):
            self._raw = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            self._raw = body.encode("utf-8")
        else:
            self._raw = body
        if omit_content_length:
            self.content_length = None
        else:
            self.content_length = len(self._raw) if content_length is None else content_length
        self.content = FakeContent(self._raw)

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSession:
    def __init__(
        self,
        handler: Callable[[str, str, dict[str, Any] | None, dict[str, str] | None], FakeResponse],
    ) -> None:
        self._handler = handler
        self.closed = False
        self.calls: list[dict[str, Any]] = []

    def post(
        self,
        url: str,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> FakeResponse:
        self.calls.append({"method": "POST", "url": url, "json": json, "headers": headers})
        return self._handler("POST", url, json, headers)

    def get(self, url: str, headers: dict[str, str] | None = None) -> FakeResponse:
        self.calls.append({"method": "GET", "url": url, "headers": headers})
        return self._handler("GET", url, None, headers)

    async def close(self) -> None:
        self.closed = True


class FakeBot:
    def __init__(self) -> None:
        self.tree = app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))

    async def is_owner(self, user: object) -> bool:
        del user
        return True


def _make_user(user_id: int = 123) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=user_id,
        __str__=lambda self: f"User#{user_id}",
        display_avatar=types.SimpleNamespace(url="https://example.com/avatar.png"),
    )


def _make_interaction(user_id: int = 123, created_at: datetime | None = None) -> types.SimpleNamespace:
    sent: list[dict[str, Any]] = []
    deferred: list[bool] = []

    async def send_message(
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        view: object = None,
        ephemeral: bool = False,
    ) -> None:
        sent.append({"kind": "response", "content": content, "embed": embed, "view": view, "ephemeral": ephemeral})

    async def defer(*, ephemeral: bool = False) -> None:
        response._done = True
        deferred.append(ephemeral)

    async def followup_send(
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        view: object = None,
        ephemeral: bool = False,
    ) -> None:
        sent.append({"kind": "followup", "content": content, "embed": embed, "view": view, "ephemeral": ephemeral})

    response = types.SimpleNamespace(
        _done=False,
        is_done=lambda: response._done,
        send_message=send_message,
        defer=defer,
    )
    followup = types.SimpleNamespace(send=followup_send)
    return types.SimpleNamespace(
        user=_make_user(user_id),
        created_at=created_at or datetime.now(tz=UTC),
        response=response,
        followup=followup,
        sent=sent,
        deferred=deferred,
    )


def _make_ctx(user_id: int = 123) -> types.SimpleNamespace:
    sent: list[dict[str, Any]] = []
    deferred = False

    async def send(
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        file: discord.File | None = None,
        view: object = None,
    ) -> None:
        sent.append({"content": content, "embed": embed, "file": file, "view": view})

    async def defer() -> None:
        nonlocal deferred
        deferred = True

    ctx = types.SimpleNamespace(
        author=_make_user(user_id),
        send=send,
        defer=defer,
        sent=sent,
    )
    ctx.is_deferred = lambda: deferred
    return ctx


def _make_message(content: str, embeds: list[object] | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(content=content, embeds=embeds or [])


async def _make_cog() -> ai_mod.AI:
    cog = ai_mod.AI(FakeBot())  # type: ignore[arg-type]
    await cog.aiohttp.close()
    return cog


def test_context_menus_have_per_user_cooldown() -> None:
    async def run() -> None:
        cog = await _make_cog()
        try:
            base = datetime.now(tz=UTC)
            for menu in (cog.summarize_menu, cog.professional_menu):
                first = _make_interaction(101, created_at=base)
                assert await menu._check_can_run(first) is True

                second = _make_interaction(101, created_at=base + timedelta(seconds=1))
                with pytest.raises(app_commands.CommandOnCooldown):
                    await menu._check_can_run(second)

                other_user = _make_interaction(202, created_at=base + timedelta(seconds=1))
                assert await menu._check_can_run(other_user) is True

                after_window = _make_interaction(101, created_at=base + timedelta(seconds=16))
                assert await menu._check_can_run(after_window) is True
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_run_message_action_limits_concurrency_to_five() -> None:
    async def run() -> None:
        cog = await _make_cog()
        in_flight = 0
        peak = 0
        gate = asyncio.Event()

        async def slow_generate(model: ai_mod.AIModel, prompt: str, *, system_prompt: str | None = None) -> str:
            nonlocal in_flight, peak
            del model, prompt, system_prompt
            in_flight += 1
            peak = max(peak, in_flight)
            await gate.wait()
            in_flight -= 1
            return "summary"

        try:
            with patch.object(cog, "_generate", side_effect=slow_generate):
                interactions = [_make_interaction(i) for i in range(10)]
                tasks = [
                    asyncio.create_task(cog.summarize_message(inter, _make_message("hello")))
                    for inter in interactions
                ]
                await asyncio.sleep(0.05)
                assert peak == ai_mod.MESSAGE_ACTION_MAX_CONCURRENCY
                assert all(inter.deferred == [True] for inter in interactions)
                gate.set()
                await asyncio.gather(*tasks)
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_input_length_caps_reject_without_upstream_call() -> None:
    async def run() -> None:
        cog = await _make_cog()
        try:
            with patch.object(cog, "_generate") as mock_gen, patch.object(
                cog, "_generate_pollinations_image"
            ) as mock_img:
                # /ai over 4000 chars
                ctx_ai = _make_ctx()
                await cog.ai.callback(
                    cog,
                    ctx_ai,
                    "groq/openai/gpt-oss-120b",
                    prompt="a" * (ai_mod.MAX_AI_PROMPT_CHARS + 1),
                )
                assert not ctx_ai.is_deferred()
                assert "too long" in ctx_ai.sent[0]["content"].lower()
                mock_gen.assert_not_called()

                # /fix-grammar over 4000 chars
                ctx_grammar = _make_ctx()
                await cog.fix_grammar.callback(cog, ctx_grammar, text="g" * (ai_mod.MAX_GRAMMAR_TEXT_CHARS + 1))
                assert not ctx_grammar.is_deferred()
                assert "too long" in ctx_grammar.sent[0]["content"].lower()
                mock_gen.assert_not_called()

                # /image-gen over 1000 chars
                ctx_img = _make_ctx()
                await cog.image_gen.callback(cog, ctx_img, prompt="p" * (ai_mod.MAX_IMAGE_PROMPT_CHARS + 1))
                assert not ctx_img.is_deferred()
                assert "too long" in ctx_img.sent[0]["content"].lower()
                mock_img.assert_not_called()

                # _extract_message_text over 8000 chars (content + embeds)
                embed = types.SimpleNamespace(
                    title="T" * 100,
                    description="D" * 5000,
                    fields=[types.SimpleNamespace(name="F", value="V" * 3500)],
                )
                big_message = _make_message("M" * 4000, embeds=[embed])
                with pytest.raises(ai_mod.AIUserError, match="too long"):
                    cog._extract_message_text(big_message)

                inter = _make_interaction()
                await cog.summarize_message(inter, big_message)
                assert not inter.deferred
                assert inter.sent[0]["kind"] == "response"
                assert inter.sent[0]["ephemeral"] is True
                assert "too long" in inter.sent[0]["content"].lower()
                mock_gen.assert_not_called()

            # Direct call to _generate_pollinations_image also enforces cap
            session = FakeSession(lambda m, u, j, h: FakeResponse(200, b"img"))
            cog.aiohttp = session  # type: ignore[assignment]
            with pytest.raises(ai_mod.AIUserError, match="too long"):
                await cog._generate_pollinations_image("x" * (ai_mod.MAX_IMAGE_PROMPT_CHARS + 1))
            assert session.calls == []

            # Exact boundary length is accepted by _extract_message_text
            exact_msg = _make_message("e" * ai_mod.MAX_MESSAGE_TEXT_CHARS)
            assert len(cog._extract_message_text(exact_msg)) == ai_mod.MAX_MESSAGE_TEXT_CHARS
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_system_prompt_only_sent_for_ai_chat() -> None:
    async def run() -> None:
        cog = await _make_cog()
        assert cog.system_prompt
        try:
            with patch.dict("os.environ", {"GROQ": "test-key", "GOOGLE": "google-key"}), patch.object(
                cog, "_send_paginated_response"
            ):
                # /ai sends system_prompt for OpenAI-compatible provider
                s_chat = FakeSession(
                    lambda m, u, j, h: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]})
                )
                cog.aiohttp = s_chat  # type: ignore[assignment]
                ctx_chat = _make_ctx()
                await cog.ai.callback(cog, ctx_chat, "groq/openai/gpt-oss-120b", prompt="hello")
                chat_messages = s_chat.calls[0]["json"]["messages"]
                assert chat_messages[0] == {"role": "system", "content": cog.system_prompt}

                # /ai sends systemInstruction for Google provider
                s_google = FakeSession(
                    lambda m, u, j, h: FakeResponse(
                        200, {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}
                    )
                )
                cog.aiohttp = s_google  # type: ignore[assignment]
                ctx_google = _make_ctx()
                await cog.ai.callback(cog, ctx_google, "google/gemini-2.5-flash", prompt="hello")
                assert s_google.calls[0]["json"]["systemInstruction"] == {
                    "parts": [{"text": cog.system_prompt}]
                }

                # Utility tasks omit system prompt completely
                for fn in (
                    lambda: cog.summarize_message(_make_interaction(), _make_message("text")),
                    lambda: cog.make_message_professional(_make_interaction(), _make_message("text")),
                    lambda: cog.fix_message_grammar(_make_interaction(), _make_message("text")),
                    lambda: cog.fix_grammar.callback(cog, _make_ctx(), text="text"),
                ):
                    s_util = FakeSession(
                        lambda m, u, j, h: FakeResponse(200, {"choices": [{"message": {"content": "ok"}}]})
                    )
                    cog.aiohttp = s_util  # type: ignore[assignment]
                    await fn()
                    msgs = s_util.calls[0]["json"]["messages"]
                    assert all(m["role"] != "system" for m in msgs)
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_pollinations_image_uses_read_limited_and_handles_none() -> None:
    async def run() -> None:
        cog = await _make_cog()
        try:
            # Oversized image via content_length header
            cog.aiohttp = FakeSession(  # type: ignore[assignment]
                lambda m, u, j, h: FakeResponse(200, b"x", content_length=ai_mod.MAX_IMAGE_BYTES + 1)
            )
            with pytest.raises(ai_mod.AIUserError, match="size limit"):
                await cog._generate_pollinations_image("a cat")

            # Oversized image via chunked stream (content_length=None)
            oversized = b"\xff" * (ai_mod.MAX_IMAGE_BYTES + 1024)
            cog.aiohttp = FakeSession(  # type: ignore[assignment]
                lambda m, u, j, h: FakeResponse(200, oversized, omit_content_length=True)
            )
            with pytest.raises(ai_mod.AIUserError, match="size limit"):
                await cog._generate_pollinations_image("a cat")

            # Empty 200 image body
            cog.aiohttp = FakeSession(  # type: ignore[assignment]
                lambda m, u, j, h: FakeResponse(200, b"")
            )
            with pytest.raises(ai_mod.AIUserError, match="empty image"):
                await cog._generate_pollinations_image("a cat")

            # Oversized non-200 error body -> read_limited returns None -> clean status fallback
            cog.aiohttp = FakeSession(  # type: ignore[assignment]
                lambda m, u, j, h: FakeResponse(502, b"E" * (ai_mod.MAX_ERROR_BODY_BYTES + 100))
            )
            with pytest.raises(ai_mod.AIUserError, match="Pollinations returned HTTP 502"):
                await cog._generate_pollinations_image("a cat")

            # Non-image HTTP 200 response (e.g. HTML challenge page)
            cog.aiohttp = FakeSession(  # type: ignore[assignment]
                lambda m, u, j, h: FakeResponse(200, b"<html>challenge</html>", content_type="text/html")
            )
            with pytest.raises(ai_mod.AIUserError, match="non-image"):
                await cog._generate_pollinations_image("a cat")

            # Valid image bytes succeed
            expected = b"\x89PNG\r\n\x1a\nvalid"
            cog.aiohttp = FakeSession(  # type: ignore[assignment]
                lambda m, u, j, h: FakeResponse(200, expected, content_type="image/png")
            )
            assert await cog._generate_pollinations_image("a cat") == expected
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_expected_upstream_errors_skip_log_exception_and_sanitize() -> None:
    async def run() -> None:
        cog = await _make_cog()
        try:
            cases: list[tuple[int, bytes | str | dict[str, Any]]] = [
                (400, {"error": {"message": "Bad request @everyone " + ("x" * 500)}}),
                (413, {"error": {"message": "Request too large"}}),
                (429, {"error": {"message": "Rate limit exceeded"}}),
                (500, "Internal Server Error"),
                (502, "<html><head><style>.x{}</style></head><body><h1>502 Bad Gateway</h1></body></html>"),
                (503, ""),
                (504, "Gateway Timeout https://example.com?key=secret123"),
                (200, ""),
                (200, "not-json"),
                (200, {"choices": []}),
                (200, {"choices": [{"message": {"content": "   "}}]}),
            ]
            with patch.dict("os.environ", {"GROQ": "test-key"}), patch.object(
                ai_mod, "log_exception"
            ) as mock_log:
                for status, body in cases:
                    cog.aiohttp = FakeSession(  # type: ignore[assignment]
                        lambda m, u, j, h, st=status, b=body: FakeResponse(st, b)
                    )
                    inter = _make_interaction()
                    await cog.summarize_message(inter, _make_message("hello"))
                    reply = inter.sent[0]["content"]
                    assert len(reply) <= ai_mod.MAX_ERROR_MESSAGE_CHARS
                    assert "<html" not in reply.lower()
                    assert "secret123" not in reply
                    assert "@everyone" not in reply
                assert mock_log.call_count == 0
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_sanitize_error_message_linear_time_and_bearer_redaction() -> None:
    async def run() -> None:
        cog = await _make_cog()
        try:
            payload = "<script>" * 5000 + "x"
            start = time.perf_counter()
            sanitized = cog._sanitize_error_message(payload)
            elapsed_ms = (time.perf_counter() - start) * 1000
            assert sanitized == ""
            assert elapsed_ms < 50, f"sanitization took {elapsed_ms:.2f} ms"

            html_payload = "foo<script>alert(1)</script><style>.x{}</style>bar"
            assert cog._sanitize_error_message(html_payload) == "foo bar"

            bearer_msg = "Upstream failed with Authorization: Bearer gsk_secret123"
            redacted = cog._sanitize_error_message(bearer_msg)
            assert "gsk_secret123" not in redacted
            assert "Bearer [redacted]" in redacted
        finally:
            await cog.cog_unload()

    asyncio.run(run())


def test_auth_errors_missing_keys_and_unexpected_exceptions_still_log() -> None:
    async def run() -> None:
        cog = await _make_cog()
        try:
            # Auth 401 and 403 (even with quota keyword) must still log_exception
            with patch.dict("os.environ", {"GROQ": "bad-key"}), patch.object(
                ai_mod, "log_exception"
            ) as mock_log:
                for status in (401, 403):
                    cog.aiohttp = FakeSession(  # type: ignore[assignment]
                        lambda m, u, j, h, st=status: FakeResponse(
                            st, {"error": {"message": "Invalid key quota check"}}
                        )
                    )
                    await cog.summarize_message(_make_interaction(), _make_message("hello"))
                assert mock_log.call_count == 2

            # Missing API key must still log_exception
            with patch.dict("os.environ", {}, clear=True), patch.object(
                ai_mod, "log_exception"
            ) as mock_log:
                ctx = _make_ctx()
                await cog.ai.callback(cog, ctx, "groq/openai/gpt-oss-120b", prompt="hello")
                assert mock_log.call_count == 1
                assert "Missing Groq API key" in ctx.sent[0]["content"]

            # Unexpected code exception must still log_exception
            with patch.object(cog, "_generate", side_effect=ZeroDivisionError("boom")), patch.object(
                ai_mod, "log_exception"
            ) as mock_log:
                inter = _make_interaction()
                await cog.summarize_message(inter, _make_message("hello"))
                assert mock_log.call_count == 1
        finally:
            await cog.cog_unload()

    asyncio.run(run())
