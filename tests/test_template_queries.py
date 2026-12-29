from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import discord
import pytest

from cogs.template import Template
from core.cache import cache
from core.templates import TemplateStore

if TYPE_CHECKING:
    from pathlib import Path


class _FakeResponse:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    def is_done(self) -> bool:
        return bool(self.sent)

    async def send_message(self, **kwargs: object) -> None:
        self.sent.append(kwargs)


class _FakeInteraction:
    def __init__(self) -> None:
        self.response = _FakeResponse()
        self.followup = _FakeResponse()

    async def original_response(self) -> None:
        return None


class _FakeContext:
    def __init__(self, author_id: int, *, use_interaction: bool = True) -> None:
        self.author = SimpleNamespace(id=author_id)
        self.interaction = _FakeInteraction() if use_interaction else None
        self.sent: list[dict[str, object]] = []

    async def send(self, **kwargs: object) -> None:
        self.sent.append(kwargs)


def _make_store(tmp_path: Path) -> TemplateStore:
    store = TemplateStore(tmp_path / "templates.db")
    store.initialize()
    return store


def _sample_data(label: str = "hello") -> dict[str, Any]:
    return {
        "content": label,
        "embed": {"title": f"Embed {label}", "description": "body" * 50},
        "buttons": [{"label": "Docs", "url": "https://example.com"}],
    }


