from __future__ import annotations

import asyncio
import math
import time
from types import SimpleNamespace

import pytest

import cogs.crypto as crypto_module
from core.cache import cache


class FakeResponse:
    def __init__(self, status: int, payload: object, delay: float = 0.0) -> None:
        self.status = status
        self.payload = payload
        self.delay = delay

    async def json(self) -> object:
        return self.payload


class FakeCM:
    def __init__(self, response: FakeResponse | BaseException) -> None:
        self.response = response

    async def __aenter__(self) -> FakeResponse:
        if isinstance(self.response, BaseException):
            raise self.response
        if self.response.delay:
            await asyncio.sleep(self.response.delay)
        return self.response

    async def __aexit__(self, *_args: object) -> None:
        return None


class MockSession:
    def __init__(self, handler: object) -> None:
        self.handler = handler
        self.get_calls: list[str] = []
        self.post_calls: list[tuple[str, dict | None]] = []

    def get(self, url: str, **_kwargs: object) -> FakeCM:
        self.get_calls.append(url)
        return FakeCM(self.handler("GET", url, None))  # type: ignore[operator]

    def post(self, url: str, **kwargs: object) -> FakeCM:
        payload = kwargs.get("json")
        self.post_calls.append((url, payload if isinstance(payload, dict) else None))
        return FakeCM(self.handler("POST", url, payload))  # type: ignore[operator]


class FakeCtx:
    def __init__(self) -> None:
        self.interaction = None
        self.sent: list[tuple[str | None, object]] = []

    async def defer(self) -> None:
        return None

    async def send(self, content: str | None = None, *, embed: object = None, **_kwargs: object) -> None:
        self.sent.append((content, embed))


def _make_cog(handler: object) -> crypto_module.Crypto:
    cog = crypto_module.Crypto.__new__(crypto_module.Crypto)
    cog.bot = SimpleNamespace()  # type: ignore[assignment]
    cog.aiohttp = MockSession(handler)  # type: ignore[assignment]
    cog._coin_lookup_source = None
    cog._coin_lookups = None
    return cog


def _clear_cache() -> None:
    cache.clear()


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("0x" + "a1b2c3d4" * 5, True),
        ("0X" + "A1B2C3D4" * 5, True),
        ("a1b2c3d4" * 5, True),
        ("0x" + "a" * 39, False),
        ("0x" + "a" * 41, False),
        ("0x" + "g" * 40, False),
        ("not-an-address", False),
    ],
)
def test_evm_address_validation(address: str, expected: bool) -> None:
    result = crypto_module._normalize_evm_address(address)
    assert (result is not None) is expected
    if expected:
        assert result is not None
        assert result.startswith("0x")
        assert len(result) == 42
        assert result == result.lower()


@pytest.mark.parametrize(
    ("tx_hash", "expected"),
    [
        ("0x" + "ab" * 32, True),
        ("0X" + "AB" * 32, True),
        ("ab" * 32, True),
        ("0x" + "a" * 63, False),
        ("0x" + "a" * 65, False),
        ("z" * 64, False),
    ],
)
def test_evm_hash_validation(tx_hash: str, expected: bool) -> None:
    result = crypto_module._normalize_evm_hash_hex(tx_hash)
    assert (result is not None) is expected
    if expected:
        assert result is not None
        assert len(result) == 64
        assert not result.startswith("0x")


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        # Legacy L / P2SH M / P2SH 3 (Base58, 26-35 chars)
        ("L" + "a" * 25, True),
        ("L" + "a" * 34, True),
        ("M" + "b" * 33, True),
        ("3" + "c" * 33, True),
        ("L" + "a" * 24, False),  # 25 chars too short
        ("L" + "a" * 35, False),  # 36 chars too long
        ("L" + "0" * 33, False),  # 0 invalid in Base58
        ("L" + "O" * 33, False),  # O invalid in Base58
        ("L" + "I" * 33, False),  # I invalid in Base58
        ("L" + "l" * 33, False),  # l invalid in Base58
        # Bech32 / Bech32m (valid bech32 charset includes 0 and l, excludes b, i, o, 1)
        ("ltc1q" + "023456789acdefghjklmnpqrstuvwxyz" + "023456", True),
        ("LTC1Q" + "023456789ACDEFGHJKLMNPQRSTUVWXYZ" + "023456", True),
        ("ltc1p" + "q" * 58, True),
        ("ltc1q" + "b" * 38, False),  # b invalid in bech32
        ("ltc1q" + "i" * 38, False),  # i invalid in bech32
        ("ltc1q" + "o" * 38, False),  # o invalid in bech32
        ("ltc1q" + "1" * 38, False),  # 1 invalid in bech32
        ("ltc1q" + "q" * 5, False),  # too short
        ("bc1q" + "q" * 38, False),  # wrong HRP
    ],
)
def test_ltc_address_validation(address: str, expected: bool) -> None:
    assert crypto_module._is_valid_ltc_address(address) is expected


