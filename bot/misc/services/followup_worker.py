"""Phase 6D-2 (Post-Purchase Follow-up) & Phase 6D-3 (Abandoned Intent Recovery) Worker and Services."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import html
import logging
from typing import Optional

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNotFound
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select, update

from bot.database.main import Database
from bot.database.methods.create import create_promo_code
from bot.database.models.main import (
    AbandonedPurchaseIntent,
    AutomationSettings,
    Goods,
    ItemValues,
    Order,
    OrderFollowupLog,
    OrderItem,
    Reviews,
    User,
)
from bot.i18n.dynamic import get_localized_field
from bot.i18n.main import localize
from bot.misc.env import EnvKeys
from bot.misc.services.coupon_service import format_coupon_benefit, generate_coupon_code

logger = logging.getLogger(__name__)


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def get_or_create_automation_settings(session) -> AutomationSettings:
    """Fetch singleton AutomationSettings(id=1), creating defaults if absent."""
    sett = await session.get(AutomationSettings, 1)
    if sett is None:
        sett = AutomationSettings(id=1)
        session.add(sett)
        await session.flush()
    return sett


async def record_purchase_intent(user_id: int, item_id: int, quantity: int = 1) -> None:
    """Record or refresh an open high-intent product/checkout interaction (fail-safe)."""
    try:
        now = datetime.now(timezone.utc)
        qty = max(1, int(quantity or 1))
        async with Database().session() as session:
            existing = (
                await session.execute(
                    select(AbandonedPurchaseIntent)
                    .where(
                        AbandonedPurchaseIntent.user_id == user_id,
                        AbandonedPurchaseIntent.item_id == item_id,
                        AbandonedPurchaseIntent.status == "open",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()

            if existing is not None:
                existing.quantity = qty
                existing.updated_at = now
            else:
                session.add(
                    AbandonedPurchaseIntent(
                        user_id=user_id,
                        item_id=item_id,
                        quantity=qty,
                        status="open",
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.commit()
    except Exception as exc:
        logger.warning(f"Failed to record purchase intent for user={user_id}, item={item_id}: {exc}")


async def mark_user_intents_converted(user_id: int, item_id: Optional[int] = None) -> int:
    """Mark open or recently reminded purchase intents for a user as converted (tracks Follow-Up ROI!)."""
    try:
        now = datetime.now(timezone.utc)
        reminded_cutoff = now - timedelta(days=7)
        async with Database().session() as session:
            from sqlalchemy import and_, or_

            stmt = (
                update(AbandonedPurchaseIntent)
                .where(
                    AbandonedPurchaseIntent.user_id == user_id,
                    or_(
                        AbandonedPurchaseIntent.status == "open",
                        and_(
                            AbandonedPurchaseIntent.status == "reminded",
                            AbandonedPurchaseIntent.reminded_at >= reminded_cutoff,
                        ),
                    ),
                )
                .values(status="converted", updated_at=now)
            )
            if item_id is not None:
                stmt = stmt.where(AbandonedPurchaseIntent.item_id == item_id)
            res = await session.execute(stmt)
            await session.commit()
            return int(res.rowcount or 0)
    except Exception as exc:
        logger.warning(f"Failed to mark purchase intents converted for user={user_id}: {exc}")
        return 0


async def get_active_direct_offer_for_user_item(user_id: int, item_id: int) -> Optional[dict]:
    """Return active, unused, unexpired private BACK-* recovery offer for (user_id, item_id) in direct_price mode."""
    from sqlalchemy import or_
    from bot.database.models.main import PromoCodes, PromoCodeUsages

    now = datetime.now(timezone.utc)
    try:
        async with Database().session() as s:
            settings = await get_or_create_automation_settings(s)
            if str(getattr(settings, "abandoned_offer_mode", "promo_code") or "promo_code") != "direct_price":
                return None
            used_subq = select(PromoCodeUsages.promo_id).where(PromoCodeUsages.user_id == int(user_id))
            row = (
                await s.execute(
                    select(PromoCodes)
                    .where(
                        PromoCodes.target_user_id == int(user_id),
                        PromoCodes.item_id == int(item_id),
                        PromoCodes.is_active.is_(True),
                        PromoCodes.code.like("BACK-%"),
                        PromoCodes.id.not_in(used_subq),
                        or_(PromoCodes.max_uses == 0, PromoCodes.current_uses < PromoCodes.max_uses),
                        or_(PromoCodes.expires_at.is_(None), PromoCodes.expires_at > now),
                    )
                    .order_by(PromoCodes.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if not row:
                return None
            return {
                "code": row.code,
                "discount_type": row.discount_type,
                "discount_value": Decimal(str(row.discount_value or 0)),
                "expires_at": row.expires_at,
            }
    except Exception as exc:
        logger.debug("get_active_direct_offer_for_user_item skipped: %s", exc)
        return None


class FollowupAutomationWorker:
    """Periodic worker for post-purchase follow-ups (6D-2) and abandoned intent recovery (6D-3)."""

    def __init__(self, poll_interval: int = 60):
        self.poll_interval = poll_interval
        self._bot = None
        self._running = False
        self._task: Optional[asyncio.Task] = None

    @property
    def bot(self):
        from bot.misc.services.bot_runtime import get_live_bot
        return get_live_bot(self._bot)

    @bot.setter
    def bot(self, value):
        self._bot = value

    @bot.deleter
    def bot(self):
        self._bot = None

    async def start(self, bot=None) -> None:
        if bot is not None:
            self.bot = bot
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="followup-automation-worker")
        logger.info("FollowupAutomationWorker started")

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("FollowupAutomationWorker stopped")

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"FollowupAutomationWorker error: {exc}", exc_info=True)
            await asyncio.sleep(self.poll_interval)

    async def run_once(self) -> dict[str, int]:
        """Run one cycle of both post-purchase follow-ups and abandoned intent recovery."""
        followups_sent = await self.process_post_purchase_followups()
        abandoned_sent = await self.process_abandoned_intents()
        return {"followups_sent": followups_sent, "abandoned_sent": abandoned_sent}

    async def _generate_private_coupon(
        self,
        *,
        user_id: int,
        prefix: str,
        discount_type: str,
        discount_value: Decimal,
        expiry_hours: int,
        item_id: Optional[int] = None,
        description: str = "",
    ) -> Optional[str]:
        expires_at = datetime.now(timezone.utc) + timedelta(hours=max(1, int(expiry_hours)))
        for _ in range(5):
            code = generate_coupon_code(prefix=prefix, length=6)
            promo_id = await create_promo_code(
                code=code,
                discount_type=discount_type,
                discount_value=discount_value,
                max_uses=1,
                expires_at=expires_at,
                item_id=item_id,
                target_user_id=user_id,
                is_public_listed=False,
                description=description,
            )
            if promo_id is not None:
                return code
        return None

    async def process_post_purchase_followups(self, limit: int = 25) -> int:
        """Send post-purchase follow-up messages for eligible completed orders."""
        if self.bot is None:
            return 0

        now = datetime.now(timezone.utc)
        async with Database().session() as session:
            settings = await get_or_create_automation_settings(session)
            if not settings.followup_enabled:
                return 0
            delay_hours = max(0, int(settings.followup_delay_hours))
            attach_coupon = bool(settings.followup_attach_coupon)
            coupon_type = settings.followup_coupon_type
            coupon_value = Decimal(str(settings.followup_coupon_value)).quantize(Decimal("0.01"))
            coupon_expiry_hours = max(1, int(settings.followup_coupon_expiry_hours))

            cutoff = now - timedelta(hours=delay_hours)

            already_logged = select(OrderFollowupLog.order_id)
            orders = (
                await session.execute(
                    select(Order)
                    .where(
                        Order.status == "completed",
                        Order.user_id.is_not(None),
                        Order.id.not_in(already_logged),
                    )
                    .order_by(Order.id.asc())
                    .limit(limit * 2)
                )
            ).scalars().all()

            eligible_orders = []
            for order in orders:
                ref_ts = _ensure_utc(order.completed_at or order.paid_at or order.created_at)
                if ref_ts is not None and ref_ts <= cutoff:
                    eligible_orders.append(order)
                if len(eligible_orders) >= limit:
                    break

        sent_count = 0
        for order in eligible_orders:
            async with Database().session() as session:
                # Re-check idempotency
                dup = (
                    await session.execute(
                        select(OrderFollowupLog.id).where(OrderFollowupLog.order_id == order.id)
                    )
                ).scalar_one_or_none()
                if dup is not None:
                    continue

                user = await session.get(User, order.user_id)
                if not user or user.is_blocked:
                    session.add(
                        OrderFollowupLog(
                            order_id=order.id,
                            user_id=order.user_id,
                            status="skipped",
                            error_message="User missing or blocked",
                        )
                    )
                    await session.commit()
                    continue

                from bot.i18n.main import get_locale
                target_locale = get_locale(user.language_code)

                # Check if any delivered OrderItem is still unreviewed
                order_items = (
                    await session.execute(
                        select(OrderItem).where(
                            OrderItem.order_id == order.id,
                            OrderItem.fulfillment_status == "delivered",
                        )
                    )
                ).scalars().all()
                unreviewed_item_id = None
                for oi in order_items:
                    has_rev = (
                        await session.execute(
                            select(Reviews.id).where(Reviews.order_item_id == oi.id).limit(1)
                        )
                    ).scalar_one_or_none()
                    if has_rev is None:
                        unreviewed_item_id = oi.id
                        break

            promo_code = None
            if attach_coupon and coupon_value > 0:
                promo_code = await self._generate_private_coupon(
                    user_id=order.user_id,
                    prefix="THX",
                    discount_type=coupon_type,
                    discount_value=coupon_value,
                    expiry_hours=coupon_expiry_hours,
                    description=f"Follow-up reward for order #{order.public_id}",
                )

            text = localize(
                "followup.message",
                default="💬 <b>Thank you for your order #{order_id}!</b>\n\nWe hope you're enjoying your purchase. If you have a moment, we'd love your feedback!",
                order_id=html.escape(str(order.public_id)),
                _locale=target_locale,
            )
            if promo_code:
                benefit = format_coupon_benefit(coupon_type, coupon_value, locale=target_locale)
                coupon_part = localize(
                    "followup.coupon_block",
                    default="🎁 <b>Here is a private coupon for your next order:</b>\n🎟️ <code>{code}</code> — <b>{benefit}</b>\n⏳ Valid for {hours} hours",
                    code=html.escape(promo_code),
                    benefit=html.escape(benefit),
                    hours=coupon_expiry_hours,
                    _locale=target_locale,
                )
                text = f"{text}\n\n{coupon_part}"

            kb = InlineKeyboardBuilder()
            if unreviewed_item_id is not None:
                kb.button(
                    text=localize("orders.leave_review", default="⭐ Leave a Review", _locale=target_locale),
                    callback_data=f"review:start:{unreviewed_item_id}:p:{order.id}",
                )
            kb.button(
                text=localize("coupons.btn_use_in_shop", default="🛒 Go to Shop", _locale=target_locale),
                callback_data="shop",
            )
            kb.adjust(1)

            status = "sent"
            err_msg = None
            try:
                await self.bot.send_message(
                    chat_id=order.user_id,
                    text=text,
                    reply_markup=kb.as_markup(),
                    parse_mode="HTML",
                )
                sent_count += 1
            except (TelegramForbiddenError, TelegramNotFound) as exc:
                status = "skipped"
                err_msg = str(exc)[:250]
                logger.info("Follow-up skipped (bot unreachable/blocked by user %s): %s", order.user_id, err_msg)
            except Exception as exc:
                status = "failed"
                err_msg = str(exc)[:250]

            async with Database().session() as session:
                session.add(
                    OrderFollowupLog(
                        order_id=order.id,
                        user_id=order.user_id,
                        status=status,
                        promo_code=promo_code,
                        error_message=err_msg,
                    )
                )
                await session.commit()

        return sent_count

    async def process_abandoned_intents(self, limit: int = 25) -> int:
        """Send recovery reminders (with optional private product coupon) for abandoned intents."""
        if self.bot is None:
            return 0

        now = datetime.now(timezone.utc)
        async with Database().session() as session:
            settings = await get_or_create_automation_settings(session)
            if not settings.abandoned_enabled:
                return 0
            delay_minutes = max(0, int(settings.abandoned_delay_minutes))
            cooldown_hours = max(0, int(settings.abandoned_cooldown_hours))
            attach_coupon = bool(settings.abandoned_attach_coupon)
            offer_mode = str(getattr(settings, "abandoned_offer_mode", "promo_code") or "promo_code").strip()
            if offer_mode not in ("promo_code", "direct_price"):
                offer_mode = "promo_code"
            coupon_type = settings.abandoned_coupon_type
            coupon_value = Decimal(str(settings.abandoned_coupon_value)).quantize(Decimal("0.01"))
            coupon_expiry_hours = max(1, int(settings.abandoned_coupon_expiry_hours))

            cutoff = now - timedelta(minutes=delay_minutes)
            intents = (
                await session.execute(
                    select(AbandonedPurchaseIntent)
                    .where(AbandonedPurchaseIntent.status == "open")
                    .order_by(AbandonedPurchaseIntent.updated_at.asc())
                    .limit(limit * 2)
                )
            ).scalars().all()

            due_intents = [
                i for i in intents
                if (_ensure_utc(i.updated_at) or now) <= cutoff
            ][:limit]

        sent_count = 0
        for intent in due_intents:
            async with Database().session() as session:
                db_intent = await session.get(AbandonedPurchaseIntent, intent.id)
                if not db_intent or db_intent.status != "open":
                    continue

                intent_ts = _ensure_utc(db_intent.updated_at) or now

                # 1. Check if user already placed a paid/completed order after this intent
                recent_order = (
                    await session.execute(
                        select(Order)
                        .where(
                            Order.user_id == db_intent.user_id,
                            Order.status.in_(("paid", "processing", "completed")),
                        )
                        .order_by(Order.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if recent_order is not None:
                    order_ts = _ensure_utc(recent_order.created_at)
                    if order_ts is not None and order_ts >= intent_ts:
                        db_intent.status = "converted"
                        db_intent.updated_at = now
                        await session.commit()
                        continue

                # 2. Check user & product availability (supports both local stock AND live Digital Supplier stock!)
                user = await session.get(User, db_intent.user_id)
                item = await session.get(Goods, db_intent.item_id)
                stock_exists = False
                if item and item.is_enabled:
                    stock_exists = (
                        await session.execute(
                            select(1).where(ItemValues.item_id == item.id).limit(1)
                        )
                    ).scalar_one_or_none() is not None
                    if not stock_exists:
                        from bot.database.models.main import DigitalSupplier, DigitalSupplierProduct
                        stock_exists = (
                            await session.execute(
                                select(1)
                                .select_from(DigitalSupplierProduct)
                                .join(DigitalSupplier, DigitalSupplier.id == DigitalSupplierProduct.supplier_id)
                                .where(
                                    DigitalSupplierProduct.goods_id == item.id,
                                    DigitalSupplierProduct.is_enabled.is_(True),
                                    DigitalSupplier.is_enabled.is_(True),
                                    DigitalSupplierProduct.remote_orderable.is_(True),
                                    DigitalSupplierProduct.remote_stock > 0,
                                )
                                .limit(1)
                            )
                        ).scalar_one_or_none() is not None

                if not user or user.is_blocked or not item or not item.is_enabled or not stock_exists:
                    db_intent.status = "skipped"
                    db_intent.error_message = "User blocked or product unavailable/out of stock"
                    db_intent.updated_at = now
                    await session.commit()
                    continue

                # 3. Respect per-user cooldown
                if cooldown_hours > 0:
                    cooldown_cutoff = now - timedelta(hours=cooldown_hours)
                    prev_reminded = (
                        await session.execute(
                            select(AbandonedPurchaseIntent.reminded_at)
                            .where(
                                AbandonedPurchaseIntent.user_id == db_intent.user_id,
                                AbandonedPurchaseIntent.status == "reminded",
                                AbandonedPurchaseIntent.reminded_at.is_not(None),
                            )
                            .order_by(AbandonedPurchaseIntent.reminded_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if prev_reminded is not None and _ensure_utc(prev_reminded) > cooldown_cutoff:
                        db_intent.status = "skipped"
                        db_intent.error_message = "Skipped due to user reminder cooldown"
                        db_intent.updated_at = now
                        await session.commit()
                        continue

                from bot.i18n.main import get_locale
                target_locale = get_locale(user.language_code)
                item_data = {
                    "name": item.name,
                    "name_en": item.name_en,
                    "name_ar": item.name_ar,
                    "name_ru": item.name_ru,
                    "name_zh": item.name_zh,
                    "name_vi": item.name_vi,
                    "name_tr": item.name_tr,
                    "name_es": item.name_es,
                }
                raw_name = get_localized_field(item_data, "name", target_locale) or item.name or ""
                safe_name = html.escape(str(raw_name))
                item_base_price = Decimal(str(item.price)).quantize(Decimal("0.01"))
                item_cat_id = item.category_id
                item_id = item.id
                user_id = user.telegram_id

            from bot.misc.pricing import calculate_order_pricing
            from bot.misc.services.sale_service import get_item_sale_pricing

            sale_info = await get_item_sale_pricing(item_id, item_cat_id, item_base_price)
            effective_unit_price = sale_info["effective_price"]
            can_attach_promo = attach_coupon and coupon_value > 0 and (
                not sale_info["has_sale"] or sale_info["allow_promo_stacking"]
            )

            promo_code = None
            if can_attach_promo:
                promo_code = await self._generate_private_coupon(
                    user_id=user_id,
                    prefix="BACK",
                    discount_type=coupon_type,
                    discount_value=coupon_value,
                    expiry_hours=coupon_expiry_hours,
                    item_id=item_id,
                    description=f"Checkout recovery offer for {raw_name[:80]}",
                )

            cur = (EnvKeys.PAY_CURRENCY or "USD").upper()
            cur_sym = "$" if cur in ("USD", "USDT") else f"{cur} "

            def _fmt_p(val: Decimal) -> str:
                q = Decimal(str(val or 0)).quantize(Decimal("0.01"))
                return f"{cur_sym}{q:,.2f}" if cur in ("USD", "USDT") else f"{q:,.2f} {cur}"

            price_str = str(effective_unit_price.quantize(Decimal("0.01")))
            kb = InlineKeyboardBuilder()

            if promo_code and offer_mode == "direct_price":
                _, _, special_price = calculate_order_pricing(
                    effective_unit_price, 1, coupon_type, coupon_value
                )
                old_s = _fmt_p(effective_unit_price)
                new_s = _fmt_p(special_price)
                text = localize(
                    "abandoned.direct_price_message",
                    default=(
                        "👀 <b>Still thinking about it?</b>\n\n"
                        "📦 <b>Product:</b> {item_name}\n"
                        "🏷️ <b>Special Price for You:</b> <s>{old_price}</s> ➜ <b>{new_price}</b>\n"
                        "⏳ <i>Offer valid for {hours} hours (stays saved on this product until you buy)</i>\n\n"
                        "Tap below to buy now at your special price 👇"
                    ),
                    item_name=safe_name,
                    old_price=old_s,
                    new_price=new_s,
                    hours=coupon_expiry_hours,
                    _locale=target_locale,
                )
                btn_lbl = localize(
                    "abandoned.btn_buy_special",
                    default="🛒 Buy Now for {price}",
                    price=new_s,
                    _locale=target_locale,
                )
                from aiogram.enums import ButtonStyle
                kb.button(
                    text=btn_lbl,
                    callback_data=f"abandoned_claim:{item_id}:{promo_code}",
                    style=ButtonStyle.SUCCESS,
                )
                kb.adjust(1)
            elif offer_mode == "direct_price" and sale_info["has_sale"]:
                # Active non-stackable Flash Sale: still present the active Flash Sale savings cleanly!
                old_s = _fmt_p(item_base_price)
                new_s = _fmt_p(effective_unit_price)
                text = localize(
                    "abandoned.sale_message",
                    default=(
                        "👀 <b>Still thinking about it?</b>\n\n"
                        "📦 <b>Product:</b> {item_name}\n"
                        "🔥 <b>Active Sale Price:</b> <s>{old_price}</s> ➜ <b>{new_price}</b>\n\n"
                        "It's still in stock on sale — tap below to complete your order 👇"
                    ),
                    item_name=safe_name,
                    old_price=old_s,
                    new_price=new_s,
                    _locale=target_locale,
                )
                btn_lbl = localize(
                    "abandoned.btn_buy_special",
                    default="🛒 Buy Now for {price}",
                    price=new_s,
                    _locale=target_locale,
                )
                from aiogram.enums import ButtonStyle
                kb.button(
                    text=btn_lbl,
                    callback_data=f"direct_item:{item_id}",
                    style=ButtonStyle.SUCCESS,
                )
                kb.adjust(1)
            else:
                text = localize(
                    "abandoned.message",
                    default="👀 <b>Still thinking about it?</b>\n\n📦 <b>Product:</b> {item_name}\n💵 <b>Price:</b> {price} {currency}\n\nIt's still in stock — tap below to complete your order.",
                    item_name=safe_name,
                    price=price_str,
                    currency=EnvKeys.PAY_CURRENCY,
                    _locale=target_locale,
                )
                if promo_code:
                    benefit = format_coupon_benefit(coupon_type, coupon_value, locale=target_locale)
                    coupon_part = localize(
                        "abandoned.coupon_block",
                        default="🎁 <b>Special private discount just for you on this product:</b>\n🎟️ <code>{code}</code> — <b>{benefit}</b>\n⏳ Valid for {hours} hours",
                        code=html.escape(promo_code),
                        benefit=html.escape(benefit),
                        hours=coupon_expiry_hours,
                        _locale=target_locale,
                    )
                    text = f"{text}\n\n{coupon_part}"

                kb.button(
                    text=localize("abandoned.btn_complete", default="🛒 Complete Purchase", _locale=target_locale),
                    callback_data=f"direct_item:{item_id}",
                )
                kb.adjust(1)

            final_status = "reminded"
            err_msg = None
            try:
                await self.bot.send_message(
                    chat_id=user_id,
                    text=text,
                    reply_markup=kb.as_markup(),
                    parse_mode="HTML",
                )
                sent_count += 1
            except (TelegramForbiddenError, TelegramNotFound) as exc:
                final_status = "skipped"
                err_msg = str(exc)[:250]
                logger.info("Abandoned recovery skipped (bot unreachable/blocked by user %s): %s", user_id, err_msg)
            except Exception as exc:
                final_status = "failed"
                err_msg = str(exc)[:250]

            async with Database().session() as session:
                db_intent = await session.get(AbandonedPurchaseIntent, intent.id)
                if db_intent:
                    db_intent.status = final_status
                    db_intent.promo_code = promo_code
                    db_intent.error_message = err_msg
                    db_intent.updated_at = now
                    if final_status == "reminded":
                        db_intent.reminded_at = now
                    await session.commit()

        return sent_count


followup_worker = FollowupAutomationWorker()
