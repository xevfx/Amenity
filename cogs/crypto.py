from __future__ import annotations

import asyncio
import math
import os
import re
from contextlib import suppress
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

import aiohttp
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from api.crypto_networks import CRYPTO_NETWORK_BY_VALUE, CRYPTO_NETWORK_CHOICES
from api.emojis import Emoji
from api.http import JsonData, close_http_session, create_http_session, fetch_json
from api.log import log_exception
from core.cache import cache

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from core.amenity import Amenity

_PRICE_CACHE_KEY = "ltc:usd_price"
_ETH_PRICE_CACHE_KEY = "eth:usd_price"
_BTC_PRICE_CACHE_KEY = "btc:usd_price"
_BLOCKCYPHER_TOKEN = os.getenv("BLOCKCYPHER_TOKEN")
_ETHERSCAN_API_KEY = os.getenv("ETHERSCAN_API_KEY", "")
_BSCSCAN_API_KEY = os.getenv("BSCSCAN_API_KEY", "")
_SOL_PRICE_CACHE_KEY = "sol:usd_price"
_USDT_PRICE_CACHE_KEY = "usdt:usd_price"
_COIN_LIST_CACHE_KEY = "coingecko:coin_list"
_PRICE_DETAILS_CACHE_PREFIX = "price:multi:"
_UNKNOWN_COIN_CACHE_PREFIX = "coingecko:unknown:"
_COIN_USD_CACHE_KEYS: dict[str, str] = {
    "litecoin": _PRICE_CACHE_KEY,
    "ethereum": _ETH_PRICE_CACHE_KEY,
    "bitcoin": _BTC_PRICE_CACHE_KEY,
    "solana": _SOL_PRICE_CACHE_KEY,
    "tether": _USDT_PRICE_CACHE_KEY,
}
_BALANCE_CACHE_TTL = 30.0
_TX_CACHE_TTL = 300.0
_UNKNOWN_COIN_TTL = 300.0
_FRANKFURTER_CACHE_TTL = 1_800.0
_FRANKFURTER_REF_AMOUNT = 10_000
_EMBED_FIELD_VALUE_LIMIT = 1024

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_EVM_ADDRESS_RE = re.compile(r"^(?:0[xX])?[0-9a-fA-F]{40}$")
_EVM_HASH_RE = re.compile(r"^(?:0[xX])?[0-9a-fA-F]{64}$")
_LTC_BASE58_RE = re.compile(r"^[LM3][1-9A-HJ-NP-Za-km-z]{25,34}$")
_LTC_BECH32_RE = re.compile(r"^ltc1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{11,86}$", re.IGNORECASE)
_SOL_ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_SOL_SIGNATURE_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{64,90}$")
_COIN_ALIASES = {
    "btc": "bitcoin",
    "eth": "ethereum",
    "ltc": "litecoin",
    "sol": "solana",
    "bnb": "binancecoin",
    "doge": "dogecoin",
    "xrp": "ripple",
    "ada": "cardano",
    "dot": "polkadot",
}
_COIN_ALIAS_VALUES = frozenset(_COIN_ALIASES.values())
_BSC_RPC_URL = os.getenv("BSC_RPC_URL", "https://bsc-dataseed.binance.org/")
_BSC_USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
_ERC20_BALANCE_OF_SELECTOR = "70a08231"
_ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
_FIAT_CODES = {
    "usd",
    "eur",
    "gbp",
    "inr",
    "aud",
    "cad",
    "chf",
    "cny",
    "jpy",
    "krw",
    "hkd",
    "sgd",
    "nzd",
    "sek",
    "nok",
    "dkk",
    "pln",
    "czk",
    "huf",
    "try",
    "mxn",
    "brl",
    "zar",
    "idr",
    "php",
    "thb",
    "myr",
    "vnd",
    "aed",
    "sar",
    "egp",
    "ngn",
    "ars",
    "clp",
    "cop",
    "pen",
    "twd",
    "uah",
    "ils",
    "ron",
    "bgn",
    "isk",
    "hrk",
    "pkr",
    "bdt",
    "lkr",
    "kes",
    "ghs",
    "mad",
    "dzd",
    "tnd",
    "qar",
    "kwd",
    "omr",
}

def _blockcypher_url(network: str, address: str) -> str:
    base = f"https://api.blockcypher.com/v1/{network}/main/addrs/{address}/balance"
    if _BLOCKCYPHER_TOKEN:
        return f"{base}?token={_BLOCKCYPHER_TOKEN}"
    return base


def _is_valid_ltc_address(address: str) -> bool:
    return bool(_LTC_BASE58_RE.fullmatch(address) or _LTC_BECH32_RE.fullmatch(address))


def _ltc_address_cache_key(address: str) -> str:
    if _LTC_BECH32_RE.fullmatch(address):
        return f"crypto:bal:ltc:{address.lower()}"
    return f"crypto:bal:ltc:{address}"


def _is_valid_hex_txid(tx_hash: str) -> bool:
    return bool(_HEX_64_RE.fullmatch(tx_hash))


def _is_valid_sol_address(address: str) -> bool:
    return bool(_SOL_ADDRESS_RE.fullmatch(address))


def _is_valid_sol_signature(signature: str) -> bool:
    return bool(_SOL_SIGNATURE_RE.fullmatch(signature))


def _normalize_evm_address(address: str) -> str | None:
    if not _EVM_ADDRESS_RE.fullmatch(address):
        return None
    raw = address[2:] if address.startswith(("0x", "0X")) else address
    return f"0x{raw.lower()}"


def _normalize_evm_hash_hex(tx_hash: str) -> str | None:
    if not _EVM_HASH_RE.fullmatch(tx_hash):
        return None
    raw = tx_hash[2:] if tx_hash.startswith(("0x", "0X")) else tx_hash
    return raw.lower()