@pytest.mark.parametrize(
    ("sig", "expected"),
    [
        ("1" * 64, True),
        ("2" * 87, True),
        ("3" * 88, True),
        ("4" * 90, True),
        ("1" * 63, False),
        ("1" * 91, False),
        ("0" * 88, False),  # 0 invalid in Base58
    ],
)
def test_sol_signature_validation(sig: str, expected: bool) -> None:
    assert crypto_module._is_valid_sol_signature(sig) is expected


@pytest.mark.asyncio
async def test_invalid_inputs_make_zero_rpc_calls() -> None:
    _clear_cache()
    cog = _make_cog(lambda _m, _u, _p: FakeResponse(500, {}))
    ctx = FakeCtx()

    await cog.ltc_balance.callback(cog, ctx, "bad-ltc")
    await cog.eth_balance.callback(cog, ctx, "bad-eth")
    await cog.sol_balance.callback(cog, ctx, "0OIl_bad_sol")
    await cog.usdt_bep20_balance.callback(cog, ctx, "bad-bsc")
    await cog.ltc_txid.callback(cog, ctx, "bad-tx")
    await cog.btc_txid.callback(cog, ctx, "bad-tx")
    await cog.sol_txid.callback(cog, ctx, "bad-sig")
    await cog.eth_txid.callback(cog, ctx, "bad-tx")
    await cog.usdt_bep20_txid.callback(cog, ctx, "bad-tx")

    assert cog.aiohttp.get_calls == []  # type: ignore[attr-defined]
    assert cog.aiohttp.post_calls == []  # type: ignore[attr-defined]
    assert len(ctx.sent) == 9


