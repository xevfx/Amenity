from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from api.http import close_http_session, create_http_session, fetch_json
from api.log import log_exception
from api.users import fetch_user_cached
from core.cache import cache
from core.checks import has_premium, premium_required
from core.database import DATA_DIR, database

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from core.amenity import Amenity

logger = logging.getLogger(__name__)

_SOL_NETWORK = "sol"
_USDT_BEP20_NETWORK = "usdt-bep20"
_NETWORK_LABELS = {
    _SOL_NETWORK: "Solana (SOL)",
    _USDT_BEP20_NETWORK: "USDT (BEP-20)",
}
_NETWORK_CHOICES = [
    app_commands.Choice(name="Solana (SOL)", value=_SOL_NETWORK),
    app_commands.Choice(name="USDT (BEP-20)", value=_USDT_BEP20_NETWORK),
]

_BSC_USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
_ERC20_BALANCE_OF_SELECTOR = "70a08231"
_SOL_PRICE_CACHE_KEY = "sol:usd_price"
_USDT_PRICE_CACHE_KEY = "usdt:usd_price"

_BASE58_ALPHABET = frozenset("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")

MAX_WATCH_USERS = 10
POLL_INTERVAL_MINUTES = 2
_MAX_SIGNATURES_PER_POLL = 10
_MAX_TRANSFERS_HEX = "0x14"  # 20 transfers
_MAX_SEEN_PER_WATCH = 100
_PRICE_CACHE_TTL = 60
_MAX_TX_FETCH_MISSES = 5
_MAX_SEED_BACKOFF_TICKS = 8
_NETWORK_CONCURRENCY = 3
_RPC_TIMEOUT = aiohttp.ClientTimeout(total=15)


def _helius_rpc_url() -> str | None:
    key = os.getenv("HELIUS_API_KEY", "").strip()
    if not key:
        return None
    return f"https://mainnet.helius-rpc.com/?api-key={key}"


def _alchemy_bsc_url() -> str | None:
    key = os.getenv("ALCHEMY_API_KEY", "").strip()
    if not key:
        return None
    return f"https://bnb-mainnet.g.alchemy.com/v2/{key}"


def _is_evm_address(address: str) -> bool:
    return address.startswith("0x") and len(address) == 42 and all(ch in _HEX_CHARS for ch in address[2:])


def _is_sol_address(address: str) -> bool:
    return 32 <= len(address) <= 44 and all(ch in _BASE58_ALPHABET for ch in address)


def _validate_and_normalize_address(network: str, address: str) -> str | None:
    cleaned = address.strip()
    if network == _USDT_BEP20_NETWORK:
        return cleaned.lower() if _is_evm_address(cleaned) else None
    if network == _SOL_NETWORK:
        return cleaned if _is_sol_address(cleaned) else None
    return None


def _short_address(address: str) -> str:
    if len(address) <= 16:
        return f"`{address}`"
    return f"`{address[:8]}...{address[-6:]}`"


def _format_decimal_amount(amount: Decimal, symbol: str, *, max_decimals: int = 6) -> str:
    quant = Decimal(10) ** -max_decimals
    text = f"{amount.quantize(quant):,.{max_decimals}f}".rstrip("0").rstrip(".")
    if not text or text == "-0":
        text = "0"
    return f"{text} {symbol}"


def _parse_iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    with suppress(ValueError):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


def _extract_account_key(entry: object) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("pubkey"), str):
        return entry["pubkey"]
    return None


def _parse_sol_incoming_tx(tx_result: dict[str, Any], target_address: str) -> dict[str, Any] | None:
    """Extract incoming native SOL received by target_address from a getTransaction result."""
    meta = tx_result.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return None

    message = (tx_result.get("transaction") or {}).get("message") or {}
    account_keys: list[str] = []
    for entry in message.get("accountKeys") or []:
        key = _extract_account_key(entry)
        if key is not None:
            account_keys.append(key)

    loaded_addresses = meta.get("loadedAddresses")
    if isinstance(loaded_addresses, dict):
        for group in ("writable", "readonly"):
            for entry in loaded_addresses.get(group) or []:
                key = _extract_account_key(entry)
                if key is not None:
                    account_keys.append(key)

    if target_address not in account_keys:
        return None

    target_index = account_keys.index(target_address)
    pre_balances = meta.get("preBalances") or []
    post_balances = meta.get("postBalances") or []
    if target_index >= len(pre_balances) or target_index >= len(post_balances):
        return None

    delta_lamports = int(post_balances[target_index]) - int(pre_balances[target_index])
    if delta_lamports <= 0:
        return None

    sender: str | None = None
    largest_outflow = 0
    for idx, key in enumerate(account_keys):
        if key == target_address or idx >= len(pre_balances) or idx >= len(post_balances):
            continue
        diff = int(post_balances[idx]) - int(pre_balances[idx])
        if diff < largest_outflow:
            largest_outflow = diff
            sender = key

    block_time = tx_result.get("blockTime")
    timestamp = datetime.fromtimestamp(block_time, tz=UTC) if isinstance(block_time, int | float) else None

    return {
        "amount": Decimal(delta_lamports) / Decimal(10**9),
        "balance": Decimal(int(post_balances[target_index])) / Decimal(10**9),
        "symbol": "SOL",
        "sender": sender,
        "timestamp": timestamp,
    }


