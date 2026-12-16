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
import base64
import hashlib
import hmac
import logging
import re
import struct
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
POLYGON_USDT_CONTRACT = "0xc2132d05d31c914a87c6611c10748aeb04b58e8f"  # 6 decimals
TRON_USDT_CONTRACT_HEX = "a614f803b6fd780986a42c78ec9c7f77e6ded13c"  # TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t (6 decimals)
TON_USDT_JETTON_RAW = "0:b113a994b5024a16719f69139328eb759596c38a25f59028b146fecdc3621dfe"  # EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs (6 decimals)

# Standard ERC20 / TRC20 Transfer(address indexed from, address indexed to, uint256 value) topic0
TRANSFER_TOPIC_HEX = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_MAP = {ch: idx for idx, ch in enumerate(_BASE58_ALPHABET)}


def _crc16_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def ton_address_to_raw(address: str) -> Optional[str]:
    """Normalize any TON address (EQ..., UQ..., kQ..., 0Q..., or raw 0:<64hex>) to canonical '<wc>:<64hex>'."""
    s = (address or "").strip()
    if not s:
        return None
    m_raw = re.fullmatch(r"(-?\d+):([0-9a-fA-F]{64})", s)
    if m_raw:
        return f"{int(m_raw.group(1))}:{m_raw.group(2).lower()}"
    try:
        b64 = s.replace("-", "+").replace("_", "/")
        pad = (-len(b64)) % 4
        decoded = base64.b64decode(b64 + ("=" * pad), validate=True)
        if len(decoded) != 36:
            return None
        crc_expected = int.from_bytes(decoded[34:36], "big")
        if _crc16_xmodem(decoded[:34]) != crc_expected:
            return None
        wc = struct.unpack("b", decoded[1:2])[0]
        if wc not in (0, -1):
            return None
        return f"{wc}:{decoded[2:34].hex().lower()}"
    except Exception:
        return None


def _extract_evm_tx_hash(ref: str) -> Optional[str]:
    """Extract 0x<64hex> transaction hash from a raw hash or BscScan/Polygonscan URL."""
    s = (ref or "").strip()
    m = re.search(r"(0x[0-9a-fA-F]{64})", s)
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"[0-9a-fA-F]{64}", s):
        return "0x" + s.lower()
    return None


def _extract_ton_tx_hash(ref: str) -> Optional[str]:
    """Extract canonical 64-char hex TON transaction hash from hex, base64/base64url, or Tonviewer/Tonscan URL."""
    s = (ref or "").strip()
    if not s:
        return None
    # Strip URL prefix if customer pasted tonviewer.com/transaction/... or tonscan.org/tx/...
    if "://" in s or "/" in s:
        s = s.rstrip("/").split("/")[-1].split("?")[0].strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", s):
        return s.lower()
    if 42 <= len(s) <= 48:
        try:
            b64 = s.replace("-", "+").replace("_", "/")
            pad = (-len(b64)) % 4
            raw = base64.b64decode(b64 + ("=" * pad), validate=True)
            if len(raw) == 32:
                return raw.hex().lower()
        except Exception:
            return None
    return None


def encrypt_provider_secret(plain: str) -> str:
    """Encrypt an API key/secret using configured DATA_ENCRYPTION_KEY_V*.

    Fails closed when encryption is configured and encryption fails; only falls
    back to plaintext when encryption is intentionally unconfigured (dev/tests).
    """
    clean = (plain or "").strip()
    if not clean:
        return ""
    if clean.startswith("enc:v"):
        return clean
    from bot.misc import encryption

    if encryption.is_configured():
        res = encryption.encrypt_text(clean)
        return f"enc:v{res['version']}:{res['ciphertext']}"
    return clean


def decrypt_provider_secret(stored: Optional[str]) -> str:
    """Decrypt a stored provider API key/secret (supports both enc:vN:... and legacy plaintext)."""
    raw = (stored or "").strip()
    if not raw:
        return ""
    if raw.startswith("enc:v"):
        try:
            from bot.misc import encryption
            _, rest = raw.split("enc:v", 1)
            ver_str, cipher = rest.split(":", 1)
            return encryption.decrypt_text(cipher, int(ver_str))
        except Exception as exc:
            logger.error(f"Failed to decrypt provider API credential: {exc}")
            return ""
    return raw


def resolve_provider_api_credentials(
    provider_settings: PaymentProviderSettings,
    env_key: str,
    env_secret: str,
) -> tuple[str, str]:
    """Resolve Read-Only API Key & Secret from Payment Center DB first, then .env fallback."""
    db_key = decrypt_provider_secret(getattr(provider_settings, "api_key_encrypted", None))
    db_secret = decrypt_provider_secret(getattr(provider_settings, "api_secret_encrypted", None))
    key = db_key or (env_key or "").strip()
    secret = db_secret or (env_secret or "").strip()
    return key, secret


def resolve_cryptobot_token(provider_settings: PaymentProviderSettings) -> str:
    """Resolve @CryptoBot (Crypto Pay) API token from encrypted api_secret_encrypted, legacy destination, or .env."""
    enc_secret = decrypt_provider_secret(getattr(provider_settings, "api_secret_encrypted", None))
    if enc_secret:
        return enc_secret
    dest = (getattr(provider_settings, "destination", None) or "").strip()
    if dest and dest.upper() not in ("ENV", "CONFIGURED"):
        decrypted = decrypt_provider_secret(dest)
        if decrypted:
            return decrypted
    return (EnvKeys.CRYPTO_PAY_TOKEN or "").strip()


async def create_cryptobot_invoice(
    *,
    provider_settings: PaymentProviderSettings,
    amount_usd: Decimal,
    description: str,
    payload: str,
    expires_in: int = 1800,
) -> tuple[bool, str, Optional[dict]]:
    """Create a 1-tap @CryptoBot (Crypto Pay API) invoice supporting USDT/TON/BTC/LTC/USDC/ETH/BNB/TRX."""
    token = resolve_cryptobot_token(provider_settings)
    if not token:
        return False, "CryptoBot API Token is not configured in Payment Center.", None

    api_base = (EnvKeys.CRYPTOBOT_API_URL or "https://pay.crypt.bot/api").rstrip("/")
    body = {
        "currency_type": "fiat",
        "fiat": "USD",
        "accepted_assets": "USDT,TON,BTC,LTC,USDC,ETH,BNB,TRX",
        "amount": f"{Decimal(str(amount_usd)).quantize(Decimal('0.01'))}",
        "description": (description or "FrogKing Digital Payment")[:1024],
        "payload": (payload or "")[:4096],
        "expires_in": min(max(300, int(expires_in)), 2678400),
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
            async with http.post(
                f"{api_base}/createInvoice",
                json=body,
                headers={"Crypto-Pay-API-Token": token},
            ) as resp:
                data = await resp.json()
    except Exception as exc:
        logger.error(f"CryptoBot createInvoice network error: {exc}")
        return False, "Could not reach CryptoBot API right now. Please try again.", None

    if not data.get("ok") or not data.get("result"):
        err_name = ((data.get("error") or {}).get("name") or "API_ERROR") if isinstance(data, dict) else "API_ERROR"
        logger.warning(f"CryptoBot createInvoice rejected: {data}")
        return False, f"CryptoBot error ({err_name}). Check your API token in Payment Center.", None

    res = data["result"]
    inv_id = str(res.get("invoice_id") or "")
    pay_url = str(res.get("bot_invoice_url") or res.get("pay_url") or res.get("mini_app_invoice_url") or "")
    if not inv_id or not pay_url:
        return False, "CryptoBot returned an incomplete invoice response.", None
    return True, "", {"invoice_id": inv_id, "pay_url": pay_url}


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


def _is_tx_stale(tx_ts_seconds: Optional[float | int], intent: PaymentIntent, max_skew_seconds: int = 120) -> bool:
    """Return True if a transaction timestamp is missing or older than intent.created_at - max_skew_seconds."""
    created_utc = _ensure_utc(getattr(intent, "created_at", None))
    if created_utc is None:
        return False
    if tx_ts_seconds is None:
        return True
    try:
        ts_val = float(tx_ts_seconds)
    except (TypeError, ValueError):
        return True
    if ts_val <= 0:
        return True
    return ts_val < (created_utc.timestamp() - max_skew_seconds)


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
        api_key, api_secret = resolve_provider_api_credentials(
            provider_settings, EnvKeys.BINANCE_API_KEY, EnvKeys.BINANCE_API_SECRET
        )
        if not api_key or not api_secret:
            return VerificationResult(
                status="not_configured",
                reason="Binance Read-Only API Key & Secret are not configured yet (set them in Payment Center or .env).",
            )

        ref = tx_reference.strip()
        ts_ms = int(time.time() * 1000)
        created_utc = _ensure_utc(intent.created_at) or datetime.now(timezone.utc)
        start_ms = int((created_utc - timedelta(seconds=120)).timestamp() * 1000)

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
            if not ref or ref not in (order_id, tx_id):
                continue

            currency = str(rec.get("currency") or "").upper()
            if currency != "USDT":
                return VerificationResult(status="rejected", reason=f"Expected USDT transfer, found {currency}.")

            raw_amt = Decimal(str(rec.get("amount") or "0"))
            # Incoming transfers in Binance Pay have positive amount
            if raw_amt <= 0:
                return VerificationResult(status="rejected", reason="Matching transaction is not an incoming payment.")

            tx_time_ms = rec.get("transactionTime")
            if tx_time_ms is not None and _is_tx_stale(int(tx_time_ms) / 1000.0, intent):
                return VerificationResult(
                    status="rejected",
                    reason="This Binance Pay transfer occurred before your invoice was created.",
                )

            canonical_id = tx_id or order_id
            return VerificationResult(
                status="confirmed",
                received_amount=raw_amt.quantize(Decimal("0.01")),
                confirmations=1,
                canonical_tx_id=canonical_id,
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
        api_key, api_secret = resolve_provider_api_credentials(
            provider_settings, EnvKeys.BYBIT_API_KEY, EnvKeys.BYBIT_API_SECRET
        )
        if not api_key or not api_secret:
            return VerificationResult(
                status="not_configured",
                reason="Bybit Read-Only API Key & Secret are not configured yet (set them in Payment Center or .env).",
            )

        ref = tx_reference.strip()
        ts_ms = str(int(time.time() * 1000))
        recv_window = "5000"
        created_utc = _ensure_utc(intent.created_at) or datetime.now(timezone.utc)
        start_ms = int((created_utc - timedelta(seconds=120)).timestamp() * 1000)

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
            tx_id = str(row.get("txID") or "").strip()
            row_id = str(row.get("id") or "").strip()
            if not ref or ref not in (tx_id, row_id):
                continue

            status_code = int(row.get("status") or 0)
            if status_code == 1:
                return VerificationResult(status="pending", reason="Bybit internal transfer is still processing. Try again shortly.")
            if status_code != 2:
                return VerificationResult(status="rejected", reason="Bybit internal transfer did not succeed.")

            amt = Decimal(str(row.get("amount") or "0"))
            if amt <= 0:
                return VerificationResult(status="rejected", reason="Invalid transfer amount.")

            created_raw = row.get("createdTime")
            if created_raw is not None:
                try:
                    c_num = float(created_raw)
                    c_sec = c_num / 1000.0 if c_num > 10**11 else c_num
                    if _is_tx_stale(c_sec, intent):
                        return VerificationResult(
                            status="rejected",
                            reason="This Bybit transfer occurred before your invoice was created.",
                        )
                except (TypeError, ValueError):
                    pass

            canonical_id = tx_id or row_id
            return VerificationResult(
                status="confirmed",
                received_amount=amt.quantize(Decimal("0.01")),
                confirmations=1,
                canonical_tx_id=canonical_id,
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
        tx_hash = _extract_evm_tx_hash(tx_reference)
        if not tx_hash:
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

                # Verify block timestamp so historical/stale transactions cannot be replayed
                async with http.post(
                    rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "eth_getBlockByNumber",
                        "params": [receipt.get("blockNumber"), False],
                    },
                ) as ts_resp:
                    ts_data = await ts_resp.json()
                blk_obj = ts_data.get("result") if isinstance(ts_data, dict) else None
                ts_hex = blk_obj.get("timestamp") if isinstance(blk_obj, dict) else None
                tx_ts = int(str(ts_hex), 16) if ts_hex else None
                if _is_tx_stale(tx_ts, intent):
                    return VerificationResult(
                        status="rejected",
                        reason="This BSC transaction occurred before your payment invoice was created. Please send a new transfer.",
                    )

                amount_usdt = (Decimal(total_raw) / Decimal(10**18)).quantize(Decimal("0.01"))
                return VerificationResult(
                    status="confirmed",
                    received_amount=amount_usdt,
                    confirmations=confirmations,
                    canonical_tx_id=tx_hash,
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
        tx_id = tx_reference.strip().removeprefix("0x").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", tx_id):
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

                block_ts_ms = info.get("blockTimeStamp")
                tx_ts = (int(block_ts_ms) / 1000.0) if block_ts_ms is not None else None
                if _is_tx_stale(tx_ts, intent):
                    return VerificationResult(
                        status="rejected",
                        reason="This TRON transaction occurred before your payment invoice was created. Please send a new transfer.",
                    )

                amount_usdt = (Decimal(total_raw) / Decimal(10**6)).quantize(Decimal("0.01"))
                return VerificationResult(
                    status="confirmed",
                    received_amount=amount_usdt,
                    confirmations=confirmations,
                    canonical_tx_id=tx_id,
                    reason="Verified on TRON (TRC20).",
                )
        except Exception as exc:
            logger.error(f"TronGrid verification error: {exc}")
            return VerificationResult(status="rejected", reason="Error connecting to TRON network. Please try again.")


# ---------------------------------------------------------------------------
# Phase 7D: USDT Polygon (PoS) On-Chain Verifier (Public JSON-RPC, 6 decimals)
# ---------------------------------------------------------------------------


class UsdtPolygonVerifier(BasePaymentVerifier):
    provider_key = "usdt_polygon"

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        tx_hash = _extract_evm_tx_hash(tx_reference)
        if not tx_hash:
            return VerificationResult(
                status="rejected",
                reason="Invalid Polygon TX hash format. Paste the 0x... transaction hash or Polygonscan link.",
            )

        dest = (intent.destination or provider_settings.destination or "").strip().lower()
        if not (dest.startswith("0x") and len(dest) == 42):
            return VerificationResult(status="not_configured", reason="Polygon USDT receiving address is not configured properly.")
        dest_no_prefix = dest[2:]

        rpc_urls = [EnvKeys.POLYGON_RPC_URL]
        if "polygon-rpc.com" not in EnvKeys.POLYGON_RPC_URL:
            rpc_urls.append("https://polygon-rpc.com")

        last_err: Optional[Exception] = None
        for rpc_url in rpc_urls:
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
                            reason="Transaction not confirmed on Polygon yet. Please wait 10–15 seconds and send the TxID again.",
                        )

                    if receipt.get("status") != "0x1":
                        return VerificationResult(status="rejected", reason="Polygon transaction failed on-chain.")

                    total_raw = 0
                    for log in receipt.get("logs") or []:
                        addr = str(log.get("address") or "").lower()
                        topics = log.get("topics") or []
                        if addr != POLYGON_USDT_CONTRACT or len(topics) < 3:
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
                            reason="No Polygon USDT transfer to our wallet address was found in this transaction.",
                        )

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
                            reason=f"Transaction has {confirmations}/{req_conf} Polygon confirmations. Please retry in a few seconds.",
                        )

                    # Verify block timestamp so historical/stale transactions cannot be replayed
                    async with http.post(
                        rpc_url,
                        json={
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "eth_getBlockByNumber",
                            "params": [receipt.get("blockNumber"), False],
                        },
                    ) as ts_resp:
                        ts_data = await ts_resp.json()
                    blk_obj = ts_data.get("result") if isinstance(ts_data, dict) else None
                    ts_hex = blk_obj.get("timestamp") if isinstance(blk_obj, dict) else None
                    tx_ts = int(str(ts_hex), 16) if ts_hex else None
                    if _is_tx_stale(tx_ts, intent):
                        return VerificationResult(
                            status="rejected",
                            reason="This Polygon transaction occurred before your payment invoice was created. Please send a new transfer.",
                        )

                    amount_usdt = (Decimal(total_raw) / Decimal(10**6)).quantize(Decimal("0.01"))
                    return VerificationResult(
                        status="confirmed",
                        received_amount=amount_usdt,
                        confirmations=confirmations,
                        canonical_tx_id=tx_hash,
                        reason="Verified on Polygon (USDT PoS).",
                    )
            except Exception as exc:
                last_err = exc
                logger.warning(f"Polygon RPC ({rpc_url}) verification error: {exc}")
                continue

        logger.error(f"All Polygon RPC endpoints failed: {last_err}")
        return VerificationResult(status="rejected", reason="Error connecting to Polygon network. Please try again.")


# ---------------------------------------------------------------------------
# Phase 7D: USDT TON (Jetton) On-Chain Verifier (TONAPI + Toncenter v3 fallback)
# ---------------------------------------------------------------------------


class UsdtTonVerifier(BasePaymentVerifier):
    provider_key = "usdt_ton"

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        tx_hash = _extract_ton_tx_hash(tx_reference)
        if not tx_hash:
            return VerificationResult(
                status="rejected",
                reason="Invalid TON transaction hash. Paste the TxID (hex or base64) or Tonviewer link.",
            )

        dest = (intent.destination or provider_settings.destination or "").strip()
        dest_raw = ton_address_to_raw(dest)
        if not dest_raw:
            return VerificationResult(status="not_configured", reason="TON USDT receiving address is not configured properly.")

        # 1. Primary: TONAPI v2 event lookup (handles wallet transfers & Tonkeeper/Telegram Wallet jetton transfers cleanly)
        tonapi_base = (EnvKeys.TONAPI_URL or "https://tonapi.io").rstrip("/")
        tonapi_headers = {"Accept": "application/json"}
        if EnvKeys.TONAPI_KEY:
            tonapi_headers["Authorization"] = f"Bearer {EnvKeys.TONAPI_KEY}"

        tonapi_failed = False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.get(f"{tonapi_base}/v2/events/{tx_hash}", headers=tonapi_headers) as resp:
                    if resp.status == 404:
                        return VerificationResult(
                            status="pending",
                            reason="TON transaction not indexed yet. Wait 5–10 seconds and paste the TxID again.",
                        )
                    if resp.status != 200:
                        tonapi_failed = True
                        logger.warning(f"TONAPI HTTP {resp.status} for tx {tx_hash[:16]}")
                    else:
                        event = await resp.json()
                        if event.get("in_progress"):
                            return VerificationResult(
                                status="pending",
                                reason="TON transaction is still confirming on-chain. Try again in 5 seconds.",
                            )

                        total_usdt = Decimal("0")
                        for action in event.get("actions") or []:
                            if action.get("type") != "JettonTransfer":
                                continue
                            if action.get("status") != "ok":
                                continue
                            jt = action.get("JettonTransfer") or {}
                            jetton_addr = ton_address_to_raw(str((jt.get("jetton") or {}).get("address") or ""))
                            recip_addr = ton_address_to_raw(str((jt.get("recipient") or {}).get("address") or ""))
                            if jetton_addr != TON_USDT_JETTON_RAW or recip_addr != dest_raw:
                                continue
                            decimals = int((jt.get("jetton") or {}).get("decimals") or 6)
                            raw_amt = int(str(jt.get("amount") or "0"))
                            if raw_amt > 0:
                                total_usdt += Decimal(raw_amt) / Decimal(10**decimals)

                        if total_usdt <= 0:
                            return VerificationResult(
                                status="rejected",
                                reason="No USDT (TON) transfer to our wallet address was found in this transaction.",
                            )

                        ev_ts = event.get("timestamp")
                        if _is_tx_stale(ev_ts, intent):
                            return VerificationResult(
                                status="rejected",
                                reason="This TON transaction occurred before your payment invoice was created. Please send a new transfer.",
                            )

                        raw_ev_id = str(event.get("event_id") or "").strip()
                        canonical_id = _extract_ton_tx_hash(raw_ev_id) or (raw_ev_id.lower() if raw_ev_id else tx_hash)
                        return VerificationResult(
                            status="confirmed",
                            received_amount=total_usdt.quantize(Decimal("0.01")),
                            confirmations=1,
                            canonical_tx_id=canonical_id,
                            reason="Verified on TON Blockchain (USDT Jetton).",
                        )
        except Exception as exc:
            tonapi_failed = True
            logger.warning(f"TONAPI verification error: {exc}")

        # 2. Automatic Fallback: Toncenter v3 Jetton Transfers
        if tonapi_failed:
            tc_base = (EnvKeys.TONCENTER_API_URL or "https://toncenter.com").rstrip("/")
            tc_headers = {"Accept": "application/json"}
            if EnvKeys.TONCENTER_API_KEY:
                tc_headers["X-API-Key"] = EnvKeys.TONCENTER_API_KEY
            try:
                params = urlencode(
                    {
                        "destination": dest_raw,
                        "jetton_master": TON_USDT_JETTON_RAW,
                        "limit": 25,
                    }
                )
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                    async with http.get(f"{tc_base}/api/v3/jetton/transfers?{params}", headers=tc_headers) as resp:
                        if resp.status != 200:
                            return VerificationResult(
                                status="rejected",
                                reason="TON network APIs are temporarily busy. Please retry in a few seconds.",
                            )
                        data = await resp.json()

                total_raw = 0
                matched_ts: Optional[int] = None
                canonical_ton_id: Optional[str] = None
                for tr in data.get("jetton_transfers") or []:
                    if tr.get("transaction_aborted"):
                        continue
                    t_hash_hex = _extract_ton_tx_hash(str(tr.get("transaction_hash") or ""))
                    trace_hex = _extract_ton_tx_hash(str(tr.get("trace_id") or ""))
                    if tx_hash not in (t_hash_hex, trace_hex):
                        continue
                    total_raw += int(str(tr.get("amount") or "0"))
                    tr_ts = tr.get("transaction_now") or tr.get("utime")
                    if tr_ts is not None:
                        try:
                            tr_ts_int = int(tr_ts)
                            if matched_ts is None or tr_ts_int < matched_ts:
                                matched_ts = tr_ts_int
                        except (TypeError, ValueError):
                            pass
                    if canonical_ton_id is None:
                        canonical_ton_id = trace_hex or t_hash_hex

                if total_raw <= 0:
                    return VerificationResult(
                        status="rejected",
                        reason="No matching USDT (TON) transfer to our wallet was found. Wait 10 seconds and retry.",
                    )

                if _is_tx_stale(matched_ts, intent):
                    return VerificationResult(
                        status="rejected",
                        reason="This TON transaction occurred before your payment invoice was created. Please send a new transfer.",
                    )

                amount_usdt = (Decimal(total_raw) / Decimal(10**6)).quantize(Decimal("0.01"))
                return VerificationResult(
                    status="confirmed",
                    received_amount=amount_usdt,
                    confirmations=1,
                    canonical_tx_id=canonical_ton_id or tx_hash,
                    reason="Verified on TON Blockchain via Toncenter.",
                )
            except Exception as exc:
                logger.error(f"Toncenter fallback verification error: {exc}")

        return VerificationResult(status="rejected", reason="Error verifying TON transaction. Please try again.")


# ---------------------------------------------------------------------------
# Phase 7D: @CryptoBot (Crypto Pay API) 1-Tap Instant Verifier
# ---------------------------------------------------------------------------


class CryptoBotVerifier(BasePaymentVerifier):
    provider_key = "cryptobot"

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        token = resolve_cryptobot_token(provider_settings)
        if not token:
            return VerificationResult(
                status="not_configured",
                reason="CryptoBot API Token is not configured in Payment Center.",
            )

        # Always enforce the invoice_id bound to THIS PaymentIntent to prevent cross-invoice spoofing
        bound_dest = (intent.destination or "").strip()
        bound_inv_id = ""
        if bound_dest.startswith("cb:"):
            bound_inv_id = bound_dest[3:].split("|", 1)[0].strip()

        req_inv_id = (tx_reference or "").strip()
        if req_inv_id.startswith("cb:"):
            req_inv_id = req_inv_id[3:].split("|", 1)[0].strip()

        invoice_id = bound_inv_id or req_inv_id
        if not invoice_id or not invoice_id.isdigit():
            return VerificationResult(status="rejected", reason="Invalid CryptoBot invoice reference.")
        if bound_inv_id and req_inv_id and req_inv_id != bound_inv_id:
            return VerificationResult(status="rejected", reason="Invoice ID does not match this payment session.")

        api_base = (EnvKeys.CRYPTOBOT_API_URL or "https://pay.crypt.bot/api").rstrip("/")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.post(
                    f"{api_base}/getInvoices",
                    json={"invoice_ids": invoice_id},
                    headers={"Crypto-Pay-API-Token": token},
                ) as resp:
                    if resp.status != 200:
                        return VerificationResult(status="rejected", reason="CryptoBot API temporarily unavailable. Please try again.")
                    data = await resp.json()
        except Exception as exc:
            logger.error(f"CryptoBot getInvoices error: {exc}")
            return VerificationResult(status="rejected", reason="Network error contacting CryptoBot. Please try again.")

        items = ((data.get("result") or {}).get("items") or []) if data.get("ok") else []
        if not items:
            return VerificationResult(status="rejected", reason="CryptoBot invoice not found.")

        inv = items[0]
        status = str(inv.get("status") or "").lower()
        if status == "active":
            return VerificationResult(
                status="pending",
                reason="Payment not completed yet in @CryptoBot. Tap the Pay button first, complete payment, then tap ✅ Verify!",
            )
        if status == "expired":
            return VerificationResult(status="rejected", reason="This CryptoBot invoice has expired. Please create a new payment.")
        if status != "paid":
            return VerificationResult(status="rejected", reason=f"CryptoBot invoice status: {status}.")

        # For fiat USD invoices, inv['amount'] is exact USD paid; fallback to paid_amount * paid_usd_rate
        raw_amount = inv.get("amount")
        if inv.get("currency_type") == "fiat" and str(inv.get("fiat") or "").upper() == "USD" and raw_amount:
            usd_received = Decimal(str(raw_amount))
        elif inv.get("paid_amount") and inv.get("paid_usd_rate"):
            usd_received = Decimal(str(inv["paid_amount"])) * Decimal(str(inv["paid_usd_rate"]))
        elif raw_amount:
            usd_received = Decimal(str(raw_amount))
        else:
            usd_received = Decimal(str(intent.expected_amount))

        if usd_received <= 0:
            return VerificationResult(status="rejected", reason="Invalid paid amount returned by CryptoBot.")

        return VerificationResult(
            status="confirmed",
            received_amount=usd_received.quantize(Decimal("0.01")),
            confirmations=1,
            canonical_tx_id=f"cb:{invoice_id}",
            reason="Verified instantly via CryptoBot (Crypto Pay API).",
        )


def register_all_payment_verifiers() -> None:
    """Register all Phase 7B, 7C & 7D automatic verifiers into Payment Core."""
    register_payment_verifier(CryptoBotVerifier())
    register_payment_verifier(BinancePayVerifier())
    register_payment_verifier(BybitUidVerifier())
    register_payment_verifier(UsdtBep20Verifier())
    register_payment_verifier(UsdtPolygonVerifier())
    register_payment_verifier(UsdtTonVerifier())
    register_payment_verifier(UsdtTrc20Verifier())
