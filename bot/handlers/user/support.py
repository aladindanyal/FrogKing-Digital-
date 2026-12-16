"""Hybrid In-Bot Support Center: Tickets + Order-Linked Support + Optional Direct Telegram Chat."""

from __future__ import annotations

import datetime
import html
import os
import re
import secrets
import uuid

from aiogram import F, Router
from aiogram.enums import ButtonStyle
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import func, select

from bot.database import Database
from bot.database.methods.orders import list_user_orders
from bot.database.methods.read import get_store_settings
from bot.database.models.main import Order, SupportMessage, SupportTicket
from bot.i18n.main import current_locale, localize
from bot.logger_mesh import logger
from bot.misc import EnvKeys
from bot.misc.utils import answer_callback_safe, safe_edit_or_send

router = Router()


class SupportStates(StatesGroup):
    waiting_new_ticket_body = State()
    waiting_reply_body = State()


def resolve_direct_support_url(settings=None) -> str | None:
    """Resolve optional direct Telegram support URL from StoreSettings.support_username or legacy HELPER_ID."""
    raw = str(getattr(settings, "support_username", "") or "").strip() if settings else ""
    if raw:
        if raw.lower().startswith(("https://", "http://", "tg://")):
            return raw
        cleaned = raw.lstrip("@").strip()
        if cleaned and re.fullmatch(r"[A-Za-z0-9_]{3,64}", cleaned):
            return f"https://t.me/{cleaned}"

    helper = str(EnvKeys.HELPER_ID or "").strip()
    if helper:
        if helper.isdigit():
            return f"tg://user?id={helper}"
        cleaned = helper.lstrip("@").strip()
        if cleaned:
            return f"https://t.me/{cleaned}"
    return None


def _ticket_status_badge(status: str, is_ar: bool) -> str:
    if status == "answered":
        return "💬 تم الرد" if is_ar else "💬 Answered"
    if status == "closed":
        return "🔒 مغلقة" if is_ar else "🔒 Closed"
    return "🟢 مفتوحة" if is_ar else "🟢 Open"


def _generate_ticket_code() -> str:
    date_part = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
    rand_part = secrets.token_hex(2).upper()
    return f"SUP-{date_part}-{rand_part}"


async def _notify_owner_new_support_activity(
    bot,
    *,
    ticket: SupportTicket,
    user_name: str,
    user_id: int,
    body: str,
    is_reply: bool = False,
) -> None:
    if not EnvKeys.OWNER_ID:
        return
    try:
        preview = html.escape(body[:350] + ("…" if len(body) > 350 else ""))
        order_line = f"\n📦 <b>Order:</b> <code>{html.escape(ticket.order_public_id)}</code>" if ticket.order_public_id else ""
        heading = "💬 <b>New Customer Reply on Ticket</b>" if is_reply else "🎫 <b>New Support Ticket Opened</b>"
        msg = (
            f"{heading}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>Ticket:</b> <code>{html.escape(ticket.ticket_code)}</code>\n"
            f"👤 <b>Customer:</b> {html.escape(user_name)} (<code>{user_id}</code>)"
            f"{order_line}\n\n"
            f"<blockquote>{preview}</blockquote>\n\n"
            f"🖥️ Reply directly from <b>Admin Dashboard → 🎧 Support Inbox</b>"
        )
        await bot.send_message(chat_id=EnvKeys.OWNER_ID, text=msg, parse_mode="HTML")
    except Exception as exc:
        logger.warning(f"Failed to notify owner of support ticket {ticket.ticket_code}: {exc}")


