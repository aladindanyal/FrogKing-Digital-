"""Phase 7A Payment Core: Unified Provider Registry, PaymentIntent Lifecycle, and Atomic Settlement.

Supports BOTH Direct Order Checkout (pay immediately for a selected product) and Wallet Top-Up,
with strict (provider_key, tx_reference) replay protection and automatic wallet-credit fallback
if a product goes out of stock or amount is short during payment.

Phase 7B registers BinancePayVerifier & BybitVerifier into PROVIDER_VERIFIERS.
Phase 7C registers UsdtBep20Verifier & UsdtTrc20Verifier into PROVIDER_VERIFIERS.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import logging
import secrets
from types import SimpleNamespace
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.methods.transactions import (
    buy_item_transaction,
    process_payment_with_referral,
)
from bot.database.models.main import (
    Goods,
    PaymentIntent,
    PaymentProviderSettings,
)

logger = logging.getLogger(__name__)

PROVIDER_DEFAULTS = [
    ("binance_pay", "🟡 Binance Pay (UID)", Decimal("0.10"), Decimal("5000.00"), 20, 0),
    ("usdt_bep20", "💎 USDT (BEP20)", Decimal("0.10"), Decimal("10000.00"), 30, 3),
    ("usdt_ton", "💠 USDT (TON)", Decimal("0.10"), Decimal("10000.00"), 30, 1),
    ("usdt_polygon", "🟣 USDT (Polygon)", Decimal("0.10"), Decimal("10000.00"), 30, 5),
    ("cryptobot", "🤖 CryptoBot (1-Tap)", Decimal("0.10"), Decimal("5000.00"), 30, 0),
    ("bybit_uid", "⚫ Bybit Pay (UID)", Decimal("0.10"), Decimal("5000.00"), 20, 0),
    ("usdt_trc20", "🔴 USDT (TRC20)", Decimal("5.00"), Decimal("10000.00"), 30, 3),
    ("telegram_stars", "⭐ Stars (Card)", Decimal("0.50"), Decimal("500.00"), 30, 0),
]

VALID_PROVIDER_KEYS = {p[0] for p in PROVIDER_DEFAULTS}
PROVIDER_LABELS = {p[0]: p[1] for p in PROVIDER_DEFAULTS}


def calculate_stars_amount(amount: Decimal, rate_str: str) -> int:
    """Convert USD/USDT amount to integer Telegram Stars (rounded up, min 1)."""
    import math
    rate = Decimal(str(rate_str).strip())
    if rate <= 0:
        raise ValueError("Stars rate must be positive")
    return max(1, int(math.ceil(float(Decimal(str(amount)) * rate))))


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _generate_public_id() -> str:
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    rand_part = secrets.token_hex(4).upper()
    return f"PAY-{date_part}-{rand_part}"


@dataclasses.dataclass(frozen=True)
class VerificationResult:
    """Standard result returned by any Phase 7B/7C payment verifier."""

    status: str  # 'confirmed' | 'pending' | 'rejected' | 'not_configured'
    received_amount: Optional[Decimal] = None
    confirmations: int = 0
    reason: str = ""
    canonical_tx_id: Optional[str] = None


class BasePaymentVerifier:
    """Abstract interface implemented by BinancePayVerifier, BybitVerifier, UsdtBep20Verifier, UsdtTrc20Verifier."""

    provider_key: str = ""

    async def verify(
        self,
        *,
        intent: PaymentIntent,
        provider_settings: PaymentProviderSettings,
        tx_reference: str,
    ) -> VerificationResult:
        return VerificationResult(
            status="not_configured",
            reason=f"Automatic verifier for '{self.provider_key}' is not configured yet.",
        )


# Registry populated by Phase 7B (Binance/Bybit) and Phase 7C (BEP20/TRC20)
PROVIDER_VERIFIERS: dict[str, BasePaymentVerifier] = {}


def register_payment_verifier(verifier: BasePaymentVerifier) -> None:
    PROVIDER_VERIFIERS[verifier.provider_key] = verifier


_PROVIDER_ORDER = {p[0]: idx for idx, p in enumerate(PROVIDER_DEFAULTS)}


async def ensure_default_providers(session) -> list[PaymentProviderSettings]:
    """Ensure all default PaymentProviderSettings rows exist, ordered by commercial priority."""
    existing = (
        await session.execute(select(PaymentProviderSettings).order_by(PaymentProviderSettings.id.asc()))
    ).scalars().all()
    existing_keys = {p.provider_key for p in existing}

    created_any = False
    for key, name, mn, mx, exp, conf in PROVIDER_DEFAULTS:
        if key not in existing_keys:
            session.add(
                PaymentProviderSettings(
                    provider_key=key,
                    display_name=name,
                    is_enabled=False,
                    destination="80" if key == "telegram_stars" else None,
                    min_amount=mn,
                    max_amount=mx,
                    expiry_minutes=exp,
                    required_confirmations=conf,
                )
            )
            created_any = True
    if created_any:
        await session.flush()
        existing = (
            await session.execute(select(PaymentProviderSettings).order_by(PaymentProviderSettings.id.asc()))
        ).scalars().all()
    return sorted(list(existing), key=lambda p: (_PROVIDER_ORDER.get(p.provider_key, 99), p.id))


async def get_enabled_providers(amount: Optional[Decimal] = None) -> list[dict]:
    """Return enabled providers that have a configured destination address/UID (optionally filtered by amount)."""
    async with Database().session() as session:
        rows = await ensure_default_providers(session)
        await session.commit()

    enabled = []
    for p in rows:
        if not p.is_enabled:
            continue
        if not (p.destination and p.destination.strip()):
            continue
        if amount is not None:
            amt = Decimal(str(amount))
            if amt < Decimal(str(p.min_amount)) or amt > Decimal(str(p.max_amount)):
                continue
        enabled.append(
            {
                "provider_key": p.provider_key,
                "display_name": p.display_name,
                "destination": p.destination.strip(),
                "min_amount": Decimal(str(p.min_amount)),
                "max_amount": Decimal(str(p.max_amount)),
                "expiry_minutes": p.expiry_minutes,
                "required_confirmations": p.required_confirmations,
                "instructions": p.instructions or "",
            }
        )
    return enabled


async def create_payment_intent(
    *,
    user_id: int,
    provider_key: str,
    purpose: str,
    expected_amount: Decimal,
    currency: str = "USDT",
    item_id: Optional[int] = None,
    item_name_snapshot: Optional[str] = None,
    quantity: int = 1,
    promo_code: Optional[str] = None,
) -> tuple[bool, str, Optional[dict]]:
    """Create a durable PaymentIntent after validating provider settings and limits."""
    if provider_key not in VALID_PROVIDER_KEYS:
        return False, "Unsupported payment provider.", None
    if purpose not in ("direct_order", "wallet_topup"):
        return False, "Invalid payment purpose.", None

    amt = Decimal(str(expected_amount)).quantize(Decimal("0.01"))
    if amt <= 0:
        return False, "Payment amount must be greater than zero.", None

    now = datetime.now(timezone.utc)
    async with Database().session() as session:
        await ensure_default_providers(session)
        prov = (
            await session.execute(
                select(PaymentProviderSettings).where(PaymentProviderSettings.provider_key == provider_key)
            )
        ).scalar_one_or_none()

        if not prov or not prov.is_enabled or not (prov.destination and prov.destination.strip()):
            return False, "This payment method is currently unavailable.", None

        min_amt = Decimal(str(prov.min_amount))
        max_amt = Decimal(str(prov.max_amount))
        if amt < min_amt or amt > max_amt:
            return False, f"Amount must be between {min_amt} and {max_amt} {currency}.", None

        if purpose == "direct_order":
            if item_id is None:
                return False, "Missing product ID for direct order payment.", None
            item = await session.get(Goods, item_id)
            if not item or not item.is_enabled:
                return False, "Selected product is unavailable.", None
            item_name_snapshot = item_name_snapshot or item.name

        expires_at = now + timedelta(minutes=max(5, int(prov.expiry_minutes)))
        stored_destination = "cryptobot_pending" if provider_key == "cryptobot" else prov.destination.strip()
        intent = PaymentIntent(
            public_id=_generate_public_id(),
            user_id=user_id,
            provider_key=provider_key,
            purpose=purpose,
            status="awaiting_tx",
            expected_amount=amt,
            currency=currency,
            destination=stored_destination,
            item_id=item_id,
            item_name_snapshot=item_name_snapshot,
            quantity=max(1, int(quantity or 1)),
            promo_code=promo_code,
            expires_at=expires_at,
        )
        session.add(intent)
        await session.commit()
        await session.refresh(intent)

        # For CryptoBot 1-tap invoices, create the remote invoice immediately and store its ID/URL (never the API token!)
        cryptobot_pay_url = ""
        cryptobot_invoice_id = ""
        if provider_key == "cryptobot":
            from bot.misc.services.payment_verifiers import create_cryptobot_invoice

            desc = (
                f"Order: {item_name_snapshot} x{intent.quantity} ({intent.public_id})"
                if purpose == "direct_order"
                else f"Wallet Top-Up ${amt} ({intent.public_id})"
            )
            cb_ok, cb_err, cb_data = await create_cryptobot_invoice(
                provider_settings=prov,
                amount_usd=amt,
                description=desc,
                payload=intent.public_id,
                expires_in=max(300, int(prov.expiry_minutes) * 60),
            )
            if not cb_ok or not cb_data:
                intent.status = "failed"
                intent.error_message = (cb_err or "CryptoBot invoice creation failed")[:250]
                await session.commit()
                return False, cb_err or "Could not create CryptoBot invoice. Please try another method.", None

            cryptobot_invoice_id = str(cb_data["invoice_id"])
            cryptobot_pay_url = str(cb_data["pay_url"])
            intent.destination = f"cb:{cryptobot_invoice_id}|{cryptobot_pay_url}"[:158]
            await session.commit()

        return True, "", {
            "id": intent.id,
            "public_id": intent.public_id,
            "provider_key": intent.provider_key,
            "display_name": prov.display_name,
            "purpose": intent.purpose,
            "expected_amount": Decimal(str(intent.expected_amount)).quantize(Decimal("0.01")),
            "min_amount": Decimal(str(prov.min_amount)).quantize(Decimal("0.01")),
            "max_amount": Decimal(str(prov.max_amount)).quantize(Decimal("0.01")),
            "currency": intent.currency,
            "destination": intent.destination,
            "cryptobot_invoice_id": cryptobot_invoice_id,
            "cryptobot_pay_url": cryptobot_pay_url,
            "expiry_minutes": prov.expiry_minutes,
            "required_confirmations": prov.required_confirmations,
            "instructions": prov.instructions or "",
            "item_id": intent.item_id,
            "item_name": intent.item_name_snapshot,
            "quantity": intent.quantity,
        }


async def cancel_payment_intent(intent_id: int, user_id: int) -> bool:
    """Cancel an awaiting_tx PaymentIntent owned by user_id."""
    async with Database().session() as session:
        intent = (
            await session.execute(
                select(PaymentIntent)
                .where(PaymentIntent.id == intent_id, PaymentIntent.user_id == user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if not intent or intent.status != "awaiting_tx":
            return False
        intent.status = "cancelled"
        await session.commit()
        return True


async def _release_verifying_claim(intent_id: int, new_status: str = "awaiting_tx") -> None:
    """Safely release a 'verifying' claim back to 'awaiting_tx' (or 'expired') if verification did not confirm."""
    async with Database().session() as session:
        await session.execute(
            update(PaymentIntent)
            .where(PaymentIntent.id == intent_id, PaymentIntent.status == "verifying")
            .values(status=new_status)
        )
        await session.commit()


def _build_payment_external_id(provider_key: str, canonical_tx_id: str) -> str:
    """Build a collision-free Payments.external_id scoped globally to (provider, canonical_tx_id)."""
    raw = f"{provider_key}:{canonical_tx_id}"
    if len(raw) <= 128:
        return raw
    digest = hashlib.sha256(canonical_tx_id.encode("utf-8")).hexdigest()
    return f"{provider_key}:sha256:{digest}"[:128]


async def submit_and_verify_payment_intent(
    *,
    intent_id: int,
    user_id: int,
    tx_reference: str,
) -> tuple[str, str, Optional[dict]]:
    """Verify a submitted TxID / Order ID via the registered provider verifier and settle atomically.

    Returns (outcome, message, details) where outcome is one of:
    'fulfilled', 'credited_wallet', 'pending', 'rejected', 'not_configured', 'expired', 'duplicate'.
    """
    clean_ref = (tx_reference or "").strip()
    if not clean_ref or len(clean_ref) < 4 or len(clean_ref) > 256:
        return "rejected", "Invalid transaction ID / order number format.", None

    now = datetime.now(timezone.utc)
    async with Database().session() as session:
        intent = (
            await session.execute(
                select(PaymentIntent)
                .where(PaymentIntent.id == intent_id, PaymentIntent.user_id == user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()

        if not intent:
            return "rejected", "Payment session not found.", None

        if intent.status in ("fulfilled", "credited_wallet"):
            return intent.status, "This payment has already been processed.", {
                "public_id": intent.public_id,
                "order_id": intent.fulfilled_order_id,
            }

        if intent.status in ("verifying", "paid"):
            return "pending", "This payment is already being verified. Please wait a few seconds.", None

        if intent.status in ("cancelled", "expired", "failed"):
            return "expired", "This payment invoice is no longer active. Please start a new payment.", None

        if _ensure_utc(intent.expires_at) <= now:
            intent.status = "expired"
            await session.commit()
            return "expired", "This payment invoice has expired. Please create a new one.", None

        # Fast preliminary replay check before hitting external API
        dup = (
            await session.execute(
                select(PaymentIntent.id).where(
                    PaymentIntent.provider_key == intent.provider_key,
                    PaymentIntent.tx_reference == clean_ref[:160],
                    PaymentIntent.id != intent.id,
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            return "duplicate", "This Transaction ID / Order Number has already been used.", None

        prov = (
            await session.execute(
                select(PaymentProviderSettings).where(
                    PaymentProviderSettings.provider_key == intent.provider_key
                )
            )
        ).scalar_one_or_none()

        verifier = PROVIDER_VERIFIERS.get(intent.provider_key)
        if verifier is None or prov is None:
            return (
                "not_configured",
                f"Automatic verifier for {intent.provider_key} is not yet active.",
                None,
            )

        intent_snapshot = SimpleNamespace(
            id=intent.id,
            public_id=intent.public_id,
            user_id=intent.user_id,
            provider_key=intent.provider_key,
            purpose=intent.purpose,
            expected_amount=intent.expected_amount,
            currency=intent.currency,
            destination=intent.destination,
            created_at=intent.created_at,
            expires_at=intent.expires_at,
        )
        prov_snapshot = SimpleNamespace(
            provider_key=prov.provider_key,
            display_name=prov.display_name,
            destination=prov.destination,
            min_amount=prov.min_amount,
            max_amount=prov.max_amount,
            expiry_minutes=prov.expiry_minutes,
            required_confirmations=prov.required_confirmations,
            instructions=prov.instructions,
            api_key_encrypted=prov.api_key_encrypted,
            api_secret_encrypted=prov.api_secret_encrypted,
        )

        # Atomically claim intent before calling external verifier (prevents concurrent double-settlement)
        claim_res = await session.execute(
            update(PaymentIntent)
            .where(PaymentIntent.id == intent_id, PaymentIntent.status == "awaiting_tx")
            .values(status="verifying")
        )
        await session.commit()
        if claim_res.rowcount != 1:
            return "pending", "This payment is already being verified. Please wait a few seconds.", None

    # Run external API / blockchain verification outside DB lock
    try:
        v_res = await verifier.verify(
            intent=intent_snapshot,
            provider_settings=prov_snapshot,
            tx_reference=clean_ref,
        )
    except Exception as exc:
        logger.error("Payment verifier exception for intent %s: %s", intent_id, exc)
        await _release_verifying_claim(intent_id, "awaiting_tx")
        return "rejected", "Verification failed due to a temporary network error. Please try again.", None

    if v_res.status == "pending":
        await _release_verifying_claim(intent_id, "awaiting_tx")
        return "pending", v_res.reason or "Transaction found but waiting for more confirmations. Please try again in a moment.", None
    if v_res.status == "not_configured":
        await _release_verifying_claim(intent_id, "awaiting_tx")
        return "not_configured", v_res.reason or "Automatic verifier is not configured.", None
    if v_res.status != "confirmed" or v_res.received_amount is None or v_res.received_amount <= 0:
        await _release_verifying_claim(intent_id, "awaiting_tx")
        return "rejected", v_res.reason or "Transaction could not be verified. Please double-check your TxID/Order ID.", None

    canonical_ref = (v_res.canonical_tx_id or clean_ref).strip()[:160]
    if not canonical_ref:
        await _release_verifying_claim(intent_id, "awaiting_tx")
        return "rejected", "Invalid canonical transaction reference.", None

    return await settle_confirmed_payment_intent(
        intent_id=intent_id,
        tx_reference=canonical_ref,
        received_amount=Decimal(str(v_res.received_amount)).quantize(Decimal("0.01")),
    )


async def settle_confirmed_payment_intent(
    *,
    intent_id: int,
    tx_reference: str,
    received_amount: Decimal,
) -> tuple[str, str, Optional[dict]]:
    """Atomically settle a verified payment intent (credits wallet and fulfills direct order with safe fallback)."""
    now = datetime.now(timezone.utc)
    clean_ref = (tx_reference or "").strip()[:160]
    if not clean_ref:
        await _release_verifying_claim(intent_id, "awaiting_tx")
        return "rejected", "Invalid transaction reference.", None
    recv = Decimal(str(received_amount)).quantize(Decimal("0.01"))

    async with Database().session() as session:
        intent = (
            await session.execute(
                select(PaymentIntent).where(PaymentIntent.id == intent_id).with_for_update()
            )
        ).scalar_one_or_none()

        if not intent:
            return "rejected", "Payment intent not found.", None
        if intent.status in ("paid", "fulfilled", "credited_wallet"):
            return intent.status, "Payment already settled.", {
                "public_id": intent.public_id,
                "order_id": intent.fulfilled_order_id,
            }
        if intent.status in ("cancelled", "expired", "failed"):
            return "expired", "This payment invoice is no longer active.", None

        # Enforce uniqueness on canonical tx_reference across all intents for this provider BEFORE settlement
        dup = (
            await session.execute(
                select(PaymentIntent.id).where(
                    PaymentIntent.provider_key == intent.provider_key,
                    PaymentIntent.tx_reference == clean_ref,
                    PaymentIntent.id != intent.id,
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            if intent.status == "verifying":
                intent.status = "awaiting_tx"
                await session.commit()
            return "duplicate", "This Transaction ID / Order Number has already been used.", None

        intent.tx_reference = clean_ref
        intent.received_amount = recv
        intent.verified_at = now
        intent.status = "paid"
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            await _release_verifying_claim(intent_id, "awaiting_tx")
            return "duplicate", "This Transaction ID / Order Number has already been used.", None

        user_id = intent.user_id
        provider_key = intent.provider_key
        purpose = intent.purpose
        expected_amt = Decimal(str(intent.expected_amount)).quantize(Decimal("0.01"))
        currency = intent.currency
        item_name = intent.item_name_snapshot
        quantity = intent.quantity
        promo_code = intent.promo_code
        public_id = intent.public_id

    # 1. Credit user's wallet atomically through the global idempotent payment ledger
    external_id = _build_payment_external_id(provider_key, clean_ref)
    credited, err_msg = await process_payment_with_referral(
        user_id=user_id,
        amount=recv,
        provider=provider_key,
        external_id=external_id,
    )
    if not credited:
        async with Database().session() as session:
            intent = (
                await session.execute(
                    select(PaymentIntent).where(PaymentIntent.id == intent_id).with_for_update()
                )
            ).scalar_one_or_none()
            if intent and intent.status == "paid":
                if err_msg == "already_processed":
                    intent.status = "failed"
                    intent.error_message = "Duplicate canonical transaction blocked by global ledger"
                else:
                    intent.status = "failed"
                    intent.error_message = str(err_msg)[:250]
                await session.commit()
        if err_msg == "already_processed":
            return "duplicate", "This Transaction ID / Order Number has already been used.", None
        return "rejected", f"Failed to credit payment: {err_msg}", None

    await log_audit(
        "payment_intent_settled",
        user_id=user_id,
        resource_type="PaymentIntent",
        resource_id=public_id,
        details=f"provider={provider_key}, purpose={purpose}, received={recv}, tx={clean_ref}",
    )

    prov_label = PROVIDER_LABELS.get(provider_key, str(provider_key))

    # 2. If wallet top-up, check independent Wallet Top-Up Bonus (strictly idempotent per PaymentIntent) and finish!
    if purpose == "wallet_topup":
        from bot.database.methods.cache_utils import safe_create_task
        from bot.misc.services.growth_service import credit_wallet_topup_bonus
        from bot.misc.services.owner_alerts import notify_owner_wallet_topup

        topup_bonus = Decimal("0.00")
        try:
            topup_bonus = await credit_wallet_topup_bonus(
                user_id=user_id,
                topup_amount=recv,
                reference=public_id,
                intent_id=intent_id,
            )
        except Exception as exc:
            logger.warning("Failed to credit wallet top-up bonus for %s: %s", public_id, exc)

        async with Database().session() as session:
            intent = await session.get(PaymentIntent, intent_id)
            if intent and intent.status == "paid":
                intent.status = "credited_wallet"
                await session.commit()

        safe_create_task(
            notify_owner_wallet_topup(
                user_id=user_id,
                amount=recv,
                currency=currency,
                payment_label=prov_label,
                bonus_amount=topup_bonus,
                reference=public_id,
            )
        )

        total_added = (recv + topup_bonus).quantize(Decimal("0.01"))
        if topup_bonus > Decimal("0.00"):
            msg = (
                f"Payment confirmed! {recv} {currency} + 🎁 {topup_bonus} {currency} Top-Up Bonus "
                f"= {total_added} {currency} added to your wallet!"
            )
        else:
            msg = f"Payment confirmed! {recv} {currency} has been added to your wallet."

        return "credited_wallet", msg, {
            "public_id": public_id,
            "received_amount": recv,
            "bonus_amount": topup_bonus,
            "total_credited": total_added,
            "currency": currency,
        }

    # 3. Direct order checkout: if underpaid, safely keep funds in wallet
    if recv < expected_amt:
        from bot.database.methods.cache_utils import safe_create_task
        from bot.misc.services.owner_alerts import notify_owner_wallet_topup

        async with Database().session() as session:
            intent = await session.get(PaymentIntent, intent_id)
            if intent:
                intent.status = "credited_wallet"
                intent.error_message = f"Underpaid ({recv} < {expected_amt}); credited to wallet"
                await session.commit()
        safe_create_task(
            notify_owner_wallet_topup(
                user_id=user_id,
                amount=recv,
                currency=currency,
                payment_label=prov_label,
                reference=public_id,
                note=f"Underpaid direct checkout ({recv} < {expected_amt}); credited to wallet",
            )
        )
        return (
            "credited_wallet",
            f"Received {recv} {currency} (less than {expected_amt} {currency}). Funds were safely added to your wallet.",
            {"public_id": public_id, "received_amount": recv, "currency": currency},
        )

    # 4. Attempt automatic instant purchase of the selected product
    # If this is a manual-fulfillment product, attach the user's latest pending intake draft token automatically!
    draft_public_token = None
    async with Database().session() as session:
        intent_row = await session.get(PaymentIntent, intent_id)
        if intent_row and intent_row.item_id:
            g_obj = await session.get(Goods, intent_row.item_id)
            if g_obj and getattr(g_obj, "fulfillment_mode", "instant") == "manual":
                from bot.database.models.main import CheckoutIntakeDraft
                draft_row = (
                    await session.execute(
                        select(CheckoutIntakeDraft)
                        .where(
                            CheckoutIntakeDraft.user_id == user_id,
                            CheckoutIntakeDraft.goods_id == g_obj.id,
                            CheckoutIntakeDraft.status == "pending",
                        )
                        .order_by(CheckoutIntakeDraft.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if draft_row:
                    draft_public_token = draft_row.public_token

    buy_ok, buy_err, buy_details = await buy_item_transaction(
        telegram_id=user_id,
        item_name=item_name,
        promo_code=promo_code,
        quantity=quantity,
        draft_public_token=draft_public_token,
        payment_label=prov_label,
    )
    if buy_ok and buy_details:
        order_id = buy_details.get("order_id")
        async with Database().session() as session:
            intent = await session.get(PaymentIntent, intent_id)
            if intent:
                intent.status = "fulfilled"
                intent.fulfilled_order_id = order_id
                await session.commit()
        return "fulfilled", "Payment confirmed and your order has been delivered!", {
            "public_id": public_id,
            "order_id": order_id,
            "buy_details": buy_details,
            "received_amount": recv,
            "currency": currency,
        }

    # 5. Safe fallback: stock sold out or product changed during payment -> keep funds in wallet!
    from bot.database.methods.cache_utils import safe_create_task
    from bot.misc.services.owner_alerts import notify_owner_wallet_topup

    async with Database().session() as session:
        intent = await session.get(PaymentIntent, intent_id)
        if intent:
            intent.status = "credited_wallet"
            intent.error_message = f"Auto-delivery fallback ({buy_err}); credited to wallet"
            await session.commit()
    safe_create_task(
        notify_owner_wallet_topup(
            user_id=user_id,
            amount=recv,
            currency=currency,
            payment_label=prov_label,
            reference=public_id,
            note=f"Auto-delivery fallback ({buy_err}); credited to wallet",
        )
    )
    return (
        "credited_wallet",
        f"Payment confirmed! However the product could not be delivered right now ({buy_err}), so {recv} {currency} has been safely added to your wallet.",
        {"public_id": public_id, "received_amount": recv, "currency": currency},
    )
