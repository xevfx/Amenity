from __future__ import annotations

import asyncio
import threading
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from cogs import crypto_notify

if TYPE_CHECKING:
    from pathlib import Path

SOL_TARGET = "Target1111111111111111111111111111111111"
SOL_SENDER = "Sender1111111111111111111111111111111111"
EVM_ADDR = "0x" + "a" * 40


def _make_cog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "cn.db") -> crypto_notify.CryptoNotify:
    monkeypatch.setattr(crypto_notify, "create_http_session", lambda **_kwargs: object())
    cog = crypto_notify.CryptoNotify(Mock(), db_path=tmp_path / name)
    cog._init_db()
    return cog


def _sol_incoming_tx(target: str = SOL_TARGET, sender: str = SOL_SENDER, lamports: int = 200_000_000) -> dict[str, Any]:
    return {
        "blockTime": 1700000000,
        "meta": {
            "err": None,
            "preBalances": [1_000_000_000, 0],
            "postBalances": [1_000_000_000 - lamports, lamports],
        },
        "transaction": {"message": {"accountKeys": [sender, target]}},
    }


def _sol_outgoing_tx(target: str = SOL_TARGET, sender: str = SOL_SENDER) -> dict[str, Any]:
    return {
        "blockTime": 1700000000,
        "meta": {
            "err": None,
            "preBalances": [0, 1_000_000_000],
            "postBalances": [500_000_000, 500_000_000],
        },
        "transaction": {"message": {"accountKeys": [sender, target]}},
    }


