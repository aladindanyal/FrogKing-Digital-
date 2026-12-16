"""Phase 8C Background Worker: Polls active SMM orders, applies auto-refunds, and notifies users on completion."""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Optional

from aiogram import Bot
from sqlalchemy import select

from bot.database.main import Database
from bot.database.models.main import SmmOrder
from bot.misc.services.smm_service import (
    ACTIVE_SMM_STATUSES,
    TERMINAL_SMM_STATUSES,
    sync_smm_order_status,
)

logger = logging.getLogger(__name__)


class SmmOrderStatusWorker:
    """Periodic background worker polling active SMM orders every 120 seconds."""

    def __init__(self, poll_interval_seconds: int = 120):
        self._poll_interval = max(30, int(poll_interval_seconds))
        self._bot: Optional[Bot] = None
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self, bot: Bot) -> None:
        if self._running:
            return
        self._bot = bot
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="smm_order_status_worker")
        logger.info("SmmOrderStatusWorker started (interval=%ss)", self._poll_interval)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("SmmOrderStatusWorker stopped")

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("SmmOrderStatusWorker poll error: %s", exc)
            await asyncio.sleep(self._poll_interval)

    async def poll_once(self) -> int:
        """Sync up to 50 active SMM orders and notify customers on newly reached terminal states."""
        async with Database().session() as session:
            active_ids = (
                await session.execute(
                    select(SmmOrder.id)
                    .where(
                        SmmOrder.status.in_(ACTIVE_SMM_STATUSES),
                        SmmOrder.provider_order_id.is_not(None),
                    )
                    .order_by(SmmOrder.updated_at.asc())
                    .limit(50)
                )
            ).scalars().all()

        synced = 0
        for order_id in active_ids:
            ok, _, info = await sync_smm_order_status(order_id)
            if ok:
                synced += 1
                if info and info.get("status") in TERMINAL_SMM_STATUSES:
                    await self._notify_terminal_if_needed(order_id)
        return synced

    async def _notify_terminal_if_needed(self, smm_order_id: int) -> None:
        from bot.misc.services.bot_runtime import get_live_bot
        active_bot = get_live_bot(self._bot)
        if not active_bot:
            return
        async with Database().session() as session:
            order = await session.get(SmmOrder, int(smm_order_id))
            if not order or order.notified_terminal or order.status not in TERMINAL_SMM_STATUSES:
                return
            user_id = order.user_id
            public_id = order.public_id
            item_name = order.item_name_snapshot
            status = order.status
            qty = order.quantity
            remains = order.remains
            refunded = order.refunded_amount
            order.notified_terminal = True
            await session.commit()

        if status == "completed":
            text = (
                f"✅ <b>SMM Order Completed!</b>\n\n"
                f"🧾 <b>Order:</b> <code>{html.escape(public_id)}</code>\n"
                f"📦 <b>Service:</b> {html.escape(item_name)}\n"
                f"🔢 <b>Quantity:</b> {qty}"
            )
        elif status == "partial":
            text = (
                f"⚠️ <b>SMM Order Partially Completed</b>\n\n"
                f"🧾 <b>Order:</b> <code>{html.escape(public_id)}</code>\n"
                f"📦 <b>Service:</b> {html.escape(item_name)}\n"
                f"📉 <b>Remaining undelivered:</b> {remains or 0} / {qty}\n"
                f"💰 <b>Auto-Refunded to Wallet:</b> <code>${refunded}</code>"
            )
        else:
            text = (
                f"❌ <b>SMM Order Canceled</b>\n\n"
                f"🧾 <b>Order:</b> <code>{html.escape(public_id)}</code>\n"
                f"📦 <b>Service:</b> {html.escape(item_name)}\n"
                f"💰 <b>Auto-Refunded to Wallet:</b> <code>${refunded}</code>"
            )

        try:
            await active_bot.send_message(user_id, text, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Failed to notify user %s for SMM order %s: %s", user_id, public_id, exc)


smm_worker = SmmOrderStatusWorker()
