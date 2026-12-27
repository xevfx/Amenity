from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from cogs import crypto_notify
from core.database import database

if TYPE_CHECKING:
    from pathlib import Path


def _make_cog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> crypto_notify.CryptoNotify:
    monkeypatch.setattr(crypto_notify, "create_http_session", lambda **_kwargs: object())
    cog = crypto_notify.CryptoNotify(Mock(), db_path=tmp_path / "crypto_notify.db")
    cog._init_db()
    return cog


def test_validate_and_normalize_address() -> None:
    valid_evm = "0x55D398326f99059fF775485246999027B3197955"
    valid_sol = "11111111111111111111111111111111"

    assert crypto_notify._validate_and_normalize_address("usdt-bep20", f"  {valid_evm} ") == valid_evm.lower()
    assert crypto_notify._validate_and_normalize_address("usdt-bep20", "0x1234") is None
    assert crypto_notify._validate_and_normalize_address("sol", valid_sol) == valid_sol
    assert crypto_notify._validate_and_normalize_address("sol", "0OIl_invalid_sol_address_1234567890") is None
    assert crypto_notify._validate_and_normalize_address("ltc", "Labc") is None


def test_parse_sol_incoming_tx_handles_json_parsed_and_filters_non_incoming() -> None:
    target = "Target1111111111111111111111111111111111"
    sender = "Sender1111111111111111111111111111111111"
    incoming = {
        "blockTime": 1700000000,
        "meta": {
            "err": None,
            "preBalances": [2_000_000_000, 100_000_000],
            "postBalances": [1_499_995_000, 600_000_000],
        },
        "transaction": {"message": {"accountKeys": [{"pubkey": sender}, {"pubkey": target}]}},
    }
    parsed = crypto_notify._parse_sol_incoming_tx(incoming, target)
    assert parsed is not None
    assert parsed["amount"] == Decimal("0.5")
    assert parsed["balance"] == Decimal("0.6")
    assert parsed["symbol"] == "SOL"
    assert parsed["sender"] == sender
    assert parsed["timestamp"] is not None

    failed = {**incoming, "meta": {**incoming["meta"], "err": {"InstructionError": [0, "Custom"]}}}
    assert crypto_notify._parse_sol_incoming_tx(failed, target) is None
    assert crypto_notify._parse_sol_incoming_tx(incoming, sender) is None


def test_parse_alchemy_transfer_prefers_raw_contract_and_handles_fallback() -> None:
    item = {
        "hash": "0xabc",
        "uniqueId": "0xabc:log:1",
        "blockNum": "0x10",
        "from": "0xsender",
        "value": 12.5,
        "rawContract": {"value": hex(125 * 10**17), "decimal": "0x12"},
        "metadata": {"blockTimestamp": "2026-12-26T12:00:00Z"},
    }
    parsed = crypto_notify._parse_alchemy_transfer(item)
    assert parsed is not None
    assert parsed["tx_ref"] == "0xabc:log:1"
    assert parsed["block_num"] == 16
    assert parsed["amount"] == Decimal("12.5")
    assert parsed["sender"] == "0xsender"
    assert parsed["timestamp"] is not None

    fallback = {"hash": "0xdef", "blockNum": "0x11", "value": 3.25}
    parsed_fallback = crypto_notify._parse_alchemy_transfer(fallback)
    assert parsed_fallback is not None
    assert parsed_fallback["amount"] == Decimal("3.25")
    assert parsed_fallback["tx_ref"].startswith("0xdef:17:")

    assert crypto_notify._parse_alchemy_transfer({"hash": "0x0", "value": 0}) is None


def test_upsert_enforces_user_limit_resets_on_address_change_and_cascades_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cog = _make_cog(tmp_path, monkeypatch)

    for user_id in range(1, crypto_notify.MAX_WATCH_USERS + 1):
        watch_id, status = cog._upsert_watch(user_id, "sol", f"Addr{user_id}")
        assert status == "ok"
        assert watch_id is not None

    # Existing user can add the second network and update their address.
    watch_id_usdt, status = cog._upsert_watch(1, "usdt-bep20", "0x" + "a" * 40)
    assert status == "ok"
    assert watch_id_usdt is not None

    # An 11th distinct user is rejected.
    blocked_id, blocked_status = cog._upsert_watch(99, "sol", "BlockedAddr")
    assert blocked_id is None
    assert blocked_status == "limit"

    cog._save_watch_state(watch_id_usdt, last_cursor="100", last_balance="500", seen_refs=["ref1"])
    updated_id, status = cog._upsert_watch(1, "usdt-bep20", "0x" + "b" * 40)
    assert updated_id == watch_id_usdt
    assert status == "ok"
    assert cog._get_seen_refs(watch_id_usdt) == set()

    cog._save_watch_state(watch_id_usdt, seen_refs=["ref2"])
    assert cog._remove_watch(1, "usdt-bep20") is True
    with database(cog.db_path) as conn:
        remaining = conn.execute("SELECT COUNT(*) FROM tx_watch_seen WHERE watch_id = ?", (watch_id_usdt,)).fetchone()[
            0
        ]
    assert remaining == 0


