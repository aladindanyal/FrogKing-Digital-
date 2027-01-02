"""Group 2 Growth Engine: Background Subscription Renewal Reminder Worker."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.enums import ButtonStyle
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from bot.database import Database
from bot.database.models.main import Goods, Order, OrderItem, User
from bot.misc.services.bot_runtime import bot_runtime
from bot.misc.services.growth_service import get_growth_settings

logger = logging.getLogger(__name__)


class SubscriptionRenewalWorker:
    """Periodically scans expiring subscription orders and sends 1-tap Buy Again reminders."""

    def __init__(self, bot: Bot, interval_seconds: int = 1800) -> None:
        self._initial_bot = bot
        self.interval_seconds = interval_seconds
        self._task: asyncio.Task | None = None
        self._running = False

    def _active_bot(self) -> Bot:
        return bot_runtime.bot or self._initial_bot

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="subscription_renewal_worker")
        logger.info("SubscriptionRenewalWorker started (interval=%ss)", self.interval_seconds)

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.run_once()
                from bot.misc.services.avoking_growth import (
                    dispatch_avoking_renewal_pushes,
                    process_due_post_purchase_followups,
                )
                await dispatch_avoking_renewal_pushes()
                await process_due_post_purchase_followups()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("SubscriptionRenewalWorker error: %s", exc)
            try:
                await asyncio.sleep(self.interval_seconds)
            except asyncio.CancelledError:
                break

    async def run_once(self) -> int:
        settings = await get_growth_settings()
        if not settings.renewal_reminders_enabled:
            return 0

        days_before = max(1, int(settings.renewal_days_before or 3))
        now = datetime.now(timezone.utc)
        window_end = now + timedelta(days=days_before)
        window_start = now - timedelta(days=2)

        sent_count = 0
        async with Database().session() as s:
            rows = (
                await s.execute(
                    select(Order, OrderItem, Goods, User)
                    .join(OrderItem, OrderItem.order_id == Order.id)
                    .join(Goods, Goods.id == OrderItem.item_id)
                    .join(User, User.telegram_id == Order.user_id)
                    .where(
                        Order.status == "completed",
                        Order.expires_at.isnot(None),
                        Order.renewal_reminder_sent_at.is_(None),
                        Order.expires_at <= window_end,
                        Order.expires_at >= window_start,
                        User.is_blocked == False,
                        Goods.is_enabled == True,
                    )
                    .limit(50)
                )
            ).all()

            seen_orders: set[int] = set()
            bot = self._active_bot()
            for order, order_item, goods, user in rows:
                if order.id in seen_orders:
                    continue
                seen_orders.add(order.id)

                is_ar = (user.language_code or "") == "ar"
                days_left = max(0, (order.expires_at - now).days)
                prod_name = (
                    (goods.name_ar if is_ar and goods.name_ar else goods.name_en or goods.name)
                    or "Subscription"
                )
                exp_str = order.expires_at.strftime("%Y-%m-%d")

                if is_ar:
                    when_txt = "خلال أقل من 24 ساعة" if days_left == 0 else f"خلال {days_left} أيام"
                    text = (
                        f"⏰ <b>تذكير تجديد اشتراكك</b>\n\n"
                        f"اشتراكك في <b>{html.escape(prod_name)}</b> قارب على الانتهاء ({when_txt} · {exp_str}).\n\n"
                        f"👇 جدّد الآن بكبسة واحدة بدون انقطاع:"
                    )
                    btn_label = "⚡ جدّد الآن (Buy Again)"
                    home_label = "🏠 القائمة الرئيسية"
                else:
                    when_txt = "within 24 hours" if days_left == 0 else f"in {days_left} day(s)"
                    text = (
                        f"⏰ <b>Subscription Renewal Reminder</b>\n\n"
                        f"Your subscription for <b>{html.escape(prod_name)}</b> is expiring {when_txt} ({exp_str}).\n\n"
                        f"👇 Renew in 1 tap so your access never drops:"
                    )
                    btn_label = "⚡ Renew Now (Buy Again)"
                    home_label = "🏠 Home"

                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=btn_label,
                                callback_data=f"item_{goods.id}",
                                style=ButtonStyle.SUCCESS,
                            )
                        ],
                        [InlineKeyboardButton(text=home_label, callback_data="back_to_menu")],
                    ]
                )

                try:
                    await bot.send_message(
                        chat_id=user.telegram_id,
                        text=text,
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                    order.renewal_reminder_sent_at = now
                    sent_count += 1
                except Exception as exc:
                    logger.warning("Renewal reminder failed for order %s user %s: %s", order.id, user.telegram_id, exc)
                    order.renewal_reminder_sent_at = now

            if seen_orders:
                await s.commit()

        return sent_count