@router.callback_query(F.data.in_({"support_center", "support_none"}))
async def support_center_handler(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await answer_callback_safe(call)
    from bot.handlers.user.main import delete_main_menu_hero_safe
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)

    user_id = call.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"
    settings = await get_store_settings()
    direct_url = resolve_direct_support_url(settings)

    async with Database().session() as s:
        total_tickets = int(
            (await s.execute(select(func.count(SupportTicket.id)).where(SupportTicket.user_id == user_id))).scalar() or 0
        )
        answered_tickets = int(
            (
                await s.execute(
                    select(func.count(SupportTicket.id)).where(
                        SupportTicket.user_id == user_id,
                        SupportTicket.status == "answered",
                    )
                )
            ).scalar()
            or 0
        )

    if is_ar:
        text = (
            "🆘 <b>مركز الدعم الفني</b>\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "تحتاج مساعدة في طلب، دفعة، أو أي استفسار؟\n"
            "افتح تذكرة دعم مباشرة داخل البوت وسنرد عليك هنا فوراً!"
        )
        if answered_tickets > 0:
            text += f"\n\n💬 لديك <b>{answered_tickets}</b> تذكرة تم الرد عليها!"
    else:
        text = (
            "🆘 <b>Support Center</b>\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "Need help with an order, payment, or account?\n"
            "Open a support ticket directly inside the bot and our team will reply right here!"
        )
        if answered_tickets > 0:
            text += f"\n\n💬 You have <b>{answered_tickets}</b> answered ticket(s)!"

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="🎫 فتح تذكرة دعم جديدة" if is_ar else "🎫 Open New Support Ticket",
            callback_data="support:new",
            style=ButtonStyle.PRIMARY,
        )
    )
    my_tickets_label = (
        f"📂 تذاكري ({total_tickets})" if is_ar else f"📂 My Tickets ({total_tickets})"
    )
    kb.row(
        InlineKeyboardButton(
            text=my_tickets_label,
            callback_data="support:list",
            style=ButtonStyle.SUCCESS if answered_tickets > 0 else None,
        )
    )
    if direct_url:
        kb.row(
            InlineKeyboardButton(
                text="💬 محادثة تيليغرام مباشرة" if is_ar else "💬 Direct Telegram Chat",
                url=direct_url,
            )
        )
    kb.row(
        InlineKeyboardButton(
            text=localize("btn.to_menu", default="🏠 Back to Menu"),
            callback_data="back_to_menu",
        )
    )

    await safe_edit_or_send(call, text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data == "support:new")
async def support_new_ticket_step1(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    user_id = call.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    async with Database().session() as s:
        recent_orders = await list_user_orders(s, user_id, limit=5, offset=0)

    if not recent_orders:
        await _prompt_ticket_message(call, state, order_public_id=None)
        return

    text = (
        "🎫 <b>فتح تذكرة دعم جديدة</b>\n\n"
        "هل مشكلتك مرتبطة بأحد طلباتك الأخيرة؟ اختر الطلب أو اضغط <b>استفسار عام</b>:"
        if is_ar
        else "🎫 <b>Open New Support Ticket</b>\n\n"
        "Is this about one of your recent orders? Pick an order below or tap <b>General Inquiry</b>:"
    )

    kb = InlineKeyboardBuilder()
    for order in recent_orders:
        kb.row(
            InlineKeyboardButton(
                text=f"📦 {order.public_id} · ${float(order.total or 0):.2f}",
                callback_data=f"support:new_order:{order.public_id}",
            )
        )
    kb.row(
        InlineKeyboardButton(
            text="💬 استفسار عام (بدون طلب)" if is_ar else "💬 General Inquiry (No Order)",
            callback_data="support:new_order:general",
            style=ButtonStyle.PRIMARY,
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=localize("btn.cancel", default="❌ Cancel"),
            callback_data="support_center",
        )
    )
    await safe_edit_or_send(call, text, reply_markup=kb.as_markup(), parse_mode="HTML")


async def _prompt_ticket_message(call: CallbackQuery, state: FSMContext, order_public_id: str | None) -> None:
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"
    await state.set_state(SupportStates.waiting_new_ticket_body)
    await state.update_data(support_order_ref=order_public_id)

    order_hint = ""
    if order_public_id:
        order_hint = (
            f"\n📦 <b>الطلب المرتبط:</b> <code>{html.escape(order_public_id)}</code>\n"
            if is_ar
            else f"\n📦 <b>Linked Order:</b> <code>{html.escape(order_public_id)}</code>\n"
        )

    prompt = (
        f"✍️ <b>اكتب رسالتك لفريق الدعم</b>{order_hint}\n"
        "اشرح مشكلتك أو سؤالك برسالة واحدة، وسنرد عليك داخل البوت بأسرع وقت."
        if is_ar
        else f"✍️ <b>Write Your Message to Support</b>{order_hint}\n"
        "Describe your issue or question in one message and our team will reply right here in the bot."
    )
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=localize("btn.cancel", default="❌ Cancel"),
            callback_data="support_center",
        )
    )
    await safe_edit_or_send(call, prompt, reply_markup=kb.as_markup(), parse_mode="HTML")


async def _verify_owned_order_ref(user_id: int, order_ref: str | None) -> str | None:
    """Verify order_ref belongs to user_id before linking it to a support ticket (prevents order spoofing)."""
    clean = (order_ref or "").strip()
    if not clean or clean == "general":
        return None
    async with Database().session() as s:
        owned = (
            await s.execute(
                select(Order.public_id).where(
                    Order.public_id == clean,
                    Order.user_id == int(user_id),
                )
            )
        ).scalar_one_or_none()
        return owned


