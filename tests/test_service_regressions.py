from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import cogs.crypto as crypto_module
import cogs.github as github_module
import cogs.tools as tools_module
from api.http import fetch_json
from core.amenity import Amenity
from core.cache import TimeCache


class FakeResponse:
    def __init__(self, status: int, payload: object) -> None:
        self.status = status
        self.payload = payload

    async def json(self) -> object:
        return self.payload


class FakeRequest:
    def __init__(self, response: FakeResponse | BaseException) -> None:
        self.response = response

    async def __aenter__(self) -> FakeResponse:
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response

    async def __aexit__(self, *_args: object) -> None:
        return None


class FakeSession:
    def __init__(self, result: FakeResponse | BaseException) -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> FakeRequest:
        self.calls.append((url, kwargs))
        return FakeRequest(self.result)


@pytest.mark.asyncio
async def test_fetch_json_returns_payload_and_forwards_request_options() -> None:
    session = FakeSession(FakeResponse(200, {"ok": True}))

    data, status = await fetch_json(
        session,  # type: ignore[arg-type]
        "https://service.example.test/data",
        headers={"Authorization": "test-value"},
        expected_status=200,
    )

    assert data == {"ok": True}
    assert status == 200
    assert len(session.calls) == 1
    url, options = session.calls[0]
    assert url == "https://service.example.test/data"
    assert options["headers"] == {"Authorization": "test-value"}
    assert getattr(options["timeout"], "total", None) == 15


@pytest.mark.asyncio
async def test_fetch_json_preserves_http_status_for_unexpected_response() -> None:
    session = FakeSession(FakeResponse(429, {"message": "rate limited"}))

    data, status = await fetch_json(session, "https://service.example.test/data")  # type: ignore[arg-type]

    assert data is None
    assert status == 429


@pytest.mark.asyncio
async def test_fetch_json_logs_unexpected_errors(caplog: pytest.LogCaptureFixture) -> None:
    session = FakeSession(ValueError("weird decode bug"))

    with caplog.at_level(logging.ERROR, logger="api.http"):
        data, status = await fetch_json(session, "https://service.example.test/data")  # type: ignore[arg-type]

    assert (data, status) == (None, None)
    assert "weird decode bug" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), asyncio.CancelledError()])
async def test_fetch_json_handles_timeout_and_propagates_cancellation(error: BaseException) -> None:
    session = FakeSession(error)

    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await fetch_json(session, "https://service.example.test/data")  # type: ignore[arg-type]
    else:
        data, status = await fetch_json(session, "https://service.example.test/data")  # type: ignore[arg-type]
        assert (data, status) == (None, None)


@pytest.mark.asyncio
async def test_async_cache_can_skip_non_cacheable_results() -> None:
    cache_instance: TimeCache[tuple[int, bool]] = TimeCache()
    calls = 0

    async def factory() -> tuple[int, bool]:
        nonlocal calls
        calls += 1
        return calls, calls > 1

    first = await cache_instance.get_or_set_async("result", factory, cache_if=lambda value: value[1])
    second = await cache_instance.get_or_set_async("result", factory, cache_if=lambda value: value[1])
    third = await cache_instance.get_or_set_async("result", factory, cache_if=lambda value: value[1])

    assert (first, second, third) == ((1, False), (2, True), (2, True))
    assert calls == 2


@pytest.mark.asyncio
async def test_amenity_user_fetch_cache_normalizes_ids_and_reuses_result() -> None:
    user = SimpleNamespace(id=123)
    bot = SimpleNamespace(fetch_user=AsyncMock(return_value=user))

    first = await Amenity.fetch_user_cached(bot, 123)  # type: ignore[arg-type]
    second = await Amenity.fetch_user_cached(bot, "123")  # type: ignore[arg-type]

    assert first is second is user
    bot.fetch_user.assert_awaited_once_with(123)


