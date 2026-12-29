from __future__ import annotations

import re
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

import discord
from discord import app_commands
from discord.ext import commands

from api.emojis import Emoji
from api.http import close_http_session, create_http_session, fetch_json
from api.log import log_exception
from core.cache import cache

if TYPE_CHECKING:
    from collections.abc import Callable

    import aiohttp

    from core.amenity import Amenity


_NOT_FOUND_TTL = 45.0
_SEARCH_OPERATORS = frozenset({"AND", "OR", "NOT"})
_QUOTED_PHRASE_RE = re.compile(r'("[^"]*")')


def _normalize_search_query(query: str) -> str:
    """Collapse whitespace and lowercase outside quoted phrases while keeping AND/OR/NOT."""
    parts: list[str] = []
    for idx, segment in enumerate(_QUOTED_PHRASE_RE.split(query)):
        if idx % 2 == 1:
            parts.append(segment)
        else:
            collapsed = re.sub(r"\s+", " ", segment)
            tokens = [token if token in _SEARCH_OPERATORS else token.lower() for token in collapsed.split(" ")]
            parts.append(" ".join(tokens))
    return "".join(parts).strip()


def _project_user(data: dict[str, Any]) -> dict[str, Any]:
    projected: dict[str, Any] = {
        "name": data.get("name"),
        "bio": data.get("bio"),
        "avatar_url": data.get("avatar_url"),
        "html_url": data.get("html_url"),
        "public_repos": data.get("public_repos", 0),
        "location": data.get("location"),
        "company": data.get("company"),
        "followers": data.get("followers", 0),
        "blog": data.get("blog"),
    }
    if "login" in data:
        projected["login"] = data["login"]
    return projected


def _project_search_repos(data: dict[str, Any]) -> dict[str, Any]:
    raw_items = data.get("items")
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for repo in raw_items:
            if not isinstance(repo, dict):
                continue
            owner = repo.get("owner") if isinstance(repo.get("owner"), dict) else {}
            license_info = repo.get("license") if isinstance(repo.get("license"), dict) else None
            projected_owner: dict[str, Any] = {}
            if owner.get("login"):
                projected_owner["login"] = owner["login"]
            if owner.get("avatar_url"):
                projected_owner["avatar_url"] = owner["avatar_url"]
            projected: dict[str, Any] = {
                "full_name": repo.get("full_name"),
                "html_url": repo.get("html_url"),
                "description": repo.get("description"),
                "stargazers_count": repo.get("stargazers_count", 0),
                "forks_count": repo.get("forks_count", 0),
                "language": repo.get("language"),
                "open_issues_count": repo.get("open_issues_count", 0),
                "default_branch": repo.get("default_branch"),
            }
            if projected_owner:
                projected["owner"] = projected_owner
            if license_info is not None:
                projected["license"] = {"name": license_info.get("name")}
            items.append(projected)
    return {"items": items}


def _project_pr(data: dict[str, Any]) -> dict[str, Any]:
    user_data = data.get("user") if isinstance(data.get("user"), dict) else {}
    head_data = data.get("head") if isinstance(data.get("head"), dict) else {}
    base_data = data.get("base") if isinstance(data.get("base"), dict) else {}
    projected: dict[str, Any] = {
        "state": data.get("state", "open"),
        "merged": bool(data.get("merged")),
        "additions": data.get("additions", 0),
        "deletions": data.get("deletions", 0),
        "changed_files": data.get("changed_files", 0),
        "commits": data.get("commits", 0),
        "created_at": data.get("created_at"),
        "user": {
            "login": user_data.get("login"),
            "avatar_url": user_data.get("avatar_url"),
        },
        "head": {"ref": head_data.get("ref")},
        "base": {"ref": base_data.get("ref")},
    }
    if "title" in data:
        projected["title"] = data["title"]
    return projected


async def _fetch_github_json(
    session: aiohttp.ClientSession,
    url: str,
    *,
    ttl: float = 30,
    headers: dict[str, str] | None = None,
    cache_prefix: str = "github:api",
    transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict | None, int | None]:
    cache_key = f"{cache_prefix}:{url}"

    async def fetch() -> tuple[dict | None, int | None]:
        data, status = await fetch_json(session, url, headers=headers)
        if status == 404:
            # TimeCache._invalidate_locked pops _async_inflight while existing waiters
            # still receive (None, 404), and cache_if below prevents extending this TTL.
            cache.set(cache_key, (None, 404), ttl=_NOT_FOUND_TTL)
            return None, 404
        if not isinstance(data, dict):
            return None, status
        return (transform(data) if transform is not None else data), status

    data, status = await cache.get_or_set_async(
        cache_key,
        fetch,
        ttl=ttl,
        cache_if=lambda result: result[1] == 200 and result[0] is not None,
    )
    if isinstance(data, dict):
        return data, status
    return None, status