@router.callback_query(F.data.startswith("support:new_order:"))
async def support_new_order_selected(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    ref = call.data.split(":", 2)[2]
    order_ref = await _verify_owned_order_ref(call.from_user.id, ref)
    await _prompt_ticket_message(call, state, order_public_id=order_ref)


@router.callback_query(F.data.startswith("support_order:"))
async def support_for_specific_order_handler(call: CallbackQuery, state: FSMContext):
    """Order-page shortcut: open support ticket pre-linked to the selected order."""
    await answer_callback_safe(call)
    raw_ref = call.data.split(":", 1)[1].strip()
    order_ref = await _verify_owned_order_ref(call.from_user.id, raw_ref)
    await _prompt_ticket_message(call, state, order_public_id=order_ref)


async def _save_customer_photo_attachment(message: Message) -> str | None:
    """Download customer-sent Telegram photo into private data/private/support_attachments/."""
    if not message.photo:
        return None
    try:
        largest = message.photo[-1]
        out_dir = os.path.join("data", "private", "support_attachments")
        os.makedirs(out_dir, exist_ok=True)
        filename = f"{uuid.uuid4().hex}.jpg"
        rel_path = f"data/private/support_attachments/{filename}"
        await message.bot.download(largest, destination=rel_path)
        return rel_path
    except Exception as exc:
        logger.warning(f"Failed to download customer support photo: {exc}")
        return None


@router.message(SupportStates.waiting_new_ticket_body)
async def support_receive_new_ticket_body(message: Message, state: FSMContext):
    body = (message.text or message.caption or "").strip()
    attachment_path = await _save_customer_photo_attachment(message)
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    if not body and not attachment_path:
        await message.answer(
            "يرجى كتابة نص رسالتك أو إرسال صورة للدعم." if is_ar else "Please write a message or attach a photo for support."
        )
        return

    body_text = body[:3000] if body else ("📷 صورة مرفقة" if is_ar else "📷 Photo attachment")
    data = await state.get_data()
    order_ref = await _verify_owned_order_ref(message.from_user.id, data.get("support_order_ref"))
    subject = (f"Order {order_ref}" if order_ref else body_text.splitlines()[0][:80]).strip() or "Support Request"
    now = datetime.datetime.now(datetime.timezone.utc)
    code = _generate_ticket_code()

    async with Database().session() as s:
        ticket = SupportTicket(
            ticket_code=code,
            user_id=message.from_user.id,
            order_public_id=order_ref,
            subject=subject[:255],
            status="open",
            created_at=now,
            updated_at=now,
            last_message_at=now,
        )
        s.add(ticket)
        await s.flush()
        s.add(
            SupportMessage(
                ticket_id=ticket.id,
                sender_role="customer",
                sender_telegram_id=message.from_user.id,
                body=body_text,
                attachment_path=attachment_path,
                created_at=now,
            )
        )
        await s.commit()
        ticket_id = ticket.id

    await state.clear()

    display_name = message.from_user.first_name or message.from_user.username or str(message.from_user.id)
    await _notify_owner_new_support_activity(
        message.bot,
        ticket=ticket,
        user_name=display_name,
        user_id=message.from_user.id,
        body=body_text,
        is_reply=False,
    )

    if is_ar:
        confirm = (
            f"✅ <b>تم إرسال تذكرة الدعم بنجاح!</b>\n\n"
            f"🆔 <b>رقم التذكرة:</b> <code>{code}</code>\n"
            f"سيصلك إشعار فوري داخل البوت بمجرد رد فريق الدعم."
        )
    else:
        confirm = (
            f"✅ <b>Support Ticket Submitted!</b>\n\n"
            f"🆔 <b>Ticket ID:</b> <code>{code}</code>\n"
            f"You will receive an instant notification right here as soon as our team replies."
        )

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="📂 عرض التذكرة" if is_ar else "📂 View Ticket",
            callback_data=f"support:view:{ticket_id}",
            style=ButtonStyle.PRIMARY,
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=localize("btn.to_menu", default="🏠 Back to Menu"),
            callback_data="back_to_menu",
        )
    )
    await message.answer(confirm, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data == "support:list")
