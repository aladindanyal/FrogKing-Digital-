"""Phase 7B & 7C Automatic Payment Verifiers.

Phase 7B:
- BinancePayVerifier: verifies Binance Pay UID transfers via Read-Only Spot/Pay API
- BybitUidVerifier: verifies Bybit Internal UID transfers via Read-Only v5 API

Phase 7C:
- UsdtBep20Verifier: verifies BEP20 USDT transfers on BNB Smart Chain via JSON-RPC (no paid API key required)
- UsdtTrc20Verifier: verifies TRC20 USDT transfers on TRON via TronGrid REST (optional TRONGRID_API_KEY)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import logging
import re
import time
from typing import Optional
from urllib.parse import urlencode

import aiohttp

from bot.database.models.main import PaymentIntent, PaymentProviderSettings
from bot.misc.env import EnvKeys
from bot.misc.services.payment_core import (
    BasePaymentVerifier,
    VerificationResult,
    register_payment_verifier,
)

logger = logging.getLogger(__name__)

# Official USDT smart contract addresses
BSC_USDT_CONTRACT = "0x55d398326f99059ff775485246999027b3197955"  # 18 decimals
TRON_USDT_CONTRACT_HEX = "a614f803b6fd780986a42c78ec9c7f77e6ded13c"  # TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t (6 decimals)

# Standard ERC20 / TRC20 Transfer(address indexed from, address indexed to, uint256 value) topic0
TRANSFER_TOPIC_HEX = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_MAP = {ch: idx for idx, ch in enumerate(_BASE58_ALPHABET)}


def tron_base58_to_hex20(address: str) -> Optional[str]:
    """Decode a TRON Base58Check address (T...) to its lowercase 20-byte hex address (without 0x41 prefix)."""
    try:
        num = 0
        for ch in address.strip():
            if ch not in _BASE58_MAP:
                return None
            num = num * 58 + _BASE58_MAP[ch]
        raw = num.to_bytes(25, "big")
        payload, checksum = raw[:21], raw[21:]
        digest = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
        if checksum != digest or payload[0] != 0x41:
            return None
        return payload[1:].hex().lower()
    except Exception:
        return None


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Phase 7B: Binance Pay UID Verifier (Read-Only API)
# ---------------------------------------------------------------------------


class BinancePayVerifier(BasePaymentVerifier):
    provider_key = "binance_pay"
    base_url = "https://api.binance.com"

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        api_key = EnvKeys.BINANCE_API_KEY
        api_secret = EnvKeys.BINANCE_API_SECRET
        if not api_key or not api_secret:
            return VerificationResult(
                status="not_configured",
                reason="Binance Read-Only API keys (BINANCE_API_KEY / BINANCE_API_SECRET) are not configured in .env.",
            )

        ref = tx_reference.strip()
        ts_ms = int(time.time() * 1000)
        created_utc = _ensure_utc(intent.created_at) or datetime.now(timezone.utc)
        start_ms = int((created_utc - timedelta(minutes=15)).timestamp() * 1000)

        params = {"startTime": start_ms, "limit": 100, "timestamp": ts_ms}
        query = urlencode(params)
        sig = hmac.new(api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
        url = f"{self.base_url}/sapi/v1/pay/transactions?{query}&signature={sig}"

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.get(url, headers={"X-MBX-APIKEY": api_key}) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        logger.warning(f"Binance Pay API error {resp.status}: {body[:200]}")
                        return VerificationResult(status="rejected", reason="Binance API temporarily unavailable. Please try again.")
                    payload = await resp.json()
        except Exception as exc:
            logger.error(f"Binance Pay API request failed: {exc}")
            return VerificationResult(status="rejected", reason="Network error contacting Binance API. Please try again.")

        records = payload.get("data") or []
        for rec in records:
            order_id = str(rec.get("orderId") or "").strip()
            tx_id = str(rec.get("transactionId") or "").strip()
            if ref not in (order_id, tx_id):
                continue

            currency = str(rec.get("currency") or "").upper()
            if currency != "USDT":
                return VerificationResult(status="rejected", reason=f"Expected USDT transfer, found {currency}.")

            raw_amt = Decimal(str(rec.get("amount") or "0"))
            # Incoming transfers in Binance Pay have positive amount
            if raw_amt <= 0:
                return VerificationResult(status="rejected", reason="Matching transaction is not an incoming payment.")

            return VerificationResult(
                status="confirmed",
                received_amount=raw_amt.quantize(Decimal("0.01")),
                confirmations=1,
                reason="Verified via Binance Pay API.",
            )

        return VerificationResult(
            status="rejected",
            reason="Binance Pay Order ID not found in recent incoming USDT transfers. Wait 10 seconds and try again.",
        )


# ---------------------------------------------------------------------------
# Phase 7B: Bybit Internal UID Verifier (Read-Only v5 API)
# ---------------------------------------------------------------------------


class BybitUidVerifier(BasePaymentVerifier):
    provider_key = "bybit_uid"
    base_url = "https://api.bybit.com"

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        api_key = EnvKeys.BYBIT_API_KEY
        api_secret = EnvKeys.BYBIT_API_SECRET
        if not api_key or not api_secret:
            return VerificationResult(
                status="not_configured",
                reason="Bybit Read-Only API keys (BYBIT_API_KEY / BYBIT_API_SECRET) are not configured in .env.",
            )

        ref = tx_reference.strip()
        ts_ms = str(int(time.time() * 1000))
        recv_window = "5000"
        created_utc = _ensure_utc(intent.created_at) or datetime.now(timezone.utc)
        start_ms = int((created_utc - timedelta(minutes=15)).timestamp() * 1000)

        query = urlencode({"coin": "USDT", "startTime": start_ms, "limit": 50})
        sign_payload = f"{ts_ms}{api_key}{recv_window}{query}"
        sig = hmac.new(api_secret.encode("utf-8"), sign_payload.encode("utf-8"), hashlib.sha256).hexdigest()

        headers = {
            "X-BAPI-API-KEY": api_key,
            "X-BAPI-SIGN": sig,
            "X-BAPI-TIMESTAMP": ts_ms,
            "X-BAPI-RECV-WINDOW": recv_window,
        }
        url = f"{self.base_url}/v5/asset/deposit/query-internal-record?{query}"

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        return VerificationResult(status="rejected", reason="Bybit API temporarily unavailable. Please try again.")
                    payload = await resp.json()
        except Exception as exc:
            logger.error(f"Bybit API request failed: {exc}")
            return VerificationResult(status="rejected", reason="Network error contacting Bybit API. Please try again.")

        if payload.get("retCode") != 0:
            logger.warning(f"Bybit API retCode={payload.get('retCode')}: {payload.get('retMsg')}")
            return VerificationResult(status="rejected", reason="Bybit API verification error. Please try again.")

        rows = (payload.get("result") or {}).get("rows") or []
        for row in rows:
            tx_id = str(row.get("txID") or row.get("id") or "").strip()
            if tx_id != ref:
                continue

            status_code = int(row.get("status") or 0)
            if status_code == 1:
                return VerificationResult(status="pending", reason="Bybit internal transfer is still processing. Try again shortly.")
            if status_code != 2:
                return VerificationResult(status="rejected", reason="Bybit internal transfer did not succeed.")

            amt = Decimal(str(row.get("amount") or "0"))
            if amt <= 0:
                return VerificationResult(status="rejected", reason="Invalid transfer amount.")

            return VerificationResult(
                status="confirmed",
                received_amount=amt.quantize(Decimal("0.01")),
                confirmations=1,
                reason="Verified via Bybit API.",
            )

        return VerificationResult(
            status="rejected",
            reason="Bybit Transaction ID not found in recent incoming USDT transfers. Wait a moment and try again.",
        )


# ---------------------------------------------------------------------------
# Phase 7C: USDT BEP20 (BNB Smart Chain) On-Chain Verifier (Public JSON-RPC)
# ---------------------------------------------------------------------------


class UsdtBep20Verifier(BasePaymentVerifier):
    provider_key = "usdt_bep20"

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        tx_hash = tx_reference.strip()
        if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
            return VerificationResult(
                status="rejected",
                reason="Invalid BSC TX hash format. It must start with 0x followed by 64 hex characters.",
            )

        dest = (intent.destination or provider_settings.destination or "").strip().lower()
        if not (dest.startswith("0x") and len(dest) == 42):
            return VerificationResult(status="not_configured", reason="BEP20 receiving address is not configured properly.")
        dest_no_prefix = dest[2:]

        rpc_url = EnvKeys.BSC_RPC_URL
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.post(
                    rpc_url,
                    json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash]},
                ) as resp:
                    receipt_data = await resp.json()

                receipt = receipt_data.get("result")
                if not receipt:
                    return VerificationResult(
                        status="pending",
                        reason="Transaction not confirmed on BSC yet. Please wait 10–15 seconds and send the TxID again.",
                    )

                if receipt.get("status") != "0x1":
                    return VerificationResult(status="rejected", reason="BSC transaction failed on-chain.")

                # Parse USDT BEP20 Transfer logs directed to our destination wallet
                total_raw = 0
                for log in receipt.get("logs") or []:
                    addr = str(log.get("address") or "").lower()
                    topics = log.get("topics") or []
                    if addr != BSC_USDT_CONTRACT or len(topics) < 3:
                        continue
                    topic0 = str(topics[0]).lower().removeprefix("0x")
                    if topic0 != TRANSFER_TOPIC_HEX:
                        continue
                    to_addr = str(topics[2]).lower().removeprefix("0x")[-40:]
                    if to_addr != dest_no_prefix:
                        continue
                    val_hex = str(log.get("data") or "0x0")
                    total_raw += int(val_hex, 16)

                if total_raw <= 0:
                    return VerificationResult(
                        status="rejected",
                        reason="No BEP20 USDT transfer to our wallet address was found in this transaction.",
                    )

                # Check confirmation count
                tx_block = int(receipt.get("blockNumber", "0x0"), 16)
                async with http.post(
                    rpc_url,
                    json={"jsonrpc": "2.0", "id": 2, "method": "eth_blockNumber", "params": []},
                ) as blk_resp:
                    blk_data = await blk_resp.json()
                latest_block = int(blk_data.get("result", "0x0"), 16)
                confirmations = max(0, latest_block - tx_block + 1)

                req_conf = max(0, int(provider_settings.required_confirmations))
                if confirmations < req_conf:
                    return VerificationResult(
                        status="pending",
                        confirmations=confirmations,
                        reason=f"Transaction has {confirmations}/{req_conf} BSC confirmations. Please retry in a few seconds.",
                    )

                amount_usdt = (Decimal(total_raw) / Decimal(10**18)).quantize(Decimal("0.01"))
                return VerificationResult(
                    status="confirmed",
                    received_amount=amount_usdt,
                    confirmations=confirmations,
                    reason="Verified on BNB Smart Chain (BEP20).",
                )
        except Exception as exc:
            logger.error(f"BSC RPC verification error: {exc}")
            return VerificationResult(status="rejected", reason="Error connecting to BSC network. Please try again.")


# ---------------------------------------------------------------------------
# Phase 7C: USDT TRC20 (TRON) On-Chain Verifier (TronGrid REST)
# ---------------------------------------------------------------------------


class UsdtTrc20Verifier(BasePaymentVerifier):
    provider_key = "usdt_trc20"

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        tx_id = tx_reference.strip().removeprefix("0x")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", tx_id):
            return VerificationResult(
                status="rejected",
                reason="Invalid TRON TxID format. It must be 64 hex characters.",
            )

        dest = (intent.destination or provider_settings.destination or "").strip()
        dest_hex20 = tron_base58_to_hex20(dest)
        if not dest_hex20:
            return VerificationResult(status="not_configured", reason="TRC20 receiving address is not configured properly.")

        base_url = EnvKeys.TRONGRID_API_URL.rstrip("/")
        headers = {"Content-Type": "application/json"}
        if EnvKeys.TRONGRID_API_KEY:
            headers["TRON-PRO-API-KEY"] = EnvKeys.TRONGRID_API_KEY

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.post(
                    f"{base_url}/wallet/gettransactioninfobyid",
                    json={"value": tx_id},
                    headers=headers,
                ) as resp:
                    info = await resp.json()

                if not info or not info.get("id"):
                    return VerificationResult(
                        status="pending",
                        reason="Transaction not confirmed on TRON yet. Please wait 10–20 seconds and send the TxID again.",
                    )

                receipt_result = (info.get("receipt") or {}).get("result")
                if receipt_result != "SUCCESS":
                    return VerificationResult(status="rejected", reason="TRON transaction did not succeed on-chain.")

                # Parse TRC20 USDT Transfer logs directed to our destination wallet
                total_raw = 0
                for log in info.get("log") or []:
                    contract_hex = str(log.get("address") or "").lower().removeprefix("0x")
                    if contract_hex.startswith("41") and len(contract_hex) == 42:
                        contract_hex = contract_hex[2:]
                    topics = log.get("topics") or []
                    if contract_hex != TRON_USDT_CONTRACT_HEX or len(topics) < 3:
                        continue
                    topic0 = str(topics[0]).lower().removeprefix("0x")
                    if topic0 != TRANSFER_TOPIC_HEX:
                        continue
                    to_hex20 = str(topics[2]).lower().removeprefix("0x")[-40:]
                    if to_hex20 != dest_hex20:
                        continue
                    data_hex = str(log.get("data") or "0")
                    total_raw += int(data_hex, 16)

                if total_raw <= 0:
                    return VerificationResult(
                        status="rejected",
                        reason="No TRC20 USDT transfer to our wallet address was found in this transaction.",
                    )

                tx_block = int(info.get("blockNumber") or 0)
                async with http.post(f"{base_url}/wallet/getnowblock", json={}, headers=headers) as blk_resp:
                    now_block = await blk_resp.json()
                latest_block = int(((now_block.get("block_header") or {}).get("raw_data") or {}).get("number") or 0)
                confirmations = max(0, latest_block - tx_block + 1) if tx_block and latest_block else 0

                req_conf = max(0, int(provider_settings.required_confirmations))
                if confirmations < req_conf:
                    return VerificationResult(
                        status="pending",
                        confirmations=confirmations,
                        reason=f"Transaction has {confirmations}/{req_conf} TRON confirmations. Please retry in a few seconds.",
                    )

                amount_usdt = (Decimal(total_raw) / Decimal(10**6)).quantize(Decimal("0.01"))
                return VerificationResult(
                    status="confirmed",
                    received_amount=amount_usdt,
                    confirmations=confirmations,
                    reason="Verified on TRON (TRC20).",
                )
        except Exception as exc:
            logger.error(f"TronGrid verification error: {exc}")
            return VerificationResult(status="rejected", reason="Error connecting to TRON network. Please try again.")


def register_all_payment_verifiers() -> None:
    """Register all Phase 7B & 7C automatic verifiers into Payment Core."""
    register_payment_verifier(BinancePayVerifier())
    register_payment_verifier(BybitUidVerifier())
    register_payment_verifier(UsdtBep20Verifier())
    register_payment_verifier(UsdtTrc20Verifier())