class Github(commands.Cog):
    display_name = "GitHub"
    group_name = "GitHub"

    def __init__(self, bot: Amenity) -> None:
        self.bot = bot
        self.aiohttp = create_http_session()

    async def cog_unload(self) -> None:
        await close_http_session(self.aiohttp)

    async def _fetch_json(
        self,
        url: str,
        *,
        ttl: float = 30,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict | None, int | None]:
        return await _fetch_github_json(self.aiohttp, url, ttl=ttl, headers=headers)

    async def _fetch_projected(
        self,
        url: str,
        *,
        ttl: float = 30,
        headers: dict[str, str] | None = None,
        cache_prefix: str,
        transform: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> tuple[dict | None, int | None]:
        bound_fetch = getattr(self, "_fetch_json", None)
        if bound_fetch is not None and getattr(bound_fetch, "__func__", bound_fetch) is not Github._fetch_json:
            if headers is not None:
                data, status = await bound_fetch(url, ttl=ttl, headers=headers)
            else:
                data, status = await bound_fetch(url, ttl=ttl)
            if status == 200 and isinstance(data, dict):
                return transform(data), status
            return (data if isinstance(data, dict) else None), status
        return await _fetch_github_json(
            self.aiohttp,
            url,
            ttl=ttl,
            headers=headers,
            cache_prefix=cache_prefix,
            transform=transform,
        )

    @commands.hybrid_group(
        name="github",
        description="Github related commands.",
        aliases=["gh"],
        invoke_without_command=True,
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 10, commands.BucketType.user)
    @commands.max_concurrency(5, commands.BucketType.default, wait=True)
    async def github(self, ctx: commands.Context) -> None:
        prefix = ctx.prefix or "/"
        cmds = "\n".join(
            [f"{prefix}github {cmd.name} - {cmd.description}" for cmd in self.github.walk_commands() if cmd.description]
        )
        if not cmds:
            cmds = "No commands available."
        embed = discord.Embed(
            description="GitHub available commands:",
            color=discord.Color.light_grey(),
            timestamp=datetime.now(),
        )
        embed.add_field(name="Commands", value=f"```{cmds}```", inline=False)
        await ctx.reply(embed=embed, mention_author=False)

    @github.command(
        name="user",
        description="Gets the profile of a GitHub user.",
        aliases=["profile", "pf"],
    )
    async def github_user(self, ctx: commands.Context, user: str) -> None:
        await ctx.defer()
        query = user.strip().lower()
        if not query:
            await ctx.send("Please provide a GitHub username.")
            return

        data, status = await self._fetch_projected(
            f"https://api.github.com/users/{quote_plus(query)}",
            ttl=120,
            cache_prefix="github:api:user",
            transform=_project_user,
        )
        if not data or status != 200:
            await ctx.send("User not found!")
            return

        embed = discord.Embed(
            title=f"GitHub: {data.get('login', query)}",
            description=f"**Bio:** {data.get('bio') or 'N/A'}",
            color=discord.Color.dark_grey(),
        )
        if data.get("avatar_url"):
            embed.set_thumbnail(url=data["avatar_url"])
        embed.add_field(
            name="Username 📛:",
            value=f"[{data.get('name') or data.get('login')}]({data.get('html_url')})",
            inline=True,
        )
        embed.add_field(name="Repos 📁:", value=str(data.get("public_repos", 0)), inline=True)
        embed.add_field(name="Location 📍:", value=data.get("location") or "N/A", inline=True)
        embed.add_field(name="Company 🏢:", value=data.get("company") or "N/A", inline=True)
        embed.add_field(name="Followers 👥:", value=str(data.get("followers", 0)), inline=True)
        embed.add_field(name="Website 🖥️:", value=data.get("blog") or "N/A", inline=True)
        await ctx.reply(embed=embed, mention_author=False)

    @github.command(
        name="repo",
        description="Search GitHub repositories.",
        aliases=["repository", "searchrepo", "reposearch", "search"],
    )
    async def reposearch(self, ctx: commands.Context, *, query: str) -> None:
        await ctx.defer()
        normalized_query = _normalize_search_query(query)
        if not normalized_query:
            await ctx.send("Please provide a repository search query.")
            return
        try:
            api_url = (
                f"https://api.github.com/search/repositories?q={quote_plus(normalized_query)}"
                "&sort=stars&order=desc&per_page=10"
            )
            data, status = await self._fetch_projected(
                api_url,
                ttl=30,
                cache_prefix="github:api:search",
                transform=_project_search_repos,
            )
            if not data or status != 200:
                await ctx.send("Failed to fetch repository info from GitHub.")
                return

            items = data.get("items", [])
            if not items:
                await ctx.send(f"No repositories found for `{normalized_query}`.")
                return

            def make_embed(repo: dict) -> discord.Embed:
                full_name = repo.get("full_name") or "Unknown repository"
                html_url = repo.get("html_url") or "https://github.com"
                embed = discord.Embed(
                    title=f"{Emoji.GITHUB.value} {full_name}",
                    url=html_url,
                    description=repo.get("description") or "No description provided.",
                    color=discord.Color.dark_grey(),
                )
                owner = repo.get("owner") or {}
                if owner.get("avatar_url"):
                    embed.set_thumbnail(url=owner["avatar_url"])
                embed.add_field(
                    name="Stars ⭐",
                    value=str(repo.get("stargazers_count", 0)),
                    inline=True,
                )
                embed.add_field(
                    name="Forks 🍴",
                    value=str(repo.get("forks_count", 0)),
                    inline=True,
                )
                embed.add_field(
                    name="Language",
                    value=repo.get("language") or "N/A",
                    inline=True,
                )
                embed.add_field(
                    name="Open Issues",
                    value=str(repo.get("open_issues_count", 0)),
                    inline=True,
                )
                license_info = repo.get("license")
                embed.add_field(
                    name="License",
                    value=license_info.get("name") if license_info else "No license",
                    inline=True,
                )
                embed.add_field(
                    name="Default Branch",
                    value=repo.get("default_branch") or "main",
                    inline=True,
                )
                if owner.get("login"):
                    embed.set_footer(text=f"Owner: {owner['login']}")
                return embed

            class RepoPaginator(discord.ui.LayoutView):
                def __init__(self, repos: list[dict]) -> None:
                    super().__init__(timeout=60)
                    self.repos = repos
                    self.index = 0
                    self.message: discord.Message | None = None
                    self.first_button = discord.ui.Button(label="<<", style=discord.ButtonStyle.secondary)
                    self.previous_button = discord.ui.Button(label="<", style=discord.ButtonStyle.secondary)
                    self.page_indicator = discord.ui.Button(
                        label=f"1/{len(repos)}",
                        style=discord.ButtonStyle.secondary,
                        disabled=True,
                    )
                    self.next_button = discord.ui.Button(label=">", style=discord.ButtonStyle.secondary)
                    self.last_button = discord.ui.Button(label=">>", style=discord.ButtonStyle.secondary)
                    self.first_button.callback = self.first_callback
                    self.previous_button.callback = self.previous_callback
                    self.next_button.callback = self.next_callback
                    self.last_button.callback = self.last_callback
                    self.update_buttons()
                    buttons = (
                        self.first_button,
                        self.previous_button,
                        self.page_indicator,
                        self.next_button,
                        self.last_button,
                    )
                    self.content_component = discord.ui.TextDisplay("")
                    self.container = discord.ui.Container(self.content_component)
                    self.add_item(self.container)
                    self.add_item(discord.ui.ActionRow(*buttons))

                def update_buttons(self) -> None:
                    at_start = self.index == 0
                    at_end = self.index == len(self.repos) - 1
                    self.first_button.disabled = at_start
                    self.previous_button.disabled = at_start
                    self.next_button.disabled = at_end
                    self.last_button.disabled = at_end
                    self.page_indicator.label = f"{self.index + 1}/{len(self.repos)}"

                async def _show_current(self, interaction: discord.Interaction) -> None:
                    self.update_buttons()
                    self._render_current()
                    with suppress(discord.HTTPException):
                        await interaction.response.edit_message(view=self)

                def _render_current(self) -> None:
                    embed = make_embed(self.repos[self.index])
                    parts = [f"## {embed.title}" if embed.title else ""]
                    if embed.description:
                        parts.append(embed.description)
                    parts.extend(f"**{field.name}**\n{field.value}" for field in embed.fields)
                    if embed.footer.text:
                        parts.append(f"-# {embed.footer.text}")
                    self.content_component.content = "\n\n".join(part for part in parts if part)
                    self.container.accent_colour = embed.colour

                async def first_callback(self, interaction: discord.Interaction) -> None:
                    self.index = 0
                    await self._show_current(interaction)

                async def previous_callback(self, interaction: discord.Interaction) -> None:
                    self.index = max(0, self.index - 1)
                    await self._show_current(interaction)

                async def next_callback(self, interaction: discord.Interaction) -> None:
                    self.index = min(len(self.repos) - 1, self.index + 1)
                    await self._show_current(interaction)

                async def last_callback(self, interaction: discord.Interaction) -> None:
                    self.index = len(self.repos) - 1
                    await self._show_current(interaction)

                async def on_timeout(self) -> None:
                    for button in self.walk_children():
                        if isinstance(button, discord.ui.Button):
                            button.disabled = True
                    if self.message:
                        with suppress(discord.HTTPException):
                            await self.message.edit(view=self)

                async def on_error(
                    self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]
                ) -> None:
                    if isinstance(error, discord.NotFound):
                        return
                    log_exception(error)

            view = RepoPaginator(items)
            view._render_current()
            message = await ctx.reply(view=view, mention_author=False)
            view.message = message

        except Exception as exc:
            await ctx.send("An error occurred while searching for repositories")
            log_exception(exc)

    @github.command(
        name="pull-request",
        description="Fetch detailed metrics about a GitHub Pull Request using its URL link.",
    )
    @app_commands.describe(pr_url="The full URL of the GitHub Pull Request to fetch details for.")
    async def pr_info_cmd(self, ctx: commands.Context, pr_url: str) -> None:
        await ctx.defer()

        # 1. Regex URL Parsing match check
        match = re.match(r"https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)", pr_url.strip())
        if not match:
            err_embed = discord.Embed(
                title=f"{Emoji.CROSS.value} Invalid PR Link",
                description="Please provide a valid GitHub PR link format.\nExample: `https://github.com/discordjs/discord.js/pull/1234`",
                color=discord.Color.red(),
            )
            await ctx.send(embed=err_embed)
            return

        owner, repo, pr_number = match.groups()
        owner = owner.lower()
        repo = repo.lower()
        api_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}"
        headers = {"User-Agent": "Discord-Bot-PR-Fetcher"}

        data, status = await self._fetch_projected(
            api_url,
            ttl=60,
            headers=headers,
            cache_prefix="github:api:pr",
            transform=_project_pr,
        )
        if status == 404:
            embed = discord.Embed(
                title=f"{Emoji.CROSS.value} PR Not Found",
                description=f"Could not find PR #{pr_number} under `{owner}/{repo}`.",
                color=discord.Color.red(),
            )
        elif status != 200 or not isinstance(data, dict):
            embed = discord.Embed(
                title=f"{Emoji.CROSS.value} API Failure",
                description=f"GitHub API returned code `{status}`.",
                color=discord.Color.red(),
            )
        else:
            # 2. Extract explicit details
            title = data.get("title", "No Title Provided")
            user_data = data.get("user") if isinstance(data.get("user"), dict) else {}
            author = user_data.get("login") or "unknown"
            avatar = user_data.get("avatar_url")

            # Status evaluation rules (Merged vs Closed vs Open)
            state = data.get("state", "open").upper()
            if data.get("merged"):
                state = "MERGED"
                color = discord.Color.purple()
            else:
                color = discord.Color.green() if state == "OPEN" else discord.Color.red()

            # Line statistics changes metrics
            additions = data.get("additions", 0)
            deletions = data.get("deletions", 0)
            changed_files = data.get("changed_files", 0)
            commits = data.get("commits", 0)

            # Branches tracking structural pointers
            head_data = data.get("head") if isinstance(data.get("head"), dict) else {}
            base_data = data.get("base") if isinstance(data.get("base"), dict) else {}
            head_branch = head_data.get("ref") or "unknown"
            base_branch = base_data.get("ref") or "unknown"

            # Timestamp conversion parsing loop
            created_raw = data.get("created_at")
            try:
                dt = datetime.strptime(str(created_raw), "%Y-%m-%dT%H:%M:%SZ")
                discord_ts = f"<t:{int(dt.timestamp())}:F>"
            except (TypeError, ValueError):
                discord_ts = "Unknown"

            # 3. Design output layout metrics block representation
            description = (
                f"{Emoji.FILE.value} **Repository:** [{owner}/{repo}](https://github.com/{owner}/{repo})\n"
                f"{Emoji.INVITE.value} **Pull Request:** [#{pr_number}]({pr_url}) — **{title}**\n"
                f"{Emoji.PING.value} **Status:** `{state}`\n"
                f"--- \n"
                f"{Emoji.CROWN.value} **Opened By:** @{author}\n"
                f"{Emoji.TIME.value} **Created At:** {discord_ts}\n"
                f"{Emoji.LEAF.value} **Branch Path:** `{head_branch}` ➡️ `{base_branch}`\n\n"
                f"{Emoji.UPSHIFT.value} **Pull Request Stats:**\n"
                f"{Emoji.ADD.value} Line Additions: `+{additions}`\n"
                f"{Emoji.DELETE.value} Line Deletions: `-{deletions}`\n"
                f"{Emoji.SHINE.value} Changed Files: `{changed_files}`\n"
                f"{Emoji.ENCRYPTION.value} Internal Commits: `{commits}`"
            )

            embed = discord.Embed(
                title=f"{Emoji.GITHUB.value} GitHub Pull Request Details",
                description=description,
                color=color,
            )
            if avatar:
                embed.set_thumbnail(url=avatar)

        await ctx.send(embed=embed)


async def setup(bot: Amenity) -> None:
    await bot.add_cog(Github(bot))
