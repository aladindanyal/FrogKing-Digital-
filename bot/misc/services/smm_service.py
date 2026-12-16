"""Phase 8A/8B/8C SMM Service: Perfect Panel v2 Client, Order Placement, Status Sync, and Idempotent Auto-Refunds."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import secrets
from typing import Any, Optional

import aiohttp
from sqlalchemy import select

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    Categories,
    Goods,
    ItemValues,
    SmmOrder,
    SmmProductMapping,
    SmmProvider,
    User,
)

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20)
_SERVICES_CACHE: dict[int, tuple[float, list[dict[str, Any]]]] = {}
_SERVICES_CACHE_TTL_SECONDS = 300

ACTIVE_SMM_STATUSES = ("submitted", "in_progress", "processing")
TERMINAL_SMM_STATUSES = ("completed", "partial", "canceled", "failed")


def _generate_smm_public_id() -> str:
    date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
    rand_part = secrets.token_hex(4).upper()
    return f"SMM-{date_part}-{rand_part}"


def calculate_smm_cost(price_per_1000: Decimal, quantity: int) -> Decimal:
    """Calculate total order cost from per-1000 rate and quantity (min $0.01)."""
    qty = int(quantity)
    if qty <= 0:
        raise ValueError("Quantity must be positive")
    rate = Decimal(str(price_per_1000))
    if rate <= 0:
        raise ValueError("Price per 1000 must be positive")
    cost = (rate * Decimal(qty) / Decimal(1000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return max(Decimal("0.01"), cost)


def normalize_provider_status(raw_status: str) -> str:
    """Normalize Perfect Panel status strings into internal SmmOrder status."""
    s = (raw_status or "").strip().lower()
    if s in ("completed", "complete", "done"):
        return "completed"
    if s in ("partial",):
        return "partial"
    if s in ("canceled", "cancelled", "refunded", "fail", "failed"):
        return "canceled"
    if s in ("processing", "pending"):
        return "processing"
    return "in_progress"


class SmmApiClient:
    """Standard Perfect Panel v2 HTTP POST client (compatible with 95%+ of SMM panels)."""

    @staticmethod
    async def _post(api_url: str, payload: dict[str, Any]) -> tuple[bool, Any, str]:
        from bot.misc.validators import validate_safe_outbound_url

        url = (api_url or "").strip()
        try:
            validate_safe_outbound_url(url, require_dns_resolution=True)
        except ValueError as exc:
            return False, None, f"Invalid SMM provider API URL: {exc}"
        try:
            async with aiohttp.ClientSession(timeout=_HTTP_TIMEOUT) as session:
                async with session.post(url, data=payload, allow_redirects=False) as resp:
                    if resp.status != 200:
                        text = (await resp.text())[:200]
                        return False, None, f"HTTP {resp.status}: {text}"
                    data = await resp.json(content_type=None)
        except Exception as exc:
            return False, None, f"SMM API connection error: {exc}"

        if isinstance(data, dict) and data.get("error"):
            return False, data, str(data.get("error"))
        return True, data, ""

    @classmethod
    async def get_balance(cls, api_url: str, api_key: str) -> tuple[bool, str, str]:
        ok, data, err = await cls._post(api_url, {"key": api_key, "action": "balance"})
        if not ok or not isinstance(data, dict):
            return False, "", err or "Unexpected balance response."
        bal = data.get("balance")
        cur = data.get("currency", "USD")
        if bal is None:
            return False, "", "Provider did not return a balance field."
        return True, f"{bal} {cur}".strip(), ""

    @classmethod
    async def get_services(cls, api_url: str, api_key: str) -> tuple[bool, list[dict], str]:
        ok, data, err = await cls._post(api_url, {"key": api_key, "action": "services"})
        if not ok:
            return False, [], err
        if not isinstance(data, list):
            return False, [], "Provider did not return a services list."
        return True, data, ""

    @classmethod
    async def add_order(
        cls,
        *,
        api_url: str,
        api_key: str,
        service_id: str,
        link: str,
        quantity: int,
    ) -> tuple[bool, str, str]:
        ok, data, err = await cls._post(
            api_url,
            {
                "key": api_key,
                "action": "add",
                "service": str(service_id),
                "link": link,
                "quantity": int(quantity),
            },
        )
        if not ok or not isinstance(data, dict):
            return False, "", err or "Failed to submit order to SMM provider."
        order_id = data.get("order")
        if order_id is None:
            return False, "", "SMM provider response missing 'order' ID."
        return True, str(order_id), ""

    @classmethod
    async def get_order_status(
        cls,
        *,
        api_url: str,
        api_key: str,
        provider_order_id: str,
    ) -> tuple[bool, dict[str, Any], str]:
        ok, data, err = await cls._post(
            api_url,
            {
                "key": api_key,
                "action": "status",
                "order": str(provider_order_id),
            },
        )
        if not ok or not isinstance(data, dict):
            return False, {}, err or "Failed to query SMM order status."
        return True, data, ""


async def get_smm_mapping_for_item(item_id: int) -> Optional[dict[str, Any]]:
    """Return active SMM mapping + provider details for a Goods item, or None if not an SMM product."""
    async with Database().session() as session:
        row = (
            await session.execute(
                select(SmmProductMapping, SmmProvider, Goods)
                .join(SmmProvider, SmmProductMapping.provider_id == SmmProvider.id)
                .join(Goods, SmmProductMapping.item_id == Goods.id)
                .where(
                    SmmProductMapping.item_id == int(item_id),
                    SmmProductMapping.is_enabled.is_(True),
                    SmmProvider.is_enabled.is_(True),
                    Goods.is_enabled.is_(True),
                )
            )
        ).first()
        if not row:
            return None
        mapping, provider, item = row
        return {
            "mapping_id": mapping.id,
            "item_id": item.id,
            "item_name": item.name,
            "price_per_1000": Decimal(str(item.price)),
            "provider_id": provider.id,
            "provider_name": provider.name,
            "service_id": mapping.service_id,
            "min_quantity": mapping.min_quantity,
            "max_quantity": mapping.max_quantity,
        }


async def check_and_save_provider_balance(provider_id: int) -> tuple[bool, str]:
    """Fetch provider balance from API and persist last_balance/last_checked_at."""
    from bot.misc.services.payment_verifiers import decrypt_provider_secret

    async with Database().session() as session:
        prov = await session.get(SmmProvider, int(provider_id))
        if not prov:
            return False, "Provider not found."
        api_url, api_key = prov.api_url, decrypt_provider_secret(prov.api_key)

    ok, bal_str, err = await SmmApiClient.get_balance(api_url, api_key)
    if not ok:
        return False, err

    async with Database().session() as session:
        prov = await session.get(SmmProvider, int(provider_id))
        if prov:
            prov.last_balance = bal_str
            prov.last_checked_at = datetime.now(timezone.utc)
            await session.commit()
    return True, bal_str


async def apply_smm_refund(
    *,
    smm_order_id: int,
    refund_amount: Decimal,
    new_status: str,
    reason: str = "",
    remains: Optional[int] = None,
) -> tuple[bool, Decimal]:
    """Atomically and idempotently refund an SMM order back to user's wallet.

    Guarantees an order can NEVER be refunded twice or for more than total_cost.
    """
    amt = Decimal(str(refund_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    now = datetime.now(timezone.utc)

    async with Database().session() as session:
        order = (
            await session.execute(
                select(SmmOrder).where(SmmOrder.id == int(smm_order_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not order:
            return False, Decimal("0.00")

        order.status = new_status
        if remains is not None:
            order.remains = remains
        if reason:
            order.error_message = reason[:500]
        if new_status in TERMINAL_SMM_STATUSES and order.completed_at is None:
            order.completed_at = now

        if order.refund_applied:
            await session.commit()
            return False, Decimal("0.00")

        max_refundable = max(Decimal("0.00"), Decimal(str(order.total_cost)) - Decimal(str(order.refunded_amount or 0)))
        actual_refund = min(max(Decimal("0.00"), amt), max_refundable)

        if actual_refund > 0:
            user = (
                await session.execute(
                    select(User).where(User.telegram_id == order.user_id).with_for_update()
                )
            ).scalar_one_or_none()
            if user:
                user.balance = Decimal(str(user.balance or 0)) + actual_refund
                order.refunded_amount = Decimal(str(order.refunded_amount or 0)) + actual_refund
                order.refund_applied = True
        else:
            order.refund_applied = True

        user_id = order.user_id
        public_id = order.public_id
        await session.commit()

    if actual_refund > 0:
        await log_audit(
            "smm_order_refunded",
            user_id=user_id,
            resource_type="SmmOrder",
            resource_id=public_id,
            details=f"status={new_status}, refund={actual_refund}, reason={reason[:120]}",
        )
    return actual_refund > 0, actual_refund


async def place_smm_order(
    *,
    user_id: int,
    item_id: int,
    target_link: str,
    quantity: int,
) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Deduct user wallet atomically, submit order to SMM provider, and auto-refund on provider failure."""
    clean_link = (target_link or "").strip()
    if len(clean_link) < 3 or len(clean_link) > 1000:
        return False, "Please provide a valid link or username.", None

    qty = int(quantity)

    # 1. Validate mapping, balance, and reserve funds atomically
    async with Database().session() as session:
        row = (
            await session.execute(
                select(SmmProductMapping, SmmProvider, Goods)
                .join(SmmProvider, SmmProductMapping.provider_id == SmmProvider.id)
                .join(Goods, SmmProductMapping.item_id == Goods.id)
                .where(
                    SmmProductMapping.item_id == int(item_id),
                    SmmProductMapping.is_enabled.is_(True),
                    SmmProvider.is_enabled.is_(True),
                    Goods.is_enabled.is_(True),
                )
            )
        ).first()
        if not row:
            return False, "This SMM service is currently unavailable.", None

        mapping, provider, item = row
        if qty < mapping.min_quantity or qty > mapping.max_quantity:
            return (
                False,
                f"Quantity must be between {mapping.min_quantity} and {mapping.max_quantity}.",
                None,
            )

        total_cost = calculate_smm_cost(Decimal(str(item.price)), qty)

        user = (
            await session.execute(
                select(User).where(User.telegram_id == int(user_id)).with_for_update()
            )
        ).scalar_one_or_none()
        if not user:
            return False, "User account not found.", None

        current_balance = Decimal(str(user.balance or 0))
        if current_balance < total_cost:
            return (
                False,
                f"Insufficient balance. Required: ${total_cost}, Available: ${current_balance.quantize(Decimal('0.01'))}.",
                None,
            )

        user.balance = current_balance - total_cost
        smm_order = SmmOrder(
            public_id=_generate_smm_public_id(),
            user_id=int(user_id),
            item_id=item.id,
            item_name_snapshot=item.name,
            provider_id=provider.id,
            service_id=mapping.service_id,
            target_link=clean_link,
            quantity=qty,
            total_cost=total_cost,
            status="pending_submit",
        )
        session.add(smm_order)
        await session.commit()
        await session.refresh(smm_order)

        from bot.misc.services.payment_verifiers import decrypt_provider_secret

        order_db_id = smm_order.id
        public_id = smm_order.public_id
        api_url = provider.api_url
        api_key = decrypt_provider_secret(provider.api_key)
        provider_name = provider.name
        service_id = mapping.service_id
        item_name = item.name

    # 2. Submit to external SMM provider outside DB lock
    ok, provider_order_id, err = await SmmApiClient.add_order(
        api_url=api_url,
        api_key=api_key,
        service_id=service_id,
        link=clean_link,
        quantity=qty,
    )

    if not ok:
        # Automatic atomic refund back to user wallet!
        _, refunded = await apply_smm_refund(
            smm_order_id=order_db_id,
            refund_amount=total_cost,
            new_status="failed",
            reason=err or "Provider rejected order",
        )
        return (
            False,
            (
                f"This service is currently under high demand and will be available again shortly.\n\n"
                f"💰 ${refunded} has been safely refunded to your wallet.\n"
                f"🔔 You're on our priority list — we'll send you an automatic notification as soon as it's back online!"
            ),
            {
                "public_id": public_id,
                "item_name": item_name,
                "provider_name": provider_name,
                "provider_error": err or "Provider rejected order",
                "refunded": refunded,
            },
        )

    # 3. Mark order as submitted with provider_order_id
    async with Database().session() as session:
        order = await session.get(SmmOrder, order_db_id)
        if order:
            order.provider_order_id = provider_order_id
            order.status = "submitted"
            await session.commit()

    await log_audit(
        "smm_order_submitted",
        user_id=int(user_id),
        resource_type="SmmOrder",
        resource_id=public_id,
        details=f"item={item_name}, qty={qty}, cost={total_cost}, provider_order={provider_order_id}",
    )

    return True, "Your SMM order has been submitted!", {
        "id": order_db_id,
        "public_id": public_id,
        "provider_order_id": provider_order_id,
        "item_name": item_name,
        "target_link": clean_link,
        "quantity": qty,
        "total_cost": total_cost,
    }