def _parse_alchemy_transfer(transfer: dict[str, Any]) -> dict[str, Any] | None:
    """Extract an incoming ERC-20 transfer from an alchemy_getAssetTransfers item."""
    tx_hash = transfer.get("hash")
    if not isinstance(tx_hash, str) or not tx_hash:
        return None

    amount: Decimal | None = None
    raw_contract = transfer.get("rawContract")
    if isinstance(raw_contract, dict):
        raw_value = raw_contract.get("value")
        raw_decimal = raw_contract.get("decimal")
        if isinstance(raw_value, str) and raw_value.startswith("0x") and isinstance(raw_decimal, str):
            with suppress(ValueError, InvalidOperation):
                decimals = int(raw_decimal, 16) if raw_decimal.startswith("0x") else int(raw_decimal)
                amount = Decimal(int(raw_value, 16)) / (Decimal(10) ** decimals)

    if amount is None:
        value = transfer.get("value")
        if isinstance(value, int | float) and not isinstance(value, bool):
            with suppress(InvalidOperation):
                amount = Decimal(str(value))

    if amount is None or amount <= 0:
        return None

    block_num_raw = transfer.get("blockNum")
    block_num: int | None = None
    if isinstance(block_num_raw, str):
        with suppress(ValueError):
            block_num = int(block_num_raw, 16) if block_num_raw.startswith("0x") else int(block_num_raw)

    unique_id = transfer.get("uniqueId")
    tx_ref = unique_id if isinstance(unique_id, str) and unique_id else f"{tx_hash}:{block_num or 0}:{amount}"
    metadata = transfer.get("metadata")
    timestamp = _parse_iso_timestamp(metadata.get("blockTimestamp")) if isinstance(metadata, dict) else None
    sender = transfer.get("from")

    return {
        "tx_ref": tx_ref,
        "tx_hash": tx_hash,
        "block_num": block_num,
        "amount": amount,
        "symbol": "USDT",
        "sender": sender if isinstance(sender, str) and sender else None,
        "timestamp": timestamp,
    }


def _build_tx_embed(
    *,
    network: str,
    address: str,
    tx_hash: str,
    amount: Decimal,
    symbol: str,
    usd_price: float | None,
    sender: str | None,
    timestamp: datetime | None,
    balance: Decimal | None = None,
) -> discord.Embed:
    usd_value = amount * Decimal(str(usd_price)) if usd_price is not None else None
    if network == _SOL_NETWORK:
        title = "Incoming SOL Received"
        color = 0x00FFA3
        tx_url = f"https://solscan.io/tx/{tx_hash}"
        addr_url = f"https://solscan.io/account/{address}"
        max_decimals = 6
    else:
        title = "Incoming USDT (BEP-20) Received"
        color = 0xF0B90B
        tx_url = f"https://bscscan.com/tx/{tx_hash}"
        addr_url = f"https://bscscan.com/address/{address}"
        max_decimals = 2

    amount_text = _format_decimal_amount(amount, symbol, max_decimals=max_decimals)
    headline = f"**+${usd_value:,.2f} USD** ({amount_text})" if usd_value is not None else f"**+{amount_text}**"
    embed = discord.Embed(title=title, description=headline, color=color, timestamp=timestamp)
    embed.add_field(name="Wallet", value=f"[{_short_address(address)}]({addr_url})", inline=True)
    if sender:
        embed.add_field(name="From", value=_short_address(sender), inline=True)
    if balance is not None:
        balance_text = _format_decimal_amount(balance, symbol, max_decimals=max_decimals)
        balance_value = (
            f"**${balance * Decimal(str(usd_price)):,.2f} USD** ({balance_text})"
            if usd_price is not None
            else balance_text
        )
        embed.add_field(name="Balance", value=balance_value, inline=True)
    embed.add_field(name="Transaction", value=f"[View on explorer]({tx_url})", inline=False)
    embed.set_footer(text=_NETWORK_LABELS.get(network, network.upper()))
    return embed


class _RateLimitedError(Exception):
    """Raised when an RPC provider returns HTTP 429 for the current tick."""


class _InFlightRead:
    __slots__ = ("done", "error", "retry", "value")

    def __init__(self) -> None:
        self.done = asyncio.Event()
        self.value: Any = None
        self.error: BaseException | None = None
        self.retry = False