@pytest.mark.asyncio
async def test_github_api_cache_reuses_success_and_retries_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []
    outcomes = iter([(None, 503), ({"login": "octocat"}, 200)])

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, str] | None, int]:
        del headers
        requests.append(url)
        return next(outcomes)

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = SimpleNamespace(aiohttp=object())

    first = await github_module.Github._fetch_json(cog, "https://api.example.test/user", ttl=60)  # type: ignore[arg-type]
    second = await github_module.Github._fetch_json(cog, "https://api.example.test/user", ttl=60)  # type: ignore[arg-type]
    third = await github_module.Github._fetch_json(cog, "https://api.example.test/user", ttl=60)  # type: ignore[arg-type]

    assert first == (None, 503)
    assert second == third == ({"login": "octocat"}, 200)
    assert requests == ["https://api.example.test/user"] * 2


@pytest.mark.asyncio
async def test_crypto_json_cache_only_stores_successful_responses() -> None:
    fetch = AsyncMock(side_effect=[(None, 502), ({"price": 2}, 200)])
    cog = SimpleNamespace(_fetch_json_status=fetch)
    url = "https://api.example.test/price"

    first = await crypto_module.Crypto._fetch_json_status_cached(cog, url)  # type: ignore[arg-type]
    second = await crypto_module.Crypto._fetch_json_status_cached(cog, url)  # type: ignore[arg-type]
    third = await crypto_module.Crypto._fetch_json_status_cached(cog, url)  # type: ignore[arg-type]

    assert first == (None, 502)
    assert second == third == ({"price": 2}, 200)
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_tavily_search_cache_normalizes_query_and_reports_cache_hit() -> None:
    search = AsyncMock(return_value=([{"title": "fixture"}], 200, 1))
    cog = SimpleNamespace(_search_web=search)

    first = await tools_module.Tools._search_web_cached(cog, "A fast bot", "api-key")  # type: ignore[arg-type]
    second = await tools_module.Tools._search_web_cached(cog, "  a FAST   bot ", "api-key")  # type: ignore[arg-type]

    assert first == ([{"title": "fixture"}], 200, 1, False)
    assert second == ([{"title": "fixture"}], 200, 1, True)
    search.assert_awaited_once_with("A fast bot", "api-key")


@pytest.mark.asyncio
async def test_tavily_search_does_not_cache_server_errors() -> None:
    search = AsyncMock(side_effect=[([], 503, 0), ([{"title": "retry"}], 200, 1)])
    cog = SimpleNamespace(_search_web=search)

    first = await tools_module.Tools._search_web_cached(cog, "retry me", "api-key")  # type: ignore[arg-type]
    second = await tools_module.Tools._search_web_cached(cog, "retry me", "api-key")  # type: ignore[arg-type]

    assert first == ([], 503, 0, False)
    assert second == ([{"title": "retry"}], 200, 1, False)
    assert search.await_count == 2


def test_code_block_truncates_to_embed_field_limit() -> None:
    block = tools_module._code_block("x" * 5000)
    inner = block.removeprefix("```\n").removesuffix("\n```")

    assert len(inner) <= tools_module.EMBED_FIELD_VALUE_LIMIT - tools_module.CODE_BLOCK_OVERHEAD
    assert inner.endswith("…")