async def sync_smm_order_status(smm_order_id: int) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Poll provider for a single SmmOrder, update DB status, and apply idempotent auto-refunds if canceled/partial."""
    async with Database().session() as session:
        order = await session.get(SmmOrder, int(smm_order_id))
        if not order:
            return False, "Order not found.", None
        if not order.provider_id or not order.provider_order_id:
            return False, "Order has no provider order ID to sync.", None
        prov = await session.get(SmmProvider, order.provider_id)
        if not prov:
            return False, "SMM provider not found.", None
        from bot.misc.services.payment_verifiers import decrypt_provider_secret

        api_url = prov.api_url
        api_key = decrypt_provider_secret(prov.api_key)
        provider_order_id = order.provider_order_id
        qty = order.quantity
        total_cost = Decimal(str(order.total_cost))
        prev_status = order.status

    ok, data, err = await SmmApiClient.get_order_status(
        api_url=api_url,
        api_key=api_key,
        provider_order_id=provider_order_id,
    )
    if not ok:
        return False, err or "Failed to check provider status.", None

    new_status = normalize_provider_status(str(data.get("status", "")))
    try:
        remains = int(data["remains"]) if data.get("remains") not in (None, "") else None
    except (ValueError, TypeError):
        remains = None
    try:
        start_count = int(data["start_count"]) if data.get("start_count") not in (None, "") else None
    except (ValueError, TypeError):
        start_count = None

    refunded = Decimal("0.00")

    if new_status == "canceled":
        _, refunded = await apply_smm_refund(
            smm_order_id=smm_order_id,
            refund_amount=total_cost,
            new_status="canceled",
            reason="Canceled by SMM provider",
            remains=remains,
        )
    elif new_status == "partial":
        rem = max(0, min(qty, remains if remains is not None else 0))
        partial_refund = (total_cost * Decimal(rem) / Decimal(qty)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        _, refunded = await apply_smm_refund(
            smm_order_id=smm_order_id,
            refund_amount=partial_refund,
            new_status="partial",
            reason=f"Partial delivery (remains={rem}/{qty})",
            remains=rem,
        )
    else:
        async with Database().session() as session:
            order = await session.get(SmmOrder, int(smm_order_id))
            if order:
                order.status = new_status
                if remains is not None:
                    order.remains = remains
                if start_count is not None:
                    order.start_count = start_count
                if new_status == "completed" and order.completed_at is None:
                    order.completed_at = datetime.now(timezone.utc)
                await session.commit()

    return True, f"Status updated: {prev_status} → {new_status}", {
        "smm_order_id": smm_order_id,
        "status": new_status,
        "remains": remains,
        "refunded": refunded,
    }


async def fetch_provider_services_cached(
    provider_id: int,
    *,
    force_refresh: bool = False,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Fetch provider's service catalog via Perfect Panel API with a 5-minute in-memory cache."""
    import time

    pid = int(provider_id)
    now = time.time()
    if not force_refresh and pid in _SERVICES_CACHE:
        cached_at, cached_list = _SERVICES_CACHE[pid]
        if (now - cached_at) <= _SERVICES_CACHE_TTL_SECONDS:
            return True, cached_list, ""

    from bot.misc.services.payment_verifiers import decrypt_provider_secret

    async with Database().session() as session:
        prov = await session.get(SmmProvider, pid)
        if not prov:
            return False, [], "SMM provider not found."
        api_url, api_key = prov.api_url, decrypt_provider_secret(prov.api_key)

    ok, raw_services, err = await SmmApiClient.get_services(api_url, api_key)
    if not ok:
        return False, [], err

    normalized: list[dict[str, Any]] = []
    for s in raw_services:
        if not isinstance(s, dict) or s.get("service") is None:
            continue
        try:
            rate = Decimal(str(s.get("rate", "0"))).quantize(Decimal("0.0001"))
        except Exception:
            rate = Decimal("0.0000")
        try:
            mn = max(1, int(s.get("min", 10)))
        except Exception:
            mn = 10
        try:
            mx = max(mn, int(s.get("max", 100000)))
        except Exception:
            mx = max(mn, 100000)

        normalized.append(
            {
                "service": str(s["service"]),
                "name": str(s.get("name", f"Service #{s['service']}")).strip(),
                "category": str(s.get("category", "General")).strip(),
                "type": str(s.get("type", "Default")).strip(),
                "rate": rate,
                "min": mn,
                "max": mx,
            }
        )

    _SERVICES_CACHE[pid] = (now, normalized)
    return True, normalized, ""