@pytest.mark.asyncio
async def test_eth_txid_without_0x_fixes_blockcypher_link() -> None:
    _clear_cache()
    raw_hex = "a1b2c3d4" * 8

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coingecko.com" in url:
            return FakeResponse(200, {"ethereum": {"usd": 3000.0}})
        return FakeResponse(
            200,
            {
                "fees": 21000000000000,
                "confirmations": 12,
                "block_height": 100,
                "inputs": [{"addresses": ["0x" + "1" * 40], "output_value": 10**18}],
                "outputs": [{"addresses": ["0x" + "2" * 40], "value": 10**18 - 21000000000000}],
            },
        )

    cog = _make_cog(handler)
    ctx = FakeCtx()
    await cog.eth_txid.callback(cog, ctx, raw_hex)
    embed = ctx.sent[-1][1]
    assert f"https://live.blockcypher.com/eth/tx/{raw_hex}" in embed.description  # type: ignore[attr-defined]

    # Repeat WITH 0x prefix hits same lowercase hex cache key
    calls_before = len(cog.aiohttp.get_calls)  # type: ignore[attr-defined]
    await cog.eth_txid.callback(cog, ctx, "0x" + raw_hex.upper())
    assert len(cog.aiohttp.get_calls) == calls_before  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_ltc_balance_parallelizes_rpc_and_price() -> None:
    _clear_cache()

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coingecko.com" in url:
            return FakeResponse(200, {"litecoin": {"usd": 80.0}}, delay=0.05)
        return FakeResponse(
            200,
            {"balance": 100_000_000, "unconfirmed_balance": 0, "total_received": 100_000_000, "n_tx": 1},
            delay=0.05,
        )

    cog = _make_cog(handler)
    ctx = FakeCtx()
    t0 = time.perf_counter()
    await cog.ltc_balance.callback(cog, ctx, "LbTjMGNZSgBLB8a1J3Z4K5m6N7p8Q9rStU")
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert elapsed_ms < 90.0
    embed = ctx.sent[-1][1]
    assert "($80.00 USD)" in embed.fields[0].value  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_price_exception_does_not_abort_balance_or_txid() -> None:
    _clear_cache()

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coingecko.com" in url or "binance.com" in url:
            raise RuntimeError("price upstream exploded")
        if "/txs/" in url:
            return FakeResponse(
                200,
                {
                    "fees": 1000,
                    "confirmations": 5,
                    "block_height": 10,
                    "size": 200,
                    "inputs": [{"addresses": ["La" + "1" * 32], "output_value": 100_000}],
                    "outputs": [{"addresses": ["Lb" + "2" * 32], "value": 99_000}],
                },
            )
        return FakeResponse(
            200,
            {"balance": 100_000_000, "unconfirmed_balance": 0, "total_received": 100_000_000, "n_tx": 2},
        )

    cog = _make_cog(handler)
    ctx = FakeCtx()
    await cog.ltc_balance.callback(cog, ctx, "LbTjMGNZSgBLB8a1J3Z4K5m6N7p8Q9rStU")
    await cog.ltc_txid.callback(cog, ctx, "c" * 64)

    assert len(ctx.sent) == 2
    assert ctx.sent[0][1].fields[0].value == "1.00000000 LTC"  # type: ignore[attr-defined]
    assert "0.00099000 LTC" in ctx.sent[1][1].fields[0].value  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_balance_and_tx_caching_and_no_0conf_or_error_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_cache()
    monkeypatch.setattr(crypto_module, "_BLOCKCYPHER_TOKEN", "secret-token-value")
    tx_calls = 0
    bal_calls = 0

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        nonlocal tx_calls, bal_calls
        if "coingecko.com" in url:
            return FakeResponse(200, {"litecoin": {"usd": 80.0}})
        if "/addrs/" in url:
            bal_calls += 1
            if bal_calls == 1:
                return FakeResponse(429, {})
            return FakeResponse(
                200,
                {"balance": 50_000_000, "unconfirmed_balance": 0, "total_received": 50_000_000, "n_tx": 1},
            )
        tx_calls += 1
        confirmations = 0 if tx_calls == 1 else 3
        return FakeResponse(
            200,
            {
                "fees": 1000,
                "confirmations": confirmations,
                "block_height": 10,
                "size": 200,
                "inputs": [],
                "outputs": [],
            },
        )

    cog = _make_cog(handler)
    ctx = FakeCtx()
    addr = "LbTjMGNZSgBLB8a1J3Z4K5m6N7p8Q9rStU"
    tx = "d" * 64

    # Balance: 429 not cached -> 200 cached -> 3rd call hits cache
    await cog.ltc_balance.callback(cog, ctx, addr)
    await cog.ltc_balance.callback(cog, ctx, addr)
    await cog.ltc_balance.callback(cog, ctx, addr)
    assert bal_calls == 2

    # Tx: 0-conf not cached -> 3-conf cached -> 3rd call hits cache
    await cog.ltc_txid.callback(cog, ctx, tx)
    await cog.ltc_txid.callback(cog, ctx, tx)
    await cog.ltc_txid.callback(cog, ctx, tx)
    assert tx_calls == 2

    # Token must never appear in cache keys
    snapshot = cache.prune()
    assert all("secret-token-value" not in key for key in snapshot)


@pytest.mark.asyncio
async def test_base58_cache_keys_are_case_sensitive() -> None:
    _clear_cache()

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coingecko.com" in url:
            return FakeResponse(200, {"solana": {"usd": 150.0}})
        return FakeResponse(200, {"result": {"value": 1_000_000_000}})

    cog = _make_cog(handler)
    ctx = FakeCtx()
    sol_upper = "A" + "b" * 32 + "C"
    sol_lower = "a" + "b" * 32 + "c"

    await cog.sol_balance.callback(cog, ctx, sol_upper)
    await cog.sol_balance.callback(cog, ctx, sol_lower)

    assert len(cog.aiohttp.post_calls) == 2  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_frankfurter_fixed_ref_amount_caching_and_guards() -> None:
    _clear_cache()

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        assert "amount=10000" in url
        return FakeResponse(200, {"rates": {"IDR": 158_432_100.0}})

    cog = _make_cog(handler)
    ctx = FakeCtx()

    # Invalid amounts never hit HTTP
    for bad in (0, -5, math.nan, math.inf, -math.inf):
        await cog.crypto_convert.callback(cog, ctx, bad, "usd", "idr")
    assert cog.aiohttp.get_calls == []  # type: ignore[attr-defined]

    # 5 different amounts share 1 cached unit rate
    for amt in (1, 10, 50, 100, 500):
        await cog.crypto_convert.callback(cog, ctx, amt, "usd", "idr")
    assert len(cog.aiohttp.get_calls) == 1  # type: ignore[attr-defined]
    assert "15,843.21 IDR" in ctx.sent[5][1].description  # type: ignore[attr-defined]
    assert "7,921,605.00 IDR" in ctx.sent[-1][1].description  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_coingecko_pair_sorted_dedup_and_canonical_cache() -> None:
    _clear_cache()

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coins/list" in url:
            return FakeResponse(
                200,
                [
                    {"id": "bitcoin", "symbol": "btc", "name": "Bitcoin"},
                    {"id": "ethereum", "symbol": "eth", "name": "Ethereum"},
                ],
            )
        return FakeResponse(200, {"bitcoin": {"usd": 60_000.0}, "ethereum": {"usd": 3_000.0}})

    cog = _make_cog(handler)
    ctx = FakeCtx()

    await cog.crypto_convert.callback(cog, ctx, 1.0, "btc", "eth")
    await cog.crypto_convert.callback(cog, ctx, 1.0, "eth", "btc")
    await cog.crypto_convert.callback(cog, ctx, 1.0, "btc", "usd")

    price_urls = [u for u in cog.aiohttp.get_calls if "simple/price" in u]  # type: ignore[attr-defined]
    assert price_urls == ["https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,ethereum&vs_currencies=usd"]
    assert cache.get("btc:usd_price") == 60_000.0
    assert cache.get("eth:usd_price") == 3_000.0


@pytest.mark.asyncio
async def test_coingecko_partial_response_never_caches_none() -> None:
    _clear_cache()
    calls = 0

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        nonlocal calls
        if "coins/list" in url:
            return FakeResponse(
                200,
                [
                    {"id": "bitcoin", "symbol": "btc", "name": "Bitcoin"},
                    {"id": "ethereum", "symbol": "eth", "name": "Ethereum"},
                ],
            )
        calls += 1
        if calls == 1:
            return FakeResponse(200, {"bitcoin": {"usd": 60_000.0}})
        return FakeResponse(200, {"ethereum": {"usd": 3_000.0}})

    cog = _make_cog(handler)
    ctx = FakeCtx()

    await cog.crypto_convert.callback(cog, ctx, 1.0, "btc", "eth")
    assert cache.get("btc:usd_price") == 60_000.0
    assert not cache.has("eth:usd_price")
    assert not cog._is_unknown_coin("ethereum")

    # Second call only needs ethereum (bitcoin came from cache)
    await cog.crypto_convert.callback(cog, ctx, 1.0, "btc", "eth")
    price_urls = [u for u in cog.aiohttp.get_calls if "simple/price" in u]  # type: ignore[attr-defined]
    assert price_urls == [
        "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,ethereum&vs_currencies=usd",
        "https://api.coingecko.com/api/v3/simple/price?ids=ethereum&vs_currencies=usd",
    ]


@pytest.mark.asyncio
async def test_coingecko_unknown_coin_negative_cache_and_guards() -> None:
    _clear_cache()

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coins/list" in url:
            return FakeResponse(200, [{"id": "bitcoin", "symbol": "btc", "name": "Bitcoin"}])
        return FakeResponse(200, {})

    cog = _make_cog(handler)
    ctx = FakeCtx()
    for _ in range(3):
        await cog.crypto_price.callback(cog, ctx, coin="definitelynotacoin")

    price_calls = [u for u in cog.aiohttp.get_calls if "simple/price" in u]  # type: ignore[attr-defined]
    assert len(price_calls) == 1

    # 429 / 503 must NEVER negative-cache
    _clear_cache()
    statuses = iter([429, 503, 200])

    def error_handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coins/list" in url:
            return FakeResponse(200, [{"id": "bitcoin", "symbol": "btc", "name": "Bitcoin"}])
        status = next(statuses)
        return FakeResponse(status, {})

    cog2 = _make_cog(error_handler)
    await cog2.crypto_price.callback(cog2, ctx, coin="transientcoin")
    assert not cog2._is_unknown_coin("transientcoin")
    await cog2.crypto_price.callback(cog2, ctx, coin="transientcoin")
    assert not cog2._is_unknown_coin("transientcoin")
    await cog2.crypto_price.callback(cog2, ctx, coin="transientcoin")
    assert cog2._is_unknown_coin("transientcoin")

    # Empty coin list keeps `or query` fallback and does NOT negative-cache
    _clear_cache()
    cog3 = _make_cog(lambda _m, _u, _p: FakeResponse(200, [] if "coins/list" in _u else {}))
    assert await cog3._get_coin_id("freshcoin") == "freshcoin"
    assert await cog3._get_price_details("freshcoin") is None
    assert not cog3._is_unknown_coin("freshcoin")


@pytest.mark.asyncio
async def test_usdt_bep20_txid_conditional_tx_lookup() -> None:
    tx_hash = "0x" + "e" * 64
    from_topic = "0x" + "0" * 24 + "1" * 40
    to_topic = "0x" + "0" * 24 + "2" * 40

    def make_handler(include_effective_gas_price: bool) -> object:
        def handler(_m: str, url: str, payload: dict | None) -> FakeResponse:
            if "coingecko.com" in url:
                return FakeResponse(200, {"tether": {"usd": 1.0}})
            assert payload is not None
            method = payload["method"]
            if method == "eth_getTransactionReceipt":
                receipt: dict[str, object] = {
                    "blockNumber": "0x10",
                    "gasUsed": "0x5208",
                    "logs": [
                        {
                            "address": crypto_module._BSC_USDT_CONTRACT,
                            "topics": [crypto_module._ERC20_TRANSFER_TOPIC, from_topic, to_topic],
                            "data": "0xde0b6b3a7640000",
                        }
                    ],
                }
                if include_effective_gas_price:
                    receipt["effectiveGasPrice"] = "0x3b9aca00"
                return FakeResponse(200, {"result": receipt})
            if method == "eth_getTransactionByHash":
                return FakeResponse(200, {"result": {"gasPrice": "0x77359400", "blockNumber": "0x10"}})
            if method == "eth_blockNumber":
                return FakeResponse(200, {"result": "0x20"})
            if method == "eth_getBlockByNumber":
                return FakeResponse(200, {"result": {"timestamp": "0x60000000"}})
            return FakeResponse(200, {"result": None})

        return handler

    # With effectiveGasPrice -> skips eth_getTransactionByHash (3 RPC calls)
    _clear_cache()
    cog1 = _make_cog(make_handler(include_effective_gas_price=True))
    ctx1 = FakeCtx()
    await cog1.usdt_bep20_txid.callback(cog1, ctx1, tx_hash)
    methods1 = [p["method"] for _u, p in cog1.aiohttp.post_calls if p]  # type: ignore[attr-defined]
    assert "eth_getTransactionByHash" not in methods1
    assert len(methods1) == 3

    # Without effectiveGasPrice -> fetches eth_getTransactionByHash (4 RPC calls)
    _clear_cache()
    cog2 = _make_cog(make_handler(include_effective_gas_price=False))
    ctx2 = FakeCtx()
    await cog2.usdt_bep20_txid.callback(cog2, ctx2, tx_hash)
    methods2 = [p["method"] for _u, p in cog2.aiohttp.post_calls if p]  # type: ignore[attr-defined]
    assert "eth_getTransactionByHash" in methods2
    assert len(methods2) == 4
    gas_field = next(f.value for f in ctx2.sent[-1][1].fields if f.name == "Gas Fee")  # type: ignore[attr-defined]
    assert gas_field == "0.00004200 BNB"


def test_format_address_list_truncates_within_discord_limit() -> None:
    short = ["`addr1`", "`addr2`"]
    assert crypto_module._format_address_list(short) == "`addr1`\n`addr2`"

    many = [f"`ltc1q{i:07d}...{i:04d}`" for i in range(60)]
    formatted = crypto_module._format_address_list(many)
    assert len(formatted) <= 1024
    assert "... and " in formatted
    assert formatted.endswith(" more")


@pytest.mark.asyncio
@pytest.mark.parametrize("network", ["ltc", "btc", "eth"])
async def test_txid_commands_truncate_60_outputs_within_1024(network: str) -> None:
    _clear_cache()
    outputs = [{"addresses": [f"{network}addr{i:036d}"], "value": 1000} for i in range(60)]
    tx_data = {
        "fees": 1000,
        "confirmations": 6,
        "confirmed": "2026-01-01T00:00:00Z",
        "block_height": 100,
        "size": 1000,
        "inputs": [{"addresses": [f"{network}sender" + "0" * 34], "output_value": 100_000}],
        "outputs": outputs,
    }

    def handler(_m: str, url: str, _p: object) -> FakeResponse:
        if "coingecko.com" in url:
            return FakeResponse(
                200,
                {"litecoin": {"usd": 80.0}, "bitcoin": {"usd": 60000.0}, "ethereum": {"usd": 3000.0}},
            )
        return FakeResponse(200, tx_data)

    cog = _make_cog(handler)
    ctx = FakeCtx()
    tx_hash = ("0x" + "f" * 64) if network == "eth" else "f" * 64
    cmd = getattr(cog, f"{network}_txid")
    await cmd.callback(cog, ctx, tx_hash)

    embed = ctx.sent[-1][1]
    to_value = next(f.value for f in embed.fields if f.name == "To")  # type: ignore[attr-defined]
    assert len(to_value) <= 1024
    assert "... and " in to_value


