from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import cogs.github as github_module
import core.cache as cache_module
from core.cache import cache


def _make_ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.defer = AsyncMock()
    ctx.send = AsyncMock()
    ctx.reply = AsyncMock()
    return ctx


def _make_cog() -> github_module.Github:
    with patch.object(github_module, "create_http_session", return_value=object()):
        return github_module.Github(MagicMock())


def _make_search_payload() -> dict[str, object]:
    items = []
    for i in range(10):
        items.append(
            {
                "id": 100000 + i,
                "node_id": f"MDEwOlJlcG9zaXRvcnkxMDAwMDA{i}",
                "name": f"repo-{i}",
                "full_name": f"discordpy/repo-{i}",
                "private": False,
                "owner": {
                    "login": "discordpy",
                    "id": 12345,
                    "node_id": "MDEyOk9yZ2FuaXphdGlvbjEyMzQ1",
                    "avatar_url": "https://avatars.githubusercontent.com/u/12345?v=4",
                    "url": "https://api.github.com/users/discordpy",
                    "html_url": "https://github.com/discordpy",
                    "followers_url": "https://api.github.com/users/discordpy/followers",
                    "following_url": "https://api.github.com/users/discordpy/following{/other_user}",
                    "gists_url": "https://api.github.com/users/discordpy/gists{/gist_id}",
                    "starred_url": "https://api.github.com/users/discordpy/starred{/owner}{/repo}",
                    "subscriptions_url": "https://api.github.com/users/discordpy/subscriptions",
                    "organizations_url": "https://api.github.com/users/discordpy/orgs",
                    "repos_url": "https://api.github.com/users/discordpy/repos",
                    "events_url": "https://api.github.com/users/discordpy/events{/privacy}",
                    "received_events_url": "https://api.github.com/users/discordpy/received_events",
                    "type": "Organization",
                    "site_admin": False,
                },
                "html_url": f"https://github.com/discordpy/repo-{i}",
                "description": f"An API wrapper for Discord written in Python (repo {i}). " * 3,
                "url": f"https://api.github.com/repos/discordpy/repo-{i}",
                "forks_url": f"https://api.github.com/repos/discordpy/repo-{i}/forks",
                "keys_url": f"https://api.github.com/repos/discordpy/repo-{i}/keys{{/key_id}}",
                "collaborators_url": f"https://api.github.com/repos/discordpy/repo-{i}/collaborators{{/collaborator}}",
                "teams_url": f"https://api.github.com/repos/discordpy/repo-{i}/teams",
                "hooks_url": f"https://api.github.com/repos/discordpy/repo-{i}/hooks",
                "issue_events_url": f"https://api.github.com/repos/discordpy/repo-{i}/issues/events{{/number}}",
                "events_url": f"https://api.github.com/repos/discordpy/repo-{i}/events",
                "assignees_url": f"https://api.github.com/repos/discordpy/repo-{i}/assignees{{/user}}",
                "branches_url": f"https://api.github.com/repos/discordpy/repo-{i}/branches{{/branch}}",
                "tags_url": f"https://api.github.com/repos/discordpy/repo-{i}/tags",
                "blobs_url": f"https://api.github.com/repos/discordpy/repo-{i}/git/blobs{{/sha}}",
                "git_tags_url": f"https://api.github.com/repos/discordpy/repo-{i}/git/tags{{/sha}}",
                "git_refs_url": f"https://api.github.com/repos/discordpy/repo-{i}/git/refs{{/sha}}",
                "trees_url": f"https://api.github.com/repos/discordpy/repo-{i}/git/trees{{/sha}}",
                "statuses_url": f"https://api.github.com/repos/discordpy/repo-{i}/statuses/{{sha}}",
                "languages_url": f"https://api.github.com/repos/discordpy/repo-{i}/languages",
                "stargazers_url": f"https://api.github.com/repos/discordpy/repo-{i}/stargazers",
                "contributors_url": f"https://api.github.com/repos/discordpy/repo-{i}/contributors",
                "subscribers_url": f"https://api.github.com/repos/discordpy/repo-{i}/subscribers",
                "subscription_url": f"https://api.github.com/repos/discordpy/repo-{i}/subscription",
                "commits_url": f"https://api.github.com/repos/discordpy/repo-{i}/commits{{/sha}}",
                "git_commits_url": f"https://api.github.com/repos/discordpy/repo-{i}/git/commits{{/sha}}",
                "comments_url": f"https://api.github.com/repos/discordpy/repo-{i}/comments{{/number}}",
                "issue_comment_url": f"https://api.github.com/repos/discordpy/repo-{i}/issues/comments{{/number}}",
                "contents_url": f"https://api.github.com/repos/discordpy/repo-{i}/contents/{{+path}}",
                "compare_url": f"https://api.github.com/repos/discordpy/repo-{i}/compare/{{base}}...{{head}}",
                "merges_url": f"https://api.github.com/repos/discordpy/repo-{i}/merges",
                "archive_url": f"https://api.github.com/repos/discordpy/repo-{i}/{{archive_format}}{{/ref}}",
                "downloads_url": f"https://api.github.com/repos/discordpy/repo-{i}/downloads",
                "issues_url": f"https://api.github.com/repos/discordpy/repo-{i}/issues{{/number}}",
                "pulls_url": f"https://api.github.com/repos/discordpy/repo-{i}/pulls{{/number}}",
                "milestones_url": f"https://api.github.com/repos/discordpy/repo-{i}/milestones{{/number}}",
                "notifications_url": f"https://api.github.com/repos/discordpy/repo-{i}/notifications{{?since,all,participating}}",
                "labels_url": f"https://api.github.com/repos/discordpy/repo-{i}/labels{{/name}}",
                "releases_url": f"https://api.github.com/repos/discordpy/repo-{i}/releases{{/id}}",
                "deployments_url": f"https://api.github.com/repos/discordpy/repo-{i}/deployments",
                "stargazers_count": 15000 - i * 100,
                "forks_count": 4000 - i * 50,
                "language": "Python",
                "open_issues_count": 42 + i,
                "license": {
                    "key": "mit",
                    "name": "MIT License",
                    "spdx_id": "MIT",
                    "url": "https://api.github.com/licenses/mit",
                },
                "default_branch": "master",
                "topics": ["discord", "python", "api", "bot", "asyncio", "library"],
                "permissions": {"admin": False, "maintain": False, "push": False, "triage": False, "pull": True},
            }
        )
    return {"total_count": 1000, "incomplete_results": False, "items": items}


def _make_pr_payload() -> dict[str, object]:
    repo_block = {
        "id": 99999,
        "name": "discord.js",
        "full_name": "discordjs/discord.js",
        "description": "A powerful JavaScript library for interacting with the Discord API. " * 4,
        "owner": {
            "login": "discordjs",
            "id": 26492485,
            "avatar_url": "https://avatars.githubusercontent.com/u/26492485?v=4",
            "url": "https://api.github.com/users/discordjs",
            "repos_url": "https://api.github.com/users/discordjs/repos",
        },
        "forks_url": "https://api.github.com/repos/discordjs/discord.js/forks",
        "issues_url": "https://api.github.com/repos/discordjs/discord.js/issues{/number}",
        "pulls_url": "https://api.github.com/repos/discordjs/discord.js/pulls{/number}",
        "commits_url": "https://api.github.com/repos/discordjs/discord.js/commits{/sha}",
        "topics": ["discord", "javascript", "library", "node", "typescript"],
    }
    return {
        "url": "https://api.github.com/repos/discordjs/discord.js/pulls/1234",
        "id": 555555,
        "title": "feat: add interaction response helpers",
        "body": "## Summary\n" + ("Detailed description of the pull request changes.\n" * 120),
        "state": "open",
        "merged": False,
        "created_at": "2026-01-01T12:00:00Z",
        "user": {
            "login": "octocat",
            "id": 583231,
            "avatar_url": "https://avatars.githubusercontent.com/u/583231?v=4",
            "repos_url": "https://api.github.com/users/octocat/repos",
        },
        "head": {"label": "octocat:feat/helpers", "ref": "feat/helpers", "sha": "a" * 40, "repo": repo_block},
        "base": {"label": "discordjs:main", "ref": "main", "sha": "b" * 40, "repo": repo_block},
        "additions": 120,
        "deletions": 15,
        "changed_files": 4,
        "commits": 3,
        "labels": [{"id": i, "name": f"label-{i}", "description": "desc " * 10} for i in range(5)],
        "_links": {"self": {"href": "x" * 100}, "html": {"href": "x" * 100}},
    }


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()


@pytest.mark.asyncio
async def test_github_user_normalizes_case_and_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, object], int]:
        del headers
        calls.append(url)
        return {
            "login": "torvalds",
            "name": "Linus Torvalds",
            "bio": "Creator of Linux",
            "avatar_url": "https://avatars.githubusercontent.com/u/1024025?v=4",
            "html_url": "https://github.com/torvalds",
            "public_repos": 7,
            "location": "Portland, OR",
            "company": "Linux Foundation",
            "followers": 200000,
            "blog": "",
            "repos_url": "https://api.github.com/users/torvalds/repos",
        }, 200

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = _make_cog()

    await cog.github_user.callback(cog, _make_ctx(), user="Torvalds")
    await cog.github_user.callback(cog, _make_ctx(), user="  torvalds ")

    assert calls == ["https://api.github.com/users/torvalds"]
    cached_entry = cache.get("github:api:user:https://api.github.com/users/torvalds")
    assert isinstance(cached_entry, tuple)
    assert "repos_url" not in cached_entry[0]
    assert cached_entry[0]["login"] == "torvalds"


@pytest.mark.asyncio
async def test_reposearch_normalizes_whitespace_and_case(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    payload = _make_search_payload()

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, object], int]:
        del headers
        calls.append(url)
        return payload, 200

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = _make_cog()

    await cog.reposearch.callback(cog, _make_ctx(), query="Discord  py")
    await cog.reposearch.callback(cog, _make_ctx(), query="  discord   PY  ")

    assert calls == ["https://api.github.com/search/repositories?q=discord+py&sort=stars&order=desc&per_page=10"]

    empty_ctx = _make_ctx()
    await cog.reposearch.callback(cog, empty_ctx, query="   ")
    empty_ctx.send.assert_awaited_once_with("Please provide a repository search query.")
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("raw_query", "expected"),
    [
        ("  Python   OR   Rust  ", "python OR rust"),
        ("python AND rust", "python AND rust"),
        ("python NOT java", "python NOT java"),
        ("Discord  py", "discord py"),
        ('  "Hello   World"   OR   Python  ', '"Hello   World" OR python'),
        ('language:Python  "Exact  Phrase"  AND  NOT  Java', 'language:python "Exact  Phrase" AND NOT java'),
        ("   ", ""),
    ],
)
def test_normalize_search_query_preserves_operators_and_quotes(raw_query: str, expected: str) -> None:
    assert github_module._normalize_search_query(raw_query) == expected


@pytest.mark.asyncio
async def test_pr_info_lowercases_owner_and_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    payload = _make_pr_payload()

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, object], int]:
        del headers
        calls.append(url)
        return payload, 200

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = _make_cog()

    await cog.pr_info_cmd.callback(cog, _make_ctx(), pr_url="https://github.com/DiscordJS/Discord.js/pull/1234")
    await cog.pr_info_cmd.callback(cog, _make_ctx(), pr_url="https://github.com/discordjs/discord.js/pull/1234")

    assert calls == ["https://api.github.com/repos/discordjs/discord.js/pulls/1234"]