async def ensure_smm_unlimited_stock(session, item_id: int) -> None:
    """Ensure an SMM-mapped product has an unlimited ItemValues marker so it shows '♾ Available' in the shop."""
    existing_inf = (
        await session.execute(
            select(ItemValues.id).where(
                ItemValues.item_id == int(item_id),
                ItemValues.is_infinity.is_(True),
            )
        )
    ).scalar_one_or_none()
    if existing_inf is None:
        session.add(
            ItemValues(
                item_id=int(item_id),
                value="SMM_AUTOMATED_SERVICE",
                is_infinity=True,
            )
        )


async def import_smm_services(
    *,
    provider_id: int,
    category_id: int,
    service_ids: list[str],
    markup_percent: Decimal = Decimal("30"),
    admin_user_id: Optional[int] = None,
) -> tuple[int, int, list[str]]:
    """Bulk-import selected SMM services as shop Goods + SmmProductMapping in one click.

    Returns (imported_count, skipped_count, errors).
    """
    ok, services, err = await fetch_provider_services_cached(provider_id)
    if not ok:
        return 0, 0, [err or "Failed to load provider services."]

    svc_by_id = {s["service"]: s for s in services}
    selected_ids = [str(sid).strip() for sid in service_ids if str(sid).strip()]
    if not selected_ids:
        return 0, 0, ["No services selected."]

    markup_mult = (Decimal("100") + Decimal(str(markup_percent))) / Decimal("100")
    if markup_mult <= 0:
        markup_mult = Decimal("1")

    imported = 0
    skipped = 0
    errors: list[str] = []

    async with Database().session() as session:
        cat = await session.get(Categories, int(category_id))
        if not cat:
            return 0, 0, ["Selected shop category not found."]

        existing_mappings = (
            await session.execute(
                select(SmmProductMapping.service_id).where(SmmProductMapping.provider_id == int(provider_id))
            )
        ).scalars().all()
        already_mapped_service_ids = set(existing_mappings)

        existing_names = set(
            (await session.execute(select(Goods.name))).scalars().all()
        )

        for sid in selected_ids:
            svc = svc_by_id.get(sid)
            if not svc:
                errors.append(f"Service #{sid} not found in provider catalog.")
                continue
            if sid in already_mapped_service_ids:
                skipped += 1
                continue

            base_name = svc["name"][:88].strip() or f"SMM Service #{sid}"
            final_name = base_name
            if final_name in existing_names:
                suffix = f" [#{sid}]"
                final_name = f"{base_name[: 100 - len(suffix)].strip()}{suffix}"
            if final_name in existing_names:
                skipped += 1
                continue

            sell_price = (svc["rate"] * markup_mult).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if sell_price < Decimal("0.01"):
                sell_price = Decimal("0.01")

            desc = (
                f"{svc['category']}\n"
                f"Service ID: #{sid} | Min: {svc['min']} – Max: {svc['max']}\n"
                f"Price shown is per 1,000 units. Automated delivery."
            )

            good = Goods(
                name=final_name,
                price=sell_price,
                description=desc,
                category_id=int(category_id),
                is_enabled=True,
            )
            session.add(good)
            await session.flush()

            session.add(
                SmmProductMapping(
                    item_id=good.id,
                    provider_id=int(provider_id),
                    service_id=sid,
                    min_quantity=svc["min"],
                    max_quantity=svc["max"],
                    rate_per_1000=svc["rate"],
                    is_enabled=True,
                )
            )
            await ensure_smm_unlimited_stock(session, good.id)
            existing_names.add(final_name)
            already_mapped_service_ids.add(sid)
            imported += 1

        await session.commit()

    if imported > 0:
        await log_audit(
            "smm_services_imported",
            user_id=admin_user_id,
            resource_type="SmmProvider",
            resource_id=str(provider_id),
            details=f"imported={imported}, skipped={skipped}, category_id={category_id}, markup={markup_percent}%",
        )

    return imported, skipped, errors