@pytest.mark.asyncio
async def test_deco_search_fetches_all_types_and_filters_by_category(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from cogs import user_utility
    from core.cache import cache

    cache.clear()
    urls: list[str] = []
    payload = {
        "results": [
            {
                "sku_id": "1",
                "name": "Cat Ears",
                "display_name": "Cat Ears",
                "type": "avatar_decoration",
                "type_label": "Avatar Decoration",
                "price_usd": "1.53",
                "discord_price_usd": "5.99",
                "save_pct": 74,
                "image": {"preview": "https://cdn.example.test/deco.png"},
            },
            {
                "sku_id": "2",
                "name": "Cat Beans",
                "display_name": "Cat Beans",
                "type": "nameplate",
                "type_label": "Nameplate",
                "category": {"name": "Dark Mode Friday"},
                "price_usd": "1.53",
                "discord_price_usd": "5.99",
                "save_pct": 74,
                "image": {"preview": "https://cdn.example.test/nameplate.png"},
            },
            {
                "sku_id": "3",
                "name": "Keyboard Cats",
                "display_name": "Keyboard Cats",
                "type": "profile_effect",
                "type_label": "Profile Effect",
                "price_usd": "2.42",
                "discord_price_usd": "7.99",
                "save_pct": 69,
                "image": {"preview": "https://cdn.example.test/effect.png"},
            },
        ]
    }

    async def fake_fetch_json(_session: object, url: str) -> tuple[dict[str, object] | None, int]:
        urls.append(url)
        return payload, 200

    monkeypatch.setattr(user_utility, "create_http_session", lambda: object())
    monkeypatch.setattr(user_utility, "fetch_json", fake_fetch_json)
    cog = user_utility.UserUtility(Mock())

    all_items, status = await cog._fetch_deco_results("cat")
    assert status == 200
    assert [item["sku_id"] for item in all_items or []] == ["1", "2", "3"]
    assert urls[-1] == f"{user_utility.SHOP_CATALOG_URL}?q=cat"

    nameplates, status = await cog._fetch_deco_results("cat", category="nameplate")
    assert status == 200
    assert [item["sku_id"] for item in nameplates or []] == ["2"]
    assert urls[-1] == f"{user_utility.SHOP_CATALOG_URL}?q=cat&type=nameplate"


@pytest.mark.asyncio
async def test_deco_search_does_not_cache_malformed_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from cogs import user_utility
    from core.cache import cache

    cache.clear()
    responses = iter([({"error": "bad gateway"}, 200), ({"results": []}, 200)])

    async def fake_fetch_json(_session: object, _url: str) -> tuple[dict[str, object], int]:
        return next(responses)

    monkeypatch.setattr(user_utility, "create_http_session", lambda: object())
    monkeypatch.setattr(user_utility, "fetch_json", fake_fetch_json)
    cog = user_utility.UserUtility(Mock())

    first, _ = await cog._fetch_deco_results("malformed")
    second, _ = await cog._fetch_deco_results("malformed")

    assert first is None
    assert second == []


def test_build_deco_embed_formats_shop_item_metadata() -> None:
    from cogs import user_utility

    item = {
        "sku_id": "1491907428344795276",
        "name": "Meow Meow Cat",
        "display_name": "Meow Meow Cat",
        "type": "profile_frame",
        "type_label": "Profile Frame",
        "category": {"name": "Frames"},
        "price_usd": "1.53",
        "discord_price_usd": "5.99",
        "save_pct": 74,
        "image": {"preview": "https://cdn.example.test/frame.png"},
        "variants": [{"label": "White"}, {"label": "Black"}],
    }

    embed = user_utility._build_deco_embed(item, 1, 3)

    assert embed.title == "Meow Meow Cat"
    assert embed.author.name == "Profile Frame • Result 1/3"
    assert embed.url == "https://discord.com/shop#itemSkuId=1491907428344795276"
    assert embed.image.url == "https://cdn.example.test/frame.png"
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Price"] == "~~$5.99~~ **$1.53** (−74%)"
    assert fields["Collection"] == "Frames"
    assert fields["Variants"] == "White, Black"


def test_build_deco_embed_without_discount_uses_plain_price() -> None:
    from cogs import user_utility

    item = {
        "sku_id": "42",
        "display_name": "2pc Bundle",
        "type": "bundle",
        "type_label": "Bundle",
        "price_usd": "9.99",
        "discord_price_usd": "9.99",
        "save_pct": 0,
        "image": {"animated": "https://cdn.example.test/bundle.png"},
    }

    embed = user_utility._build_deco_embed(item, 1, 1)

    assert embed.title == "2pc Bundle"
    assert embed.author.name == "Bundle • Result 1/1"
    assert embed.image.url == "https://cdn.example.test/bundle.png"
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Price"] == "**$9.99**"