async def support_list_tickets_handler(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await answer_callback_safe(call)
    user_id = call.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    async with Database().session() as s:
        tickets = list(
            (
                await s.execute(
                    select(SupportTicket)
                    .where(SupportTicket.user_id == user_id)
                    .order_by(SupportTicket.last_message_at.desc())
                    .limit(10)
                )
            )
            .scalars()
            .all()
        )

    if not tickets:
        text = (
            "📂 <b>تذاكري</b>\n\nلا توجد لديك تذاكر دعم حالياً."
            if is_ar
            else "📂 <b>My Tickets</b>\n\nYou haven't opened any support tickets yet."
        )
    else:
        text = (
            "📂 <b>تذاكر الدعم الخاصة بك</b>\n\nاختر أي تذكرة لعرض المحادثة أو إرسال رد:"
            if is_ar
            else "📂 <b>Your Support Tickets</b>\n\nSelect any ticket below to view the thread or reply:"
        )

    kb = InlineKeyboardBuilder()
    for t in tickets:
        icon = "💬" if t.status == "answered" else ("🔒" if t.status == "closed" else "🟢")
        label = f"{icon} {t.ticket_code} · {t.subject[:26]}"
        kb.row(
            InlineKeyboardButton(
                text=label,
                callback_data=f"support:view:{t.id}",
                style=ButtonStyle.SUCCESS if t.status == "answered" else None,
            )
        )
    kb.row(
        InlineKeyboardButton(
            text="🎫 تذكرة جديدة" if is_ar else "🎫 New Ticket",
            callback_data="support:new",
            style=ButtonStyle.PRIMARY,
        )
    )
    kb.row(
        InlineKeyboardButton(text=localize("btn.back", default="🔙 Back"), callback_data="support_center"),
        InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Menu"), callback_data="back_to_menu"),
    )
    await safe_edit_or_send(call, text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("support:view:"))
async def support_view_ticket_handler(call: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        ticket_id = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await answer_callback_safe(call, "Invalid ticket.", show_alert=True)
        return

    user_id = call.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    async with Database().session() as s:
        ticket = (
            await s.execute(
                select(SupportTicket).where(
                    SupportTicket.id == ticket_id,
                    SupportTicket.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if not ticket:
            await answer_callback_safe(call, "التذكرة غير موجودة." if is_ar else "Ticket not found.", show_alert=True)
            return
        if ticket.status == "closed":
            await answer_callback_safe(
                call,
                "🔒 تم إغلاق هذه التذكرة. يرجى فتح تذكرة جديدة للمتابعة."
                if is_ar
                else "🔒 This ticket is closed. Please open a new ticket if you need more help.",
                show_alert=True,
            )
            return

        msgs = list(
            (
                await s.execute(
                    select(SupportMessage)
                    .where(SupportMessage.ticket_id == ticket.id)
                    .order_by(SupportMessage.created_at.asc())
                )
            )
            .scalars()
            .all()
        )

    await answer_callback_safe(call)
    status_str = _ticket_status_badge(ticket.status, is_ar)
    lines = [
        f"🎫 <b>{html.escape(ticket.ticket_code)}</b>  ·  {status_str}",
    ]
    if ticket.order_public_id:
        lines.append(f"📦 <b>{'الطلب' if is_ar else 'Order'}:</b> <code>{html.escape(ticket.order_public_id)}</code>")
    lines.append("━━━━━━━━━━━━━━━━━━")

    for m in msgs[-10:]:
        ts = m.created_at.strftime("%d %b %H:%M") if m.created_at else ""
        who = (
            ("🛡️ الدعم" if is_ar else "🛡️ Support")
            if m.sender_role == "admin"
            else ("👤 أنت" if is_ar else "👤 You")
        )
        lines.append(f"\n<b>{who}</b> <i>({ts})</i>:\n{html.escape(m.body)}")

    kb = InlineKeyboardBuilder()
    if ticket.status == "closed":
        lines.append(
            "\n\n🔒 <i>تم إغلاق هذه التذكرة. افتح تذكرة جديدة إذا احتجت مساعدة أخرى.</i>"
            if is_ar
            else "\n\n🔒 <i>This ticket is closed. Open a new ticket if you need further assistance.</i>"
        )
        kb.row(
            InlineKeyboardButton(
                text="🎫 فتح تذكرة جديدة" if is_ar else "🎫 Open New Ticket",
                callback_data="support:new",
                style=ButtonStyle.PRIMARY,
            )
        )
    else:
        kb.row(
            InlineKeyboardButton(
                text="✍️ إرسال رد" if is_ar else "✍️ Send Reply",
                callback_data=f"support:reply:{ticket.id}",
                style=ButtonStyle.PRIMARY,
            )
        )
    kb.row(
        InlineKeyboardButton(text="🔙 تذاكري" if is_ar else "🔙 My Tickets", callback_data="support:list"),
        InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Menu"), callback_data="back_to_menu"),
    )
    await safe_edit_or_send(call, "\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data.startswith("support:reply:"))
async def support_reply_start_handler(call: CallbackQuery, state: FSMContext):
    try:
        ticket_id = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await answer_callback_safe(call, "Invalid ticket.", show_alert=True)
        return

    user_id = call.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    async with Database().session() as s:
        ticket = (
            await s.execute(
                select(SupportTicket).where(
                    SupportTicket.id == ticket_id,
                    SupportTicket.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if not ticket:
            await answer_callback_safe(call, "التذكرة غير موجودة." if is_ar else "Ticket not found.", show_alert=True)
            return
        if ticket.status == "closed":
            await answer_callback_safe(
                call,
                "🔒 تم إغلاق هذه التذكرة. يرجى فتح تذكرة جديدة للمتابعة."
                if is_ar
                else "🔒 This ticket is closed. Please open a new ticket if you need more help.",
                show_alert=True,
            )
            return

    await answer_callback_safe(call)
    await state.set_state(SupportStates.waiting_reply_body)
    await state.update_data(reply_ticket_id=ticket.id)

    prompt = (
        f"✍️ <b>الرد على التذكرة <code>{html.escape(ticket.ticket_code)}</code></b>\n\nاكتب ردك الآن:"
        if is_ar
        else f"✍️ <b>Reply to Ticket <code>{html.escape(ticket.ticket_code)}</code></b>\n\nType your reply below:"
    )
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=localize("btn.cancel", default="❌ Cancel"),
            callback_data=f"support:view:{ticket.id}",
        )
    )
    await safe_edit_or_send(call, prompt, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.message(SupportStates.waiting_reply_body)
async def support_receive_reply_body(message: Message, state: FSMContext):
    body = (message.text or message.caption or "").strip()
    attachment_path = await _save_customer_photo_attachment(message)
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"
    if not body and not attachment_path:
        return
    body_text = body[:3000] if body else ("📷 صورة مرفقة" if is_ar else "📷 Photo attachment")

    data = await state.get_data()
    ticket_id = data.get("reply_ticket_id")
    if not ticket_id:
        await state.clear()
        return

    now = datetime.datetime.now(datetime.timezone.utc)
    async with Database().session() as s:
        ticket = (
            await s.execute(
                select(SupportTicket).where(
                    SupportTicket.id == int(ticket_id),
                    SupportTicket.user_id == message.from_user.id,
                )
            )
        ).scalar_one_or_none()
        if not ticket:
            await state.clear()
            return
        if ticket.status == "closed":
            await state.clear()
            kb_closed = InlineKeyboardBuilder()
            kb_closed.row(
                InlineKeyboardButton(
                    text="🎫 فتح تذكرة جديدة" if is_ar else "🎫 Open New Ticket",
                    callback_data="support:new",
                    style=ButtonStyle.PRIMARY,
                )
            )
            await message.answer(
                f"🔒 <b>تم إغلاق التذكرة <code>{html.escape(ticket.ticket_code)}</code>.</b>\n"
                "لا يمكن إرسال ردود جديدة عليها — يمكنك فتح تذكرة جديدة بالأسفل."
                if is_ar
                else f"🔒 <b>Ticket <code>{html.escape(ticket.ticket_code)}</code> is closed.</b>\n"
                "Replies are disabled on closed tickets — please open a new ticket below.",
                reply_markup=kb_closed.as_markup(),
                parse_mode="HTML",
            )
            return

        ticket.status = "open"
        ticket.updated_at = now
        ticket.last_message_at = now
        s.add(
            SupportMessage(
                ticket_id=ticket.id,
                sender_role="customer",
                sender_telegram_id=message.from_user.id,
                body=body_text,
                attachment_path=attachment_path,
                created_at=now,
            )
        )
        await s.commit()

    await state.clear()
    display_name = message.from_user.first_name or message.from_user.username or str(message.from_user.id)
    await _notify_owner_new_support_activity(
        message.bot,
        ticket=ticket,
        user_name=display_name,
        user_id=message.from_user.id,
        body=body_text,
        is_reply=True,
    )

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="📂 عرض التذكرة" if is_ar else "📂 View Ticket",
            callback_data=f"support:view:{ticket.id}",
            style=ButtonStyle.PRIMARY,
        )
    )
    await message.answer(
        f"✅ <b>تم إرسال ردك على التذكرة <code>{html.escape(ticket.ticket_code)}</code></b>"
        if is_ar
        else f"✅ <b>Your reply was added to ticket <code>{html.escape(ticket.ticket_code)}</code></b>",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )
