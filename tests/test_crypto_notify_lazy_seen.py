from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from cogs import crypto_notify

if TYPE_CHECKING:
    from pathlib import Path


def _make_cog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> crypto_notify.CryptoNotify:
    monkeypatch.setattr(crypto_notify, "create_http_session", lambda **_kwargs: object())
    cog = crypto_notify.CryptoNotify(Mock(), db_path=tmp_path / "crypto_notify.db")
    cog._init_db()
    return cog


@pytest.mark.asyncio
async def test_idle_sol_poll_skips_get_seen_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    watch_id, _ = cog._upsert_watch(1, "sol", "TargetWallet11111111111111111111111111")
    assert watch_id is not None
    cog._save_watch_state(watch_id, last_cursor="sig_cursor", seen_refs=["sig_cursor", "sig_older1"])

    get_seen_mock = Mock(wraps=cog._get_seen_refs)
    monkeypatch.setattr(cog, "_get_seen_refs", get_seen_mock)
    monkeypatch.setattr(
        cog,
        "_rpc_post",
        AsyncMock(
            return_value=[
                {"signature": "sig_cursor", "err": None},
                {"signature": "sig_older1", "err": None},
                {"signature": "sig_older2", "err": None},
            ]
        ),
    )

    watch = cog._list_all_watches()[0]
    await cog._check_sol_watch(watch)

    get_seen_mock.assert_not_called()


@pytest.mark.asyncio
async def test_malformed_only_sol_poll_skips_get_seen_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    watch_id, _ = cog._upsert_watch(2, "sol", "TargetWallet11111111111111111111111111")
    assert watch_id is not None
    cog._save_watch_state(watch_id, last_cursor="sig_cursor", seen_refs=["sig_cursor"])

    get_seen_mock = Mock(wraps=cog._get_seen_refs)
    monkeypatch.setattr(cog, "_get_seen_refs", get_seen_mock)
    monkeypatch.setattr(
        cog,
        "_rpc_post",
        AsyncMock(
            return_value=[
                "not-a-dict",
                None,
                {},
                {"signature": ""},
                {"signature": 12345},
            ]
        ),
    )

    watch = cog._list_all_watches()[0]
    await cog._check_sol_watch(watch)

    get_seen_mock.assert_not_called()


@pytest.mark.asyncio
async def test_new_signature_loads_seen_refs_and_breaks_on_out_of_order_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    watch_id, _ = cog._upsert_watch(3, "sol", "TargetWallet11111111111111111111111111")
    assert watch_id is not None
    cog._save_watch_state(watch_id, last_cursor="sig_cursor", seen_refs=["sig_cursor", "sig_already_seen"])

    get_seen_mock = Mock(wraps=cog._get_seen_refs)
    monkeypatch.setattr(cog, "_get_seen_refs", get_seen_mock)

    rpc_mock = AsyncMock(
        side_effect=[
            [
                {"signature": "sig_new", "err": None},
                {"signature": "sig_already_seen", "err": None},
                {"signature": "sig_after_seen", "err": None},
                {"signature": "sig_cursor", "err": None},
            ],
            {
                "blockTime": 1700000001,
                "meta": {"err": None, "preBalances": [10**9, 0], "postBalances": [0, 10**8]},
                "transaction": {"message": {"accountKeys": ["SenderA", "TargetWallet11111111111111111111111111"]}},
            },
        ]
    )
    dm_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(cog, "_rpc_post", rpc_mock)
    monkeypatch.setattr(cog, "_get_price_usd", AsyncMock(return_value=150.0))
    monkeypatch.setattr(cog, "_send_dm_notification", dm_mock)

    watch = cog._list_all_watches()[0]
    await cog._check_sol_watch(watch)

    get_seen_mock.assert_called_once_with(watch_id)
    assert dm_mock.await_count == 1
    assert rpc_mock.await_count == 2  # getSignaturesForAddress + getTransaction for sig_new only
    updated = cog._list_all_watches()[0]
    assert updated["last_cursor"] == "sig_new"
    assert "sig_new" in cog._get_seen_refs(watch_id)
    assert "sig_after_seen" not in cog._get_seen_refs(watch_id)


@pytest.mark.asyncio
async def test_empty_last_cursor_still_deduplicates_with_seen_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    watch_id, _ = cog._upsert_watch(4, "sol", "TargetWallet11111111111111111111111111")
    assert watch_id is not None
    cog._save_watch_state(watch_id, last_cursor="", seen_refs=["sig_seen_1"])

    get_seen_mock = Mock(wraps=cog._get_seen_refs)
    monkeypatch.setattr(cog, "_get_seen_refs", get_seen_mock)
    rpc_mock = AsyncMock(
        return_value=[
            {"signature": "sig_seen_1", "err": None},
            {"signature": "sig_older", "err": None},
        ]
    )
    dm_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(cog, "_rpc_post", rpc_mock)
    monkeypatch.setattr(cog, "_send_dm_notification", dm_mock)

    watch = cog._list_all_watches()[0]
    await cog._check_sol_watch(watch)

    get_seen_mock.assert_called_once_with(watch_id)
    dm_mock.assert_not_awaited()
    assert rpc_mock.await_count == 1  # No getTransaction calls for deduplicated/post-seen signatures.
    assert cog._list_all_watches()[0]["last_cursor"] == ""
