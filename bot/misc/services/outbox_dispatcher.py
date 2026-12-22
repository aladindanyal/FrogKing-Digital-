import asyncio
from datetime import datetime, timedelta, timezone
import logging
from sqlalchemy import select, update, func
from sqlalchemy.orm import selectinload
from bot.database.main import Database
from bot.database.models.main import ManualOrderNotification, Order, ManualFulfillmentJob, OrderItem, User

logger = logging.getLogger(__name__)

class OutboxDispatcher:
    def __init__(self, polling_interval: int = 15):
        self.polling_interval = polling_interval
        self._is_running = False
        self._task = None
        self._bot = None
        self._wake_event = asyncio.Event()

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

    def wake_up(self):
        self._wake_event.set()

    async def start(self, bot):
        if self._is_running:
            return
        self.bot = bot
        self._is_running = True
        self._task = asyncio.create_task(self._poll_outbox())
        logger.info("OutboxDispatcher started")

    async def stop(self):
        self._is_running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("OutboxDispatcher stopped")

    async def _poll_outbox(self):
        while self._is_running:
            try:
                await self._process_pending_notifications()
            except Exception as e:
                logger.error(f"Error in OutboxDispatcher: {e}")

            try:
                # Wait for either the polling interval or the wake event
                await asyncio.wait_for(self._wake_event.wait(), timeout=self.polling_interval)
                self._wake_event.clear()
            except asyncio.TimeoutError:
                pass

    async def _process_pending_notifications(self):
        async with Database().session() as session:
            # Find pending notifications
            result = await session.execute(
                select(ManualOrderNotification)
                .options(
                    selectinload(ManualOrderNotification.order).selectinload(Order.user),
                    selectinload(ManualOrderNotification.job).selectinload(ManualFulfillmentJob.order_item)
                )
                .filter(
                    ManualOrderNotification.status == 'pending',
                    (ManualOrderNotification.next_attempt_at == None) | (ManualOrderNotification.next_attempt_at <= func.now())
                )
                .limit(50)
            )
            notifications = result.scalars().all()

            if not notifications:
                return

            for notif in notifications:
                if not notif.order or not notif.order.user or not notif.job or not notif.job.order_item:
                    notif.status = 'failed'
                    notif.last_error = 'Orphaned notification (order/user deleted)'
                    continue
                try:
                    await self._send_notification(notif, session)
                    notif.status = 'sent'
                    notif.sent_at = func.now()
                except Exception as e:
                    logger.error(f"Failed to send notification {notif.id}: {e}")
                    notif.attempts += 1
                    notif.last_error = str(e)

                    if notif.attempts >= 3:
                        notif.status = 'failed'
                    else:
                        # Exponential backoff: 30s, 120s
                        backoff = 30 * (4 ** (notif.attempts - 1))
                        notif.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=backoff)

            await session.commit()

    async def _send_notification(self, notif: ManualOrderNotification, session):
        telegram_id = notif.order.user.telegram_id
        public_id = notif.order.public_id
        product_name = notif.job.order_item.product_name_snapshot

        parts = notif.idempotency_key.split('_')
        notif_type = parts[0]

        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from aiogram.enums import ButtonStyle
        from bot.database.models.main import ManualOrderInteraction, ManualOrderConversationSession
        from sqlalchemy import select

        interaction = None
        if notif_type in ('msg', 'verify', 'comp') and len(parts) >= 2:
            interaction_id = int(parts[1])
            interaction = await session.get(ManualOrderInteraction, interaction_id)

        # Centralized keyboard policy
        active_session_res = await session.execute(
            select(ManualOrderConversationSession).filter(
                ManualOrderConversationSession.telegram_id == telegram_id,
                ManualOrderConversationSession.order_id == notif.order_id,
                ManualOrderConversationSession.fulfillment_job_id == notif.fulfillment_job_id,
                ManualOrderConversationSession.status == 'active'
            )
        )
        is_active = active_session_res.scalar_one_or_none() is not None

        # Source context logic
        source_id = interaction.id if interaction else 0

        kb = None
        message_text = ""

        from bot.database.methods.read import get_user_language_cached
        locale = await get_user_language_cached(telegram_id)
        is_ar = (locale == "ar")
        from bot.i18n.main import localize

        if notif_type == 'comp':
            source_kind = "c"
            view_callback = f"orders:view:{notif.order_id}:{source_kind}:{source_id}"

            buttons = [
                [InlineKeyboardButton(text=localize("btn.view_order", _locale=locale), callback_data=view_callback, style=ButtonStyle.PRIMARY)]
            ]

            # The 'comp' type is canonical for completed manual fulfillment.
            buttons.append([InlineKeyboardButton(text=localize("orders.leave_review", _locale=locale, default="⭐ Leave a Review"), callback_data=f"review:start:{notif.job.order_item_id}:c:{notif.order_id}")])

            buttons.append([InlineKeyboardButton(text=localize("btn.to_menu", _locale=locale, default="🏠 Home"), callback_data="back_to_menu")])

            kb = InlineKeyboardMarkup(inline_keyboard=buttons)

            message_text = localize("intake.order_completed", _locale=locale, order_id=public_id, product_name=product_name)
            if interaction and interaction.safe_preview and interaction.safe_preview != "Order completed":
                message_text += f"\n\n{interaction.safe_preview}"

            # Send Branded Receipt Card PNG on manual order completion
            from bot.misc.services.receipt_card import send_branded_receipt_card
            order_obj = notif.order
            order_total = getattr(order_obj, "total", None) or getattr(order_obj, "subtotal", "0.00")
            order_currency = getattr(order_obj, "currency", "USD") or "USD"
            order_qty = getattr(getattr(notif, "job", None), "order_item", None)
            qty_val = int(getattr(order_qty, "quantity", 1) or 1)
            job_item_id = getattr(getattr(getattr(notif, "job", None), "order_item", None), "item_id", None)
            await send_branded_receipt_card(
                self.bot,
                telegram_id,
                order_ref=str(public_id),
                product_name=str(product_name),
                quantity=qty_val,
                total_amount=order_total,
                currency=order_currency,
                payment_label="Fulfilled & Verified",
                item_id=job_item_id,
            )
            # Group 2 Growth Engine: Cashback, VIP Rank, Subscription Expiry & Live Sales Feed
            from bot.misc.services.growth_service import process_completed_order_growth
            await process_completed_order_growth(
                self.bot,
                user_id=telegram_id,
                order_id=notif.order_id,
                paid_amount=order_total,
                item_id=job_item_id,
                product_name=str(product_name),
                quantity=qty_val,
                currency=order_currency,
                payment_label="Manual · Fulfilled",
            )

        elif notif_type == 'verify':
            source_kind = "v"
            view_callback = f"orders:view:{notif.order_id}:{source_kind}:{source_id}"

            if is_active:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=localize("btn.view_order", _locale=locale), callback_data=view_callback, style=ButtonStyle.PRIMARY)]
                ])
                note = "\n\n" + localize("intake.conversation_already_active", _locale=locale)
                message_text = localize("intake.verification_req", _locale=locale, note=note)
            else:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=localize("intake.btn.reply_order", _locale=locale, default="Reply to this Order"), callback_data=f"reply_order_{notif.order_id}_{notif.fulfillment_job_id}")],
                    [InlineKeyboardButton(text=localize("btn.view_order", _locale=locale), callback_data=view_callback, style=ButtonStyle.PRIMARY)]
                ])
                message_text = localize("intake.verification_req", _locale=locale, note="")

        elif notif_type == 'msg':
            source_kind = "m"
            view_callback = f"orders:view:{notif.order_id}:{source_kind}:{source_id}"

            if is_active:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=localize("btn.view_order", _locale=locale), callback_data=view_callback, style=ButtonStyle.PRIMARY)]
                ])
                message_text = localize("intake.msg_about_order_active", _locale=locale, public_id=public_id, preview=interaction.safe_preview)
            else:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=localize("intake.btn.reply_order", _locale=locale, default="Reply to this Order"), callback_data=f"reply_order_{notif.order_id}_{notif.fulfillment_job_id}")],
                    [InlineKeyboardButton(text=localize("btn.view_order", _locale=locale), callback_data=view_callback, style=ButtonStyle.PRIMARY)]
                ])
                message_text = localize("intake.msg_about_order_inactive", _locale=locale, public_id=public_id, preview=interaction.safe_preview)

        msg = await self.bot.send_message(chat_id=telegram_id, text=message_text, reply_markup=kb)
        if interaction:
            interaction.telegram_message_id = msg.message_id
            interaction.sent_at = func.now()

outbox_dispatcher = OutboxDispatcher()