class CryptoNotify(commands.Cog):
    display_name = "Crypto Alerts"
    group_name = "Crypto"

    def __init__(self, bot: commands.Bot, *, db_path: Path = DATA_DIR / "crypto_notify.db") -> None:
        self.bot = bot
        self.db_path = db_path
        self.aiohttp = create_http_session(timeout=_RPC_TIMEOUT)
        self._sol_tx_misses: dict[tuple[int, str], int] = {}
        self._seed_backoff: dict[int, tuple[int, int]] = {}

    def _prune_sol_tx_misses(self, watch_id: int, keep_sigs: set[str]) -> None:
        if not self._sol_tx_misses:
            return
        for key in [k for k in self._sol_tx_misses if k[0] == watch_id and k[1] not in keep_sigs]:
            self._sol_tx_misses.pop(key, None)

    def _clear_watch_retry_state(self, watch_id: int) -> None:
        self._seed_backoff.pop(watch_id, None)
        self._prune_sol_tx_misses(watch_id, set())

    def _should_attempt_seed(self, watch_id: int) -> bool:
        state = self._seed_backoff.get(watch_id)
        if state is None:
            return True
        backoff, remaining = state
        if remaining > 0:
            self._seed_backoff[watch_id] = (backoff, remaining - 1)
            return False
        return True

    def _record_seed_failure(self, watch_id: int) -> None:
        state = self._seed_backoff.get(watch_id)
        next_backoff = 1 if state is None else min(state[0] * 2, _MAX_SEED_BACKOFF_TICKS)
        self._seed_backoff[watch_id] = (next_backoff, next_backoff)

    async def _read_cached(
        self,
        read_cache: dict[Any, Any] | None,
        key: tuple[object, ...],
        loader: Callable[[], Awaitable[object]],
    ) -> object:
        if read_cache is None:
            return await loader()
        while True:
            if key in read_cache:
                entry = read_cache[key]
                if isinstance(entry, _InFlightRead):
                    await entry.done.wait()
                    if entry.retry:
                        continue
                    if entry.error is not None:
                        raise entry.error
                    return entry.value
                return entry

            inflight = _InFlightRead()
            read_cache[key] = inflight
            try:
                value = await loader()
            except asyncio.CancelledError:
                inflight.retry = True
                if read_cache.get(key) is inflight:
                    read_cache.pop(key, None)
                inflight.done.set()
                raise
            except BaseException as exc:
                inflight.error = exc
                if read_cache.get(key) is inflight:
                    read_cache.pop(key, None)
                inflight.done.set()
                raise
            inflight.value = value
            read_cache[key] = value
            inflight.done.set()
            return value

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with database(self.db_path) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tx_watches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    network TEXT NOT NULL,
                    address TEXT NOT NULL,
                    last_cursor TEXT,
                    last_balance TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(user_id, network)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tx_watch_seen (
                    watch_id INTEGER NOT NULL,
                    tx_ref TEXT NOT NULL,
                    seen_at INTEGER NOT NULL,
                    PRIMARY KEY (watch_id, tx_ref),
                    FOREIGN KEY (watch_id) REFERENCES tx_watches(id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tx_watch_seen_watch_seen_at ON tx_watch_seen (watch_id, seen_at)"
            )

    async def cog_unload(self) -> None:
        self.poll_watches.cancel()
        task = self.poll_watches.get_task()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        await close_http_session(self.aiohttp)

    def _list_all_watches(self) -> list[dict[str, Any]]:
        with database(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, user_id, network, address, last_cursor, last_balance FROM tx_watches ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def _list_user_watches(self, user_id: int) -> list[dict[str, Any]]:
        with database(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, network, address, last_cursor, updated_at FROM tx_watches "
                "WHERE user_id = ? ORDER BY network",
                (user_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def _upsert_watch_row(self, user_id: int, network: str, address: str) -> tuple[int | None, str, int | None]:
        """Insert or update a watch. Returns (watch_id, status, cleared_watch_id)."""
        now = int(time.time())
        with database(self.db_path, immediate=True) as conn:
            existing = conn.execute(
                "SELECT id, address FROM tx_watches WHERE user_id = ? AND network = ?",
                (user_id, network),
            ).fetchone()
            if existing is not None:
                watch_id = int(existing["id"])
                cleared_watch_id: int | None = None
                if existing["address"] != address:
                    conn.execute(
                        """
                        UPDATE tx_watches
                        SET address = ?, last_cursor = NULL, last_balance = NULL, updated_at = ?
                        WHERE id = ?
                        """,
                        (address, now, watch_id),
                    )
                    conn.execute("DELETE FROM tx_watch_seen WHERE watch_id = ?", (watch_id,))
                    cleared_watch_id = watch_id
                return watch_id, "ok", cleared_watch_id

            user_has_any = conn.execute(
                "SELECT 1 FROM tx_watches WHERE user_id = ? LIMIT 1",
                (user_id,),
            ).fetchone()
            if user_has_any is None:
                distinct_users = conn.execute("SELECT COUNT(DISTINCT user_id) FROM tx_watches").fetchone()[0]
                if distinct_users >= MAX_WATCH_USERS:
                    return None, "limit", None

            cursor = conn.execute(
                """
                INSERT INTO tx_watches (user_id, network, address, last_cursor, last_balance, created_at, updated_at)
                VALUES (?, ?, ?, NULL, NULL, ?, ?)
                """,
                (user_id, network, address, now, now),
            )
            return int(cursor.lastrowid), "ok", None

    def _upsert_watch(self, user_id: int, network: str, address: str) -> tuple[int | None, str]:
        """Insert or update a watch. Returns (watch_id, status) where status is 'ok' or 'limit'."""
        watch_id, status, _ = self._upsert_watch_row(user_id, network, address)
        return watch_id, status

    def _remove_watch_row(self, user_id: int, network: str) -> int | None:
        with database(self.db_path, immediate=True) as conn:
            row = conn.execute(
                "SELECT id FROM tx_watches WHERE user_id = ? AND network = ?",
                (user_id, network),
            ).fetchone()
            if row is None:
                return None
            watch_id = int(row["id"])
            conn.execute("DELETE FROM tx_watch_seen WHERE watch_id = ?", (watch_id,))
            conn.execute("DELETE FROM tx_watches WHERE id = ?", (watch_id,))
            return watch_id

    def _remove_watch(self, user_id: int, network: str) -> bool:
        return self._remove_watch_row(user_id, network) is not None

    def _get_seen_refs(self, watch_id: int) -> set[str]:
        with database(self.db_path) as conn:
            rows = conn.execute(
                "SELECT tx_ref FROM tx_watch_seen WHERE watch_id = ?",
                (watch_id,),
            ).fetchall()
        return {str(row["tx_ref"]) for row in rows}

    def _save_watch_state(
        self,
        watch_id: int,
        *,
        last_cursor: str | None = None,
        last_balance: str | None = None,
        seen_refs: list[str] | None = None,
    ) -> None:
        now = int(time.time())
        with database(self.db_path, immediate=True) as conn:
            updates: list[str] = ["updated_at = ?"]
            params: list[Any] = [now]
            if last_cursor is not None:
                updates.append("last_cursor = ?")
                params.append(last_cursor)
            if last_balance is not None:
                updates.append("last_balance = ?")
                params.append(last_balance)
            params.append(watch_id)
            conn.execute(f"UPDATE tx_watches SET {', '.join(updates)} WHERE id = ?", params)

            if seen_refs:
                conn.executemany(
                    "INSERT OR IGNORE INTO tx_watch_seen (watch_id, tx_ref, seen_at) VALUES (?, ?, ?)",
                    [(watch_id, ref, now) for ref in seen_refs],
                )
                conn.execute(
                    """
                    DELETE FROM tx_watch_seen
                    WHERE watch_id = ?
                      AND tx_ref NOT IN (
                          SELECT tx_ref FROM tx_watch_seen
                          WHERE watch_id = ?
                          ORDER BY seen_at DESC, rowid DESC
                          LIMIT ?
                      )
                    """,
                    (watch_id, watch_id, _MAX_SEEN_PER_WATCH),
                )

    async def _is_user_entitled(self, user_id: int) -> bool:
        if user_id == getattr(self.bot, "owner_id", None):
            return True
        owner_ids = getattr(self.bot, "owner_ids", None)
        if owner_ids and user_id in owner_ids:
            return True
        return has_premium(user_id)

    async def _rpc_post(self, url: str, method: str, params: list[Any]) -> object:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        async with self.aiohttp.post(url, json=payload, timeout=_RPC_TIMEOUT) as response:
            if response.status == 429:
                raise _RateLimitedError(f"{method} returned HTTP 429")
            if response.status != 200:
                logger.warning("RPC %s returned HTTP %s", method, response.status)
                return None
            data = await response.json()
        if not isinstance(data, dict) or data.get("error"):
            if isinstance(data, dict) and data.get("error"):
                logger.warning("RPC %s error: %s", method, data["error"])
            return None
        return data.get("result")

    async def _get_price_usd(self, coin_id: str, cache_key: str, *, binance_symbol: str | None = None) -> float | None:
        async def _load() -> float | None:
            cg_url = f"https://api.coingecko.com/api/v3/simple/price?ids={coin_id}&vs_currencies=usd"
            data, status = await fetch_json(self.aiohttp, cg_url, timeout=_RPC_TIMEOUT)
            if status == 200 and isinstance(data, dict) and isinstance(data.get(coin_id), dict):
                raw_price = data[coin_id].get("usd")
                if isinstance(raw_price, int | float) and not isinstance(raw_price, bool):
                    return float(raw_price)

            if binance_symbol:
                bn_url = f"https://api.binance.com/api/v3/ticker/price?symbol={binance_symbol}"
                data, status = await fetch_json(self.aiohttp, bn_url, timeout=_RPC_TIMEOUT)
                if status == 200 and isinstance(data, dict) and "price" in data:
                    with suppress(ValueError, TypeError):
                        return float(data["price"])
            return None

        return await cache.get_or_set_async(
            cache_key,
            _load,
            ttl=_PRICE_CACHE_TTL,
            cache_if=lambda value: isinstance(value, int | float),
        )

    async def _send_dm_notification(self, user_id: int, embed: discord.Embed) -> bool:
        """Send a DM. Return True if handled (delivered or permanently undeliverable)."""
        try:
            user = await fetch_user_cached(self.bot, user_id)
            if user is None:
                return True
            await user.send(embed=embed)
            return True
        except (discord.Forbidden, discord.NotFound):
            return True
        except discord.HTTPException as exc:
            logger.warning("Failed to DM user %s for crypto alert: %s", user_id, exc)
            return exc.status < 500
        except Exception as exc:
            log_exception(exc)
            return False

    async def _seed_sol_watch(
        self, watch_id: int, address: str, read_cache: dict[Any, Any] | None = None
    ) -> bool:
        url = _helius_rpc_url()
        if not url:
            return False
        params = {"limit": _MAX_SIGNATURES_PER_POLL, "commitment": "finalized"}
        result = await self._read_cached(
            read_cache,
            (_SOL_NETWORK, "getSignaturesForAddress", address, ""),
            lambda: self._rpc_post(url, "getSignaturesForAddress", [address, params]),
        )
        if not isinstance(result, list):
            return False
        sigs = [
            item["signature"] for item in result if isinstance(item, dict) and isinstance(item.get("signature"), str)
        ]
        latest = sigs[0] if sigs else ""
        await asyncio.to_thread(self._save_watch_state, watch_id, last_cursor=latest, seen_refs=sigs)
        return True

    async def _seed_usdt_watch(
        self, watch_id: int, address: str, read_cache: dict[Any, Any] | None = None
    ) -> bool:
        url = _alchemy_bsc_url()
        if not url:
            return False
        block_hex = await self._read_cached(
            read_cache,
            (_USDT_BEP20_NETWORK, "eth_blockNumber"),
            lambda: self._rpc_post(url, "eth_blockNumber", []),
        )
        if not isinstance(block_hex, str) or not block_hex.startswith("0x"):
            return False
        try:
            seed_block = int(block_hex, 16)
        except ValueError:
            return False

        call_data = f"0x{_ERC20_BALANCE_OF_SELECTOR}{address[2:].lower().rjust(64, '0')}"
        balance_hex = await self._read_cached(
            read_cache,
            (_USDT_BEP20_NETWORK, "eth_call", address, "balanceOf"),
            lambda: self._rpc_post(url, "eth_call", [{"to": _BSC_USDT_CONTRACT, "data": call_data}, "latest"]),
        )
        if not isinstance(balance_hex, str) or not balance_hex.startswith("0x"):
            return False
        raw_balance = str(int(balance_hex, 16))

        transfers_res = await self._read_cached(
            read_cache,
            (_USDT_BEP20_NETWORK, address, 0),
            lambda: self._rpc_post(
                url,
                "alchemy_getAssetTransfers",
                [
                    {
                        "fromBlock": "0x0",
                        "toBlock": "latest",
                        "toAddress": address,
                        "contractAddresses": [_BSC_USDT_CONTRACT],
                        "category": ["erc20"],
                        "order": "desc",
                        "maxCount": _MAX_TRANSFERS_HEX,
                        "excludeZeroValue": True,
                        "withMetadata": True,
                    }
                ],
            ),
        )
        if not isinstance(transfers_res, dict):
            return False
        transfers = transfers_res.get("transfers") or []
        seen_refs: list[str] = []
        max_block = 0
        has_block = False
        for item in transfers:
            if not isinstance(item, dict):
                continue
            parsed = _parse_alchemy_transfer(item)
            if not parsed:
                continue
            seen_refs.append(parsed["tx_ref"])
            if parsed["block_num"] is not None:
                max_block = max(max_block, parsed["block_num"])
                has_block = True

        cursor_block = max_block if has_block else seed_block
        await asyncio.to_thread(
            self._save_watch_state,
            watch_id,
            last_cursor=str(cursor_block),
            last_balance=raw_balance,
            seen_refs=seen_refs,
        )
        return True

    async def _check_sol_watch(
        self, watch: dict[str, Any], read_cache: dict[Any, Any] | None = None
    ) -> None:
        url = _helius_rpc_url()
        if not url:
            return
        watch_id = int(watch["id"])
        user_id = int(watch["user_id"])
        address = str(watch["address"])
        last_cursor = watch["last_cursor"]

        if last_cursor is None:
            if not self._should_attempt_seed(watch_id):
                return
            if await self._seed_sol_watch(watch_id, address, read_cache=read_cache):
                self._seed_backoff.pop(watch_id, None)
            else:
                self._record_seed_failure(watch_id)
            return

        sig_params: dict[str, Any] = {"limit": _MAX_SIGNATURES_PER_POLL, "commitment": "finalized"}
        if last_cursor:
            sig_params["until"] = last_cursor

        result = await self._read_cached(
            read_cache,
            (_SOL_NETWORK, "getSignaturesForAddress", address, last_cursor),
            lambda: self._rpc_post(url, "getSignaturesForAddress", [address, sig_params]),
        )
        if not isinstance(result, list) and last_cursor:
            fallback_params = {"limit": _MAX_SIGNATURES_PER_POLL, "commitment": "finalized"}
            result = await self._read_cached(
                read_cache,
                (_SOL_NETWORK, "getSignaturesForAddress", address, ""),
                lambda: self._rpc_post(url, "getSignaturesForAddress", [address, fallback_params]),
            )
        if not isinstance(result, list):
            return
        if not result:
            self._prune_sol_tx_misses(watch_id, set())
            return

        candidate_entries: list[dict[str, Any]] = []
        for entry in result:
            if not isinstance(entry, dict):
                continue
            sig = entry.get("signature")
            if not isinstance(sig, str) or not sig:
                continue
            if sig == last_cursor:
                break
            candidate_entries.append(entry)

        if not candidate_entries:
            self._prune_sol_tx_misses(watch_id, set())
            return

        seen = await asyncio.to_thread(self._get_seen_refs, watch_id)
        new_entries: list[dict[str, Any]] = []
        for entry in candidate_entries:
            if str(entry["signature"]) in seen:
                break
            new_entries.append(entry)

        if self._sol_tx_misses:
            self._prune_sol_tx_misses(watch_id, {str(entry["signature"]) for entry in new_entries})

        if not new_entries:
            return

        # Process oldest -> newest so DMs arrive in chronological order.
        new_entries.reverse()
        price_usd: float | None = None
        price_loaded = False
        handled_refs: list[str] = []
        latest_handled: str | None = None

        for entry in new_entries:
            sig = str(entry["signature"])
            if entry.get("err") is not None:
                handled_refs.append(sig)
                latest_handled = sig
                continue

            tx_result = await self._read_cached(
                read_cache,
                (_SOL_NETWORK, "getTransaction", sig),
                lambda s=sig: self._rpc_post(
                    url,
                    "getTransaction",
                    [s, {"encoding": "json", "maxSupportedTransactionVersion": 0}],
                ),
            )
            if not isinstance(tx_result, dict):
                miss_key = (watch_id, sig)
                misses = self._sol_tx_misses.get(miss_key, 0) + 1
                if misses < _MAX_TX_FETCH_MISSES:
                    self._sol_tx_misses[miss_key] = misses
                    # Stop advancing cursor past a signature we couldn't fetch yet.
                    break
                self._sol_tx_misses.pop(miss_key, None)
                logger.warning(
                    "Skipping SOL signature %s for watch %s after %s consecutive misses",
                    sig,
                    watch_id,
                    misses,
                )
                handled_refs.append(sig)
                latest_handled = sig
                continue

            self._sol_tx_misses.pop((watch_id, sig), None)
            parsed = _parse_sol_incoming_tx(tx_result, address)
            if parsed is not None:
                if not price_loaded:
                    price_usd = await self._get_price_usd("solana", _SOL_PRICE_CACHE_KEY, binance_symbol="SOLUSDT")
                    price_loaded = True
                embed = _build_tx_embed(
                    network=_SOL_NETWORK,
                    address=address,
                    tx_hash=sig,
                    amount=parsed["amount"],
                    symbol=parsed["symbol"],
                    usd_price=price_usd,
                    sender=parsed["sender"],
                    timestamp=parsed["timestamp"],
                    balance=parsed["balance"],
                )
                if not await self._send_dm_notification(user_id, embed):
                    break

            handled_refs.append(sig)
            latest_handled = sig

        if handled_refs:
            await asyncio.to_thread(
                self._save_watch_state,
                watch_id,
                last_cursor=latest_handled,
                seen_refs=handled_refs,
            )

    async def _check_usdt_watch(
        self, watch: dict[str, Any], read_cache: dict[Any, Any] | None = None
    ) -> None:
        url = _alchemy_bsc_url()
        if not url:
            return
        watch_id = int(watch["id"])
        user_id = int(watch["user_id"])
        address = str(watch["address"])
        last_cursor = watch["last_cursor"]
        last_balance = watch["last_balance"]

        if last_cursor is None or last_balance is None:
            if not self._should_attempt_seed(watch_id):
                return
            if await self._seed_usdt_watch(watch_id, address, read_cache=read_cache):
                self._seed_backoff.pop(watch_id, None)
            else:
                self._record_seed_failure(watch_id)
            return

        call_data = f"0x{_ERC20_BALANCE_OF_SELECTOR}{address[2:].lower().rjust(64, '0')}"
        balance_hex = await self._read_cached(
            read_cache,
            (_USDT_BEP20_NETWORK, "eth_call", address, "balanceOf"),
            lambda: self._rpc_post(url, "eth_call", [{"to": _BSC_USDT_CONTRACT, "data": call_data}, "latest"]),
        )
        if not isinstance(balance_hex, str) or not balance_hex.startswith("0x"):
            return
        current_balance = str(int(balance_hex, 16))
        if current_balance == last_balance:
            return

        try:
            from_block_int = max(0, int(last_cursor))
        except ValueError:
            from_block_int = 0

        transfers_res = await self._read_cached(
            read_cache,
            (_USDT_BEP20_NETWORK, address, from_block_int),
            lambda: self._rpc_post(
                url,
                "alchemy_getAssetTransfers",
                [
                    {
                        "fromBlock": hex(from_block_int),
                        "toBlock": "latest",
                        "toAddress": address,
                        "contractAddresses": [_BSC_USDT_CONTRACT],
                        "category": ["erc20"],
                        "order": "desc",
                        "maxCount": _MAX_TRANSFERS_HEX,
                        "excludeZeroValue": True,
                        "withMetadata": True,
                    }
                ],
            ),
        )
        if not isinstance(transfers_res, dict):
            return

        seen = await asyncio.to_thread(self._get_seen_refs, watch_id)
        parsed_new: list[dict[str, Any]] = []
        for item in transfers_res.get("transfers") or []:
            if not isinstance(item, dict):
                continue
            parsed = _parse_alchemy_transfer(item)
            if not parsed or parsed["tx_ref"] in seen:
                continue
            parsed_new.append(parsed)

        if not parsed_new:
            # Balance likely decreased (outgoing transfer), so save the new balance.
            await asyncio.to_thread(self._save_watch_state, watch_id, last_balance=current_balance)
            return

        # Oldest -> newest for chronological DM delivery.
        parsed_new.sort(key=lambda item: (item["block_num"] or 0, item["tx_ref"]))
        usdt_price = await self._get_price_usd("tether", _USDT_PRICE_CACHE_KEY)
        effective_price = usdt_price if usdt_price is not None else 1.0

        handled_refs: list[str] = []
        max_block = from_block_int
        all_handled = True

        for tx in parsed_new:
            embed = _build_tx_embed(
                network=_USDT_BEP20_NETWORK,
                address=address,
                tx_hash=tx["tx_hash"],
                amount=tx["amount"],
                symbol=tx["symbol"],
                usd_price=effective_price,
                sender=tx["sender"],
                timestamp=tx["timestamp"],
            )
            if not await self._send_dm_notification(user_id, embed):
                all_handled = False
                break
            handled_refs.append(tx["tx_ref"])
            if tx["block_num"] is not None:
                max_block = max(max_block, tx["block_num"])

        if handled_refs:
            await asyncio.to_thread(
                self._save_watch_state,
                watch_id,
                last_cursor=str(max_block),
                last_balance=current_balance if all_handled else None,
                seen_refs=handled_refs,
            )

    @tasks.loop(minutes=POLL_INTERVAL_MINUTES)
    async def poll_watches(self) -> None:
        watches = await asyncio.to_thread(self._list_all_watches)
        if not watches:
            return

        read_cache: dict[Any, Any] = {}
        semaphores = {
            _SOL_NETWORK: asyncio.Semaphore(_NETWORK_CONCURRENCY),
            _USDT_BEP20_NETWORK: asyncio.Semaphore(_NETWORK_CONCURRENCY),
        }
        rate_limited = {
            _SOL_NETWORK: False,
            _USDT_BEP20_NETWORK: False,
        }

        async def _poll_one(watch: dict[str, Any]) -> None:
            network = str(watch["network"])
            sem = semaphores.get(network)
            if sem is None or rate_limited.get(network, False):
                return
            if not await self._is_user_entitled(int(watch["user_id"])):
                return

            async with sem:
                if rate_limited.get(network, False):
                    return
                try:
                    if network == _SOL_NETWORK:
                        await self._check_sol_watch(watch, read_cache=read_cache)
                    elif network == _USDT_BEP20_NETWORK:
                        await self._check_usdt_watch(watch, read_cache=read_cache)
                except _RateLimitedError:
                    logger.warning("Rate limited while polling %s watches; backing off until next cycle.", network)
                    rate_limited[network] = True
                except Exception as exc:
                    log_exception(exc)

        await asyncio.gather(*(_poll_one(watch) for watch in watches))

    @poll_watches.before_loop
    async def _before_poll_watches(self) -> None:
        await self.bot.wait_until_ready()

    async def _reply_embed(
        self,
        ctx: commands.Context,
        description: str,
        *,
        title: str | None = None,
        color: discord.Color = discord.Color.blurple(),
        ephemeral: bool = True,
    ) -> None:
        embed = discord.Embed(title=title, description=description, color=color)
        await ctx.reply(embed=embed, ephemeral=ephemeral, mention_author=False)

    @commands.hybrid_group(
        name="notify",
        description="Get DM alerts when you receive SOL or USDT (BEP-20).",
        invoke_without_command=True,
    )
    @app_commands.allowed_installs(guilds=False, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @premium_required()
    async def notify(self, ctx: commands.Context) -> None:
        if ctx.invoked_subcommand is not None:
            return
        await self._send_watch_list(ctx)

    async def _send_watch_list(self, ctx: commands.Context) -> None:
        watches = await asyncio.to_thread(self._list_user_watches, ctx.author.id)
        if not watches:
            await self._reply_embed(
                ctx,
                "You aren't watching any wallets yet.\n"
                "Use `/notify add <network> <address>` to start receiving DM alerts.",
                title="Transaction Alerts",
            )
            return

        lines = [
            f"**{_NETWORK_LABELS.get(w['network'], w['network'].upper())}:** `{w['address']}`"
            + (" *(syncing)*" if w["last_cursor"] is None else "")
            for w in watches
        ]
        embed = discord.Embed(
            title="Your Transaction Alerts",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Checks every {POLL_INTERVAL_MINUTES} minutes • Alerts sent via DM")
        await ctx.reply(embed=embed, ephemeral=True, mention_author=False)

    @notify.command(name="add", description="Watch a SOL or USDT (BEP-20) wallet for incoming transactions.")
    @app_commands.choices(network=_NETWORK_CHOICES)
    @app_commands.describe(
        network="The network to monitor (SOL or USDT BEP-20).",
        address="Your wallet address to watch.",
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @premium_required()
    async def notify_add(self, ctx: commands.Context, network: str, *, address: str) -> None:
        network_value = network.value if isinstance(network, app_commands.Choice) else network
        network_value = network_value.strip().lower()
        if network_value not in _NETWORK_LABELS:
            await self._reply_embed(ctx, "Choose either `sol` or `usdt-bep20`.", color=discord.Color.red())
            return

        if network_value == _SOL_NETWORK and not _helius_rpc_url():
            await self._reply_embed(
                ctx,
                "Solana notifications are not configured yet (`HELIUS_API_KEY` is missing).",
                color=discord.Color.red(),
            )
            return
        if network_value == _USDT_BEP20_NETWORK and not _alchemy_bsc_url():
            await self._reply_embed(
                ctx,
                "USDT (BEP-20) notifications are not configured yet (`ALCHEMY_API_KEY` is missing).",
                color=discord.Color.red(),
            )
            return

        normalized = _validate_and_normalize_address(network_value, address)
        if not normalized:
            await self._reply_embed(
                ctx,
                f"That doesn't look like a valid {_NETWORK_LABELS[network_value]} address.",
                color=discord.Color.red(),
            )
            return

        await ctx.defer(ephemeral=True)
        watch_id, status, cleared_watch_id = await asyncio.to_thread(
            self._upsert_watch_row, ctx.author.id, network_value, normalized
        )
        if status == "limit" or watch_id is None:
            await self._reply_embed(
                ctx,
                f"All {MAX_WATCH_USERS} premium alert slots are currently in use. Try again later.",
                color=discord.Color.red(),
            )
            return
        if cleared_watch_id is not None:
            self._clear_watch_retry_state(cleared_watch_id)

        seeded = False
        try:
            if network_value == _SOL_NETWORK:
                seeded = await self._seed_sol_watch(watch_id, normalized)
            else:
                seeded = await self._seed_usdt_watch(watch_id, normalized)
        except (_RateLimitedError, TimeoutError, aiohttp.ClientError) as exc:
            logger.warning("Deferred baseline sync for %s watch %s: %s", network_value, watch_id, exc)
        except Exception as exc:
            log_exception(exc)

        note = (
            f"I'll DM you for new incoming transactions (checked every {POLL_INTERVAL_MINUTES} minutes)."
            if seeded
            else "Watch saved; baseline sync will finish on the next check before sending alerts."
        )
        await self._reply_embed(
            ctx,
            f"Now watching **{_NETWORK_LABELS[network_value]}**: `{normalized}`\n{note}",
            title="Transaction Alerts Enabled",
            color=discord.Color.green(),
        )

    @notify.command(name="remove", description="Stop watching a wallet for incoming transactions.")
    @app_commands.choices(network=_NETWORK_CHOICES)
    @app_commands.describe(network="The network to stop watching.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    @premium_required()
    async def notify_remove(self, ctx: commands.Context, network: str) -> None:
        network_value = network.value if isinstance(network, app_commands.Choice) else network
        network_value = network_value.strip().lower()
        if network_value not in _NETWORK_LABELS:
            await self._reply_embed(ctx, "Choose either `sol` or `usdt-bep20`.", color=discord.Color.red())
            return

        removed_watch_id = await asyncio.to_thread(self._remove_watch_row, ctx.author.id, network_value)
        if removed_watch_id is None:
            await self._reply_embed(
                ctx,
                f"You don't have an active {_NETWORK_LABELS[network_value]} alert.",
                color=discord.Color.red(),
            )
            return
        self._clear_watch_retry_state(removed_watch_id)
        await self._reply_embed(
            ctx,
            f"Stopped watching your **{_NETWORK_LABELS[network_value]}** wallet.",
            title="Transaction Alerts Disabled",
            color=discord.Color.green(),
        )

    @notify.command(name="list", description="List your active transaction alert wallets.")
    @commands.cooldown(1, 5, commands.BucketType.user)
    @premium_required()
    async def notify_list(self, ctx: commands.Context) -> None:
        await self._send_watch_list(ctx)


async def setup(bot: Amenity) -> None:
    cog = CryptoNotify(bot)
    await asyncio.to_thread(cog._init_db)
    await bot.add_cog(cog)
    cog.poll_watches.start()