@pytest.mark.asyncio
async def test_empty_200_never_negative_caches_known_or_listed_coins() -> None:
    _clear_cache()
    coin_list = [
        {"id": "bitcoin", "symbol": "btc", "name": "Bitcoin"},
        {"id": "custom-listed-coin", "symbol": "clc", "name": "Custom Listed Coin"},
    ]
    cache.set(crypto_module._COIN_LIST_CACHE_KEY, coin_list, ttl=21_600)

    # Fresh cog instance whose _coin_lookups has not been built yet
    cog = _make_cog(lambda _m, _u, _p: FakeResponse(200, {}))

    for known_coin in ("bitcoin", "ethereum", "solana", "tether", "custom-listed-coin"):
        assert await cog._get_price_details(known_coin) is None
        assert not cog._is_unknown_coin(known_coin)
        assert not cache.has(f"coingecko:unknown:{known_coin}")

    # Lookup map was populated from cached coin list
    assert cog._coin_lookups is not None
    assert "custom-listed-coin" in cog._coin_lookups[0]

    # Unlisted typo IS negative-cached for ~300s
    assert await cog._get_price_details("notacoin123") is None
    assert cog._is_unknown_coin("notacoin123")
    snapshot = cache.prune()
    key = "coingecko:unknown:notacoin123"
    assert key in snapshot
    remaining_ttl = snapshot[key][1] - time.monotonic()
    assert 295.0 < remaining_ttl <= 300.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cmd_name", "arg"),
    [
        ("ltc_balance", "LbTjMGNZSgBLB8a1J3Z4K5m6N7p8Q9rStU"),
        ("eth_balance", "0x" + "1" * 40),
        ("sol_balance", "A" + "b" * 32 + "C"),
        ("usdt_bep20_balance", "0x" + "2" * 40),
        ("ltc_txid", "a" * 64),
        ("btc_txid", "b" * 64),
        ("sol_txid", "1" * 88),
        ("eth_txid", "0x" + "c" * 64),
    ],
)
async def test_balance_and_txid_propagate_cancelled_error_from_price(
    cmd_name: str,
    arg: str,
) -> None:
    _clear_cache()

    def handler(_m: str, _u: str, payload: dict | None) -> FakeResponse:
        if payload and payload.get("method") == "eth_call":
            return FakeResponse(200, {"result": "0x0"})
        if payload and payload.get("method") == "getBalance":
            return FakeResponse(200, {"result": {"value": 1_000_000_000}})
        if payload and payload.get("method") == "getTransaction":
            return FakeResponse(200, {"result": {"slot": 100, "meta": {"fee": 5000}}})
        return FakeResponse(
            200,
            {"balance": 0, "unconfirmed_balance": 0, "total_received": 0, "n_tx": 0, "confirmations": 1},
        )

    cog = _make_cog(handler)

    async def cancelled_price(coro: object) -> None:
        if hasattr(coro, "close"):
            coro.close()
        raise asyncio.CancelledError()

    cog._safe_fetch_price = cancelled_price  # type: ignore[method-assign]
    ctx = FakeCtx()

    with pytest.raises(asyncio.CancelledError):
        await getattr(cog, cmd_name).callback(cog, ctx, arg)


@pytest.mark.asyncio
async def test_usdt_bep20_txid_propagates_cancelled_error_from_price() -> None:
    _clear_cache()
    tx_hash = "0x" + "d" * 64
    from_topic = "0x" + "0" * 24 + "1" * 40
    to_topic = "0x" + "0" * 24 + "2" * 40

    def handler(_m: str, _u: str, payload: dict | None) -> FakeResponse:
        assert payload is not None
        method = payload["method"]
        if method == "eth_getTransactionReceipt":
            return FakeResponse(
                200,
                {
                    "result": {
                        "blockNumber": "0x10",
                        "gasUsed": "0x5208",
                        "effectiveGasPrice": "0x3b9aca00",
                        "logs": [
                            {
                                "address": crypto_module._BSC_USDT_CONTRACT,
                                "topics": [crypto_module._ERC20_TRANSFER_TOPIC, from_topic, to_topic],
                                "data": "0xde0b6b3a7640000",
                            }
                        ],
                    }
                },
            )
        if method == "eth_blockNumber":
            return FakeResponse(200, {"result": "0x20"})
        if method == "eth_getBlockByNumber":
            return FakeResponse(200, {"result": {"timestamp": "0x60000000"}})
        return FakeResponse(200, {"result": None})

    cog = _make_cog(handler)

    async def cancelled_price(coro: object) -> None:
        if hasattr(coro, "close"):
            coro.close()
        raise asyncio.CancelledError()

    cog._safe_fetch_price = cancelled_price  # type: ignore[method-assign]
    ctx = FakeCtx()

    with pytest.raises(asyncio.CancelledError):
        await cog.usdt_bep20_txid.callback(cog, ctx, tx_hash)
