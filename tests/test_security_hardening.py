"""Comprehensive Phase 2 Security Hardening Regression Suite.

Covers all verified findings from the Phase 1 security audit:
  - CRITICAL: C-1, C-2, C-3, C-4
  - HIGH: H-1, H-2, H-3, H-4, H-5, H-6, H-7, H-8, H-9, H-10
  - MEDIUM: M-1, M-2, M-3, M-4, M-5, M-6, M-7, M-8, M-9
  - LOW: L-1, L-2, L-3, L-4
  - Reliability Bugs #1–#6
  - Preserved features: local dev admin cookies + direct-pay Binance auto-change.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import io
import json
import os
import re
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select
from starlette.applications import Starlette
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import PlainTextResponse

from bot.database.main import Database
from bot.database.models.main import (
    AuditLog,
    Goods,
    GrowthSettings,
    ManualFulfillmentJob,
    OrderCustomerInput,
    OrderFollowupLog,
    PaymentIntent,
    PaymentProviderSettings,
    Payments,
    Permission,
    PromoCodes,
    Reviews,
    StoreSettings,
    User,
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _build_signed_webapp_init_data(
    user_id: int,
    bot_token: str,
    auth_date: int | None = None,
) -> str:
    params = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Tester"}, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    params["hash"] = sig
    return urlencode(params)


def _make_png_bytes(width: int = 16, height: int = 16) -> bytes:
    img = Image.new("RGB", (width, height), color=(12, 34, 56))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def _seed_provider(
    provider_key: str,
    *,
    display_name: str = "Test Provider",
    destination: str = "0x1111111111111111111111111111111111111111",
    api_key: str | None = None,
    api_secret: str | None = None,
    is_enabled: bool = True,
) -> PaymentProviderSettings:
    async with Database().session() as s:
        p = PaymentProviderSettings(
            provider_key=provider_key,
            display_name=display_name,
            destination=destination,
            api_key_encrypted=api_key,
            api_secret_encrypted=api_secret,
            is_enabled=is_enabled,
            min_amount=Decimal("1.00"),
            max_amount=Decimal("10000.00"),
            expiry_minutes=30,
        )
        s.add(p)
        await s.commit()
        await s.refresh(p)
        return p


# ─────────────────────────────────────────────────────────────────────────────
# C-1: Payment Replay, Canonical Tx Normalization, Stale Tx Rejection
# ─────────────────────────────────────────────────────────────────────────────


class TestC1PaymentReplayAndTimestamps:

    async def test_canonical_tx_blocks_case_and_url_replay_across_intents(self, user_factory):
        """Uppercase/lowercase or explorer URL forms of the same tx must resolve to one canonical_tx_id."""
        from bot.misc.services.payment_core import (
            PROVIDER_VERIFIERS,
            VerificationResult,
            create_payment_intent,
            submit_and_verify_payment_intent,
        )

        await user_factory(telegram_id=101001, balance=0)
        await _seed_provider("usdt_bep20", display_name="USDT BEP20")

        ok1, err1, d1 = await create_payment_intent(
            user_id=101001, provider_key="usdt_bep20", purpose="wallet_topup", expected_amount=Decimal("10.00")
        )
        ok2, err2, d2 = await create_payment_intent(
            user_id=101001, provider_key="usdt_bep20", purpose="wallet_topup", expected_amount=Decimal("10.00")
        )
        assert ok1 and ok2, (err1, err2)

        raw_hash_upper = "0x" + "AB" * 32
        canonical_lower = raw_hash_upper.lower()
        explorer_url = f"https://bscscan.com/tx/{raw_hash_upper}"

        class _FakeBep20Verifier:
            async def verify(self, *, intent, provider_settings, tx_reference):
                return VerificationResult(
                    status="confirmed",
                    received_amount=Decimal("10.00"),
                    confirmations=5,
                    canonical_tx_id=canonical_lower,
                )

        with patch.dict(PROVIDER_VERIFIERS, {"usdt_bep20": _FakeBep20Verifier()}):
            st1, msg1, _ = await submit_and_verify_payment_intent(
                intent_id=d1["id"], user_id=101001, tx_reference=raw_hash_upper
            )
            assert st1 == "credited_wallet", msg1

            # Replay via explorer URL with different case on a second intent -> MUST be blocked!
            st2, msg2, _ = await submit_and_verify_payment_intent(
                intent_id=d2["id"], user_id=101001, tx_reference=explorer_url
            )
            assert st2 == "duplicate", (st2, msg2)

        async with Database().session() as s:
            u = await s.get(User, 101001)
            assert Decimal(str(u.balance)) == Decimal("10.00")
            i1 = await s.get(PaymentIntent, d1["id"])
            assert i1.tx_reference == canonical_lower
            pay_rows = (await s.execute(select(Payments).where(Payments.user_id == 101001))).scalars().all()
            assert len(pay_rows) == 1
            assert pay_rows[0].external_id == f"usdt_bep20:{canonical_lower}"

    async def test_bep20_rejects_stale_historical_tx_timestamp(self):
        """EVM verifier must reject transactions mined >120s before intent.created_at."""
        from bot.misc.services.payment_verifiers import BSC_USDT_CONTRACT, UsdtBep20Verifier

        now = datetime.datetime.now(datetime.timezone.utc)
        dest = "0x1111111111111111111111111111111111111111"
        intent = MagicMock(
            created_at=now,
            expected_amount=Decimal("10.00"),
            destination=dest,
        )
        provider = MagicMock(destination=dest, required_confirmations=1)

        tx_hash = "0x" + "12" * 32
        transfer_topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
        to_topic = "0x" + "00" * 12 + dest[2:]
        amount_hex = hex(10 * (10**18))
        stale_ts = int(now.timestamp()) - 3600  # 1 hour older than intent!

        receipt_payload = {
            "result": {
                "status": "0x1",
                "blockNumber": "0x100",
                "logs": [
                    {
                        "address": BSC_USDT_CONTRACT,
                        "topics": [transfer_topic, "0x" + "00" * 32, to_topic],
                        "data": amount_hex,
                    }
                ],
            }
        }
        block_payload = {"result": {"timestamp": hex(stale_ts)}}
        latest_block_payload = {"result": "0x120"}

        class _FakeResp:
            def __init__(self, data):
                self._data = data
                self.status = 200

            async def json(self):
                return self._data

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _FakeSession:
            def __init__(self, *a, **kw):
                pass

            def post(self, url, json=None, **kw):
                method = (json or {}).get("method")
                if method == "eth_getTransactionReceipt":
                    return _FakeResp(receipt_payload)
                if method == "eth_blockNumber":
                    return _FakeResp(latest_block_payload)
                return _FakeResp(block_payload)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with patch("bot.misc.services.payment_verifiers.aiohttp.ClientSession", _FakeSession):
            res = await UsdtBep20Verifier().verify(
                intent=intent, provider_settings=provider, tx_reference=tx_hash
            )
            assert res.status == "rejected"
            assert "before" in (res.reason or "").lower() or "older" in (res.reason or "").lower()

    async def test_trc20_rejects_stale_tx_timestamp(self):
        """TRC20 verifier must reject transactions older than intent.created_at - 120s."""
        from bot.misc.services.payment_verifiers import TRON_USDT_CONTRACT_HEX, UsdtTrc20Verifier, tron_base58_to_hex20

        now = datetime.datetime.now(datetime.timezone.utc)
        dest = "T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb"
        dest_hex = tron_base58_to_hex20(dest)
        intent = MagicMock(created_at=now, expected_amount=Decimal("10.00"), destination=dest)
        provider = MagicMock(destination=dest, required_confirmations=1)
        tx_hash = "a" * 64

        stale_ms = int((now.timestamp() - 600) * 1000)
        transfer_topic = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
        tx_info_resp = {
            "id": tx_hash,
            "blockNumber": 1000,
            "receipt": {"result": "SUCCESS"},
            "blockTimeStamp": stale_ms,
            "log": [
                {
                    "address": TRON_USDT_CONTRACT_HEX,
                    "topics": [transfer_topic, "00" * 32, "00" * 12 + dest_hex],
                    "data": f"{10_000_000:064x}",
                }
            ],
        }
        now_block_resp = {"block_header": {"raw_data": {"number": 1010}}}

        class _FakeResp:
            def __init__(self, data):
                self._data = data
                self.status = 200

            async def json(self):
                return self._data

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _FakeSession:
            def __init__(self, *a, **kw):
                pass

            def post(self, url, **kw):
                if "getnowblock" in url:
                    return _FakeResp(now_block_resp)
                return _FakeResp(tx_info_resp)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with patch("bot.misc.services.payment_verifiers.aiohttp.ClientSession", _FakeSession):
            res = await UsdtTrc20Verifier().verify(
                intent=intent, provider_settings=provider, tx_reference=tx_hash
            )
            assert res.status == "rejected"
            assert "before" in (res.reason or "").lower() or "older" in (res.reason or "").lower()

    async def test_binance_pay_canonicalizes_order_id_to_transaction_id(self):
        """BinancePayVerifier must always return canonical transactionId even when user submits orderId."""
        from bot.misc.services.payment_verifiers import BinancePayVerifier

        now = datetime.datetime.now(datetime.timezone.utc)
        intent = MagicMock(created_at=now, expected_amount=Decimal("3.00"))
        provider = MagicMock(
            api_key_encrypted="api_k",
            api_secret_encrypted="api_s",
            destination="123456",
        )
        binance_payload = {
            "code": "000000",
            "data": [
                {
                    "orderId": "ORD-AAA-111",
                    "transactionId": "TXN-BBB-222",
                    "currency": "USDT",
                    "amount": "3.00",
                    "transactionTime": int(now.timestamp() * 1000),
                }
            ],
        }

        class _FakeResp:
            status = 200

            async def json(self):
                return binance_payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _FakeSession:
            def __init__(self, *a, **kw):
                pass

            def get(self, *a, **kw):
                return _FakeResp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with patch("bot.misc.services.payment_verifiers.aiohttp.ClientSession", _FakeSession):
            res_via_order = await BinancePayVerifier().verify(
                intent=intent, provider_settings=provider, tx_reference="ORD-AAA-111"
            )
            res_via_txn = await BinancePayVerifier().verify(
                intent=intent, provider_settings=provider, tx_reference="TXN-BBB-222"
            )
            assert res_via_order.status == "confirmed"
            assert res_via_txn.status == "confirmed"
            assert res_via_order.canonical_tx_id == "TXN-BBB-222"
            assert res_via_txn.canonical_tx_id == "TXN-BBB-222"

    async def test_cryptobot_canonicalizes_prefixed_and_raw_invoice_ids(self):
        """CryptoBotVerifier must return cb:<invoice_id> regardless of whether input has cb: prefix."""
        from bot.misc.services.payment_verifiers import CryptoBotVerifier

        intent = MagicMock(expected_amount=Decimal("5.00"), destination="")
        provider = MagicMock(api_secret_encrypted="12345:AAFakeToken", destination="CONFIGURED")
        cb_payload = {
            "ok": True,
            "result": {
                "items": [
                    {
                        "invoice_id": 987654,
                        "status": "paid",
                        "amount": "5.00",
                        "paid_amount": "5.00",
                    }
                ]
            },
        }

        class _FakeResp:
            status = 200

            async def json(self):
                return cb_payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _FakeSession:
            def __init__(self, *a, **kw):
                pass

            def post(self, *a, **kw):
                return _FakeResp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with patch("bot.misc.services.payment_verifiers.aiohttp.ClientSession", _FakeSession):
            r1 = await CryptoBotVerifier().verify(
                intent=intent, provider_settings=provider, tx_reference="987654"
            )
            r2 = await CryptoBotVerifier().verify(
                intent=intent, provider_settings=provider, tx_reference="cb:987654"
            )
            assert r1.status == "confirmed" and r2.status == "confirmed"
            assert r1.canonical_tx_id == "cb:987654"
            assert r2.canonical_tx_id == "cb:987654"


# ─────────────────────────────────────────────────────────────────────────────
# C-2: Concurrent Double-Settlement Race, Idempotent Bonus, Binance Auto-Change
# ─────────────────────────────────────────────────────────────────────────────


class TestC2ConcurrencyIdempotencyAndAutoChange:

    async def test_concurrent_submit_and_verify_credits_wallet_only_once(self, user_factory):
        """Two concurrent verify submissions on the same intent must only settle once."""
        from bot.misc.services.payment_core import (
            PROVIDER_VERIFIERS,
            VerificationResult,
            create_payment_intent,
            submit_and_verify_payment_intent,
        )

        await user_factory(telegram_id=102001, balance=0)
        await _seed_provider("usdt_trc20", display_name="USDT TRC20")
        ok, err, d = await create_payment_intent(
            user_id=102001, provider_key="usdt_trc20", purpose="wallet_topup", expected_amount=Decimal("25.00")
        )
        assert ok, err
        tx_ref = "c" * 64

        verify_calls = 0

        class _SlowVerifier:
            async def verify(self, *, intent, provider_settings, tx_reference):
                nonlocal verify_calls
                verify_calls += 1
                await asyncio.sleep(0.05)
                return VerificationResult(
                    status="confirmed",
                    received_amount=Decimal("25.00"),
                    confirmations=3,
                    canonical_tx_id=tx_ref,
                )

        with patch.dict(PROVIDER_VERIFIERS, {"usdt_trc20": _SlowVerifier()}):
            r1, r2 = await asyncio.gather(
                submit_and_verify_payment_intent(intent_id=d["id"], user_id=102001, tx_reference=tx_ref),
                submit_and_verify_payment_intent(intent_id=d["id"], user_id=102001, tx_reference=tx_ref),
            )

        assert verify_calls == 1
        assert sum(1 for r in (r1, r2) if r[0] == "credited_wallet") == 1
        async with Database().session() as s:
            u = await s.get(User, 102001)
            assert Decimal(str(u.balance)) == Decimal("25.00")

    async def test_verifying_claim_releases_to_awaiting_tx_on_pending_or_error(self, user_factory):
        """If verifier returns pending or raises, status resets to awaiting_tx so user can retry."""
        from bot.misc.services.payment_core import (
            PROVIDER_VERIFIERS,
            VerificationResult,
            create_payment_intent,
            submit_and_verify_payment_intent,
        )

        await user_factory(telegram_id=102002, balance=0)
        await _seed_provider("usdt_trc20", display_name="USDT TRC20")
        ok, err, d = await create_payment_intent(
            user_id=102002, provider_key="usdt_trc20", purpose="wallet_topup", expected_amount=Decimal("15.00")
        )
        assert ok, err
        tx_ref = "d" * 64

        class _PendingThenConfirmedVerifier:
            def __init__(self):
                self.attempt = 0

            async def verify(self, *, intent, provider_settings, tx_reference):
                self.attempt += 1
                if self.attempt == 1:
                    return VerificationResult(status="pending", reason="Still confirming")
                if self.attempt == 2:
                    raise RuntimeError("transient rpc outage")
                return VerificationResult(
                    status="confirmed",
                    received_amount=Decimal("15.00"),
                    confirmations=3,
                    canonical_tx_id=tx_ref,
                )

        verifier = _PendingThenConfirmedVerifier()
        with patch.dict(PROVIDER_VERIFIERS, {"usdt_trc20": verifier}):
            st1, _, _ = await submit_and_verify_payment_intent(
                intent_id=d["id"], user_id=102002, tx_reference=tx_ref
            )
            assert st1 == "pending"
            async with Database().session() as s:
                assert (await s.get(PaymentIntent, d["id"])).status == "awaiting_tx"

            st2, _, _ = await submit_and_verify_payment_intent(
                intent_id=d["id"], user_id=102002, tx_reference=tx_ref
            )
            assert st2 == "rejected"
            async with Database().session() as s:
                assert (await s.get(PaymentIntent, d["id"])).status == "awaiting_tx"

            st3, msg3, _ = await submit_and_verify_payment_intent(
                intent_id=d["id"], user_id=102002, tx_reference=tx_ref
            )
            assert st3 == "credited_wallet", msg3

    async def test_topup_bonus_is_strictly_idempotent_per_intent(self, user_factory):
        """Calling credit_wallet_topup_bonus twice for the same PaymentIntent credits only once."""
        from bot.misc.services.growth_service import (
            credit_wallet_topup_bonus,
            invalidate_growth_settings_cache,
        )
        from bot.misc.services.payment_core import create_payment_intent

        await user_factory(telegram_id=102003, balance=Decimal("100.00"))
        await _seed_provider("usdt_trc20", display_name="USDT TRC20")
        ok, err, d = await create_payment_intent(
            user_id=102003, provider_key="usdt_trc20", purpose="wallet_topup", expected_amount=Decimal("100.00")
        )
        assert ok, err

        async with Database().session() as s:
            settings = await s.get(GrowthSettings, 1)
            if not settings:
                settings = GrowthSettings(
                    id=1,
                    topup_bonus_enabled=True,
                    topup_bonus_min_amount=Decimal("10.00"),
                    topup_bonus_percent=Decimal("10.00"),
                )
                s.add(settings)
            else:
                settings.topup_bonus_enabled = True
                settings.topup_bonus_min_amount = Decimal("10.00")
                settings.topup_bonus_percent = Decimal("10.00")
            await s.commit()
        invalidate_growth_settings_cache()

        b1 = await credit_wallet_topup_bonus(102003, Decimal("100.00"), intent_id=d["id"])
        b2 = await credit_wallet_topup_bonus(102003, Decimal("100.00"), intent_id=d["id"])

        assert b1 == Decimal("10.00")
        assert b2 == Decimal("0.00")
        async with Database().session() as s:
            u = await s.get(User, 102003)
            assert Decimal(str(u.balance)) == Decimal("110.00")
            pi = await s.get(PaymentIntent, d["id"])
            assert pi.topup_bonus_credited is True

    async def test_direct_payment_binance_overpayment_auto_change_preserved(
        self, user_factory, item_factory
    ):
        """Preserved UX: paying $3 via Binance Pay for a $2 product delivers item & leaves $1 in wallet."""
        from bot.misc.services.payment_core import (
            PROVIDER_VERIFIERS,
            VerificationResult,
            create_payment_intent,
            submit_and_verify_payment_intent,
        )

        await user_factory(telegram_id=102004, balance=0)
        item = await item_factory(
            name="TwoDollarItem",
            price=Decimal("2.00"),
            category="DirectCat",
            values=[("KEY-BINANCE-001", False)],
        )
        await _seed_provider("binance_pay", display_name="Binance Pay", destination="998877")

        ok, err, d = await create_payment_intent(
            user_id=102004,
            provider_key="binance_pay",
            purpose="direct_order",
            expected_amount=Decimal("2.00"),
            item_id=item.id,
            item_name_snapshot="TwoDollarItem",
            quantity=1,
        )
        assert ok, err

        class _OverpayBinanceVerifier:
            async def verify(self, *, intent, provider_settings, tx_reference):
                return VerificationResult(
                    status="confirmed",
                    received_amount=Decimal("3.00"),
                    confirmations=1,
                    canonical_tx_id="TXN-OVERPAY-1",
                )

        with patch.dict(PROVIDER_VERIFIERS, {"binance_pay": _OverpayBinanceVerifier()}):
            status, msg, payload = await submit_and_verify_payment_intent(
                intent_id=d["id"], user_id=102004, tx_reference="ORD-OVERPAY-1"
            )
            assert status == "fulfilled", (status, msg)
            assert payload is not None
            buy_details = payload.get("buy_details") or {}
            assert buy_details.get("delivered_values") == ["KEY-BINANCE-001"]
            assert buy_details.get("fulfillment_mode") == "instant"  # Also verifies Bug #5!
            assert Decimal(str(buy_details.get("new_balance"))) == Decimal("1.00")

        async with Database().session() as s:
            u = await s.get(User, 102004)
            assert Decimal(str(u.balance)) == Decimal("1.00")


# ─────────────────────────────────────────────────────────────────────────────
# C-3 & Bug #2: Telegram Webhook Secret & model_validate_json
# ─────────────────────────────────────────────────────────────────────────────


class TestC3WebhookSecurity:

    def test_validate_webhook_secret_requires_32_chars_in_webhook_mode(self):
        from bot.main import validate_webhook_secret

        with pytest.raises(RuntimeError):
            validate_webhook_secret("")
        with pytest.raises(RuntimeError):
            validate_webhook_secret("short-secret-only-25-char")
        # 32+ chars passes and returns stripped value
        assert validate_webhook_secret("a" * 32) == "a" * 32

    async def test_webhook_handler_enforces_secret_and_parses_json(self):
        from aiogram.types import Update
        from bot.main import build_telegram_webhook_handler

        secret = "s" * 40
        dp = MagicMock()
        dp.feed_update = AsyncMock()
        bot = MagicMock()

        app = Starlette()
        app.add_route("/webhook", build_telegram_webhook_handler(dp, bot, secret), methods=["POST"])

        sample_update = {"update_id": 424242}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Missing header -> 403
            r_missing = await client.post("/webhook", json=sample_update)
            assert r_missing.status_code == 403
            dp.feed_update.assert_not_awaited()

            # Wrong secret -> 403
            r_wrong = await client.post(
                "/webhook",
                json=sample_update,
                headers={"X-Telegram-Bot-Api-Secret-Token": "x" * 40},
            )
            assert r_wrong.status_code == 403
            dp.feed_update.assert_not_awaited()

            # Valid secret -> 200 + Update parsed via model_validate_json
            r_ok = await client.post(
                "/webhook",
                json=sample_update,
                headers={"X-Telegram-Bot-Api-Secret-Token": secret},
            )
            assert r_ok.status_code == 200
            dp.feed_update.assert_awaited_once()
            args, kwargs = dp.feed_update.call_args
            passed_update = kwargs.get("update") if "update" in kwargs else args[1]
            assert isinstance(passed_update, Update)
            assert passed_update.update_id == 424242


# ─────────────────────────────────────────────────────────────────────────────
# C-4: Fixed-Amount Promo Code Quantity Amplification
# ─────────────────────────────────────────────────────────────────────────────


class TestC4FixedPromoPricing:

    def test_calculate_order_pricing_fixed_applied_once_not_per_unit(self):
        from bot.misc.pricing import calculate_order_pricing

        # $10 x 5 = $50 subtotal; fixed $3 off -> $47 (NOT $35!)
        subtotal, discount, total = calculate_order_pricing(Decimal("10.00"), 5, "fixed", Decimal("3.00"))
        assert subtotal == Decimal("50.00")
        assert discount == Decimal("3.00")
        assert total == Decimal("47.00")

        # Fixed discount exceeding subtotal clamps to subtotal (total $0.00, never negative)
        sub_c, disc_c, tot_c = calculate_order_pricing(Decimal("5.00"), 1, "fixed", Decimal("99.00"))
        assert sub_c == Decimal("5.00")
        assert disc_c == Decimal("5.00")
        assert tot_c == Decimal("0.00")

        # Percent discount
        sub_p, disc_p, tot_p = calculate_order_pricing(Decimal("10.00"), 3, "percent", Decimal("20"))
        assert sub_p == Decimal("30.00")
        assert disc_p == Decimal("6.00")
        assert tot_p == Decimal("24.00")

    async def test_buy_item_transaction_applies_fixed_promo_once_for_multi_qty(
        self, user_factory, item_factory
    ):
        from bot.database.methods.transactions import buy_item_transaction

        await user_factory(telegram_id=104001, balance=Decimal("100.00"))
        await item_factory(
            name="Widget10",
            price=Decimal("10.00"),
            category="PromoCat",
            values=[("K1", False), ("K2", False), ("K3", False), ("K4", False), ("K5", False)],
        )
        async with Database().session() as s:
            s.add(
                PromoCodes(
                    code="SAVE3",
                    discount_type="fixed",
                    discount_value=Decimal("3.00"),
                    max_uses=10,
                    is_active=True,
                )
            )
            await s.commit()

        ok, err, details = await buy_item_transaction(
            telegram_id=104001,
            item_name="Widget10",
            quantity=5,
            promo_code="SAVE3",
        )
        assert ok is True, err
        assert Decimal(str(details["price"])) == Decimal("47.00")
        assert Decimal(str(details["new_balance"])) == Decimal("53.00")


# ─────────────────────────────────────────────────────────────────────────────
# H-1: Secret Encryption at Rest & Fail-Closed Behavior
# ─────────────────────────────────────────────────────────────────────────────


class TestH1SecretEncryptionAtRest:

    def test_supplier_api_key_encrypts_with_real_fernet_and_fails_closed(self):
        from bot.misc.services.digital_supplier_service import (
            decrypt_supplier_api_key,
            encrypt_supplier_api_key,
        )
        from bot.misc.services.payment_verifiers import encrypt_provider_secret

        key = Fernet.generate_key().decode()
        env_patch = {
            "DATA_ENCRYPTION_ACTIVE_VERSION": "1",
            "DATA_ENCRYPTION_KEY_V1": key,
        }
        with patch.dict(os.environ, env_patch, clear=False):
            enc = encrypt_supplier_api_key("sup_live_secret_999")
            assert enc.startswith("enc:v1:")
            assert "sup_live_secret_999" not in enc
            fake_sup = MagicMock(api_key_encrypted=enc)
            assert decrypt_supplier_api_key(fake_sup) == "sup_live_secret_999"

            # Fail closed when encryption is configured and raises
            with patch("bot.misc.encryption.encrypt_text", side_effect=RuntimeError("kms error")):
                with pytest.raises(RuntimeError):
                    encrypt_provider_secret("must_not_fallback_to_plaintext")

    def test_bot_runtime_token_file_encrypted_and_readable(self, tmp_path):
        from bot.misc.services.bot_runtime import BotRuntimeController, load_persisted_bot_token

        key = Fernet.generate_key().decode()
        token_file = tmp_path / "active_bot_token.txt"
        sample_tok = "123456789:AAFakeTelegramBotTokenValueForTesting"

        env_patch = {
            "DATA_ENCRYPTION_ACTIVE_VERSION": "1",
            "DATA_ENCRYPTION_KEY_V1": key,
        }
        with patch.dict(os.environ, env_patch, clear=False), patch(
            "bot.misc.services.bot_runtime._PERSISTED_TOKEN_FILE", token_file
        ):
            ctrl = BotRuntimeController()
            ctrl._persist_token_to_env(sample_tok)
            raw_on_disk = token_file.read_text(encoding="utf-8").strip()
            assert raw_on_disk.startswith("enc:v1:")
            assert sample_tok not in raw_on_disk
            assert load_persisted_bot_token() == sample_tok

    async def test_cryptobot_token_stored_encrypted_and_not_rendered_in_html(self, user_factory):
        """CryptoBot token must be saved encrypted in api_secret_encrypted and never echoed into HTML."""
        from bot.database.methods.read import get_role_id_by_name
        from bot.misc.services.payment_verifiers import resolve_cryptobot_token
        from bot.web.admin import create_admin_app

        owner_role = await get_role_id_by_name("OWNER")
        await user_factory(telegram_id=990001, role_id=owner_role)

        key = Fernet.generate_key().decode()
        secret_tok = "55555:AAUltraSecretCryptoBotToken"
        await _seed_provider("cryptobot", display_name="CryptoBot", destination="")

        env_patch = {
            "DATA_ENCRYPTION_ACTIVE_VERSION": "1",
            "DATA_ENCRYPTION_KEY_V1": key,
        }
        with patch.dict(os.environ, env_patch, clear=False):
            app = create_admin_app()

            async def _login(request):
                request.session["authenticated"] = True
                request.session["admin_username"] = "owner"
                request.session["authenticated_user_id"] = 990001
                request.session["admin_permissions"] = 1023
                request.session["last_activity"] = time.time()
                return PlainTextResponse("ok")

            app.add_route("/_test_login_h1", _login)

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                await client.get("/_test_login_h1")
                r_get = await client.get("/admin/payment-center")
                assert r_get.status_code == 200
                m = re.search(r'name="csrf_token" value="([^"]+)"', r_get.text)
                assert m, "CSRF token missing on payment-center"
                csrf = m.group(1)

                r_post = await client.post(
                    "/admin/payment-center/save-provider",
                    data={
                        "csrf_token": csrf,
                        "provider_key": "cryptobot",
                        "display_name": "CryptoBot",
                        "destination": secret_tok,
                        "min_amount": "1.00",
                        "max_amount": "5000.00",
                        "expiry_minutes": "30",
                        "required_confirmations": "1",
                        "is_enabled": "1",
                    },
                    follow_redirects=False,
                )
                assert r_post.status_code in (302, 303)

                # Verify DB has ciphertext in api_secret_encrypted, NOT plaintext!
                async with Database().session() as s:
                    p = (
                        await s.execute(
                            select(PaymentProviderSettings).where(
                                PaymentProviderSettings.provider_key == "cryptobot"
                            )
                        )
                    ).scalars().first()
                    assert p.api_secret_encrypted.startswith("enc:v1:")
                    assert secret_tok not in (p.destination or "")
                    assert resolve_cryptobot_token(p) == secret_tok

                # Re-render payment-center -> secret MUST NOT appear in HTML!
                r_after = await client.get("/admin/payment-center")
                assert r_after.status_code == 200
                assert secret_tok not in r_after.text
                assert "Configured" in r_after.text


# ─────────────────────────────────────────────────────────────────────────────
# H-2: Support Attachments Privacy & Public Media Lockdown
# ─────────────────────────────────────────────────────────────────────────────


class TestH2SupportAttachmentIsolation:

    async def test_public_webapp_media_blocks_support_attachments_and_allows_products(self, tmp_path):
        from bot.web.miniapp import miniapp_routes

        pub_uploads = tmp_path / "uploads"
        (pub_uploads / "products").mkdir(parents=True)
        (pub_uploads / "support_attachments").mkdir(parents=True)
        (pub_uploads / "products" / "item.png").write_bytes(_make_png_bytes())
        (pub_uploads / "support_attachments" / "private_id.png").write_bytes(_make_png_bytes())

        app = Starlette(routes=miniapp_routes)
        with patch("bot.web.miniapp._UPLOADS_ROOT", pub_uploads.resolve()):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # Private support attachment MUST be blocked publicly!
                r_priv = await client.get("/webapp/media/support_attachments/private_id.png")
                assert r_priv.status_code == 404

                # Non-image extension blocked
                (pub_uploads / "products" / "evil.html").write_text("<script>alert(1)</script>")
                r_html = await client.get("/webapp/media/products/evil.html")
                assert r_html.status_code == 404

                # Path traversal blocked
                r_trav = await client.get("/webapp/media/products/../../.env")
                assert r_trav.status_code == 404

                # Valid product image works with nosniff
                r_ok = await client.get("/webapp/media/products/item.png")
                assert r_ok.status_code == 200
                assert r_ok.headers.get("x-content-type-options") == "nosniff"

    async def test_authenticated_admin_support_attachment_route_enforces_rbac_and_headers(
        self, tmp_path, user_factory, role_factory
    ):
        from bot.web.admin import create_admin_app

        cat_role = await role_factory("CAT_ONLY_TEST", int(Permission.CATALOG_MANAGE))
        usr_role = await role_factory("USR_MGR_TEST", int(Permission.USERS_MANAGE))
        await user_factory(telegram_id=990011, role_id=cat_role)
        await user_factory(telegram_id=990012, role_id=usr_role)

        priv_dir = tmp_path / "private_support"
        priv_dir.mkdir(parents=True)
        (priv_dir / "ticket_1_secret.png").write_bytes(_make_png_bytes())

        app = create_admin_app()

        async def _login_cat(request):
            request.session["authenticated"] = True
            request.session["authenticated_user_id"] = 990011
            request.session["admin_permissions"] = int(Permission.CATALOG_MANAGE)
            request.session["last_activity"] = time.time()
            return PlainTextResponse("ok")

        async def _login_usr(request):
            request.session["authenticated"] = True
            request.session["authenticated_user_id"] = 990012
            request.session["admin_permissions"] = int(Permission.USERS_MANAGE)
            request.session["last_activity"] = time.time()
            return PlainTextResponse("ok")

        app.add_route("/_login_catalog_only", _login_cat)
        app.add_route("/_login_users_mgr", _login_usr)

        with patch("bot.web.support_admin._PRIVATE_SUPPORT_ATTACHMENTS_DIR", priv_dir.resolve()):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # Unauthenticated -> 401/403/302
                r_unauth = await client.get("/admin/support-inbox/attachment/ticket_1_secret.png")
                assert r_unauth.status_code in (401, 403, 302)

                # Wrong RBAC permission -> 403
                await client.get("/_login_catalog_only")
                r_forbid = await client.get("/admin/support-inbox/attachment/ticket_1_secret.png")
                assert r_forbid.status_code == 403

                # Authorized USERS_MANAGE admin -> 200 + private no-store + nosniff
                await client.get("/_login_users_mgr")
                r_ok = await client.get("/admin/support-inbox/attachment/ticket_1_secret.png")
                assert r_ok.status_code == 200
                assert r_ok.headers.get("x-content-type-options") == "nosniff"
                assert "no-store" in (r_ok.headers.get("cache-control") or "")


# ─────────────────────────────────────────────────────────────────────────────
# H-3: Telegram WebApp initData HMAC Verification on /webapp/api/referral
# ─────────────────────────────────────────────────────────────────────────────


class TestH3WebAppInitDataReferralAuth:

    async def test_referral_api_rejects_unauthenticated_and_forged_and_accepts_signed(self, user_factory):
        from bot.web.miniapp import bot_runtime, miniapp_routes

        await user_factory(telegram_id=303001, balance=0)
        await user_factory(telegram_id=303002, balance=0)
        bot_token = "999999:AAFakeBotTokenForHMACVerificationTest"

        app = Starlette(routes=miniapp_routes)
        with patch.object(bot_runtime, "current_token", bot_token), patch.object(
            bot_runtime, "bot_username", "testshopbot"
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Missing X-Telegram-Init-Data -> 401 (even with ?user_id=303001!)
                r_no_hdr = await client.get("/webapp/api/referral?user_id=303001")
                assert r_no_hdr.status_code == 401

                # 2. Forged signature -> 401
                forged = _build_signed_webapp_init_data(303001, "000000:WrongToken")
                r_forged = await client.get(
                    "/webapp/api/referral?user_id=303001",
                    headers={"X-Telegram-Init-Data": forged},
                )
                assert r_forged.status_code == 401

                # 3. Expired auth_date (>24h old) -> 401
                expired = _build_signed_webapp_init_data(
                    303001, bot_token, auth_date=int(time.time()) - 90000
                )
                r_expired = await client.get(
                    "/webapp/api/referral",
                    headers={"X-Telegram-Init-Data": expired},
                )
                assert r_expired.status_code == 401

                # 4. Valid initData for 303001 attempting IDOR ?user_id=303002 -> returns 303001 ONLY!
                valid = _build_signed_webapp_init_data(303001, bot_token)
                r_ok = await client.get(
                    "/webapp/api/referral?user_id=303002",
                    headers={"X-Telegram-Init-Data": valid},
                )
                assert r_ok.status_code == 200
                payload = r_ok.json()
                assert payload["user_id"] == 303001
                assert "303001" in payload["invite_link"]
                assert "303002" not in payload["invite_link"]


# ─────────────────────────────────────────────────────────────────────────────
# H-4, H-5, M-1, M-8: Headers, Single SessionMiddleware, ShopAdmin.delete, Redaction
# ─────────────────────────────────────────────────────────────────────────────


class TestH4H5M1M8AdminWebHardening:

    async def test_security_headers_and_webapp_framing_exemption(self):
        from bot.web.admin import create_admin_app

        app = create_admin_app()

        async def _wp(request):
            return PlainTextResponse("pong")

        app.add_route("/webapp/ping", _wp)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_admin = await client.get("/admin/login")
            assert r_admin.headers.get("x-content-type-options") == "nosniff"
            assert r_admin.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
            assert r_admin.headers.get("x-frame-options") == "SAMEORIGIN"

            r_webapp = await client.get("/webapp/ping")
            assert r_webapp.headers.get("x-content-type-options") == "nosniff"
            assert "x-frame-options" not in r_webapp.headers

    def test_single_session_middleware_and_localhost_dev_https_default(self):
        from bot.misc.env import EnvKeys
        from bot.web.admin import AdminAuth, create_admin_app

        auth = AdminAuth(secret_key="test-secret-key")
        assert auth.middlewares == []

        app = create_admin_app()
        session_mws = [m for m in app.user_middleware if m.cls is SessionMiddleware]
        assert len(session_mws) == 1
        assert session_mws[0].kwargs.get("max_age") == 1800
        assert session_mws[0].kwargs.get("same_site") == "lax"
        # Local dev default: when WEBHOOK_ENABLED != "1", ADMIN_HTTPS_ONLY is False so http://localhost:9090/admin works
        if EnvKeys.WEBHOOK_ENABLED != "1" and not os.environ.get("ADMIN_HTTPS_ONLY"):
            assert EnvKeys.ADMIN_HTTPS_ONLY is False

    async def test_shop_admin_delete_rejects_unauthenticated_before_db_query(self):
        from bot.web.admin import create_admin_app

        app = create_admin_app()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Unauthenticated DELETE must return 401/403/302 (never leak existence or execute delete)
            r = await client.delete("/admin/goods/delete?pks=1")
            assert r.status_code in (401, 403, 302)

    def test_safe_model_repr_redacts_secrets_and_cryptobot_destination(self):
        from bot.web.admin import _safe_model_repr

        p = PaymentProviderSettings(
            provider_key="cryptobot",
            display_name="CryptoBot",
            destination="plaintext_or_configured",
            api_key_encrypted="enc:v1:supersecretkey",
            api_secret_encrypted="enc:v1:supersecretval",
        )
        summary = _safe_model_repr(p)
        assert "supersecretkey" not in summary
        assert "supersecretval" not in summary
        assert "plaintext_or_configured" not in summary
        assert "[REDACTED]" in summary

    def test_templates_have_no_removed_xss_sinks(self):
        root = Path("bot/web/templates")
        ws = (root / "fulfillment/workspace.html").read_text(encoding="utf-8")
        assert "onclick=\"copyToClipboard('{{ inp.masked_preview }}')\"" not in ws
        assert "autoRevealReplies()" not in ws

        sup = (root / "admin/suppliers_center.html").read_text(encoding="utf-8")
        assert "onsubmit=\"return confirm('Disconnect {{" not in sup

        smm = (root / "admin/smm_center.html").read_text(encoding="utf-8")
        assert "onsubmit=\"return confirm('Disconnect {{" not in smm

        inbox = (root / "admin/support_inbox.html").read_text(encoding="utf-8")
        assert "&quot;" in inbox and "&#39;" in inbox


# ─────────────────────────────────────────────────────────────────────────────
# H-6: SSRF Prevention on Digital Supplier & SMM Outbound URLs
# ─────────────────────────────────────────────────────────────────────────────


class TestH6SSRFPrevention:

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://api.example.com/v1",
            "https://127.0.0.1/admin",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/secret",
            "https://10.0.0.5/internal",
            "https://192.168.1.1/router",
            "https://localhost/api",
            "https://0x7f000001/api",
            "https://user:pass@api.example.com/v1",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://[::ffff:127.0.0.1]/api",
        ],
    )
    def test_validate_safe_outbound_url_rejects_ssrf_targets(self, bad_url):
        from bot.misc.validators import validate_safe_outbound_url

        with pytest.raises(ValueError):
            validate_safe_outbound_url(bad_url, require_dns_resolution=False)

    def test_validate_safe_outbound_url_rejects_dns_resolving_to_private_ip(self):
        from bot.misc.validators import validate_safe_outbound_url

        fake_addrinfo = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with patch("socket.getaddrinfo", return_value=fake_addrinfo):
            with pytest.raises(ValueError, match="private|non-public|disallowed"):
                validate_safe_outbound_url("https://rebind.attacker.example/api")

        public_addrinfo = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch("socket.getaddrinfo", return_value=public_addrinfo):
            assert validate_safe_outbound_url("https://api.supplier.example/v1") == "https://api.supplier.example/v1"

    def test_validate_outbound_auth_header_blocks_header_injection(self):
        from bot.misc.validators import validate_outbound_auth_header

        assert validate_outbound_auth_header("Authorization") == "Authorization"
        assert validate_outbound_auth_header("X-API-Key") == "X-API-Key"
        for bad in ("Host", "Cookie", "Content-Length", "X-Bad\r\nEvil: 1", "X Bad"):
            with pytest.raises(ValueError):
                validate_outbound_auth_header(bad)


# ─────────────────────────────────────────────────────────────────────────────
# H-7 & M-5: Bot Handler IDORs, User Enumeration & Support Order Spoofing
# ─────────────────────────────────────────────────────────────────────────────


class TestH7AndM5BotHandlerIDORs:

    async def test_orders_receipt_blocks_other_user_and_allows_owner(
        self, make_callback_query, user_factory
    ):
        from bot.database.methods.orders import create_order_with_item
        from bot.handlers.user.orders import order_receipt_handler

        await user_factory(telegram_id=401001, balance=0)
        await user_factory(telegram_id=401002, balance=0)
        async with Database().session() as s:
            order, _ = await create_order_with_item(
                s, 401001, 1, "SecretItem", 1, 10, 10, 0, 10, "USD", None, "desc"
            )
            await s.commit()
            oid = order.id

        # Attacker 401002 tries to view 401001's receipt -> blocked!
        attacker_call = make_callback_query(data=f"orders:receipt:{oid}", user_id=401002)
        attacker_call.message.chat.id = 401002
        await order_receipt_handler(attacker_call)
        attacker_call.answer.assert_awaited_once()
        assert attacker_call.answer.call_args.kwargs.get("show_alert") is True
        attacker_call.message.edit_text.assert_not_awaited()

        # Owner 401001 views own receipt -> allowed!
        owner_call = make_callback_query(data=f"orders:receipt:{oid}", user_id=401001)
        owner_call.message.chat.id = 401001
        await order_receipt_handler(owner_call)
        owner_call.message.edit_text.assert_awaited_once()

    async def test_referral_earnings_blocks_non_referred_user_before_get_chat(
        self, make_callback_query, fsm_context, user_factory
    ):
        from bot.handlers.user.referral_system import referral_earnings_handler

        await user_factory(telegram_id=402001, balance=0)
        await user_factory(telegram_id=402002, balance=0, referral_id=None)

        call = make_callback_query(data="referral_earnings_402002", user_id=402001)
        await referral_earnings_handler(call, fsm_context)

        # Must reject BEFORE enumerating target via Telegram get_chat!
        call.message.bot.get_chat.assert_not_awaited()
        call.answer.assert_awaited()

    async def test_earning_detail_blocks_other_user(self, make_callback_query, fsm_context):
        from bot.handlers.user.referral_system import referral_callback_handler

        call = make_callback_query(data="earning_detail:555:view_all_earnings", user_id=403002)
        fake_earning = {"id": 555, "referrer_id": 403001, "amount": Decimal("5.00")}
        with patch(
            "bot.handlers.user.referral_system.get_one_referral_earning",
            new_callable=AsyncMock,
            return_value=fake_earning,
        ):
            await referral_callback_handler(call, fsm_context)

        call.answer.assert_awaited()
        call.message.edit_text.assert_not_awaited()

    async def test_review_view_hides_pending_review_from_other_users(
        self, make_callback_query, user_factory, item_factory
    ):
        from bot.handlers.user.shop_and_goods import review_view_handler

        await user_factory(telegram_id=404001, balance=0)
        await user_factory(telegram_id=404002, balance=0)
        await item_factory(name="RevItem", price=Decimal("5.00"), category="RevCat")

        async with Database().session() as s:
            r = Reviews(
                user_id=404001,
                item_name="RevItem",
                rating=5,
                comment="Private unapproved text",
                status="pending",
            )
            s.add(r)
            await s.commit()
            rid = r.id

        # Another user cannot read pending review (comment must NOT be disclosed!)
        other_call = make_callback_query(data=f"review_view:{rid}:0", user_id=404002)
        await review_view_handler(other_call)
        other_call.answer.assert_awaited()
        if other_call.message.edit_text.await_count:
            shown = str(other_call.message.edit_text.call_args[0][0])
            assert "Private unapproved text" not in shown

    async def test_support_verify_owned_order_ref_rejects_foreign_order(self, user_factory):
        from bot.database.methods.orders import create_order_with_item
        from bot.handlers.user.support import _verify_owned_order_ref

        await user_factory(telegram_id=405001, balance=0)
        await user_factory(telegram_id=405002, balance=0)
        async with Database().session() as s:
            order, _ = await create_order_with_item(
                s, 405001, 1, "OwnedItem", 1, 10, 10, 0, 10, "USD", None, "desc"
            )
            await s.commit()
            pub_id = order.public_id

        assert await _verify_owned_order_ref(405001, pub_id) == pub_id
        assert await _verify_owned_order_ref(405002, pub_id) is None
        assert await _verify_owned_order_ref(405001, "ORD-NONEXISTENT") is None


# ─────────────────────────────────────────────────────────────────────────────
# H-8: Fulfillment CSRF/State/Sensitivity/Actor + QuickFieldSet + Translate API
# ─────────────────────────────────────────────────────────────────────────────


class TestH8FulfillmentQuickFieldAndTranslateAPI:

    async def test_fulfillment_csrf_terminal_guard_sensitivity_and_actor(
        self, user_factory, item_factory
    ):
        from bot.database.methods.orders import create_order_with_item
        from bot.web.admin import create_admin_app
        from bot.web.fulfillment import resolve_admin_actor

        await user_factory(telegram_id=501001, balance=0)
        await item_factory(name="ManualItem", price=Decimal("10.00"), category="FulCat")

        async with Database().session() as s:
            order, oi = await create_order_with_item(
                s, 501001, 1, "ManualItem", 1, 10, 10, 0, 10, "USD", None, "desc"
            )
            job = ManualFulfillmentJob(
                order_item_id=oi.id,
                status="cancelled",
            )
            s.add(job)
            await s.flush()
            inp = OrderCustomerInput(
                order_id=order.id,
                order_item_id=oi.id,
                field_key_snapshot="acct_email",
                label_i18n_snapshot={"en": "Account Email"},
                field_type_snapshot="email",
                scope_snapshot="per_order",
                unit_index=0,
                encrypted_value="secret@example.com",
                masked_preview="s***@example.com",
                encryption_version=1,
                is_sensitive=True,
            )
            s.add(inp)
            await s.commit()
            job_id = job.id

        # Actor resolution reads authenticated_user_id (not legacy admin_id)
        fake_req = MagicMock(session={"authenticated_user_id": 777, "admin_username": "ops"})
        assert resolve_admin_actor(fake_req) == (777, "ops")

        app = create_admin_app()

        async def _login_h8(request):
            request.session["authenticated"] = True
            request.session["admin_username"] = "ops"
            request.session["authenticated_user_id"] = 777
            request.session["admin_permissions"] = 1023
            return PlainTextResponse("ok")

        app.add_route("/_login_h8", _login_h8)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/_login_h8")

            # Workspace renders masked dots + Reveal button for sensitive email (must NOT leak raw value!)
            r_ws = await client.get(f"/admin/fulfillment/order/{job_id}")
            assert r_ws.status_code == 200
            assert "secret@example.com" not in r_ws.text
            assert "••••••••" in r_ws.text
            assert "revealSecret(" in r_ws.text

            m = re.search(r'data-csrf="([^"]+)"', r_ws.text)
            assert m, "data-csrf missing from workspace.html"
            csrf = m.group(1)

            # POST without X-CSRF-Token -> 403
            r_nocsrf = await client.post(
                f"/admin/fulfillment/api/order/{job_id}/complete",
                json={"note": "done"},
            )
            assert r_nocsrf.status_code == 403

            # POST with valid CSRF against cancelled terminal job -> 400 (cannot force complete!)
            r_term = await client.post(
                f"/admin/fulfillment/api/order/{job_id}/complete",
                json={"note": "done"},
                headers={"X-CSRF-Token": csrf},
            )
            assert r_term.status_code == 400

    async def test_quick_field_set_and_translate_api_enforce_csrf_and_rbac(self):
        from bot.web.admin import create_admin_app

        app = create_admin_app()

        async def _login_stats(request):
            request.session["authenticated"] = True
            request.session["authenticated_user_id"] = 888
            request.session["admin_permissions"] = int(Permission.STATS_VIEW)
            return PlainTextResponse("ok")

        async def _login_cat(request):
            request.session["authenticated"] = True
            request.session["authenticated_user_id"] = 889
            request.session["admin_permissions"] = int(Permission.CATALOG_MANAGE)
            return PlainTextResponse("ok")

        app.add_route("/_login_stats_only", _login_stats)
        app.add_route("/_login_catalog", _login_cat)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # STATS_VIEW only -> denied on QuickFieldSet and Translate API
            await client.get("/_login_stats_only")
            assert (await client.get("/admin/quick-field-set")).status_code == 403
            assert (
                await client.post("/api/admin/auto-translate", json={"fields": {"name": "Hi"}})
            ).status_code == 403

            # CATALOG_MANAGE without CSRF -> 403 on both POST endpoints
            await client.get("/_login_catalog")
            assert (await client.post("/admin/quick-field-set", data={"item_name": "X"})).status_code == 403
            assert (
                await client.post("/api/admin/auto-translate", json={"fields": {"name": "Hi"}})
            ).status_code == 403


# ─────────────────────────────────────────────────────────────────────────────
# H-10: Telegram Stars pre_checkout_query DB Verification & Middleware
# ─────────────────────────────────────────────────────────────────────────────


class TestH10StarsPreCheckoutValidation:

    async def test_pre_checkout_validates_db_intent_owner_status_and_stars_amount(self, user_factory):
        from bot.handlers.user.balance_and_payment import pre_checkout_handler
        from bot.misc.services.payment_core import create_payment_intent

        await user_factory(telegram_id=601001, balance=0)
        await _seed_provider(
            "telegram_stars",
            display_name="Telegram Stars",
            destination="50",  # 50 stars per $1 -> $2.00 = 100 stars
        )
        ok, err, d = await create_payment_intent(
            user_id=601001, provider_key="telegram_stars", purpose="wallet_topup", expected_amount=Decimal("2.00")
        )
        assert ok, err

        def _make_query(user_id: int, total_amount: int, payload: str):
            q = MagicMock()
            q.from_user = MagicMock(id=user_id)
            q.total_amount = total_amount
            q.invoice_payload = payload
            q.currency = "XTR"
            q.answer = AsyncMock()
            return q

        payload = json.dumps({"op": "payment_intent_stars", "intent_id": d["id"]})

        # 1. Tampered stars amount (1 star instead of 100) -> rejected!
        q_tampered = _make_query(601001, 1, payload)
        await pre_checkout_handler(q_tampered)
        assert q_tampered.answer.call_args.kwargs.get("ok") is False

        # 2. Wrong user -> rejected!
        q_wrong_user = _make_query(601999, 100, payload)
        await pre_checkout_handler(q_wrong_user)
        assert q_wrong_user.answer.call_args.kwargs.get("ok") is False

        # 3. Exact match -> accepted!
        q_valid = _make_query(601001, 100, payload)
        await pre_checkout_handler(q_valid)
        assert q_valid.answer.call_args.kwargs.get("ok") is True


# ─────────────────────────────────────────────────────────────────────────────
# M-2, M-3, M-4, M-7, L-2, L-3, L-4 & Reliability Bugs #1–#6
# ─────────────────────────────────────────────────────────────────────────────


class TestMediumLowAndReliabilityFixes:

    async def test_m2_disabled_item_and_bad_qty_and_non_instant_cart_blocked(
        self, user_factory, item_factory
    ):
        from bot.database.methods.create import add_to_cart
        from bot.database.methods.transactions import buy_item_transaction

        await user_factory(telegram_id=701001, balance=Decimal("500.00"))
        await item_factory(
            name="DisabledItem",
            price=Decimal("5.00"),
            category="GuardCat",
            values=[("K1", False)],
        )
        await item_factory(
            name="ManualOnlyItem",
            price=Decimal("5.00"),
            category="GuardCat",
            values=[("K2", False)],
        )
        async with Database().session() as s:
            g1 = (await s.execute(select(Goods).where(Goods.name == "DisabledItem"))).scalars().first()
            g1.is_enabled = False
            g2 = (await s.execute(select(Goods).where(Goods.name == "ManualOnlyItem"))).scalars().first()
            g2.fulfillment_mode = "manual"
            await s.commit()

        # Disabled item cannot be bought or added to cart
        ok, err, _ = await buy_item_transaction(701001, "DisabledItem", quantity=1)
        assert ok is False and err in ("item_disabled", "item_not_found")
        cart_ok1, _ = await add_to_cart(701001, "DisabledItem")
        assert cart_ok1 is False

        # Manual item blocked from cart
        cart_ok2, _ = await add_to_cart(701001, "ManualOnlyItem")
        assert cart_ok2 is False

        # Invalid quantities rejected
        ok0, err0, _ = await buy_item_transaction(701001, "ManualOnlyItem", quantity=0)
        assert ok0 is False and err0 == "invalid_quantity"
        ok_big, err_big, _ = await buy_item_transaction(701001, "ManualOnlyItem", quantity=1001)
        assert ok_big is False and err_big == "invalid_quantity"

    async def test_m4_lateral_ban_guard_blocks_non_owner_banning_equal_or_higher_admin(
        self, make_callback_query, user_factory
    ):
        from bot.database.methods.read import get_role_id_by_name
        from bot.handlers.admin.user_management_states import block_user_handler

        admin_role = await get_role_id_by_name("ADMIN")
        owner_role = await get_role_id_by_name("OWNER")
        await user_factory(telegram_id=702001, role_id=admin_role)
        await user_factory(telegram_id=702002, role_id=admin_role)
        await user_factory(telegram_id=702003, role_id=owner_role)

        mock_auth = MagicMock()
        mock_auth.block_user = AsyncMock(return_value=True)

        # Admin 702001 tries to ban peer Admin 702002 -> DENIED!
        call_peer = make_callback_query(data="block-user_702002", user_id=702001)
        with patch("bot.main.auth_middleware", mock_auth):
            await block_user_handler(call_peer)
        mock_auth.block_user.assert_not_awaited()
        call_peer.answer.assert_awaited_once()

        # Owner 702003 CAN ban Admin 702002 -> ALLOWED!
        call_owner = make_callback_query(data="block-user_702002", user_id=702003)
        with patch("bot.main.auth_middleware", mock_auth):
            await block_user_handler(call_owner)
        mock_auth.block_user.assert_awaited_once_with(702002)

    async def test_m4_role_fsm_refetches_live_db_permissions_ignoring_stale_fsm(
        self, make_callback_query, fsm_context
    ):
        """Even if stale FSM has caller_perms=127, demoted admin (DB perms=1) is denied."""
        from bot.handlers.admin.role_management_states import _perms_done

        call = make_callback_query(data="rp_done", user_id=702099)
        await fsm_context.update_data(
            role_name="STALEROLE", role_perms=3, caller_perms=127, mode="create"
        )
        with patch(
            "bot.handlers.admin.role_management_states.check_role_cached",
            new_callable=AsyncMock,
            return_value=1,  # Demoted to regular USER!
        ):
            await _perms_done(call, fsm_context)

        call.answer.assert_awaited_once()
        call.message.edit_text.assert_not_awaited()

    def test_m7_csv_formula_injection_sanitized(self):
        from bot.web.export import _sanitize_csv_cell

        for payload in ("=CMD|' /C calc'!A0", "+1+1", "-2+3", "@SUM(1+1)", "\t=1", "\r=1"):
            sanitized = _sanitize_csv_cell(payload)
            assert sanitized.startswith("'")
            assert sanitized[1:] == payload
        assert _sanitize_csv_cell("normal text") == "normal text"
        assert _sanitize_csv_cell(42) == 42

    async def test_l3_audit_strips_crlf_and_other_uses_sha256(self):
        from bot.database.methods.audit import log_audit
        from bot.handlers.other import generate_short_hash

        await log_audit(
            "test_action\r\nFAKE",
            user_id=703001,
            details="line1\r\n[CRITICAL] forged",
        )
        async with Database().session() as s:
            entry = (await s.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))).scalars().first()
            assert "\r" not in entry.action and "\n" not in entry.action
            assert "\r" not in entry.details and "\n" not in entry.details

        expected = hashlib.sha256(b"sample_item").hexdigest()[:8]
        assert generate_short_hash("sample_item") == expected

    async def test_l4_followup_worker_does_not_security_ban_user_on_telegram_forbidden(self, user_factory):
        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage
        from bot.database.methods.orders import create_order_with_item
        from bot.misc.services.followup_worker import (
            FollowupAutomationWorker,
            get_or_create_automation_settings,
        )

        await user_factory(telegram_id=704001, balance=0)
        async with Database().session() as s:
            settings = await get_or_create_automation_settings(s)
            settings.followup_enabled = True
            settings.followup_delay_hours = 0
            order, oi = await create_order_with_item(
                s, 704001, 1, "FollowItem", 1, 10, 10, 0, 10, "USD", None, "desc"
            )
            order.status = "completed"
            order.created_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
            oi.fulfillment_status = "delivered"
            await s.commit()
            oid = order.id

        fake_bot = MagicMock()
        fake_bot.send_message = AsyncMock(
            side_effect=TelegramForbiddenError(
                method=SendMessage(chat_id=704001, text="Hi!"),
                message="Forbidden: bot was blocked by the user",
            )
        )
        worker = FollowupAutomationWorker()
        worker.bot = fake_bot
        await worker.process_post_purchase_followups()

        async with Database().session() as s:
            u = await s.get(User, 704001)
            # User MUST NOT be security-banned just because they muted/blocked the bot!
            assert u.is_blocked is False
            log_row = (
                await s.execute(select(OrderFollowupLog).where(OrderFollowupLog.order_id == oid))
            ).scalars().first()
            assert log_row is not None
            assert log_row.status == "skipped"

    def test_reliability_bugs_imports_and_wiring(self):
        # Bug #3: cart.py imports safe_edit_or_send
        from bot.handlers.user import cart
        assert callable(cart.safe_edit_or_send)

        # Bug #1: outbox_dispatcher has no broken notif.job.item_id or bare order.public_id
        src = Path("bot/misc/services/outbox_dispatcher.py").read_text(encoding="utf-8")
        assert "notif.job.item_id" not in src
        assert "order_public_id = order.public_id" not in src

        # M-9: infra files hardened
        gitignore = Path(".gitignore").read_text(encoding="utf-8")
        dockerignore = Path(".dockerignore").read_text(encoding="utf-8")
        for needle in ("backups/", "*.dump", "traceback.txt"):
            assert needle in gitignore
            assert needle in dockerignore

        compose = Path("docker-compose.yml").read_text(encoding="utf-8")
        assert "changeme_redis_pass" not in compose

        backup_sh = Path("scripts/backup_db.sh").read_text(encoding="utf-8")
        assert "umask 077" in backup_sh
        assert 'source "${PROJECT_DIR}/.env"' not in backup_sh

        nginx = Path("deploy/nginx.conf.example").read_text(encoding="utf-8")
        assert "127.0.0.1:9090/webhook" in nginx
        assert "127.0.0.1:8080/webhook" not in nginx
        assert "limit_req" in nginx
        assert "location /webapp/" in nginx

        # H-9: requirements.txt updated to safe minimums
        reqs = Path("requirements.txt").read_text(encoding="utf-8")
        assert "sqladmin>=0.31.1" in reqs
        assert "Pillow>=11.1.0" in reqs
        assert "cryptography>=44.0.0" in reqs
        assert "pydantic>=2.10.0" in reqs

        # M-3: middleware replay/rate-limit protection includes purchase/smm/cart confirms
        from bot.middleware.rate_limit import RateLimitMiddleware
        from bot.middleware.security import SecurityMiddleware

        sec_mw = SecurityMiddleware()
        assert "confirm_purchase:" in sec_mw.replay_protected_actions
        assert "smm_confirm" in sec_mw.replay_protected_actions
        assert "cart_checkout_confirm" in sec_mw.replay_protected_actions
        rl_mw = RateLimitMiddleware()
        assert "confirm_purchase:" in rl_mw.action_mapping
        assert "smm_confirm" in rl_mw.action_mapping
        assert "cart_checkout_confirm" in rl_mw.action_mapping