@pytest.mark.asyncio
async def test_check_sol_watch_seeds_and_notifies_chronologically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    watch_id, _ = cog._upsert_watch(42, "sol", "TargetWallet11111111111111111111111111")
    assert watch_id is not None

    sent: list[tuple[int, object]] = []

    async def fake_dm(user_id: int, embed: object) -> bool:
        sent.append((user_id, embed))
        return True

    rpc_mock = AsyncMock(
        side_effect=[
            # First poll seeds baseline (no DMs).
            [{"signature": "sig_old", "err": None}],
            # Second poll finds two new signatures (newest first).
            [{"signature": "sig_2", "err": None}, {"signature": "sig_1", "err": None}, {"signature": "sig_old"}],
            # getTransaction for sig_1
            {
                "blockTime": 1700000001,
                "meta": {"err": None, "preBalances": [10**9, 0], "postBalances": [0, 2 * 10**8]},
                "transaction": {"message": {"accountKeys": ["SenderA", "TargetWallet11111111111111111111111111"]}},
            },
            # getTransaction for sig_2
            {
                "blockTime": 1700000002,
                "meta": {"err": None, "preBalances": [10**9, 0], "postBalances": [0, 5 * 10**8]},
                "transaction": {"message": {"accountKeys": ["SenderB", "TargetWallet11111111111111111111111111"]}},
            },
        ]
    )
    monkeypatch.setattr(cog, "_rpc_post", rpc_mock)
    monkeypatch.setattr(cog, "_get_price_usd", AsyncMock(return_value=150.0))
    monkeypatch.setattr(cog, "_send_dm_notification", fake_dm)

    watch = cog._list_all_watches()[0]
    await cog._check_sol_watch(watch)
    assert sent == []

    watch = cog._list_all_watches()[0]
    assert watch["last_cursor"] == "sig_old"
    await cog._check_sol_watch(watch)

    assert len(sent) == 2
    assert "+$30.00 USD" in (sent[0][1].description or "")
    assert "+$75.00 USD" in (sent[1][1].description or "")
    fields_0 = {field.name: field.value for field in sent[0][1].fields}
    fields_1 = {field.name: field.value for field in sent[1][1].fields}
    assert fields_0["Balance"] == "**$30.00 USD** (0.2 SOL)"
    assert fields_1["Balance"] == "**$75.00 USD** (0.5 SOL)"
    assert cog._list_all_watches()[0]["last_cursor"] == "sig_2"


@pytest.mark.asyncio
async def test_check_usdt_watch_skips_transfers_when_balance_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALCHEMY_API_KEY", "test-alchemy")
    cog = _make_cog(tmp_path, monkeypatch)
    watch_id, _ = cog._upsert_watch(7, "usdt-bep20", "0x" + "1" * 40)
    assert watch_id is not None
    cog._save_watch_state(watch_id, last_cursor="100", last_balance=str(5 * 10**18), seen_refs=["old:1"])

    rpc_mock = AsyncMock(return_value=hex(5 * 10**18))
    monkeypatch.setattr(cog, "_rpc_post", rpc_mock)

    await cog._check_usdt_watch(cog._list_all_watches()[0])
    rpc_mock.assert_awaited_once()
    assert rpc_mock.await_args.args[1] == "eth_call"


@pytest.mark.asyncio
async def test_check_usdt_watch_notifies_on_balance_increase_and_dedupes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALCHEMY_API_KEY", "test-alchemy")
    cog = _make_cog(tmp_path, monkeypatch)
    watch_id, _ = cog._upsert_watch(7, "usdt-bep20", "0x" + "1" * 40)
    assert watch_id is not None
    cog._save_watch_state(watch_id, last_cursor="100", last_balance=str(5 * 10**18), seen_refs=["old:1"])

    sent: list[Any] = []

    async def fake_dm(_user_id: int, embed: object) -> bool:
        sent.append(embed)
        return True

    rpc_mock = AsyncMock(
        side_effect=[
            hex(20 * 10**18),
            {
                "transfers": [
                    {
                        "hash": "0xnew",
                        "uniqueId": "new:1",
                        "blockNum": hex(105),
                        "from": "0x" + "2" * 40,
                        "rawContract": {"value": hex(15 * 10**18), "decimal": "0x12"},
                    },
                    {
                        "hash": "0xold",
                        "uniqueId": "old:1",
                        "blockNum": hex(100),
                        "from": "0x" + "3" * 40,
                        "rawContract": {"value": hex(5 * 10**18), "decimal": "0x12"},
                    },
                ]
            },
        ]
    )
    monkeypatch.setattr(cog, "_rpc_post", rpc_mock)
    monkeypatch.setattr(cog, "_get_price_usd", AsyncMock(return_value=1.0))
    monkeypatch.setattr(cog, "_send_dm_notification", fake_dm)

    await cog._check_usdt_watch(cog._list_all_watches()[0])
    assert len(sent) == 1
    assert "+$15.00 USD" in (sent[0].description or "")
    updated = cog._list_all_watches()[0]
    assert updated["last_cursor"] == "105"
    assert updated["last_balance"] == str(20 * 10**18)