def _last_embed_description(ctx: _FakeContext) -> str:
    payload = ctx.interaction.response.sent[-1] if ctx.interaction else ctx.sent[-1]
    embed = payload["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.description is not None
    return embed.description


def _last_ephemeral(ctx: _FakeContext) -> object:
    if not ctx.interaction:
        return None
    return ctx.interaction.response.sent[-1].get("ephemeral")


def test_exists_is_exact_case_and_user_scoped(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(1, "Welcome", _sample_data())

    with patch("core.templates._decode_template", side_effect=AssertionError("should not decode")):
        assert store.exists(1, "Welcome") is True
        assert store.exists(1, "welcome") is False
        assert store.exists(1, "WELCOME") is False
        assert store.exists(2, "Welcome") is False
        assert store.exists(1, "missing") is False


def test_exists_preserves_case_sensitive_uniqueness(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(1, "Welcome", _sample_data("upper"))
    store.save(1, "welcome", _sample_data("lower"))

    assert store.exists(1, "Welcome") is True
    assert store.exists(1, "welcome") is True
    assert len(store.names(1)) == 2


def test_delete_by_reference_exact_case_and_user_scoped(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(1, "Welcome", _sample_data("upper"))
    store.save(1, "welcome", _sample_data("lower"))
    store.save(2, "Welcome", _sample_data("other"))

    assert store.delete_by_reference(1, "WELCOME") is None
    assert store.delete_by_reference(1, "  welcome  ") == "welcome"
    assert store.exists(1, "Welcome") is True
    assert store.exists(1, "welcome") is False
    assert store.exists(2, "Welcome") is True


def test_delete_by_reference_id_and_single_connection(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(1, "Alpha", _sample_data("alpha"))
    store.save(1, "Beta", _sample_data("beta"))
    entries = dict((name, row_id) for row_id, name in store.names(1))

    connections = 0
    orig_connect = sqlite3.connect

    def counted_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        nonlocal connections
        connections += 1
        return orig_connect(*args, **kwargs)

    with (
        patch("core.database.sqlite3.connect", side_effect=counted_connect),
        patch("core.templates._decode_template", side_effect=AssertionError("should not decode")),
    ):
        deleted = store.delete_by_reference(1, f"  id:{entries['Alpha']:04d}  ")

    assert deleted == "Alpha"
    assert connections == 1
    assert store.exists(1, "Alpha") is False
    assert store.exists(1, "Beta") is True


def test_delete_by_reference_wrong_user_id_does_not_delete(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(1, "Alpha", _sample_data("alpha"))
    row_id = store.names(1)[0][0]

    assert store.delete_by_reference(2, f"id:{row_id}") is None
    assert store.exists(1, "Alpha") is True


@pytest.mark.parametrize("bad_ref", ["id:", "id:   ", "id:abc", "id:-1", "id:0", "id:99999999999999999999"])
def test_delete_by_reference_invalid_id_skips_sqlite(tmp_path: Path, bad_ref: str) -> None:
    store = _make_store(tmp_path)
    store.save(1, "Alpha", _sample_data("alpha"))

    with patch("core.database.sqlite3.connect", side_effect=AssertionError("must not open sqlite")):
        assert store.delete_by_reference(1, bad_ref) is None

    assert store.exists(1, "Alpha") is True


def test_delete_by_reference_cache_invalidation_only_on_delete(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(1, "Keep", _sample_data("keep"))
    store.save(1, "Drop", _sample_data("drop"))
    names_key = store._names_key(1)

    initial_names = store.names(1)
    assert len(initial_names) == 2

    with patch.object(cache, "delete", wraps=cache.delete) as delete_spy:
        assert store.delete_by_reference(1, "Missing") is None
        assert store.delete_by_reference(1, "drop") is None
        assert store.delete_by_reference(1, "id:9999") is None
        assert store.delete_by_reference(1, "id:nope") is None
        delete_spy.assert_not_called()

        assert store.delete_by_reference(1, "Drop") == "Drop"
        delete_spy.assert_called_once_with(names_key)

    assert [name for _, name in store.names(1)] == ["Keep"]


def test_template_create_command_uses_exists_and_preserves_messages(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(42, "Greeting", _sample_data("hi"))
    cog = Template(bot=SimpleNamespace(), store=store)

    dup_ctx = _FakeContext(42)
    new_case_ctx = _FakeContext(42)

    with (
        patch.object(store, "find", side_effect=AssertionError("template_create should not call find")),
        patch("core.templates._decode_template", side_effect=AssertionError("should not decode")),
    ):
        asyncio.run(cog.template_create.callback(cog, dup_ctx, "  Greeting  "))
        asyncio.run(cog.template_create.callback(cog, new_case_ctx, "greeting"))

    assert _last_embed_description(dup_ctx) == "A template with that name already exists. Use `/template edit`."
    assert _last_ephemeral(dup_ctx) is True

    assert len(new_case_ctx.interaction.response.sent) == 1
    assert "view" in new_case_ctx.interaction.response.sent[0]
    assert new_case_ctx.interaction.response.sent[0]["ephemeral"] is True


def test_template_delete_command_uses_single_query_and_preserves_messages(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(42, "First", _sample_data("1"))
    store.save(42, "Second", _sample_data("2"))
    ids = {name: row_id for row_id, name in store.names(42)}
    cog = Template(bot=SimpleNamespace(), store=store)

    by_name_ctx = _FakeContext(42)
    by_id_ctx = _FakeContext(42)
    missing_ctx = _FakeContext(42)
    wrong_case_ctx = _FakeContext(42)
    invalid_id_ctx = _FakeContext(42)

    with (
        patch.object(store, "find", side_effect=AssertionError("template_delete should not call find")),
        patch.object(store, "delete", side_effect=AssertionError("template_delete should not call delete")),
        patch("core.templates._decode_template", side_effect=AssertionError("should not decode")),
    ):
        asyncio.run(cog.template_delete.callback(cog, wrong_case_ctx, "first"))
        asyncio.run(cog.template_delete.callback(cog, by_name_ctx, "First"))
        asyncio.run(cog.template_delete.callback(cog, by_id_ctx, f"id:{ids['Second']}"))
        asyncio.run(cog.template_delete.callback(cog, missing_ctx, "First"))
        with patch("core.database.sqlite3.connect", side_effect=AssertionError("must not open sqlite")):
            asyncio.run(cog.template_delete.callback(cog, invalid_id_ctx, "id:invalid"))

    assert _last_embed_description(wrong_case_ctx) == "Template not found."
    assert _last_ephemeral(wrong_case_ctx) is True
    assert _last_embed_description(by_name_ctx) == "Deleted template `First`."
    assert _last_ephemeral(by_name_ctx) is True
    assert _last_embed_description(by_id_ctx) == "Deleted template `Second`."
    assert _last_ephemeral(by_id_ctx) is True
    assert _last_embed_description(missing_ctx) == "Template not found."
    assert _last_ephemeral(missing_ctx) is True
    assert _last_embed_description(invalid_id_ctx) == "Template not found."
    assert _last_ephemeral(invalid_id_ctx) is True


def test_existing_find_delete_and_previews_remain_intact(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.save(7, "Note", _sample_data("note"))

    found = store.find(7, "Note")
    assert found is not None
    assert found["name"] == "Note"
    assert found["content"] == "note"

    items, total = store.previews(7, 10)
    assert total == 1
    assert items[0]["id"] == found["id"]

    assert store.delete(7, found["id"]) == 1
    assert store.find(7, "Note") is None
