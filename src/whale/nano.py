"""
Gheezy Crypto - Nano (XNO) Whale Tracker

Отслеживание крупных транзакций в сети Nano через JSON-RPC узла.
Nano — собственный layer-1 блокчейн: комиссий нет, адрес имеет вид
nano_<60 символов>, минимальная единица — raw (1 XNO = 10^30 raw).
Публичный узел по умолчанию: https://node.somenano.com/proxy (ключ не нужен).
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

import aiohttp
import structlog

from config import settings

logger = structlog.get_logger()

# Nano JSON-RPC (POST, поле action)
NANO_RPC_URL = "https://node.somenano.com/proxy"

# 1 XNO = 10^30 raw
RAW_PER_XNO = Decimal(10) ** 30

# Алфавит адресов Nano (base32)
NANO_ALPHABET = "13456789abcdefghijkmnopqrstuwxyz"


def validate_nano_address(address: str) -> bool:
    """Проверка адреса Nano по алфавиту и контрольной сумме BLAKE2b."""
    if not isinstance(address, str):
        return False
    if address.startswith("nano_"):
        body = address[5:]
    elif address.startswith("xrb_"):
        body = address[4:]
    else:
        return False
    if len(body) != 60 or any(c not in NANO_ALPHABET for c in body):
        return False

    def decode(chars: str) -> int:
        value = 0
        for c in chars:
            value = value * 32 + NANO_ALPHABET.index(c)
        return value

    account, checksum = body[:52], body[52:]
    if account[0] not in ("1", "3"):
        return False
    key = (decode(account) & ((1 << 256) - 1)).to_bytes(32, "big")
    digest = hashlib.blake2b(key, digest_size=5).digest()[::-1]
    expected = "".join(
        NANO_ALPHABET[(int.from_bytes(digest, "big") >> shift) & 31]
        for shift in range(35, -1, -5)
    )
    return checksum == expected


@dataclass
class NanoTransaction:
    """Транзакция в сети Nano."""

    tx_hash: str
    from_address: str
    to_address: str
    amount_xno: Decimal
    value_usd: float
    timestamp: Optional[datetime] = None
    confirmed: bool = False

    @property
    def primary_from(self) -> str:
        return self.from_address

    @property
    def primary_to(self) -> str:
        return self.to_address

    @property
    def from_label(self) -> Optional[str]:
        return None

    @property
    def to_label(self) -> Optional[str]:
        return None


class NanoTracker:
    """Трекер крупных XNO переводов через RPC узла Nano."""

    def __init__(self):
        self.rpc_url = getattr(settings, "nano_rpc_url", "") or NANO_RPC_URL
        self.min_value_usd = settings.whale_min_transaction
        accounts = getattr(settings, "nano_tracked_accounts", "") or ""
        self.accounts = [a.strip() for a in accounts.split(",") if a.strip()]
        self._session: Optional[aiohttp.ClientSession] = None
        self._xno_price: float = 0.0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _rpc(self, action: str, **params) -> dict:
        """Вызов JSON-RPC узла Nano (POST, поле action)."""
        session = await self._get_session()
        payload = {"action": action, **params}
        timeout = aiohttp.ClientTimeout(total=15)
        async with session.post(self.rpc_url, json=payload, timeout=timeout) as response:
            if response.status != 200:
                logger.error(f"Nano RPC error: {response.status}")
                return {}
            return await response.json()

    async def _update_xno_price(self) -> None:
        """Обновление цены XNO через CoinGecko (id nano)."""
        try:
            session = await self._get_session()
            url = "https://api.coingecko.com/api/v3/simple/price"
            params = {"ids": "nano", "vs_currencies": "usd"}
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.get(url, params=params, timeout=timeout) as response:
                if response.status == 200:
                    data = await response.json()
                    price = data.get("nano", {}).get("usd")
                    if price:
                        self._xno_price = float(price)
        except Exception as e:
            logger.warning(f"Failed to update XNO price: {e}")

    async def get_account_transactions(
        self, account: str, limit: int = 50
    ) -> list[NanoTransaction]:
        """Подтверждённые send-блоки аккаунта через account_history/blocks_info."""
        history = await self._rpc("account_history", account=account, count=limit)
        hashes = [
            item.get("hash")
            for item in history.get("history", [])
            if item.get("type") == "send" and item.get("hash")
        ]
        if not hashes:
            return []

        info = await self._rpc("blocks_info", hashes=hashes, json_block="true")
        blocks = info.get("blocks", {})
        transactions = []
        for tx_hash in hashes:
            block = blocks.get(tx_hash) or {}
            contents = block.get("contents") or {}
            # Узел отдаёт confirmed строкой "true"/"false"
            if str(block.get("confirmed")).lower() != "true" or block.get("subtype") != "send":
                continue
            raw = block.get("amount")
            to_address = contents.get("link_as_account")
            # local_timestamp - время, когда узел увидел блок (секунды Unix).
            # Для старых блоков (до 2019 г.) узел может вернуть "0": это не свежий перевод,
            # пропускаем его, иначе он сохранился бы и показался с текущим временем.
            local_ts = str(block.get("local_timestamp") or "")
            if not (local_ts.isdigit() and int(local_ts) > 0):
                continue
            timestamp = datetime.fromtimestamp(int(local_ts), tz=timezone.utc)
            if raw is None or not to_address:
                continue
            # Точное деление на 10^30 без потери точности (raw до 39 цифр)
            amount_xno = Decimal(str(raw)).scaleb(-30)
            value_usd = float(amount_xno) * self._xno_price
            if value_usd < self.min_value_usd:
                continue
            transactions.append(
                NanoTransaction(
                    tx_hash=tx_hash,
                    from_address=account,
                    to_address=to_address,
                    amount_xno=amount_xno,
                    value_usd=value_usd,
                    timestamp=timestamp,
                    confirmed=True,
                )
            )
        return transactions

    async def get_large_transactions(
        self, accounts: Optional[list[str]] = None, limit: int = 20
    ) -> list[NanoTransaction]:
        """Крупные XNO транзакции по настроенным аккаунтам (NANO_TRACKED_ACCOUNTS)."""
        await self._update_xno_price()
        targets = accounts if accounts is not None else self.accounts
        if not targets:
            logger.warning("Nano tracked accounts not configured")
            return []

        transactions: list[NanoTransaction] = []
        for account in targets:
            if not validate_nano_address(account):
                logger.warning(f"Invalid Nano address: {account}")
                continue
            transactions.extend(await self.get_account_transactions(account))

        seen: set[str] = set()
        unique = []
        for tx in sorted(transactions, key=lambda x: x.value_usd, reverse=True):
            if tx.tx_hash not in seen:
                seen.add(tx.tx_hash)
                unique.append(tx)
                if len(unique) >= limit:
                    break
        return unique