@pytest.mark.asyncio
async def test_404_cached_with_explicit_45s_ttl_without_sliding_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(cache_module.time, "monotonic", lambda: now[0])

    calls: list[str] = []

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[None, int]:
        del headers
        calls.append(url)
        return None, 404

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = _make_cog()

    await cog.github_user.callback(cog, _make_ctx(), user="MissingUser")
    assert len(calls) == 1

    # Cache hit at +30s must NOT trigger HTTP and must NOT extend expiry beyond +45s.
    now[0] = 1030.0
    await cog.github_user.callback(cog, _make_ctx(), user="missinguser")
    assert len(calls) == 1

    # Still cached at +44.9s.
    now[0] = 1044.9
    await cog.github_user.callback(cog, _make_ctx(), user="missinguser")
    assert len(calls) == 1

    # Expired at +45.0s — must NOT reuse github_user's ttl=120!
    now[0] = 1045.0
    await cog.github_user.callback(cog, _make_ctx(), user="missinguser")
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error_status", [429, 500, 502, 503, None])
async def test_transient_errors_and_network_failures_are_not_cached(
    monkeypatch: pytest.MonkeyPatch,
    error_status: int | None,
) -> None:
    calls: list[str] = []
    outcomes = iter([(None, error_status), ({"login": "octocat"}, 200)])

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, str] | None, int | None]:
        del headers
        calls.append(url)
        return next(outcomes)

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = _make_cog()

    await cog.github_user.callback(cog, _make_ctx(), user="octocat")
    await cog.github_user.callback(cog, _make_ctx(), user="octocat")

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_projected_payloads_dramatically_reduce_cached_json_size(monkeypatch: pytest.MonkeyPatch) -> None:
    search_payload = _make_search_payload()
    pr_payload = _make_pr_payload()
    raw_search_bytes = len(json.dumps(search_payload).encode())
    raw_pr_bytes = len(json.dumps(pr_payload).encode())

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, object], int]:
        del headers
        if "search/repositories" in url:
            return search_payload, 200
        return pr_payload, 200

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = _make_cog()

    await cog.reposearch.callback(cog, _make_ctx(), query="discord py")
    search_entry = cache.get(
        "github:api:search:https://api.github.com/search/repositories?q=discord+py&sort=stars&order=desc&per_page=10"
    )
    assert isinstance(search_entry, tuple)
    cached_search_bytes = len(json.dumps(search_entry[0]).encode())
    assert cached_search_bytes < raw_search_bytes * 0.15
    assert cached_search_bytes < 6000
    first_item = search_entry[0]["items"][0]
    assert first_item["full_name"] == "discordpy/repo-0"
    assert first_item["owner"]["login"] == "discordpy"
    assert first_item["license"]["name"] == "MIT License"
    assert first_item["stargazers_count"] == 15000

    await cog.pr_info_cmd.callback(cog, _make_ctx(), pr_url="https://github.com/discordjs/discord.js/pull/1234")
    pr_entry = cache.get("github:api:pr:https://api.github.com/repos/discordjs/discord.js/pulls/1234")
    assert isinstance(pr_entry, tuple)
    cached_pr_bytes = len(json.dumps(pr_entry[0]).encode())
    assert cached_pr_bytes < raw_pr_bytes * 0.15
    assert cached_pr_bytes < 1000
    assert pr_entry[0]["title"] == "feat: add interaction response helpers"
    assert pr_entry[0]["head"] == {"ref": "feat/helpers"}
    assert pr_entry[0]["base"] == {"ref": "main"}
    assert "body" not in pr_entry[0]


@pytest.mark.asyncio
async def test_fetch_json_preserves_signature_and_raw_dict_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    sig = inspect.signature(github_module.Github._fetch_json)
    assert list(sig.parameters) == ["self", "url", "ttl", "headers"]
    assert sig.parameters["ttl"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["ttl"].default == 30
    assert sig.parameters["headers"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["headers"].default is None

    raw_payload = {"login": "octocat", "extra_field": "preserve-me"}

    async def fake_fetch_json(
        _session: object,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], int]:
        del url, headers
        return raw_payload, 200

    monkeypatch.setattr(github_module, "fetch_json", fake_fetch_json)
    cog = SimpleNamespace(aiohttp=object())

    data, status = await github_module.Github._fetch_json(cog, "https://api.example.test/raw", ttl=60)  # type: ignore[arg-type]

    assert status == 200
    assert data == {"login": "octocat", "extra_field": "preserve-me"}


def test_github_group_max_concurrency_is_5() -> None:
    cog = _make_cog()
    assert cog.github._max_concurrency is not None
    assert cog.github._max_concurrency.number == 5
