from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from core.help import HelpCog, HelpIndex, HelpView, _build_command_embed, _build_command_text


async def _build_test_bot() -> commands.Bot:
    bot = commands.Bot(command_prefix=",", intents=discord.Intents.default())
    bot.owner_id = 999

    class Tools(commands.Cog):
        display_name = "Tools"
        group_name = "tools"

        @commands.command(name="ping", help="Check latency info")
        async def ping(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @commands.command(name="secret_tool", help="Hidden tool info", hidden=True)
        async def secret_tool(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @commands.command(name="disabled_tool", help="Disabled tool info", enabled=False)
        async def disabled_tool(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @commands.group(name="qr", help="QR code tools")
        async def qr(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @qr.command(name="text", help="Create text QR")
        async def qr_text(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @qr.command(name="url", help="Create URL QR")
        async def qr_url(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @qr.command(name="wifi", help="Create WiFi QR")
        async def qr_wifi(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @qr.command(name="crypto", help="Create crypto QR")
        async def qr_crypto(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @qr.command(name="secret", help="Hidden QR sub", hidden=True)
        async def qr_secret(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

    class AI(commands.Cog):
        display_name = "AI"
        group_name = "ai"

        @commands.command(name="ai", help="Chat with AI")
        async def ai(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

        @commands.command(name="grammar", help="Fix grammar info")
        async def grammar(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

    class Owner(commands.Cog):
        display_name = "Owner"
        group_name = "owner"

        @commands.command(name="eval", help="Eval info")
        async def eval_cmd(self, ctx: commands.Context[commands.Bot]) -> None:
            pass

    await bot.add_cog(Tools())
    await bot.add_cog(AI())
    await bot.add_cog(Owner())

    @bot.command(name="standalone", help="Standalone uncategorized info")
    async def standalone(ctx: commands.Context[commands.Bot]) -> None:
        pass

    return bot


def _track_counts(bot: commands.Bot, index: HelpIndex) -> dict[str, int]:
    counts = {"is_owner": 0, "visible_cogs": 0, "visible_uncategorized": 0}
    orig_is_owner = bot.is_owner
    orig_visible_cogs = index.visible_cogs
    orig_visible_uncategorized = index.visible_uncategorized

    async def tracked_is_owner(user: discord.abc.User) -> bool:
        counts["is_owner"] += 1
        return await orig_is_owner(user)

    async def tracked_visible_cogs(
        user: discord.abc.User,
        *,
        is_owner: bool | None = None,
    ) -> dict[commands.Cog, list[commands.Command]]:
        counts["visible_cogs"] += 1
        return await orig_visible_cogs(user, is_owner=is_owner)

    async def tracked_visible_uncategorized(
        user: discord.abc.User,
        *,
        is_owner: bool | None = None,
    ) -> list[commands.Command]:
        counts["visible_uncategorized"] += 1
        return await orig_visible_uncategorized(user, is_owner=is_owner)

    bot.is_owner = tracked_is_owner  # type: ignore[method-assign]
    index.visible_cogs = tracked_visible_cogs  # type: ignore[method-assign]
    index.visible_uncategorized = tracked_visible_uncategorized  # type: ignore[method-assign]
    return counts


def _make_interaction(user: SimpleNamespace) -> MagicMock:
    interaction = MagicMock()
    interaction.user = user
    interaction.response.send_message = AsyncMock()
    interaction.original_response = AsyncMock(return_value=MagicMock())
    return interaction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected_is_owner", "expected_vis_cogs", "expected_vis_uncat"),
    [
        (None, 1, 1, 1),
        ("owner", 0, 0, 0),
        ("  JISHAKU  ", 0, 0, 0),
        ("Tools", 1, 1, 0),
        ("ai", 1, 1, 0),
        ("ping", 1, 1, 0),
        ("qr", 1, 1, 0),
        ("info", 1, 1, 0),
    ],
)
async def test_help_command_call_counts(
    query: str | None,
    expected_is_owner: int,
    expected_vis_cogs: int,
    expected_vis_uncat: int,
) -> None:
    bot = await _build_test_bot()
    help_cog = HelpCog(bot)
    await bot.add_cog(help_cog)
    counts = _track_counts(bot, help_cog.index)

    interaction = _make_interaction(SimpleNamespace(id=123))
    await help_cog.help.callback(help_cog, interaction, query=query)

    assert counts["is_owner"] == expected_is_owner
    assert counts["visible_cogs"] == expected_vis_cogs
    assert counts["visible_uncategorized"] == expected_vis_uncat


@pytest.mark.asyncio
async def test_direct_helpers_hoist_is_owner_once() -> None:
    bot = await _build_test_bot()
    index = HelpIndex(bot)
    counts = _track_counts(bot, index)
    user = SimpleNamespace(id=123)
    qr = bot.get_command("qr")
    assert qr is not None

    counts["is_owner"] = 0
    await index.search("info", user)  # type: ignore[arg-type]
    assert counts["is_owner"] == 1

    counts["is_owner"] = 0
    await index.search("   ", user)  # type: ignore[arg-type]
    assert counts["is_owner"] == 0

    counts["is_owner"] = 0
    await _build_command_embed(qr, index, user, "/")  # type: ignore[arg-type]
    assert counts["is_owner"] == 1

    counts["is_owner"] = 0
    await _build_command_text(qr, index, user, "/")  # type: ignore[arg-type]
    assert counts["is_owner"] == 1


@pytest.mark.asyncio
async def test_cog_precedence_over_command_collision() -> None:
    """`/help ai` must match the AI cog before looking up the `ai` command."""
    bot = await _build_test_bot()
    help_cog = HelpCog(bot)
    await bot.add_cog(help_cog)

    interaction = _make_interaction(SimpleNamespace(id=123))
    await help_cog.help.callback(help_cog, interaction, query="ai")

    kwargs = interaction.response.send_message.await_args.kwargs
    assert "view" in kwargs
    assert "embed" not in kwargs
    view = kwargs["view"]
    assert isinstance(view, HelpView)
    assert view.mode == "cog"
    assert view.current_cog is not None
    assert view.current_cog.qualified_name == "AI"


@pytest.mark.asyncio
async def test_owner_vs_non_owner_visibility_matches() -> None:
    bot = await _build_test_bot()
    index = HelpIndex(bot)
    owner = SimpleNamespace(id=999)
    regular = SimpleNamespace(id=123)
    qr = bot.get_command("qr")
    assert qr is not None

    # Search visibility: owner sees hidden command, neither sees ignored cog or disabled command.
    owner_names = {cmd.qualified_name for cmd in await index.search("info", owner)}  # type: ignore[arg-type]
    regular_names = {cmd.qualified_name for cmd in await index.search("info", regular)}  # type: ignore[arg-type]
    assert "secret_tool" in owner_names
    assert "secret_tool" not in regular_names
    assert "eval" not in owner_names
    assert "disabled_tool" not in owner_names
    assert owner_names - {"secret_tool"} == regular_names

    # Group command embed & text subcommand visibility match between embed and text.
    owner_embed = await _build_command_embed(qr, index, owner, "/")  # type: ignore[arg-type]
    regular_embed = await _build_command_embed(qr, index, regular, "/")  # type: ignore[arg-type]
    owner_text = await _build_command_text(qr, index, owner, "/")  # type: ignore[arg-type]
    regular_text = await _build_command_text(qr, index, regular, "/")  # type: ignore[arg-type]

    owner_subs = next(field.value for field in owner_embed.fields if field.name == "Subcommands")
    regular_subs = next(field.value for field in regular_embed.fields if field.name == "Subcommands")
    assert "qr secret" in owner_subs
    assert "qr secret" not in regular_subs
    assert "qr secret" in owner_text
    assert "qr secret" not in regular_text

    # can_see_command remains intact.
    secret_cmd = bot.get_command("secret_tool")
    assert secret_cmd is not None
    assert await index.can_see_command(secret_cmd, owner) is True  # type: ignore[arg-type]
    assert await index.can_see_command(secret_cmd, regular) is False  # type: ignore[arg-type]