def _is_confirmed_blockcypher_tx(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    confirmations = data.get("confirmations")
    return isinstance(confirmations, int) and not isinstance(confirmations, bool) and confirmations > 0


def _is_valid_solana_balance_response(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    result = data.get("result")
    return isinstance(result, dict) and result.get("value") is not None


def _is_confirmed_solana_tx_response(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    result = data.get("result")
    if not isinstance(result, dict):
        return False
    slot = result.get("slot")
    return isinstance(slot, int) and not isinstance(slot, bool) and slot > 0


def _is_positive_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _usd_price_cache_key(coin_id: str) -> str:
    return _COIN_USD_CACHE_KEYS.get(coin_id, f"{coin_id}:usd_price")


def _format_address_list(lines: list[str], limit: int = _EMBED_FIELD_VALUE_LIMIT) -> str:
    """Join address lines without exceeding Discord's embed field value limit."""
    if not lines:
        return ""
    full = "\n".join(lines)
    if len(full) <= limit:
        return full

    included: list[str] = []
    current_len = 0
    total = len(lines)
    for idx, line in enumerate(lines):
        remaining = total - (idx + 1)
        suffix = f"\n... and {remaining} more" if remaining > 0 else ""
        sep = 1 if included else 0
        if current_len + sep + len(line) + len(suffix) > limit:
            leftover = total - idx
            tail = f"... and {leftover} more"
            if not included:
                return tail[:limit]
            while included and len("\n".join(included)) + 1 + len(tail) > limit:
                included.pop()
                leftover += 1
                tail = f"... and {leftover} more"
            if not included:
                return tail[:limit]
            included.append(tail)
            return "\n".join(included)
        included.append(line)
        current_len += sep + len(line)
    return "\n".join(included)


class Crypto(commands.Cog):
    display_name = "Crypto"
    group_name = "Crypto"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.aiohttp = create_http_session()
        self._coin_lookup_source: list[dict] | None = None
        self._coin_lookups: tuple[dict[str, str], dict[str, str], dict[str, str]] | None = None

    async def cog_load(self) -> None:
        self.addy_db_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "data/addy.db"),
        )
        os.makedirs(os.path.dirname(self.addy_db_path), exist_ok=True)
        self.addy_conn = await aiosqlite.connect(self.addy_db_path)
        await self.addy_conn.execute("""
            CREATE TABLE IF NOT EXISTS addresses (
                user_id INTEGER NOT NULL,
                coin TEXT NOT NULL,
                address TEXT NOT NULL,
                PRIMARY KEY (user_id, coin)
            )
        """)
        await self.addy_conn.commit()

    async def cog_unload(self) -> None:
        await close_http_session(self.aiohttp)
        await self.addy_conn.close()

    def _is_fiat(self, code: str) -> bool:
        return code.lower().strip() in _FIAT_CODES

    async def _fetch_json(self, url: str) -> JsonData | None:
        data, _ = await fetch_json(self.aiohttp, url)
        return data

    async def _fetch_json_status(self, url: str) -> tuple[dict | None, int | None]:
        data, status = await fetch_json(self.aiohttp, url)
        if isinstance(data, dict):
            return data, status
        return None, status

    async def _fetch_json_status_cached(
        self,
        url: str,
        *,
        ttl: float = 60,
    ) -> tuple[dict | None, int | None]:
        async def fetch() -> tuple[dict | None, int | None]:
            return await self._fetch_json_status(url)

        return await cache.get_or_set_async(
            f"crypto:json:{url}",
            fetch,
            ttl=ttl,
            cache_if=lambda result: result[1] == 200 and result[0] is not None,
        )  # type: ignore[return-value]

    def _is_evm_address(self, address: str) -> bool:
        return _normalize_evm_address(address) is not None

    def _is_evm_hash(self, tx_hash: str) -> bool:
        return _normalize_evm_hash_hex(tx_hash) is not None

    def _is_unknown_coin(self, coin_id: str) -> bool:
        return cache.has(f"{_UNKNOWN_COIN_CACHE_PREFIX}{coin_id}")

    def _ensure_coin_lookups(
        self,
        coins: list[dict],
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        if coins is not self._coin_lookup_source or self._coin_lookups is None:
            by_id: dict[str, str] = {}
            by_name: dict[str, str] = {}
            by_symbol: dict[str, str] = {}
            for entry in coins:
                coin_id = entry.get("id")
                if not isinstance(coin_id, str) or not coin_id:
                    continue

                by_id.setdefault(coin_id, coin_id)
                name = str(entry.get("name") or "").lower()
                symbol = str(entry.get("symbol") or "").lower()
                if name:
                    by_name.setdefault(name, coin_id)
                if symbol:
                    by_symbol.setdefault(symbol, coin_id)

            self._coin_lookups = (by_id, by_name, by_symbol)
            self._coin_lookup_source = coins

        return self._coin_lookups

    def _mark_unknown_coin_if_listed(self, coin_id: str) -> None:
        if coin_id in _COIN_ALIAS_VALUES or coin_id in _COIN_USD_CACHE_KEYS:
            return
        cached_list = cache.get(_COIN_LIST_CACHE_KEY)
        if isinstance(cached_list, list) and cached_list:
            coins = cached_list
        elif self._coin_lookup_source:
            coins = self._coin_lookup_source
        else:
            return
        by_id, _, _ = self._ensure_coin_lookups(coins)
        if not by_id or coin_id in by_id:
            return
        cache.set(f"{_UNKNOWN_COIN_CACHE_PREFIX}{coin_id}", True, ttl=_UNKNOWN_COIN_TTL)

    async def _safe_fetch_price(self, coro: Awaitable[float | None]) -> float | None:
        try:
            return await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_exception(exc)
            return None

    async def _fetch_blockcypher_cached(
        self,
        cache_key: str,
        url: str,
        *,
        ttl: float,
        confirmed_only: bool = False,
    ) -> tuple[dict | None, int | None]:
        async def fetch() -> tuple[dict | None, int | None]:
            async with self.aiohttp.get(url, timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status == 200:
                    data = await response.json()
                    return (data if isinstance(data, dict) else None), 200
                return None, response.status

        def is_cacheable(result: tuple[dict | None, int | None]) -> bool:
            data, status = result
            if status != 200 or not isinstance(data, dict):
                return False
            return _is_confirmed_blockcypher_tx(data) if confirmed_only else True

        return await cache.get_or_set_async(
            cache_key,
            fetch,
            ttl=ttl,
            cache_if=is_cacheable,
        )  # type: ignore[return-value]

    async def _fetch_solana_rpc_cached(
        self,
        cache_key: str,
        payload: dict,
        *,
        ttl: float,
        validator: Callable[[object], bool],
    ) -> tuple[dict | None, int | None]:
        async def fetch() -> tuple[dict | None, int | None]:
            async with self.aiohttp.post(
                "https://api.mainnet-beta.solana.com",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    return (data if isinstance(data, dict) else None), 200
                return None, response.status

        return await cache.get_or_set_async(
            cache_key,
            fetch,
            ttl=ttl,
            cache_if=lambda result: result[1] == 200 and validator(result[0]),
        )  # type: ignore[return-value]

    async def _get_bsc_usdt_balance_raw(self, normalized_address: str) -> str | None:
        call_data = f"0x{_ERC20_BALANCE_OF_SELECTOR}{normalized_address[2:].rjust(64, '0')}"

        async def fetch() -> str | None:
            result = await self._bsc_rpc_call(
                "eth_call",
                [{"to": _BSC_USDT_CONTRACT, "data": call_data}, "latest"],
            )
            return result if isinstance(result, str) else None

        return await cache.get_or_set_async(
            f"crypto:bal:usdt-bep20:{normalized_address}",
            fetch,
            ttl=_BALANCE_CACHE_TTL,
            cache_if=lambda value: isinstance(value, str) and value.startswith("0x"),
        )  # type: ignore[return-value]

    async def _get_bsc_tx_receipt(self, tx_hash: str) -> dict | None:
        async def fetch() -> dict | None:
            result = await self._bsc_rpc_call("eth_getTransactionReceipt", [tx_hash])
            return result if isinstance(result, dict) else None

        return await cache.get_or_set_async(
            f"crypto:tx:usdt-bep20:receipt:{tx_hash}",
            fetch,
            ttl=_TX_CACHE_TTL,
            cache_if=lambda value: isinstance(value, dict) and bool(value.get("blockNumber")),
        )  # type: ignore[return-value]

    async def _get_bsc_tx(self, tx_hash: str) -> dict | None:
        async def fetch() -> dict | None:
            result = await self._bsc_rpc_call("eth_getTransactionByHash", [tx_hash])
            return result if isinstance(result, dict) else None

        return await cache.get_or_set_async(
            f"crypto:tx:usdt-bep20:tx:{tx_hash}",
            fetch,
            ttl=_TX_CACHE_TTL,
            cache_if=lambda value: isinstance(value, dict) and bool(value.get("blockNumber")),
        )  # type: ignore[return-value]

    async def _get_frankfurter_rate(self, from_code: str, to_code: str) -> tuple[float | None, int | None]:
        url = f"https://api.frankfurter.app/latest?amount={_FRANKFURTER_REF_AMOUNT}&from={from_code}&to={to_code}"

        async def fetch() -> tuple[float | None, int | None]:
            data, status = await self._fetch_json_status(url)
            if status != 200 or not isinstance(data, dict):
                return None, status
            rates = data.get("rates")
            raw_rate = rates.get(to_code) if isinstance(rates, dict) else None
            if not _is_positive_finite_number(raw_rate):
                return None, status
            return float(raw_rate) / _FRANKFURTER_REF_AMOUNT, status

        return await cache.get_or_set_async(
            f"crypto:fx:{from_code}:{to_code}",
            fetch,
            ttl=_FRANKFURTER_CACHE_TTL,
            cache_if=lambda result: result[1] == 200 and _is_positive_finite_number(result[0]),
        )  # type: ignore[return-value]

    def _short_evm_value(self, value: str) -> str:
        if len(value) <= 18:
            return f"`{value}`"
        return f"`{value[:12]}...{value[-4:]}`"

    def _address_from_topic(self, topic: str) -> str | None:
        if not isinstance(topic, str) or not topic.startswith("0x") or len(topic) != 66:
            return None
        return f"0x{topic[-40:]}"

    def _format_token_amount(self, raw_value: int, decimals: int, symbol: str) -> str:
        try:
            amount = Decimal(raw_value) / (Decimal(10) ** decimals)
        except (InvalidOperation, ValueError):
            return f"0 {symbol}"

        normalized = amount.normalize()
        if normalized == normalized.to_integral():
            amount_str = f"{normalized:,.0f}"
        else:
            amount_str = f"{amount:,.8f}".rstrip("0").rstrip(".")
        return f"{amount_str} {symbol}"

    async def _bsc_rpc_call(self, method: str, params: list) -> dict | list | str | int | None:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        }
        async with self.aiohttp.post(
            _BSC_RPC_URL,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as response:
            if response.status != 200:
                return None
            data = await response.json()

        if not isinstance(data, dict) or data.get("error"):
            return None
        return data.get("result")

    async def _get_coin_list(self) -> list[dict]:
        url = "https://api.coingecko.com/api/v3/coins/list"

        async def fetch() -> list[dict]:
            data = await self._fetch_json(url)
            return data if isinstance(data, list) and data else []

        return await cache.get_or_set_async(
            _COIN_LIST_CACHE_KEY,
            fetch,
            ttl=21_600,
            cache_if=bool,
        )  # type: ignore[return-value]

    async def _get_coin_id(self, coin: str) -> str | None:
        query = coin.lower().strip()
        if not query:
            return None

        alias = _COIN_ALIASES.get(query)
        if alias is not None:
            return alias

        coins = await self._get_coin_list()
        if not coins:
            self._coin_lookup_source = None
            self._coin_lookups = None
            return query

        by_id, by_name, by_symbol = self._ensure_coin_lookups(coins)
        resolved = by_id.get(query) or by_name.get(query) or by_symbol.get(query)
        if resolved is not None:
            return resolved
        if self._is_unknown_coin(query):
            return None
        return query

    async def _get_price_details(self, coin_id: str) -> dict | None:
        if self._is_unknown_coin(coin_id):
            return None
        cache_key = f"{_PRICE_DETAILS_CACHE_PREFIX}{coin_id}"
        url = (
            "https://api.coingecko.com/api/v3/simple/price"
            f"?ids={coin_id}&vs_currencies=usd,eur,inr,gbp&include_24hr_change=true"
        )

        async def fetch() -> dict | None:
            data, status = await self._fetch_json_status(url)
            if status != 200 or not isinstance(data, dict):
                return None
            details = data.get(coin_id)
            if isinstance(details, dict):
                return details
            self._mark_unknown_coin_if_listed(coin_id)
            return None

        return await cache.get_or_set_async(
            cache_key,
            fetch,
            ttl=60,
            cache_if=lambda value: isinstance(value, dict),
        )  # type: ignore[return-value]

    async def _get_simple_price_usd(
        self,
        coin_id: str,
        cache_key: str,
        *,
        binance_symbol: str | None = None,
    ) -> float | None:
        """Shared CoinGecko-first, Binance-fallback price fetch."""
        if self._is_unknown_coin(coin_id):
            return None

        async def fetch() -> float | None:
            coingecko_url = f"https://api.coingecko.com/api/v3/simple/price?ids={coin_id}&vs_currencies=usd"
            data, status = await self._fetch_json_status(coingecko_url)
            price = None
            coin_entry = data.get(coin_id) if isinstance(data, dict) else None
            if status == 200 and isinstance(coin_entry, dict):
                price = coin_entry.get("usd")
            elif status == 200 and isinstance(data, dict) and binance_symbol is None:
                self._mark_unknown_coin_if_listed(coin_id)

            if price is None and binance_symbol is not None:
                binance_url = f"https://api.binance.com/api/v3/ticker/price?symbol={binance_symbol}"
                data, _ = await self._fetch_json_status(binance_url)
                if isinstance(data, dict) and "price" in data:
                    with suppress(ValueError, TypeError):
                        price = float(data["price"])

            return float(price) if _is_positive_finite_number(price) else None

        return await cache.get_or_set_async(
            cache_key,
            fetch,
            ttl=60,
            cache_if=lambda value: _is_positive_finite_number(value),
        )  # type: ignore[return-value]

    async def _get_ltc_price_usd(self) -> float | None:
        return await self._get_simple_price_usd("litecoin", _PRICE_CACHE_KEY, binance_symbol="LTCUSDT")

    async def _get_btc_price_usd(self) -> float | None:
        return await self._get_simple_price_usd("bitcoin", _BTC_PRICE_CACHE_KEY, binance_symbol="BTCUSDT")

    async def _get_price_usd(self, coin_id: str, cache_key: str) -> float | None:
        return await self._get_simple_price_usd(coin_id, cache_key)

    async def _get_simple_prices_usd(self, coin_ids: list[str]) -> tuple[dict[str, float], int | None]:
        """Fetch USD prices for one or more coins using canonical single-coin caches."""
        sorted_ids = sorted(set(coin_ids))
        prices: dict[str, float] = {}
        to_fetch: list[str] = []

        for cid in sorted_ids:
            cached = cache.get(_usd_price_cache_key(cid))
            if _is_positive_finite_number(cached):
                prices[cid] = float(cached)
            elif not self._is_unknown_coin(cid):
                to_fetch.append(cid)

        if not to_fetch:
            return prices, 200 if len(prices) == len(sorted_ids) else None

        url = f"https://api.coingecko.com/api/v3/simple/price?ids={','.join(to_fetch)}&vs_currencies=usd"
        data, status = await self._fetch_json_status(url)
        if status != 200 or not isinstance(data, dict):
            return prices, status

        for cid in to_fetch:
            entry = data.get(cid)
            price = entry.get("usd") if isinstance(entry, dict) else None
            if _is_positive_finite_number(price):
                value = float(price)
                prices[cid] = value
                cache.set(_usd_price_cache_key(cid), value, ttl=60)
            elif not data:
                self._mark_unknown_coin_if_listed(cid)

        return prices, status

    async def _get_simple_price_vs(
        self,
        coin_id: str,
        vs_currency: str,
    ) -> tuple[float | None, int | None]:
        """Fetch a single coin price against a fiat currency without caching partial/empty results."""
        if vs_currency == "usd":
            prices, status = await self._get_simple_prices_usd([coin_id])
            return prices.get(coin_id), status

        if self._is_unknown_coin(coin_id):
            return None, 200

        url = f"https://api.coingecko.com/api/v3/simple/price?ids={coin_id}&vs_currencies={vs_currency}"

        async def fetch() -> tuple[float | None, int | None]:
            data, status = await self._fetch_json_status(url)
            if status != 200 or not isinstance(data, dict):
                return None, status
            entry = data.get(coin_id)
            if not isinstance(entry, dict):
                self._mark_unknown_coin_if_listed(coin_id)
                return None, status
            raw_price = entry.get(vs_currency)
            if not _is_positive_finite_number(raw_price):
                return None, status
            return float(raw_price), status

        return await cache.get_or_set_async(
            f"crypto:price:{coin_id}:{vs_currency}",
            fetch,
            ttl=60,
            cache_if=lambda result: result[1] == 200 and _is_positive_finite_number(result[0]),
        )  # type: ignore[return-value]

    async def _send_embed(
        self,
        ctx: commands.Context,
        description: str,
        *,
        title: str | None = None,
        color: discord.Color = discord.Color.blurple(),
        ephemeral: bool = True,
    ) -> None:
        embed = discord.Embed(description=description, color=color)
        if title:
            embed.title = title
        if ctx.interaction:
            if ctx.interaction.response.is_done():
                await ctx.interaction.followup.send(embed=embed, ephemeral=ephemeral)
            else:
                await ctx.interaction.response.send_message(embed=embed, ephemeral=ephemeral)
            return
        await ctx.send(embed=embed)

    @commands.hybrid_group(
        name="balance",
        description="Get crypto address balances",
        invoke_without_command=True,
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def balance(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @balance.command(name="ltc", description="Get the balance of a ltc address.")
    @app_commands.describe(address="The Litecoin address to check")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def ltc_balance(self, ctx: commands.Context, address: str) -> None:
        await ctx.defer()
        address = address.strip()
        if not address:
            await self._send_embed(ctx, "Usage: /balance ltc <address>", ephemeral=False)
            return
        if not _is_valid_ltc_address(address):
            await ctx.send("Please provide a valid Litecoin address.")
            return

        request_address = address.lower() if _LTC_BECH32_RE.fullmatch(address) else address
        url = _blockcypher_url("ltc", request_address)
        try:
            rpc_result, price_usd = await asyncio.gather(
                self._fetch_blockcypher_cached(
                    _ltc_address_cache_key(address),
                    url,
                    ttl=_BALANCE_CACHE_TTL,
                ),
                self._safe_fetch_price(self._get_ltc_price_usd()),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            data, status = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching LTC balance.")
            return

        if status == 429:
            await ctx.send("⚠️ Rate limited by BlockCypher. Please try again later.")
            return
        if status != 200 or data is None:
            await ctx.send(f"Error fetching balance from BlockCypher (Status: {status}).")
            return

        if isinstance(price_usd, BaseException):
            price_usd = None

        balance = data.get("balance", 0)
        unconfirmed_balance = data.get("unconfirmed_balance", 0)
        total_received = data.get("total_received", 0)
        n_tx = data.get("n_tx", 0)

        balance_in_coin = balance / 10**8
        unconfirmed_balance_in_coin = unconfirmed_balance / 10**8
        total_received_in_coin = total_received / 10**8

        embed = discord.Embed(
            description=f"[{address}](https://live.blockcypher.com/ltc/address/{request_address})",
            color=0xB0C4DE,
        )

        balance_str = f"{balance_in_coin:.8f} LTC"
        if price_usd:
            balance_usd = balance_in_coin * price_usd
            balance_str += f" (${balance_usd:,.2f} USD)"
        embed.add_field(name="Balance", value=balance_str, inline=False)

        unconfirmed_balance_str = f"{unconfirmed_balance_in_coin:.8f} LTC"
        if price_usd:
            unconfirmed_balance_usd = unconfirmed_balance_in_coin * price_usd
            unconfirmed_balance_str += f" (${unconfirmed_balance_usd:,.2f} USD)"
        embed.add_field(
            name="Unconfirmed Balance",
            value=unconfirmed_balance_str,
            inline=False,
        )

        total_received_str = f"{total_received_in_coin:.8f} LTC"
        if price_usd:
            total_received_usd = total_received_in_coin * price_usd
            total_received_str += f" (${total_received_usd:,.2f} USD)"
        embed.add_field(name="Total Received", value=total_received_str, inline=False)

        embed.set_footer(text=f"Total Transactions: {n_tx}")
        await ctx.send(embed=embed)

    @balance.command(name="eth", description="Get the balance of an eth address.")
    @app_commands.describe(address="The Ethereum address to check")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def eth_balance(self, ctx: commands.Context, address: str) -> None:
        await ctx.defer()
        address = address.strip()
        if not address:
            await self._send_embed(ctx, "Usage: /balance eth <address>", ephemeral=False)
            return
        normalized_address = _normalize_evm_address(address)
        if normalized_address is None:
            await ctx.send("Please provide a valid Ethereum address.")
            return

        url = _blockcypher_url("eth", normalized_address)
        try:
            rpc_result, price_usd = await asyncio.gather(
                self._fetch_blockcypher_cached(
                    f"crypto:bal:eth:{normalized_address}",
                    url,
                    ttl=_BALANCE_CACHE_TTL,
                ),
                self._safe_fetch_price(self._get_price_usd("ethereum", _ETH_PRICE_CACHE_KEY)),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            data, status = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching ETH balance.")
            return

        if status == 429:
            await ctx.send("⚠️ Rate limited by BlockCypher. Please try again later.")
            return
        if status != 200 or data is None:
            await ctx.send(f"Error fetching balance from BlockCypher (Status: {status}).")
            return

        if isinstance(price_usd, BaseException):
            price_usd = None

        balance = data.get("balance", 0)
        unconfirmed_balance = data.get("unconfirmed_balance", 0)
        total_received = data.get("total_received", 0)
        n_tx = data.get("n_tx", 0)

        balance_in_coin = balance / 10**18
        unconfirmed_balance_in_coin = unconfirmed_balance / 10**18
        total_received_in_coin = total_received / 10**18

        embed = discord.Embed(
            description=f"[{normalized_address}](https://live.blockcypher.com/eth/address/{normalized_address})",
            color=0x627EEA,
        )

        balance_str = f"{balance_in_coin:.8f} ETH"
        if price_usd:
            balance_usd = balance_in_coin * price_usd
            balance_str += f" (${balance_usd:,.2f} USD)"
        embed.add_field(name="Balance", value=balance_str, inline=False)

        unconfirmed_balance_str = f"{unconfirmed_balance_in_coin:.8f} ETH"
        if price_usd:
            unconfirmed_balance_usd = unconfirmed_balance_in_coin * price_usd
            unconfirmed_balance_str += f" (${unconfirmed_balance_usd:,.2f} USD)"
        embed.add_field(
            name="Unconfirmed Balance",
            value=unconfirmed_balance_str,
            inline=False,
        )

        total_received_str = f"{total_received_in_coin:.8f} ETH"
        if price_usd:
            total_received_usd = total_received_in_coin * price_usd
            total_received_str += f" (${total_received_usd:,.2f} USD)"
        embed.add_field(name="Total Received", value=total_received_str, inline=False)

        embed.set_footer(text=f"Total Transactions: {n_tx}")
        await ctx.send(embed=embed)

    @balance.command(name="sol", description="Get the balance of a sol address.")
    @app_commands.describe(address="The Solana address to check")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def sol_balance(self, ctx: commands.Context, address: str) -> None:
        await ctx.defer()
        address = address.strip()
        if not address:
            await self._send_embed(ctx, "Usage: /balance sol <address>", ephemeral=False)
            return
        if not _is_valid_sol_address(address):
            await ctx.send("Please provide a valid Solana address.")
            return

        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getBalance",
            "params": [address],
        }
        try:
            rpc_result, price_usd = await asyncio.gather(
                self._fetch_solana_rpc_cached(
                    f"crypto:bal:sol:{address}",
                    payload,
                    ttl=_BALANCE_CACHE_TTL,
                    validator=_is_valid_solana_balance_response,
                ),
                self._safe_fetch_price(self._get_price_usd("solana", _SOL_PRICE_CACHE_KEY)),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            data, status = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching SOL balance.")
            return

        if status != 200 or data is None:
            await ctx.send(f"Error fetching balance from Solana RPC (Status: {status}).")
            return

        result = data.get("result") or {}
        value = result.get("value")
        if value is None:
            await ctx.send("Unable to read balance from Solana RPC response.")
            return

        if isinstance(price_usd, BaseException):
            price_usd = None

        balance_in_coin = value / 10**9

        embed = discord.Embed(
            description=f"[{address}](https://solscan.io/account/{address})",
            color=0x00FFA3,
        )

        balance_str = f"{balance_in_coin:.9f} SOL"
        if price_usd:
            balance_usd = balance_in_coin * price_usd
            balance_str += f" (${balance_usd:,.2f} USD)"
        embed.add_field(name="Balance", value=balance_str, inline=False)
        await ctx.send(embed=embed)

    @balance.command(name="usdt-bep20", description="Get the USDT (BEP-20) balance of a BSC address.")
    @app_commands.describe(address="The BSC address to check")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def usdt_bep20_balance(self, ctx: commands.Context, address: str) -> None:
        await ctx.defer()
        address = address.strip()
        if not address:
            await self._send_embed(ctx, "Usage: /balance usdt-bep20 <address>", ephemeral=False)
            return

        normalized_address = _normalize_evm_address(address)
        if normalized_address is None:
            await ctx.send("Please provide a valid BSC address.")
            return

        try:
            rpc_result, price_usd = await asyncio.gather(
                self._get_bsc_usdt_balance_raw(normalized_address),
                self._safe_fetch_price(self._get_price_usd("tether", _USDT_PRICE_CACHE_KEY)),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            result = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching USDT balance.")
            return

        if not isinstance(result, str) or not result.startswith("0x"):
            await ctx.send(f"Unable to fetch USDT balance for `{normalized_address}`.")
            return

        try:
            balance_raw = int(result, 16)
        except ValueError:
            await ctx.send(f"Unable to fetch USDT balance for `{normalized_address}`.")
            return

        if isinstance(price_usd, BaseException):
            price_usd = None

        balance = balance_raw / 10**18

        embed = discord.Embed(
            description=f"[{normalized_address}](https://bscscan.com/address/{normalized_address})",
            color=0xF0B90B,
        )

        balance_str = f"{balance:,.2f} USDT"
        if price_usd:
            balance_usd = balance * price_usd
            balance_str += f" (${balance_usd:,.2f} USD)"
        embed.add_field(name="Balance", value=balance_str, inline=False)
        await ctx.send(embed=embed)

    # ── /txid group ─────────────────────────────────────────────────

    @commands.hybrid_group(
        name="txid",
        description="Get information about a blockchain transaction",
        invoke_without_command=True,
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def txid(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is None:
            await ctx.send_help(ctx.command)

    @txid.command(name="ltc", description="Get information about a Litecoin transaction.")
    @app_commands.describe(tx_hash="The Litecoin transaction hash (TXID)")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def ltc_txid(self, ctx: commands.Context, tx_hash: str) -> None:
        await ctx.defer()
        tx_hash = tx_hash.strip()
        if not tx_hash:
            await self._send_embed(ctx, "Usage: /txid ltc <tx_hash>", ephemeral=False)
            return
        if not _is_valid_hex_txid(tx_hash):
            await ctx.send("Please provide a valid Litecoin transaction hash.")
            return

        tx_lower = tx_hash.lower()
        url = f"https://api.blockcypher.com/v1/ltc/main/txs/{tx_lower}"
        if _BLOCKCYPHER_TOKEN:
            url += f"?token={_BLOCKCYPHER_TOKEN}"

        try:
            rpc_result, price_usd = await asyncio.gather(
                self._fetch_blockcypher_cached(
                    f"crypto:tx:ltc:{tx_lower}",
                    url,
                    ttl=_TX_CACHE_TTL,
                    confirmed_only=True,
                ),
                self._safe_fetch_price(self._get_ltc_price_usd()),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            data, status = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching the transaction.")
            return

        if status == 404:
            await ctx.send(f"Transaction `{tx_hash}` not found on Litecoin network.")
            return
        if status == 429:
            await ctx.send("⚠️ Rate limited by BlockCypher. Please try again later.")
            return
        if status != 200 or data is None:
            await ctx.send(f"Error fetching transaction from BlockCypher (Status: {status}).")
            return

        if isinstance(price_usd, BaseException):
            price_usd = None

        fees_sat = data.get("fees", 0)
        confirmations = data.get("confirmations", 0)
        confirmed = data.get("confirmed", "")
        block_height = data.get("block_height", 0)
        size = data.get("size", 0)
        inputs = data.get("inputs", [])
        outputs = data.get("outputs", [])

        fees_ltc = fees_sat / 10**8

        input_addrs = {addr for inp in inputs for addr in (inp.get("addresses") or [])}

        sent_sat = sum(
            out.get("value", 0) for out in outputs
            if not any(addr in input_addrs for addr in (out.get("addresses") or []))
        )

        embed = discord.Embed(
            title=f"{Emoji.CRYPTO.value} Litecoin Transaction",
            description=f"[`{tx_lower}`](https://live.blockcypher.com/ltc/tx/{tx_lower})",
            color=0xB0C4DE,
        )
        sent_ltc = sent_sat / 10**8
        sent_str = f"{sent_ltc:.8f} LTC"
        if price_usd:
            sent_str += f" (${sent_ltc * price_usd:,.2f} USD)"
        embed.add_field(name="Amount Sent", value=sent_str, inline=False)

        def _short_addr(addr: str) -> str:
            return f"`{addr[:12]}...{addr[-4:]}`"

        def _group_by_address(items: list[dict], value_key: str) -> dict[str, int]:
            groups: dict[str, int] = {}
            for item in items:
                addrs = item.get("addresses") or []
                val = item.get(value_key) or 0
                addr = addrs[0] if addrs else "unknown"
                groups[addr] = groups.get(addr, 0) + val
            return groups

        def _format_group(groups: dict[str, int]) -> list[str]:
            return [_short_addr(addr) for addr in groups]

        from_groups = _group_by_address(inputs, "output_value")
        to_groups_all = _group_by_address(outputs, "value")

        to_groups = {a: v for a, v in to_groups_all.items() if a not in input_addrs}

        from_lines = _format_group(from_groups)
        to_lines = _format_group(to_groups)

        if from_lines:
            embed.add_field(name="From", value=_format_address_list(from_lines), inline=False)

        if to_lines:
            embed.add_field(name="To", value=_format_address_list(to_lines), inline=False)

        fees_str = f"{fees_ltc:.8f} LTC"
        if price_usd:
            fees_str += f" (${fees_ltc * price_usd:,.2f} USD)"
        embed.add_field(name="Fees", value=fees_str, inline=True)
        embed.add_field(name="Confirmations", value=str(confirmations), inline=True)
        embed.add_field(name="Block Height", value=str(block_height), inline=True)
        embed.add_field(name="Size", value=f"{size} bytes", inline=True)

        if confirmed:
            try:
                dt = datetime.fromisoformat(confirmed.replace("Z", "+00:00"))
                embed.add_field(name="Confirmed", value=f"<t:{int(dt.timestamp())}:R>", inline=False)
            except (ValueError, TypeError):
                pass

        await ctx.send(embed=embed)

    @txid.command(name="btc", description="Get information about a Bitcoin transaction.")
    @app_commands.describe(tx_hash="The Bitcoin transaction hash (TXID)")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def btc_txid(self, ctx: commands.Context, tx_hash: str) -> None:
        await ctx.defer()
        tx_hash = tx_hash.strip()
        if not tx_hash:
            await self._send_embed(ctx, "Usage: /txid btc <tx_hash>", ephemeral=False)
            return
        if not _is_valid_hex_txid(tx_hash):
            await ctx.send("Please provide a valid Bitcoin transaction hash.")
            return

        tx_lower = tx_hash.lower()
        url = f"https://api.blockcypher.com/v1/btc/main/txs/{tx_lower}"
        if _BLOCKCYPHER_TOKEN:
            url += f"?token={_BLOCKCYPHER_TOKEN}"

        try:
            rpc_result, price_usd = await asyncio.gather(
                self._fetch_blockcypher_cached(
                    f"crypto:tx:btc:{tx_lower}",
                    url,
                    ttl=_TX_CACHE_TTL,
                    confirmed_only=True,
                ),
                self._safe_fetch_price(self._get_btc_price_usd()),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            data, status = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching the transaction.")
            return

        if status == 404:
            await ctx.send(f"Transaction `{tx_hash}` not found on Bitcoin network.")
            return
        if status == 429:
            await ctx.send("⚠️ Rate limited by BlockCypher. Please try again later.")
            return
        if status != 200 or data is None:
            await ctx.send(f"Error fetching transaction from BlockCypher (Status: {status}).")
            return

        if isinstance(price_usd, BaseException):
            price_usd = None

        fees_sat = data.get("fees", 0)
        confirmations = data.get("confirmations", 0)
        confirmed = data.get("confirmed", "")
        block_height = data.get("block_height", 0)
        size = data.get("size", 0)
        inputs = data.get("inputs", [])
        outputs = data.get("outputs", [])

        fees_btc = fees_sat / 10**8

        input_addrs = {addr for inp in inputs for addr in (inp.get("addresses") or [])}

        sent_sat = sum(
            out.get("value", 0) for out in outputs
            if not any(addr in input_addrs for addr in (out.get("addresses") or []))
        )

        embed = discord.Embed(
            title=f"{Emoji.CRYPTO.value} Bitcoin Transaction",
            description=f"[`{tx_lower}`](https://live.blockcypher.com/btc/tx/{tx_lower})",
            color=0xF7931A,
        )

        sent_btc = sent_sat / 10**8
        sent_str = f"{sent_btc:.8f} BTC"
        if price_usd:
            sent_str += f" (${sent_btc * price_usd:,.2f} USD)"
        embed.add_field(name="Amount Sent", value=sent_str, inline=False)

        def _short_addr(addr: str) -> str:
            return f"`{addr[:12]}...{addr[-4:]}`"

        def _group_by_address(items: list[dict], value_key: str) -> dict[str, int]:
            groups: dict[str, int] = {}
            for item in items:
                addrs = item.get("addresses") or []
                val = item.get(value_key) or 0
                addr = addrs[0] if addrs else "unknown"
                groups[addr] = groups.get(addr, 0) + val
            return groups

        from_groups = _group_by_address(inputs, "output_value")
        to_groups_all = _group_by_address(outputs, "value")
        to_groups = {a: v for a, v in to_groups_all.items() if a not in input_addrs}

        from_lines = [_short_addr(addr) for addr in from_groups]
        to_lines = [_short_addr(addr) for addr in to_groups]

        if from_lines:
            embed.add_field(name="From", value=_format_address_list(from_lines), inline=False)
        if to_lines:
            embed.add_field(name="To", value=_format_address_list(to_lines), inline=False)

        fees_str = f"{fees_btc:.8f} BTC"
        if price_usd:
            fees_str += f" (${fees_btc * price_usd:,.2f} USD)"
        embed.add_field(name="Fees", value=fees_str, inline=True)
        embed.add_field(name="Confirmations", value=str(confirmations), inline=True)
        embed.add_field(name="Block Height", value=str(block_height), inline=True)
        embed.add_field(name="Size", value=f"{size} bytes", inline=True)
        embed.set_footer(text="NOTE: These values are based on current price of the coin.")
        if confirmed:
            try:
                dt = datetime.fromisoformat(confirmed.replace("Z", "+00:00"))
                embed.add_field(name="Confirmed", value=f"<t:{int(dt.timestamp())}:R>", inline=False)
            except (ValueError, TypeError):
                pass

        await ctx.send(embed=embed)

    @txid.command(name="sol", description="Get information about a Solana transaction.")
    @app_commands.describe(tx_hash="The Solana transaction hash (signature)")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def sol_txid(self, ctx: commands.Context, tx_hash: str) -> None:
        await ctx.defer()
        tx_hash = tx_hash.strip()
        if not tx_hash:
            await self._send_embed(ctx, "Usage: /txid sol <tx_hash>", ephemeral=False)
            return
        if not _is_valid_sol_signature(tx_hash):
            await ctx.send("Please provide a valid Solana transaction signature.")
            return

        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTransaction",
            "params": [tx_hash, {"encoding": "json", "maxSupportedTransactionVersion": 0}],
        }

        try:
            rpc_result, price_usd = await asyncio.gather(
                self._fetch_solana_rpc_cached(
                    f"crypto:tx:sol:{tx_hash}",
                    payload,
                    ttl=_TX_CACHE_TTL,
                    validator=_is_confirmed_solana_tx_response,
                ),
                self._safe_fetch_price(self._get_price_usd("solana", _SOL_PRICE_CACHE_KEY)),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            data, status = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching the transaction.")
            return

        if status != 200 or data is None:
            await ctx.send(f"Error fetching transaction from Solana RPC (Status: {status}).")
            return

        result = data.get("result") if isinstance(data, dict) else None
        if not result:
            await ctx.send(f"Transaction `{tx_hash}` not found on Solana network.")
            return

        meta = result.get("meta") or {}
        tx_message = result.get("transaction", {}).get("message", {})
        account_keys = tx_message.get("accountKeys", [])
        pre_balances = meta.get("preBalances", [])
        post_balances = meta.get("postBalances", [])
        fee_lamports = meta.get("fee", 0)
        block_time = result.get("blockTime")
        slot = result.get("slot", 0)
        err = meta.get("err")

        if err:
            await ctx.send("❌ This transaction failed.")
            return

        sender_addr = account_keys[0] if account_keys else "unknown"

        receiver_addr = None
        received_lamports = 0
        for i, addr in enumerate(account_keys):
            if i == 0:
                continue
            if i < len(pre_balances) and i < len(post_balances):
                diff = post_balances[i] - pre_balances[i]
                if diff > 0:
                    receiver_addr = addr
                    received_lamports = diff
                    break

        if isinstance(price_usd, BaseException):
            price_usd = None

        sent_lamports = received_lamports
        sent_sol = sent_lamports / 10**9
        fees_sol = fee_lamports / 10**9

        embed = discord.Embed(
            title=f"{Emoji.CRYPTO.value} Solana Transaction",
            description=f"[`{tx_hash}`](https://solscan.io/tx/{tx_hash})",
            color=0x00FFA3,
        )

        sent_str = f"{sent_sol:.9f} SOL"
        if price_usd:
            sent_str += f" (${sent_sol * price_usd:,.2f} USD)"
        embed.add_field(name="Amount Sent", value=sent_str, inline=False)

        if sender_addr:
            embed.add_field(name="From", value=f"`{sender_addr[:12]}...{sender_addr[-4:]}`", inline=False)
        if receiver_addr:
            embed.add_field(name="To", value=f"`{receiver_addr[:12]}...{receiver_addr[-4:]}`", inline=False)

        fees_str = f"{fees_sol:.9f} SOL"
        if price_usd:
            fees_str += f" (${fees_sol * price_usd:,.2f} USD)"
        embed.add_field(name="Fees", value=fees_str, inline=True)
        embed.add_field(name="Slot", value=str(slot), inline=True)
        embed.set_footer(text="NOTE: These values are based on current price of the coin.")
        if block_time:
            embed.add_field(name="Confirmed", value=f"<t:{block_time}:R>", inline=False)

        await ctx.send(embed=embed)

    @txid.command(name="eth", description="Get information about an Ethereum transaction.")
    @app_commands.describe(tx_hash="The Ethereum transaction hash (TXID)")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def eth_txid(self, ctx: commands.Context, tx_hash: str) -> None:
        await ctx.defer()
        tx_hash = tx_hash.strip()
        if not tx_hash:
            await self._send_embed(ctx, "Usage: /txid eth <tx_hash>", ephemeral=False)
            return
        tx_hex = _normalize_evm_hash_hex(tx_hash)
        if tx_hex is None:
            await ctx.send("Please provide a valid Ethereum transaction hash.")
            return

        normalized_tx = f"0x{tx_hex}"
        url = f"https://api.blockcypher.com/v1/eth/main/txs/{normalized_tx}"
        if _BLOCKCYPHER_TOKEN:
            url += f"?token={_BLOCKCYPHER_TOKEN}"

        try:
            rpc_result, price_usd = await asyncio.gather(
                self._fetch_blockcypher_cached(
                    f"crypto:tx:eth:{tx_hex}",
                    url,
                    ttl=_TX_CACHE_TTL,
                    confirmed_only=True,
                ),
                self._safe_fetch_price(self._get_price_usd("ethereum", _ETH_PRICE_CACHE_KEY)),
                return_exceptions=True,
            )
            if isinstance(rpc_result, BaseException):
                raise rpc_result
            if isinstance(price_usd, asyncio.CancelledError):
                raise price_usd
            data, status = rpc_result
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching the transaction.")
            return

        if status == 404:
            await ctx.send(f"Transaction `{normalized_tx}` not found on Ethereum network.")
            return
        if status == 429:
            await ctx.send("⚠️ Rate limited by BlockCypher. Please try again later.")
            return
        if status != 200 or data is None:
            await ctx.send(f"Error fetching transaction from BlockCypher (Status: {status}).")
            return

        if isinstance(price_usd, BaseException):
            price_usd = None

        fees_wei = data.get("fees", 0)
        confirmations = data.get("confirmations", 0)
        confirmed = data.get("confirmed", "")
        block_height = data.get("block_height", 0)
        inputs = data.get("inputs", [])
        outputs = data.get("outputs", [])

        fees_eth = fees_wei / 10**18

        input_addrs = {addr for inp in inputs for addr in (inp.get("addresses") or [])}

        sent_wei = sum(
            out.get("value", 0) for out in outputs
            if not any(addr in input_addrs for addr in (out.get("addresses") or []))
        )

        embed = discord.Embed(
            title=f"{Emoji.CRYPTO.value} Ethereum Transaction",
            description=f"[`{normalized_tx}`](https://live.blockcypher.com/eth/tx/{tx_hex})",
            color=0x627EEA,
        )

        sent_eth = sent_wei / 10**18
        sent_str = f"{sent_eth:.8f} ETH"
        if price_usd:
            sent_str += f" (${sent_eth * price_usd:,.2f} USD)"
        embed.add_field(name="Amount Sent", value=sent_str, inline=False)

        def _short_addr(addr: str) -> str:
            return f"`{addr[:12]}...{addr[-4:]}`"

        def _group_by_address(items: list[dict], value_key: str) -> dict[str, int]:
            groups: dict[str, int] = {}
            for item in items:
                addrs = item.get("addresses") or []
                val = item.get(value_key) or 0
                addr = addrs[0] if addrs else "unknown"
                groups[addr] = groups.get(addr, 0) + val
            return groups

        from_groups = _group_by_address(inputs, "output_value")
        to_groups_all = _group_by_address(outputs, "value")
        to_groups = {a: v for a, v in to_groups_all.items() if a not in input_addrs}

        from_lines = [_short_addr(addr) for addr in from_groups]
        to_lines = [_short_addr(addr) for addr in to_groups]

        if from_lines:
            embed.add_field(name="From", value=_format_address_list(from_lines), inline=False)
        if to_lines:
            embed.add_field(name="To", value=_format_address_list(to_lines), inline=False)

        fees_str = f"{fees_eth:.8f} ETH"
        if price_usd:
            fees_str += f" (${fees_eth * price_usd:,.2f} USD)"
        embed.add_field(name="Fees", value=fees_str, inline=True)
        embed.add_field(name="Confirmations", value=str(confirmations), inline=True)
        embed.add_field(name="Block Height", value=str(block_height), inline=True)
        embed.set_footer(text="NOTE: These values are based on current price of the coin.")
        if confirmed:
            try:
                dt = datetime.fromisoformat(confirmed.replace("Z", "+00:00"))
                embed.add_field(name="Confirmed", value=f"<t:{int(dt.timestamp())}:R>", inline=False)
            except (ValueError, TypeError):
                pass

        await ctx.send(embed=embed)

    @txid.command(name="usdt-bep20", description="Get information about a USDT BEP-20 transaction on BSC.")
    @app_commands.describe(tx_hash="The BSC transaction hash")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def usdt_bep20_txid(self, ctx: commands.Context, tx_hash: str) -> None:
        await ctx.defer()
        tx_hash = tx_hash.strip()
        if not tx_hash:
            await self._send_embed(ctx, "Usage: /txid usdt-bep20 <tx_hash>", ephemeral=False)
            return

        tx_hex = _normalize_evm_hash_hex(tx_hash)
        if tx_hex is None:
            await ctx.send("Please provide a valid BSC transaction hash.")
            return
        normalized_tx = f"0x{tx_hex}"

        try:
            receipt = await self._get_bsc_tx_receipt(normalized_tx)
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching the transaction.")
            return

        if not isinstance(receipt, dict):
            await ctx.send(f"Transaction `{normalized_tx}` not found on BSC.")
            return

        logs = receipt.get("logs") or []
        transfer_log = None
        for log in logs:
            if not isinstance(log, dict):
                continue
            topics = log.get("topics") or []
            if (
                isinstance(topics, list)
                and len(topics) >= 3
                and str(log.get("address", "")).lower() == _BSC_USDT_CONTRACT.lower()
                and str(topics[0]).lower() == _ERC20_TRANSFER_TOPIC
            ):
                transfer_log = log
                break

        if transfer_log is None:
            await ctx.send(f"No USDT transfer found in transaction `{normalized_tx}`.")
            return

        topics = transfer_log.get("topics") or []
        from_addr = self._address_from_topic(str(topics[1])) or "unknown"
        to_addr = self._address_from_topic(str(topics[2])) or "unknown"
        try:
            value_raw = int(str(transfer_log.get("data", "0x0")), 16)
        except ValueError:
            value_raw = 0
        value_float = value_raw / 10**18

        try:
            gas_used = int(str(receipt.get("gasUsed", "0x0")), 16)
        except ValueError:
            gas_used = 0

        block_number = 0
        block_number_hex = receipt.get("blockNumber")
        with suppress(ValueError, TypeError):
            block_number = int(str(block_number_hex), 16)

        gas_price_hex = receipt.get("effectiveGasPrice")
        need_tx_lookup = gas_price_hex is None

        rpc_calls: list[Awaitable[object]] = [
            self._bsc_rpc_call("eth_blockNumber", []),
            self._safe_fetch_price(self._get_price_usd("tether", _USDT_PRICE_CACHE_KEY)),
        ]
        if block_number_hex:
            rpc_calls.append(self._bsc_rpc_call("eth_getBlockByNumber", [block_number_hex, False]))
        if need_tx_lookup:
            rpc_calls.append(self._get_bsc_tx(normalized_tx))

        try:
            rpc_results = await asyncio.gather(*rpc_calls, return_exceptions=True)
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred while fetching transaction details.")
            return

        for result in rpc_results:
            if isinstance(result, asyncio.CancelledError):
                raise result

        latest_block = rpc_results[0]
        if isinstance(latest_block, BaseException):
            log_exception(latest_block)
            await ctx.send("An error occurred while fetching transaction details.")
            return

        price_usd = rpc_results[1] if not isinstance(rpc_results[1], BaseException) else None

        next_idx = 2
        block_data = None
        if block_number_hex:
            raw_block = rpc_results[next_idx]
            if not isinstance(raw_block, BaseException):
                block_data = raw_block
            next_idx += 1

        tx = None
        if need_tx_lookup:
            raw_tx = rpc_results[next_idx]
            if not isinstance(raw_tx, BaseException):
                tx = raw_tx

        if gas_price_hex is None and isinstance(tx, dict):
            gas_price_hex = tx.get("gasPrice")
        try:
            gas_price = int(str(gas_price_hex or "0x0"), 16)
        except ValueError:
            gas_price = 0
        gas_fee_bnb = (gas_used * gas_price) / 10**18

        confirmations = "0"
        with suppress(ValueError, TypeError):
            confirmations = str(max(int(str(latest_block), 16) - block_number + 1, 0))

        time_stamp = None
        if isinstance(block_data, dict):
            with suppress(ValueError, TypeError):
                time_stamp = int(str(block_data.get("timestamp", "0x0")), 16)

        embed = discord.Embed(
            title=f"{Emoji.CRYPTO.value} USDT (BEP-20) Transaction",
            description=f"[{self._short_evm_value(normalized_tx)}](https://bscscan.com/tx/{normalized_tx})",
            color=0xF0B90B,
        )

        sent_str = self._format_token_amount(value_raw, 18, "USDT")
        if price_usd:
            sent_str += f" (${value_float * price_usd:,.2f} USD)"
        embed.add_field(name="Amount Sent", value=sent_str, inline=False)

        embed.add_field(name="From", value=self._short_evm_value(from_addr), inline=False)
        embed.add_field(name="To", value=self._short_evm_value(to_addr), inline=False)

        embed.add_field(name="Gas Fee", value=f"{gas_fee_bnb:.8f} BNB", inline=True)
        embed.add_field(name="Confirmations", value=str(confirmations), inline=True)
        embed.add_field(name="Block", value=str(block_number), inline=True)
        embed.set_footer(text="NOTE: These values are based on current price of the coin.")
        if time_stamp:
            embed.add_field(name="Confirmed", value=f"<t:{time_stamp}:R>", inline=False)

        await ctx.send(embed=embed)

    @commands.hybrid_command(name="price", description="Get the price of a cryptocurrency.")
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(coin="The cryptocurrency to get the price of")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def crypto_price(self, ctx: commands.Context, *, coin: str) -> None:
        await ctx.defer()
        """
        Get the price of a cryptocurrency.
        Examples: ,price btc | ,price bitcoin | ,price eth
        """
        coin = coin.lower().strip()
        coin_id = await self._get_coin_id(coin)
        if not coin_id:
            await self._send_embed(
                ctx,
                f"Could not find a coin with the name: `{coin}`",
                color=discord.Color.red(),
                ephemeral=False,
            )
            return

        coin_data = await self._get_price_details(coin_id)
        if not coin_data:
            await self._send_embed(
                ctx,
                f"Could not fetch price data for `{coin}`",
                color=discord.Color.red(),
                ephemeral=False,
            )
            return

        def format_line(symbol: str, value: float | int | None) -> str | None:
            if value is None:
                return None
            value = float(value)
            if value >= 0.01:
                return f"{symbol}{value:,.2f}"
            return f"{symbol}{value:.8f}"

        lines = [
            format_line("$", coin_data.get("usd")),
            format_line("€", coin_data.get("eur")),
            format_line("£", coin_data.get("gbp")),
            format_line("₹", coin_data.get("inr")),
        ]
        lines = [line for line in lines if line]
        if not lines:
            await self._send_embed(
                ctx,
                f"Could not fetch price data for `{coin}`",
                color=discord.Color.red(),
                ephemeral=False,
            )
            return

        change_24h = coin_data.get("usd_24h_change")
        change_str = ""
        if isinstance(change_24h, (int, float)):
            emoji = Emoji.UPSHIFT.value if change_24h >= 0 else Emoji.DOWNSHIFT.value
            change_str = f"\n\n{emoji} **24h Change:** {change_24h:+.2f}%"

        embed = discord.Embed(
            title=f"{Emoji.CRYPTO.value} Price of {coin.upper()}",
            description=" | ".join(lines) + change_str,
            color=discord.Color.green()
            if (isinstance(change_24h, (int, float)) and change_24h >= 0)
            else discord.Color.gold(),
        )
        embed.set_footer(text="Data from CoinGecko")
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="convert",
        description="Convert between currencies (crypto & fiat).",
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    @app_commands.describe(
        amount="The amount to convert",
        fromm="The currency to convert from",
        to="The currency to convert to",
    )
    async def crypto_convert(
        self,
        ctx: commands.Context,
        amount: float,
        fromm: str,
        to: str,
    ) -> None:
        await ctx.defer()
        """
        Convert between any currencies (crypto & fiat).
        Examples:
        - ,convert 100 usd inr (fiat to fiat)
        - ,convert 1 btc usd (crypto to fiat)
        - ,convert 500 usd btc (fiat to crypto)
        - ,convert 1 btc eth (crypto to crypto)
        """
        if not math.isfinite(amount) or amount <= 0:
            await ctx.send("Please provide a positive finite amount to convert.")
            return

        fromm = fromm.lower().strip()
        to = to.lower().strip()

        if fromm == to:
            await ctx.send(f"{amount:,.2f} {fromm.upper()} = {amount:,.2f} {to.upper()}")
            return

        from_is_fiat = self._is_fiat(fromm)
        to_is_fiat = self._is_fiat(to)

        try:
            if from_is_fiat and to_is_fiat:
                from_code = fromm.upper()
                to_code = to.upper()
                unit_rate, status = await self._get_frankfurter_rate(from_code, to_code)
                if unit_rate is not None:
                    result = amount * unit_rate
                    embed = discord.Embed(
                        title="Currency Conversion",
                        description=(f"**{amount:,.2f} {from_code}** = **{result:,.2f} {to_code}**"),
                        color=discord.Color.blue(),
                    )
                    embed.set_footer(text="Exchange rates from Frankfurter (ECB)")
                    await ctx.send(embed=embed)
                elif status == 404:
                    await ctx.send(f"Invalid currency code: `{from_code}` or `{to_code}`")
                else:
                    await ctx.send(f"Could not convert {from_code} to {to_code}.")
                return

            if not from_is_fiat and to_is_fiat:
                coin_id = await self._get_coin_id(fromm)
                if not coin_id:
                    await ctx.send(f"Could not find crypto: `{fromm}`")
                    return

                rate, status = await self._get_simple_price_vs(coin_id, to)
                if status == 429:
                    await ctx.send("⚠️ Rate limited. Please try again later.")
                    return
                if rate is not None:
                    result = amount * rate
                    embed = discord.Embed(
                        title="Crypto to Fiat",
                        description=(f"**{amount:,.8g} {fromm.upper()}** = **{result:,.2f} {to.upper()}**"),
                        color=discord.Color.gold(),
                    )
                    embed.set_footer(text="Data from CoinGecko")
                    await ctx.send(embed=embed)
                else:
                    await ctx.send(f"Could not get rate for {fromm.upper()} in {to.upper()}.")
                return

            if from_is_fiat and not to_is_fiat:
                coin_id = await self._get_coin_id(to)
                if not coin_id:
                    await ctx.send(f"Could not find crypto: `{to}`")
                    return

                rate, status = await self._get_simple_price_vs(coin_id, fromm)
                if status == 429:
                    await ctx.send("⚠️ Rate limited. Please try again later.")
                    return
                if rate:
                    result = amount / rate
                    result_str = f"{result:,.6f}" if result >= 1 else f"{result:.8f}"
                    embed = discord.Embed(
                        title="Fiat to Crypto",
                        description=(f"**{amount:,.2f} {fromm.upper()}** = **{result_str} {to.upper()}**"),
                        color=discord.Color.gold(),
                    )
                    embed.set_footer(text="Data from CoinGecko")
                    await ctx.send(embed=embed)
                else:
                    await ctx.send(f"Could not get rate for {to.upper()} in {fromm.upper()}.")
                return

            if not from_is_fiat and not to_is_fiat:
                from_coin_id, to_coin_id = await asyncio.gather(
                    self._get_coin_id(fromm),
                    self._get_coin_id(to),
                )

                if not from_coin_id:
                    await ctx.send(f"Could not find crypto: `{fromm}`")
                    return
                if not to_coin_id:
                    await ctx.send(f"Could not find crypto: `{to}`")
                    return

                prices, status = await self._get_simple_prices_usd([from_coin_id, to_coin_id])
                if status == 429:
                    await ctx.send("⚠️ Rate limited. Please try again later.")
                    return
                from_usd = prices.get(from_coin_id)
                to_usd = prices.get(to_coin_id)

                if from_usd and to_usd:
                    result = (amount * from_usd) / to_usd
                    result_str = f"{result:,.6f}" if result >= 1 else f"{result:.8f}"
                    embed = discord.Embed(
                        title="Crypto to Crypto",
                        description=(f"**{amount:,.8g} {fromm.upper()}** = **{result_str} {to.upper()}**"),
                        color=discord.Color.purple(),
                    )
                    embed.add_field(
                        name="Rate",
                        value=f"1 {fromm.upper()} = {from_usd / to_usd:.8g} {to.upper()}",
                        inline=False,
                    )
                    embed.set_footer(text="Data from CoinGecko (via USD)")
                    await ctx.send(embed=embed)
                else:
                    await ctx.send("Could not get USD prices for one or both coins.")
                return
        except Exception as exc:
            log_exception(exc)
            await ctx.send("An error occurred during conversion.")


    # addy helpers

    def _addy_cache_key(self, user_id: int) -> str:
        return f"addy:{user_id}"

    def _invalidate_addy_cache(self, user_id: int) -> None:
        cache.delete(self._addy_cache_key(user_id))

    async def _get_user_addresses(self, user_id: int) -> dict[str, str]:
        key = self._addy_cache_key(user_id)

        async def _fetch() -> dict[str, str]:
            cursor = await self.addy_conn.execute(
                "SELECT coin, address FROM addresses WHERE user_id = ?",
                (user_id,),
            )
            rows = await cursor.fetchall()
            return {row[0]: row[1] for row in rows}

        return await cache.get_or_set_async(key, _fetch, ttl=300)  # type: ignore[return-value]

    async def _set_user_address(self, user_id: int, coin: str, address: str) -> None:
        await self.addy_conn.execute(
            "INSERT OR REPLACE INTO addresses (user_id, coin, address) VALUES (?, ?, ?)",
            (user_id, coin, address),
        )
        await self.addy_conn.commit()
        self._invalidate_addy_cache(user_id)

    # /addy group

    @commands.hybrid_group(
        name="addy",
        description="Manage your saved crypto addresses",
        invoke_without_command=True,
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def addy(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is not None:
            return
        addresses = await self._get_user_addresses(ctx.author.id)
        if not addresses:
            await self._send_embed(
                ctx,
                "You have no saved addresses.\n"
                "Use `/addy set <network> <addy>` to add one.",
                ephemeral=False,
            )
            return
        lines = [f"**{coin.upper()}:** `{addr}`" for coin, addr in sorted(addresses.items())]
        embed = discord.Embed(
            title=f"{Emoji.CRYPTO.value} Your saved addresses",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        embed.set_footer(
            text="Use /addy set <network> <addy> to update",
        )
        await ctx.send(embed=embed)

    @addy.command(name="set", description="Save one of your crypto addresses")
    @app_commands.describe(network="The network to save", addy="Your crypto address")
    @app_commands.choices(network=CRYPTO_NETWORK_CHOICES)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def addy_set(self, ctx: commands.Context, network: str, *, addy: str) -> None:
        network = network.value if isinstance(network, app_commands.Choice) else network
        network = network.strip().lower()
        network_data = CRYPTO_NETWORK_BY_VALUE.get(network)
        if not network_data:
            await self._send_embed(ctx, "Please choose a supported network.", ephemeral=True)
            return

        addy = addy.strip()
        if not addy:
            await self._send_embed(ctx, f"Please provide a {network_data.name} address.", ephemeral=False)
            return

        await self._set_user_address(ctx.author.id, network, addy)
        await self._send_embed(
            ctx,
            f"Your {network_data.name} address has been saved: `{addy}`",
            ephemeral=True,
        )

    # /addy get lookup

    async def _addy_lookup(self, ctx: commands.Context, network: str, display: str) -> None:
        addresses = await self._get_user_addresses(ctx.author.id)
        addr = addresses.get(network)
        if not addr:
            await self._send_embed(
                ctx,
                f"You have no saved {display} address.\nUse `/addy set {network} <addy>` to add one.",
                ephemeral=True,
            )
            return
        await self._send_embed(
            ctx,
            f"{addr}",
            ephemeral=False,
        )

    @addy.command(name="get", description="Get one of your saved crypto addresses")
    @app_commands.describe(network="The network to show")
    @app_commands.choices(network=CRYPTO_NETWORK_CHOICES)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def addy_get(self, ctx: commands.Context, network: str) -> None:
        network = network.value if isinstance(network, app_commands.Choice) else network
        network = network.strip().lower()
        network_data = CRYPTO_NETWORK_BY_VALUE.get(network)
        if not network_data:
            await self._send_embed(ctx, "Please choose a supported network.", ephemeral=True)
            return
        await self._addy_lookup(ctx, network, network_data.name)


async def setup(bot: Amenity) -> None:
    await bot.add_cog(Crypto(bot))