@pytest.mark.asyncio
async def test_sol_get_signatures_until_param_and_pruned_cursor_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "sol", SOL_TARGET)
    assert wid is not None

    # 1. Empty last_cursor must NOT pass "until".
    cog._save_watch_state(wid, last_cursor="", seen_refs=[])
    calls: list[dict[str, Any]] = []

    async def rpc_empty_cursor(_url: str, method: str, params: list[Any]) -> object:
        assert method == "getSignaturesForAddress"
        calls.append(dict(params[1]))
        return []

    monkeypatch.setattr(cog, "_rpc_post", rpc_empty_cursor)
    await cog._check_sol_watch(cog._list_all_watches()[0])
    assert len(calls) == 1
    assert "until" not in calls[0]

    # 2. Empty last_cursor failure does NOT trigger a redundant fallback call.
    calls.clear()

    async def rpc_empty_cursor_fail(_url: str, _method: str, params: list[Any]) -> object:
        calls.append(dict(params[1]))
        return None

    monkeypatch.setattr(cog, "_rpc_post", rpc_empty_cursor_fail)
    await cog._check_sol_watch(cog._list_all_watches()[0])
    assert len(calls) == 1

    # 3. Non-empty last_cursor passes "until", and falls back ONCE without "until" on non-429 error.
    cog._save_watch_state(wid, last_cursor="sig_pruned", seen_refs=["sig_pruned"])
    calls.clear()

    async def rpc_fallback(_url: str, method: str, params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            calls.append(dict(params[1]))
            if "until" in params[1]:
                return None  # simulate pruned cursor error
            return [{"signature": "sig_new", "err": None}, {"signature": "sig_pruned", "err": None}]
        return _sol_outgoing_tx()

    monkeypatch.setattr(cog, "_rpc_post", rpc_fallback)
    await cog._check_sol_watch(cog._list_all_watches()[0])
    assert len(calls) == 2
    assert calls[0]["until"] == "sig_pruned"
    assert "until" not in calls[1]
    assert cog._list_all_watches()[0]["last_cursor"] == "sig_new"

    # 4. _RateLimitedError (429) must NOT trigger fallback without "until".
    calls.clear()

    async def rpc_429(_url: str, _method: str, params: list[Any]) -> object:
        calls.append(dict(params[1]))
        raise crypto_notify._RateLimitedError("429")

    monkeypatch.setattr(cog, "_rpc_post", rpc_429)
    with pytest.raises(crypto_notify._RateLimitedError):
        await cog._check_sol_watch(cog._list_all_watches()[0])
    assert len(calls) == 1
    assert "until" in calls[0]


@pytest.mark.asyncio
async def test_sol_get_transaction_uses_json_and_merges_loaded_addresses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # v0 transaction where sender is in loadedAddresses.writable and target is in loadedAddresses.readonly.
    v0_tx = {
        "blockTime": 1700000000,
        "meta": {
            "err": None,
            "preBalances": [100_000, 1_500_000_000, 200_000_000],
            "postBalances": [95_000, 1_000_000_000, 700_000_000],
            "loadedAddresses": {
                "writable": [SOL_SENDER],
                "readonly": [SOL_TARGET],
            },
        },
        "transaction": {"message": {"accountKeys": ["FeePayer11111111111111111111111111111111"]}},
    }
    parsed = crypto_notify._parse_sol_incoming_tx(v0_tx, SOL_TARGET)
    assert parsed is not None
    assert parsed["amount"] == Decimal("0.5")
    assert parsed["balance"] == Decimal("0.7")
    assert parsed["sender"] == SOL_SENDER

    # Also verify dict {"pubkey": ...} shape still works alongside loadedAddresses.
    v0_dict_keys = {
        **v0_tx,
        "transaction": {"message": {"accountKeys": [{"pubkey": "FeePayer11111111111111111111111111111111"}]}},
    }
    parsed_dict = crypto_notify._parse_sol_incoming_tx(v0_dict_keys, SOL_TARGET)
    assert parsed_dict is not None
    assert parsed_dict["amount"] == Decimal("0.5")

    # Verify _check_sol_watch requests encoding="json".
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "sol", SOL_TARGET)
    assert wid is not None
    cog._save_watch_state(wid, last_cursor="sig_old", seen_refs=["sig_old"])

    tx_params: list[dict[str, Any]] = []

    async def rpc(_url: str, method: str, params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            return [{"signature": "sig_v0", "err": None}]
        tx_params.append(dict(params[1]))
        return v0_tx

    monkeypatch.setattr(cog, "_rpc_post", rpc)
    monkeypatch.setattr(cog, "_get_price_usd", AsyncMock(return_value=100.0))
    monkeypatch.setattr(cog, "_send_dm_notification", AsyncMock(return_value=True))

    await cog._check_sol_watch(cog._list_all_watches()[0])
    assert tx_params == [{"encoding": "json", "maxSupportedTransactionVersion": 0}]


@pytest.mark.asyncio
async def test_sol_defers_coingecko_until_incoming_tx_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "sol", SOL_TARGET)
    assert wid is not None
    cog._save_watch_state(wid, last_cursor="sig_old", seen_refs=["sig_old"])

    price_mock = AsyncMock(return_value=150.0)
    dm_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(cog, "_get_price_usd", price_mock)
    monkeypatch.setattr(cog, "_send_dm_notification", dm_mock)

    async def rpc_no_incoming(_url: str, method: str, _params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            return [
                {"signature": "sig_out", "err": None},
                {"signature": "sig_err", "err": {"InstructionError": [0, "Custom"]}},
            ]
        return _sol_outgoing_tx()

    monkeypatch.setattr(cog, "_rpc_post", rpc_no_incoming)
    await cog._check_sol_watch(cog._list_all_watches()[0])
    price_mock.assert_not_awaited()
    dm_mock.assert_not_awaited()

    # Now 2 incoming txs should trigger exactly 1 price fetch.
    async def rpc_two_incoming(_url: str, method: str, _params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            return [
                {"signature": "sig_in2", "err": None},
                {"signature": "sig_in1", "err": None},
            ]
        return _sol_incoming_tx()

    monkeypatch.setattr(cog, "_rpc_post", rpc_two_incoming)
    await cog._check_sol_watch(cog._list_all_watches()[0])
    price_mock.assert_awaited_once()
    assert dm_mock.await_count == 2


@pytest.mark.asyncio
async def test_sol_get_transaction_miss_cap_and_429_exclusion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "sol", SOL_TARGET)
    assert wid is not None
    cog._save_watch_state(wid, last_cursor="sig_old", seen_refs=["sig_old"])

    async def rpc_none(_url: str, method: str, _params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            return [{"signature": "sig_stuck", "err": None}]
        return None

    async def rpc_429_tx(_url: str, method: str, _params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            return [{"signature": "sig_stuck", "err": None}]
        raise crypto_notify._RateLimitedError("429")

    # Misses 1..4 must NOT skip.
    monkeypatch.setattr(cog, "_rpc_post", rpc_none)
    for expected in range(1, 5):
        await cog._check_sol_watch(cog._list_all_watches()[0])
        assert cog._list_all_watches()[0]["last_cursor"] == "sig_old"
        assert cog._sol_tx_misses[(wid, "sig_stuck")] == expected

    # A 429 must NOT increment the miss counter or skip.
    monkeypatch.setattr(cog, "_rpc_post", rpc_429_tx)
    with pytest.raises(crypto_notify._RateLimitedError):
        await cog._check_sol_watch(cog._list_all_watches()[0])
    assert cog._sol_tx_misses[(wid, "sig_stuck")] == 4
    assert cog._list_all_watches()[0]["last_cursor"] == "sig_old"

    # Miss 5 skips/advances past sig_stuck and clears the miss entry.
    monkeypatch.setattr(cog, "_rpc_post", rpc_none)
    await cog._check_sol_watch(cog._list_all_watches()[0])
    assert cog._list_all_watches()[0]["last_cursor"] == "sig_stuck"
    assert (wid, "sig_stuck") not in cog._sol_tx_misses

    # Success clears miss count before cap.
    async def rpc_ok(_url: str, method: str, _params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            return [{"signature": "sig_recover", "err": None}]
        return _sol_outgoing_tx()

    cog._sol_tx_misses[(wid, "sig_recover")] = 3
    monkeypatch.setattr(cog, "_rpc_post", rpc_ok)
    await cog._check_sol_watch(cog._list_all_watches()[0])
    assert (wid, "sig_recover") not in cog._sol_tx_misses

    # Worker-thread _remove_watch must not clear retry state directly.
    cog._sol_tx_misses[(wid, "sig_orphan")] = 2
    cog._seed_backoff[wid] = (4, 2)
    assert cog._remove_watch(1, "sol") is True
    assert (wid, "sig_orphan") in cog._sol_tx_misses
    assert wid in cog._seed_backoff


@pytest.mark.asyncio
async def test_seed_backoff_exponential_and_429_excluded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALCHEMY_API_KEY", "test-alchemy")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "usdt-bep20", EVM_ADDR)
    assert wid is not None

    attempts = 0

    async def rpc_fail(_url: str, _method: str, _params: list[Any]) -> object:
        nonlocal attempts
        attempts += 1
        return None

    # 429 must NOT trigger backoff.
    async def rpc_429(_url: str, _method: str, _params: list[Any]) -> object:
        nonlocal attempts
        attempts += 1
        raise crypto_notify._RateLimitedError("429")

    monkeypatch.setattr(cog, "_rpc_post", rpc_429)
    with pytest.raises(crypto_notify._RateLimitedError):
        await cog._check_usdt_watch(cog._list_all_watches()[0])
    assert wid not in cog._seed_backoff
    assert attempts == 1

    # Non-429 failures back off 1 -> 2 -> 4 -> 8 ticks skipped.
    attempts = 0
    monkeypatch.setattr(cog, "_rpc_post", rpc_fail)
    attempt_ticks: list[int] = []
    for tick in range(1, 21):
        before = attempts
        await cog._check_usdt_watch(cog._list_all_watches()[0])
        if attempts > before:
            attempt_ticks.append(tick)

    # Tick 1 (fail -> skip 1), tick 3 (fail -> skip 2), tick 6 (fail -> skip 4),
    # tick 11 (fail -> skip 8), tick 20 (fail -> skip 8).
    assert attempt_ticks == [1, 3, 6, 11, 20]

    # When seed succeeds on the next due tick, backoff clears.
    cog._seed_backoff[wid] = (4, 0)

    async def rpc_seed_ok(_url: str, method: str, _params: list[Any]) -> object:
        if method == "eth_blockNumber":
            return hex(500)
        if method == "eth_call":
            return "0x0"
        return {"transfers": []}

    monkeypatch.setattr(cog, "_rpc_post", rpc_seed_ok)
    await cog._check_usdt_watch(cog._list_all_watches()[0])
    assert wid not in cog._seed_backoff
    assert cog._list_all_watches()[0]["last_cursor"] == "500"


@pytest.mark.asyncio
async def test_usdt_seed_fetches_block_number_before_eth_call_and_preserves_non_empty_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALCHEMY_API_KEY", "test-alchemy")
    cog = _make_cog(tmp_path, monkeypatch)
    w_empty, _ = cog._upsert_watch(1, "usdt-bep20", EVM_ADDR)
    w_nonempty, _ = cog._upsert_watch(2, "usdt-bep20", "0x" + "b" * 40)
    assert w_empty is not None and w_nonempty is not None

    method_order: list[str] = []

    async def rpc_empty(_url: str, method: str, _params: list[Any]) -> object:
        method_order.append(method)
        if method == "eth_blockNumber":
            return hex(42_000_123)
        if method == "eth_call":
            return "0x0"
        return {"transfers": []}

    monkeypatch.setattr(cog, "_rpc_post", rpc_empty)
    assert await cog._seed_usdt_watch(w_empty, EVM_ADDR) is True
    assert method_order == ["eth_blockNumber", "eth_call", "alchemy_getAssetTransfers"]
    empty_watch = next(w for w in cog._list_all_watches() if w["id"] == w_empty)
    assert empty_watch["last_cursor"] == "42000123"

    # Non-empty history must keep exact max_block (105), NOT max_block + 1.
    async def rpc_nonempty(_url: str, method: str, _params: list[Any]) -> object:
        if method == "eth_blockNumber":
            return hex(42_000_999)
        if method == "eth_call":
            return hex(5 * 10**18)
        return {
            "transfers": [
                {
                    "hash": "0xabc",
                    "uniqueId": "0xabc:1",
                    "blockNum": hex(105),
                    "from": "0x" + "c" * 40,
                    "rawContract": {"value": hex(5 * 10**18), "decimal": "0x12"},
                }
            ]
        }

    monkeypatch.setattr(cog, "_rpc_post", rpc_nonempty)
    assert await cog._seed_usdt_watch(w_nonempty, "0x" + "b" * 40) is True
    nonempty_watch = next(w for w in cog._list_all_watches() if w["id"] == w_nonempty)
    assert nonempty_watch["last_cursor"] == "105"


@pytest.mark.asyncio
async def test_usdt_balance_decrease_still_checks_transfers_and_queries_tether_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALCHEMY_API_KEY", "test-alchemy")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "usdt-bep20", EVM_ADDR)
    assert wid is not None
    # Balance went from 100 -> 90 (e.g. +50 deposit and -60 withdrawal).
    cog._save_watch_state(wid, last_cursor="100", last_balance=str(100 * 10**18), seen_refs=[])

    methods: list[str] = []

    async def rpc(_url: str, method: str, _params: list[Any]) -> object:
        methods.append(method)
        if method == "eth_call":
            return hex(90 * 10**18)
        return {
            "transfers": [
                {
                    "hash": "0xdep",
                    "uniqueId": "dep:1",
                    "blockNum": hex(105),
                    "from": "0x" + "d" * 40,
                    "rawContract": {"value": hex(50 * 10**18), "decimal": "0x12"},
                }
            ]
        }

    price_mock = AsyncMock(return_value=0.998)
    sent: list[Any] = []

    async def fake_dm(_uid: int, embed: object) -> bool:
        sent.append(embed)
        return True

    monkeypatch.setattr(cog, "_rpc_post", rpc)
    monkeypatch.setattr(cog, "_get_price_usd", price_mock)
    monkeypatch.setattr(cog, "_send_dm_notification", fake_dm)

    await cog._check_usdt_watch(cog._list_all_watches()[0])
    assert methods == ["eth_call", "alchemy_getAssetTransfers"]
    price_mock.assert_awaited_once_with("tether", crypto_notify._USDT_PRICE_CACHE_KEY)
    assert len(sent) == 1
    assert "+$49.90 USD" in (sent[0].description or "")


@pytest.mark.asyncio
async def test_per_tick_read_dedup_keeps_watch_state_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    monkeypatch.setenv("ALCHEMY_API_KEY", "test-alchemy")
    cog = _make_cog(tmp_path, monkeypatch)

    s1, _ = cog._upsert_watch(1, "sol", SOL_TARGET)
    s2, _ = cog._upsert_watch(2, "sol", SOL_TARGET)
    u1, _ = cog._upsert_watch(1, "usdt-bep20", EVM_ADDR)
    u2, _ = cog._upsert_watch(2, "usdt-bep20", EVM_ADDR)
    assert s1 is not None and s2 is not None and u1 is not None and u2 is not None

    cog._save_watch_state(s1, last_cursor="sig_old", seen_refs=["sig_old"])
    cog._save_watch_state(s2, last_cursor="sig_old", seen_refs=["sig_old"])
    cog._save_watch_state(u1, last_cursor="100", last_balance="0", seen_refs=[])
    cog._save_watch_state(u2, last_cursor="100", last_balance="0", seen_refs=[])

    rpc_counts: dict[str, int] = {}

    async def rpc(_url: str, method: str, _params: list[Any]) -> object:
        rpc_counts[method] = rpc_counts.get(method, 0) + 1
        await asyncio.sleep(0.01)  # force concurrent overlap for in-flight dedup
        if method == "getSignaturesForAddress":
            return [{"signature": "sig_new", "err": None}]
        if method == "getTransaction":
            return _sol_incoming_tx()
        if method == "eth_call":
            return hex(5 * 10**18)
        return {
            "transfers": [
                {
                    "hash": "0x1",
                    "uniqueId": "0x1:1",
                    "blockNum": hex(105),
                    "from": "0x" + "b" * 40,
                    "rawContract": {"value": hex(5 * 10**18), "decimal": "0x12"},
                }
            ]
        }

    # User 1's DM fails; user 2's DM succeeds. State must stay completely independent.
    async def dm(user_id: int, _embed: object) -> bool:
        return user_id == 2

    monkeypatch.setattr(cog, "_rpc_post", rpc)
    monkeypatch.setattr(cog, "_get_price_usd", AsyncMock(return_value=1.0))
    monkeypatch.setattr(cog, "_send_dm_notification", dm)
    monkeypatch.setattr(cog, "_is_user_entitled", AsyncMock(return_value=True))

    await cog.poll_watches.coro(cog)

    assert rpc_counts == {
        "getSignaturesForAddress": 1,
        "getTransaction": 1,
        "eth_call": 1,
        "alchemy_getAssetTransfers": 1,
    }
    by_id = {w["id"]: w for w in cog._list_all_watches()}
    assert by_id[s1]["last_cursor"] == "sig_old"
    assert by_id[s2]["last_cursor"] == "sig_new"
    assert by_id[u1]["last_cursor"] == "100"
    assert by_id[u1]["last_balance"] == "0"
    assert by_id[u2]["last_cursor"] == "105"
    assert by_id[u2]["last_balance"] == str(5 * 10**18)


@pytest.mark.asyncio
async def test_poll_watches_bounds_per_network_concurrency_and_rechecks_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    monkeypatch.setenv("ALCHEMY_API_KEY", "test-alchemy")
    cog = _make_cog(tmp_path, monkeypatch)

    for uid in range(1, 8):
        cog._upsert_watch(uid, "sol", f"Wallet{uid:02d}" + "1" * 28)
        cog._upsert_watch(uid, "usdt-bep20", f"0x{uid:040x}")
    for w in cog._list_all_watches():
        cog._save_watch_state(w["id"], last_cursor="100", last_balance="0", seen_refs=[])

    active = {"sol": 0, "usdt-bep20": 0}
    max_active = {"sol": 0, "usdt-bep20": 0}
    rate_limit_calls = {"sol": 0, "usdt-bep20": 0}

    async def fake_check_sol(watch: dict[str, Any], read_cache: dict[Any, Any] | None = None) -> None:
        assert read_cache is not None
        active["sol"] += 1
        max_active["sol"] = max(max_active["sol"], active["sol"])
        try:
            await asyncio.sleep(0.02)
        finally:
            active["sol"] -= 1

    async def fake_check_usdt(watch: dict[str, Any], read_cache: dict[Any, Any] | None = None) -> None:
        assert read_cache is not None
        active["usdt-bep20"] += 1
        max_active["usdt-bep20"] = max(max_active["usdt-bep20"], active["usdt-bep20"])
        try:
            await asyncio.sleep(0.02)
        finally:
            active["usdt-bep20"] -= 1

    monkeypatch.setattr(cog, "_check_sol_watch", fake_check_sol)
    monkeypatch.setattr(cog, "_check_usdt_watch", fake_check_usdt)
    monkeypatch.setattr(cog, "_is_user_entitled", AsyncMock(return_value=True))

    await cog.poll_watches.coro(cog)
    assert max_active["sol"] == 3
    assert max_active["usdt-bep20"] == 3

    # When SOL hits 429, queued SOL watches waiting on the semaphore must bail out,
    # while USDT watches continue polling all 7 wallets.
    async def sol_429(_watch: dict[str, Any], read_cache: dict[Any, Any] | None = None) -> None:
        rate_limit_calls["sol"] += 1
        await asyncio.sleep(0.02)
        raise crypto_notify._RateLimitedError("429")

    async def usdt_ok(_watch: dict[str, Any], read_cache: dict[Any, Any] | None = None) -> None:
        rate_limit_calls["usdt-bep20"] += 1
        await asyncio.sleep(0.01)

    monkeypatch.setattr(cog, "_check_sol_watch", sol_429)
    monkeypatch.setattr(cog, "_check_usdt_watch", usdt_ok)

    await cog.poll_watches.coro(cog)
    assert rate_limit_calls["sol"] <= 3
    assert rate_limit_calls["usdt-bep20"] == 7


@pytest.mark.asyncio
async def test_retry_state_cleared_only_on_event_loop_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    loop_thread = threading.get_ident()
    cleared_calls: list[tuple[int, int]] = []
    real_clear = cog._clear_watch_retry_state

    def tracking_clear(watch_id: int) -> None:
        cleared_calls.append((watch_id, threading.get_ident()))
        real_clear(watch_id)

    monkeypatch.setattr(cog, "_clear_watch_retry_state", tracking_clear)
    monkeypatch.setattr(cog, "_seed_sol_watch", AsyncMock(return_value=True))

    wid, status = await asyncio.to_thread(cog._upsert_watch, 1, "sol", SOL_TARGET)
    assert status == "ok" and wid is not None
    other_wid, _ = await asyncio.to_thread(cog._upsert_watch, 2, "sol", SOL_SENDER)
    assert other_wid is not None

    # Direct worker-thread _upsert_watch (address change) must NOT call _clear_watch_retry_state.
    cog._sol_tx_misses[(wid, "sig_old")] = 2
    cog._seed_backoff[wid] = (4, 2)
    cog._sol_tx_misses[(other_wid, "sig_other")] = 1
    cog._seed_backoff[other_wid] = (2, 1)
    updated_wid, updated_status = await asyncio.to_thread(cog._upsert_watch, 1, "sol", SOL_SENDER)
    assert updated_wid == wid and updated_status == "ok"
    assert cleared_calls == []
    assert (wid, "sig_old") in cog._sol_tx_misses
    assert wid in cog._seed_backoff

    # Direct worker-thread _remove_watch must NOT call _clear_watch_retry_state.
    removed = await asyncio.to_thread(cog._remove_watch, 2, "sol")
    assert removed is True
    assert cleared_calls == []
    assert (other_wid, "sig_other") in cog._sol_tx_misses
    assert other_wid in cog._seed_backoff

    # Re-add user 2 for /notify remove test below.
    rem_wid, _ = await asyncio.to_thread(cog._upsert_watch, 2, "sol", SOL_SENDER)
    assert rem_wid is not None
    cog._sol_tx_misses[(rem_wid, "sig_rem")] = 3
    cog._seed_backoff[rem_wid] = (8, 4)

    def make_ctx(user_id: int) -> Mock:
        ctx = Mock()
        ctx.author = Mock(id=user_id)
        ctx.defer = AsyncMock()
        ctx.reply = AsyncMock()
        return ctx

    # /notify add with unchanged address must NOT clear retry state.
    await cog.notify_add.callback(cog, make_ctx(1), "sol", address=SOL_SENDER)
    assert cleared_calls == []
    assert (wid, "sig_old") in cog._sol_tx_misses
    assert wid in cog._seed_backoff

    # /notify add with changed address clears retry state on the event loop thread.
    await cog.notify_add.callback(cog, make_ctx(1), "sol", address=SOL_TARGET)
    assert cleared_calls == [(wid, loop_thread)]
    assert (wid, "sig_old") not in cog._sol_tx_misses
    assert wid not in cog._seed_backoff

    # /notify remove clears retry state on the event loop thread.
    await cog.notify_remove.callback(cog, make_ctx(2), "sol")
    assert cleared_calls == [(wid, loop_thread), (rem_wid, loop_thread)]
    assert (rem_wid, "sig_rem") not in cog._sol_tx_misses
    assert rem_wid not in cog._seed_backoff


@pytest.mark.asyncio
async def test_read_cached_owner_cancellation_lets_waiters_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cog = _make_cog(tmp_path, monkeypatch)
    read_cache: dict[Any, Any] = {}
    key = ("sol", "getTransaction", "sig_cancel")

    owner_started = asyncio.Event()
    owner_release = asyncio.Event()
    calls = 0

    async def owner_loader() -> str:
        nonlocal calls
        calls += 1
        owner_started.set()
        await owner_release.wait()
        return "stale"

    async def retry_loader() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return "recovered"

    owner = asyncio.create_task(cog._read_cached(read_cache, key, owner_loader))
    await owner_started.wait()

    waiter_1 = asyncio.create_task(cog._read_cached(read_cache, key, retry_loader))
    waiter_2 = asyncio.create_task(cog._read_cached(read_cache, key, retry_loader))
    await asyncio.sleep(0)

    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner

    results = await asyncio.gather(waiter_1, waiter_2)
    assert results == ["recovered", "recovered"]
    assert calls == 2
    assert read_cache[key] == "recovered"

    # Non-cancellation errors still propagate to waiters and clear the cache key.
    err_key = ("sol", "getTransaction", "sig_err")
    err_started = asyncio.Event()
    err_release = asyncio.Event()

    async def failing_loader() -> str:
        err_started.set()
        await err_release.wait()
        raise crypto_notify._RateLimitedError("429")

    err_owner = asyncio.create_task(cog._read_cached(read_cache, err_key, failing_loader))
    await err_started.wait()
    err_waiter = asyncio.create_task(cog._read_cached(read_cache, err_key, retry_loader))
    await asyncio.sleep(0)
    err_release.set()

    with pytest.raises(crypto_notify._RateLimitedError):
        await err_owner
    with pytest.raises(crypto_notify._RateLimitedError):
        await err_waiter
    assert err_key not in read_cache


@pytest.mark.asyncio
async def test_sol_check_prunes_stale_tx_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "sol", SOL_TARGET)
    other_wid, _ = cog._upsert_watch(2, "sol", SOL_SENDER)
    assert wid is not None and other_wid is not None
    cog._save_watch_state(wid, last_cursor="sig_cursor", seen_refs=["sig_cursor"])

    cog._sol_tx_misses[(wid, "sig_stale")] = 3
    cog._sol_tx_misses[(wid, "sig_active")] = 2
    cog._sol_tx_misses[(other_wid, "sig_other")] = 1

    async def rpc_partial(_url: str, method: str, _params: list[Any]) -> object:
        if method == "getSignaturesForAddress":
            return [{"signature": "sig_active", "err": None}]
        raise crypto_notify._RateLimitedError("429")

    monkeypatch.setattr(cog, "_rpc_post", rpc_partial)
    with pytest.raises(crypto_notify._RateLimitedError):
        await cog._check_sol_watch(cog._list_all_watches()[0])

    assert (wid, "sig_stale") not in cog._sol_tx_misses
    assert cog._sol_tx_misses[(wid, "sig_active")] == 2
    assert cog._sol_tx_misses[(other_wid, "sig_other")] == 1

    # When new_entries is empty (only cursor returned), remaining stale entries for watch_id are pruned.
    async def rpc_only_cursor(_url: str, _method: str, _params: list[Any]) -> object:
        return [{"signature": "sig_cursor", "err": None}]

    monkeypatch.setattr(cog, "_rpc_post", rpc_only_cursor)
    await cog._check_sol_watch(cog._list_all_watches()[0])

    assert (wid, "sig_active") not in cog._sol_tx_misses
    assert cog._sol_tx_misses[(other_wid, "sig_other")] == 1


@pytest.mark.asyncio
async def test_sol_check_prunes_stale_tx_misses_on_empty_and_cursor_only_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HELIUS_API_KEY", "test-helius")
    cog = _make_cog(tmp_path, monkeypatch)
    wid, _ = cog._upsert_watch(1, "sol", SOL_TARGET)
    other_wid, _ = cog._upsert_watch(2, "sol", SOL_SENDER)
    assert wid is not None and other_wid is not None
    cog._save_watch_state(wid, last_cursor="sig_cursor", seen_refs=["sig_cursor"])

    # Empty list result clears all miss entries for watch_id without touching other watches.
    cog._sol_tx_misses[(wid, "sig_empty_1")] = 2
    cog._sol_tx_misses[(wid, "sig_empty_2")] = 4
    cog._sol_tx_misses[(other_wid, "sig_other")] = 1

    async def rpc_empty(_url: str, _method: str, _params: list[Any]) -> object:
        return []

    monkeypatch.setattr(cog, "_rpc_post", rpc_empty)
    await cog._check_sol_watch(cog._list_all_watches()[0])

    assert (wid, "sig_empty_1") not in cog._sol_tx_misses
    assert (wid, "sig_empty_2") not in cog._sol_tx_misses
    assert cog._sol_tx_misses[(other_wid, "sig_other")] == 1

    # Cursor-only result clears all miss entries for watch_id before the early return,
    # without loading seen_refs or touching other watches.
    cog._sol_tx_misses[(wid, "sig_cursor_stale")] = 3
    get_seen_mock = Mock(wraps=cog._get_seen_refs)
    monkeypatch.setattr(cog, "_get_seen_refs", get_seen_mock)

    async def rpc_cursor_only(_url: str, _method: str, _params: list[Any]) -> object:
        return [{"signature": "sig_cursor", "err": None}]

    monkeypatch.setattr(cog, "_rpc_post", rpc_cursor_only)
    await cog._check_sol_watch(cog._list_all_watches()[0])

    get_seen_mock.assert_not_called()
    assert (wid, "sig_cursor_stale") not in cog._sol_tx_misses
    assert cog._sol_tx_misses[(other_wid, "sig_other")] == 1