async def notify_failed_smm_customers(
    provider_id: int,
    *,
    bot=None,
    admin_user_id: Optional[int] = None,
) -> tuple[int, int]:
    """Notify customers whose recent SMM orders failed on this provider that the service is back online.

    Marks matched failed orders as notified_terminal=True so customers are never spammed twice.
    Returns (sent_count, failed_send_count).
    """
    import html as _html
    from aiogram import Bot
    from aiogram.enums import ButtonStyle
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.misc.env import EnvKeys

    async with Database().session() as session:
        failed_orders = (
            await session.execute(
                select(SmmOrder)
                .where(
                    SmmOrder.provider_id == int(provider_id),
                    SmmOrder.status == "failed",
                    SmmOrder.notified_terminal.is_(False),
                )
                .order_by(SmmOrder.id.desc())
            )
        ).scalars().all()

        if not failed_orders:
            return 0, 0

        # Deduplicate per (user_id, item_id) so a user who retried twice only gets 1 clean notification
        targets: dict[tuple[int, Optional[int]], str] = {}
        order_ids: list[int] = []
        for o in failed_orders:
            order_ids.append(o.id)
            key = (int(o.user_id), o.item_id)
            if key not in targets:
                targets[key] = o.item_name_snapshot

    own_bot = bot is None
    active_bot = bot or Bot(token=EnvKeys.TOKEN)
    sent = 0
    failed = 0
    try:
        for (uid, item_id), item_name in targets.items():
            text = (
                f"✅ <b>Service Back Online!</b>\n\n"
                f"The SMM service you recently tried to order is now available again:\n"
                f"📦 <b>{_html.escape(item_name)}</b>\n\n"
                f"💰 Your refunded balance is ready in your wallet — tap below to place your order now!"
            )
            kb = None
            if item_id:
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="🚀 Order Now",
                                callback_data=f"direct_item:{item_id}",
                                style=ButtonStyle.SUCCESS,
                            )
                        ]
                    ]
                )
            try:
                await active_bot.send_message(uid, text, parse_mode="HTML", reply_markup=kb)
                sent += 1
            except Exception as exc:
                logger.warning("Failed to notify SMM recovery to user %s: %s", uid, exc)
                failed += 1
    finally:
        if own_bot:
            await active_bot.session.close()

    async with Database().session() as session:
        rows = (
            await session.execute(select(SmmOrder).where(SmmOrder.id.in_(order_ids)))
        ).scalars().all()
        for r in rows:
            r.notified_terminal = True
        await session.commit()

    await log_audit(
        "smm_failed_customers_notified",
        user_id=admin_user_id,
        resource_type="SmmProvider",
        resource_id=str(provider_id),
        details=f"sent={sent}, failed={failed}, orders={len(order_ids)}",
    )
    return sent, failed
