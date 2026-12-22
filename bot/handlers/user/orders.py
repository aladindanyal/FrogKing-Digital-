from aiogram import Router, F
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from datetime import datetime

from aiogram import Router, F
from aiogram.types import CallbackQuery, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession
from aiogram.utils.keyboard import InlineKeyboardBuilder
from datetime import datetime

from bot.database import Database
from bot.database.methods.orders import (
    get_order_by_id, list_user_orders, count_user_orders, get_order_items, get_order_item_by_id
)
from bot.database.models.main import BoughtGoods, Goods, Order, OrderCustomerInput, OrderItem
from sqlalchemy import select
from bot.i18n.main import localize, current_locale
from bot.misc.customer_fields import get_localized_label
from bot.misc.validators import sanitize_html
from bot.misc.utils import safe_edit_or_send
from bot.misc import EnvKeys

router = Router()

def get_status_emoji(status: str) -> str:
    mapping = {
        "pending": "⏳",
        "paid": "💳",
        "processing": "⚙️",
        "completed": "✅",
        "failed": "❌",
        "cancelled": "🚫",
        "refunded": "💵"
    }
    return mapping.get(status, "❓")

def get_status_label(status: str, is_ar: bool = False) -> str:
    st = str(status or "").lower()
    if is_ar:
        return {
            "pending": "⏳ قيد الانتظار",
            "paid": "💳 مدفوع",
            "processing": "⚙️ قيد التنفيذ",
            "completed": "✅ مكتمل",
            "failed": "❌ فشل",
            "cancelled": "🚫 ملغي",
            "refunded": "💵 مسترد",
        }.get(st, f"{get_status_emoji(st)} {st.capitalize()}")
    return {
        "pending": "⏳ Pending",
        "paid": "💳 Paid",
        "processing": "⚙️ Processing",
        "completed": "✅ Completed",
        "failed": "❌ Failed",
        "cancelled": "🚫 Cancelled",
        "refunded": "💵 Refunded",
    }.get(st, f"{get_status_emoji(st)} {st.capitalize()}")


def _fmt_order_money(val, currency: str = "USD") -> str:
    try:
        num = float(val or 0)
    except (TypeError, ValueError):
        num = 0.0
    cur = str(currency or "USD").upper()
    if cur in ("USD", "USDT"):
        return f"${num:,.2f}"
    return f"{num:,.2f} {cur}"


async def _resolve_order_item_icon_html(session: AsyncSession, item) -> str:
    from bot.misc.brand_icons import format_brand_icon_html, match_brand_icon
    from bot.database.methods.read import get_category_icon_map

    if not item:
        return "📦"
    eid = ""
    if getattr(item, "item_id", None):
        goods = (await session.execute(select(Goods).where(Goods.id == item.item_id))).scalar_one_or_none()
        if goods:
            eid = str(getattr(goods, "icon_custom_emoji_id", "") or "").strip()
            if not eid.isdigit():
                eid = match_brand_icon(goods.name, getattr(goods, "name_en", None), getattr(goods, "name_ar", None)) or ""
            if not eid.isdigit() and getattr(goods, "category_id", None):
                cmap = await get_category_icon_map([goods.category_id])
                eid = cmap.get(int(goods.category_id), "")
    if not eid.isdigit():
        eid = match_brand_icon(getattr(item, "product_name_snapshot", "")) or ""
    return format_brand_icon_html(eid, "📦")


@router.callback_query(F.data.startswith("orders:list:"))
async def orders_list_handler(call: CallbackQuery, answer_callback: bool = True):
    from aiogram.types import InlineKeyboardButton

    page = int(call.data.split(":")[2])
    limit = 10
    offset = page * limit
    user_id = call.from_user.id
    is_ar = (current_locale.get() or "en") == "ar"

    async with Database().session() as s:
        total_orders = await count_user_orders(s, user_id)
        orders = await list_user_orders(s, user_id, limit=limit, offset=offset)
        order_prod_map: dict[int, str] = {}
        if orders:
            oids = [o.id for o in orders]
            oi_rows = (
                await s.execute(
                    select(OrderItem.order_id, OrderItem.product_name_snapshot)
                    .where(OrderItem.order_id.in_(oids))
                    .order_by(OrderItem.id.asc())
                )
            ).all()
            for oid, pname in oi_rows:
                if int(oid) not in order_prod_map and pname:
                    order_prod_map[int(oid)] = str(pname)

    if total_orders == 0:
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="profile"),
            InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
        )
        empty_txt = (
            "📦 <b>طلباتي</b>\n\n<blockquote>لا توجد لديك أي طلبات حتى الآن.\nتصفّح المتجر وابدأ أول طلب فوري!</blockquote>"
            if is_ar
            else "📦 <b>My Orders</b>\n\n<blockquote>You don't have any orders yet.\nBrowse the shop to place your first instant order!</blockquote>"
        )
        await safe_edit_or_send(call, empty_txt, reply_markup=kb.as_markup(), parse_mode="HTML")
        if answer_callback:
            await call.answer()
        return

    total_pages = max(1, (total_orders + limit - 1) // limit)
    if is_ar:
        text = (
            f"📦 <b>{localize('orders.my_orders', default='طلباتي')}</b>\n\n"
            f"<blockquote>🧾 إجمالي الطلبات: <b>{total_orders}</b>  ·  صفحة <b>{page + 1}/{total_pages}</b>\n"
            f"اضغط على أي طلب لعرض الفاتورة والأكواد المسلّمة.</blockquote>"
        )
    else:
        text = (
            f"📦 <b>{localize('orders.my_orders', default='My Orders')}</b>\n\n"
            f"<blockquote>🧾 Total Orders: <b>{total_orders}</b>  ·  Page <b>{page + 1}/{total_pages}</b>\n"
            f"Select any order below to view details &amp; delivered items.</blockquote>"
        )

    from bot.handlers.user.shop_and_goods import _fit_commercial_product_name, _visual_units
    kb = InlineKeyboardBuilder()
    for order in orders:
        emoji = get_status_emoji(order.status)
        pname = order_prod_map.get(order.id, "")
        price_tag = _fmt_order_money(order.total, order.currency or "USD")
        if pname:
            budget = max(800, 2240 - _visual_units(f"{emoji}  | {price_tag}"))
            short_p = _fit_commercial_product_name(pname, budget)
            label = f"{emoji} {short_p} | {price_tag}"
        else:
            label = f"{emoji} {order.public_id} | {price_tag}"
        kb.row(InlineKeyboardButton(text=label, callback_data=f"orders:view:{order.id}"))

    if total_pages > 1:
        nav_buttons = []
        if page > 0:
            nav_buttons.append(InlineKeyboardButton(text="◀️", callback_data=f"orders:list:{page - 1}"))
        nav_buttons.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if offset + limit < total_orders:
            nav_buttons.append(InlineKeyboardButton(text="▶️", callback_data=f"orders:list:{page + 1}"))
        kb.row(*nav_buttons)

    kb.row(
        InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="profile"),
        InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
    )

    await safe_edit_or_send(call, text, reply_markup=kb.as_markup(), parse_mode="HTML")
    if answer_callback:
        await call.answer()

@router.callback_query(F.data.startswith("orders:view:"))
async def order_view_handler(call: CallbackQuery):
    from aiogram.types import InlineKeyboardButton
    from aiogram.enums import ButtonStyle

    parts = call.data.split(":")
    order_id = int(parts[2])
    origin = parts[3] if len(parts) > 3 else "m"
    user_id = call.from_user.id
    language = current_locale.get() or "en"
    is_ar = language == "ar"

    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order or order.user_id != user_id:
            await call.answer(localize("orders.not_found", default="Order not found."), show_alert=True)
            return

        items = await get_order_items(s, order.id)
        item = items[0] if items else None
        icon_html = await _resolve_order_item_icon_html(s, item)

        date_str = order.created_at.strftime("%Y-%m-%d · %H:%M") if order.created_at else "—"
        cur = order.currency or EnvKeys.PAY_CURRENCY or "USD"
        status_txt = get_status_label(order.status, is_ar=is_ar)

        card_lines: list[str] = []
        if item:
            card_lines.append(f"{icon_html} <b>{sanitize_html(item.product_name_snapshot)}</b>")
        if is_ar:
            card_lines.append(f"🧾 رقم الطلب: <code>{sanitize_html(order.public_id)}</code>")
            card_lines.append(f"📌 الحالة: <b>{status_txt}</b>")
            card_lines.append(f"🕒 التاريخ: <code>{date_str}</code>")
            if item:
                card_lines.append(
                    f"🔢 الكمية: <b>{item.quantity}</b> × <code>{_fmt_order_money(item.unit_price, cur)}</code>"
                )
        else:
            card_lines.append(f"🧾 Order ID: <code>{sanitize_html(order.public_id)}</code>")
            card_lines.append(f"📌 Status: <b>{status_txt}</b>")
            card_lines.append(f"🕒 Date: <code>{date_str}</code>")
            if item:
                card_lines.append(
                    f"🔢 Quantity: <b>{item.quantity}</b> × <code>{_fmt_order_money(item.unit_price, cur)}</code>"
                )

        if item and order.status == "processing":
            goods = (await s.execute(select(Goods).where(Goods.id == item.item_id))).scalar_one_or_none()
            if goods and goods.fulfillment_eta_minutes:
                eta_lbl = "⏳ الوقت المتوقع:" if is_ar else "⏳ ETA:"
                card_lines.append(f"{eta_lbl} ~{goods.fulfillment_eta_minutes} min")

        if order.discount_total and float(order.discount_total) > 0:
            disc_lbl = "🎟️ الخصم:" if is_ar else "🎟️ Discount:"
            card_lines.append(f"{disc_lbl} <b>-{_fmt_order_money(order.discount_total, cur)}</b>")

        submitted_block = ""
        if item:
            inputs = (await s.execute(
                select(OrderCustomerInput).where(OrderCustomerInput.order_item_id == item.id).order_by(OrderCustomerInput.id.asc())
            )).scalars().all()
            if inputs:
                sub_lines = ["📝 <b>البيانات المرسلة:</b>" if is_ar else "📝 <b>Submitted Details:</b>"]
                if item.quantity == 1:
                    for inp in inputs:
                        label = sanitize_html(get_localized_label(inp.label_i18n_snapshot, language) or inp.field_key_snapshot)
                        if inp.field_type_snapshot == 'secret':
                            val = "تم الإرسال ✅" if is_ar else "Submitted ✅"
                        elif '@' in inp.masked_preview:
                            val = "*@" + sanitize_html(inp.masked_preview.split('@')[-1])
                        else:
                            val = sanitize_html(inp.masked_preview)
                        sub_lines.append(f"• {label}: <code>{val}</code>")
                else:
                    by_unit = {}
                    for inp in inputs:
                        idx = inp.unit_index if inp.scope_snapshot == 'per_unit' else 0
                        by_unit.setdefault(idx, []).append(inp)
                    for idx in sorted(by_unit.keys()):
                        if idx != 0:
                            sub_lines.append(f"<b>{'العنصر' if is_ar else 'Item'} {idx}</b>")
                        for inp in by_unit[idx]:
                            label = sanitize_html(get_localized_label(inp.label_i18n_snapshot, language) or inp.field_key_snapshot)
                            if inp.field_type_snapshot == 'secret':
                                val = "تم الإرسال ✅" if is_ar else "Submitted ✅"
                            elif '@' in inp.masked_preview:
                                val = "*@" + sanitize_html(inp.masked_preview.split('@')[-1])
                            else:
                                val = sanitize_html(inp.masked_preview)
                            sub_lines.append(f"• {label}: <code>{val}</code>")
                submitted_block = "\n\n<blockquote>" + "\n".join(sub_lines) + "</blockquote>"

        title_line = "🧾 <b>تفاصيل الطلب</b>" if is_ar else "🧾 <b>Order Details</b>"
        total_line = (
            f"💰 <b>الإجمالي المدفوع:</b> <code>{_fmt_order_money(order.total, cur)}</code>"
            if is_ar
            else f"💰 <b>Total Paid:</b> <code>{_fmt_order_money(order.total, cur)}</code>"
        )
        extras: list[str] = []
        if getattr(order, "cashback_awarded", 0) and float(order.cashback_awarded) > 0:
            cb_lbl = "💸 <b>كاش باك مكتسب:</b>" if is_ar else "💸 <b>Cashback Earned:</b>"
            extras.append(f"{cb_lbl} <b>+{_fmt_order_money(order.cashback_awarded, cur)}</b>")
        if getattr(order, "expires_at", None):
            exp_lbl = "⏰ <b>ينتهي الاشتراك:</b>" if is_ar else "⏰ <b>Expires:</b>"
            extras.append(f"{exp_lbl} <code>{order.expires_at.strftime('%Y-%m-%d')}</code>")

        text = f"{title_line}\n\n<blockquote>" + "\n".join(card_lines) + f"</blockquote>{submitted_block}\n\n{total_line}"
        if extras:
            text += "\n" + "\n".join(extras)

        kb = InlineKeyboardBuilder()

        # Primary CTA: View Delivered Keys
        if item and item.fulfillment_status == "delivered":
            kb.row(
                InlineKeyboardButton(
                    text=localize("orders.view_delivered", default="🔑 عرض الأكواد المسلّمة" if is_ar else "🔑 View Delivered Items"),
                    callback_data=f"orders:delivered:{order.id}",
                    style=ButtonStyle.SUCCESS,
                )
            )

        # Row 2: Buy Again + Review (side-by-side)
        action_row: list[InlineKeyboardButton] = []
        if order.status == "completed" and items:
            from bot.database.methods.read import get_review_by_order_item
            primary_item = items[0]
            action_row.append(
                InlineKeyboardButton(
                    text="🔁 شراء مجدداً" if is_ar else "🔁 Buy Again",
                    callback_data=f"order_buy_again:{primary_item.id}",
                    style=ButtonStyle.PRIMARY,
                )
            )
            if primary_item.fulfillment_status == "delivered":
                existing_review = await get_review_by_order_item(primary_item.id)
                if existing_review:
                    action_row.append(
                        InlineKeyboardButton(
                            text="⭐ عرض تقييمي" if is_ar else "⭐ My Review",
                            callback_data=f"review_view:{primary_item.id}",
                        )
                    )
                else:
                    action_row.append(
                        InlineKeyboardButton(
                            text="⭐ تقييم الطلب" if is_ar else "⭐ Leave Review",
                            callback_data=f"review:start:{primary_item.id}:{origin}:{order.id}",
                        )
                    )
        elif item:
            action_row.append(
                InlineKeyboardButton(
                    text="🔁 شراء مجدداً" if is_ar else "🔁 Buy Again",
                    callback_data=f"order_buy_again:{item.id}",
                    style=ButtonStyle.PRIMARY,
                )
            )
        if action_row:
            kb.row(*action_row)

        # Row 3: Copy Order ID + Support (side-by-side)
        kb.row(
            InlineKeyboardButton(
                text="📋 نسخ الرقم" if is_ar else "📋 Copy ID",
                callback_data=f"orders:copy:{order.id}",
            ),
            InlineKeyboardButton(
                text="🆘 الدعم الفني" if is_ar else "🆘 Support",
                callback_data=f"support_order:{order.public_id}",
            ),
        )

        if origin in ("r", "p"):
            back_data = f"orders:receipt:{order.id}"
        elif origin == "a":
            back_data = f"orders:active:{order.id}"
        elif origin in ("v", "m", "c") and len(parts) > 4:
            source_id = parts[4]
            back_data = f"orders:source_back:{order.id}:{origin}:{source_id}"
        else:
            back_data = "orders:list:0"

        kb.row(
            InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data=back_data),
            InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
        )

        await safe_edit_or_send(call, text, reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()

@router.callback_query(F.data.startswith("orders:copy:"))
async def order_copy_handler(call: CallbackQuery):
    order_id = int(call.data.split(":")[2])
    user_id = call.from_user.id

    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order or order.user_id != user_id:
            await call.answer("Order not found.", show_alert=True)
            return

    await call.answer(localize("orders.copied", default="Order ID copied!"), show_alert=False)
    # Some clients support sending the ID directly in a simple message that is easy to copy
    await call.message.answer(f"<code>{order.public_id}</code>", parse_mode="HTML")

@router.callback_query(F.data.startswith("orders:delivered:"))
async def order_delivered_handler(call: CallbackQuery):
    from aiogram.types import InlineKeyboardButton

    order_id = int(call.data.split(":")[2])
    user_id = call.from_user.id
    is_ar = (current_locale.get() or "en") == "ar"

    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order or order.user_id != user_id:
            await call.answer("Order not found.", show_alert=True)
            return

        items = await get_order_items(s, order.id)
        item = items[0] if items else None
        icon_html = await _resolve_order_item_icon_html(s, item)

        bought_goods = (await s.execute(
            select(BoughtGoods).where(BoughtGoods.order_id == order.id).order_by(BoughtGoods.id.asc())
        )).scalars().all()

        if not bought_goods:
            await call.answer("No delivered items found for this order.", show_alert=True)
            return

        if len(bought_goods) > 1:
            keys_body = "\n".join(f"{i}) {sanitize_html(bg.value)}" for i, bg in enumerate(bought_goods, 1))
        else:
            keys_body = sanitize_html(bought_goods[0].value)

        prod_line = f"{icon_html} <b>{sanitize_html(item.product_name_snapshot)}</b>\n" if item else ""
        if is_ar:
            text = (
                f"🔑 <b>بيانات التسليم</b>\n\n"
                f"<blockquote>{prod_line}🧾 رقم الطلب: <code>{sanitize_html(order.public_id)}</code>\n\n"
                f"<code>{keys_body}</code></blockquote>\n\n"
                f"⚠️ <i>اضغط على الكود للنسخ واحفظه في مكان آمن.</i>"
            )
        else:
            text = (
                f"🔑 <b>Delivered Items</b>\n\n"
                f"<blockquote>{prod_line}🧾 Order ID: <code>{sanitize_html(order.public_id)}</code>\n\n"
                f"<code>{keys_body}</code></blockquote>\n\n"
                f"⚠️ <i>Tap to copy &amp; keep this message secure.</i>"
            )

        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data=f"orders:view:{order.id}"),
            InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
        )

        await safe_edit_or_send(call, text, reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()

from aiogram.fsm.context import FSMContext
from bot.database.methods.audit import log_audit

@router.callback_query(F.data.startswith("order_buy_again:"))
async def order_buy_again_handler(call: CallbackQuery, state: FSMContext):
    try:
        order_item_id = int(call.data.split(":")[1])
    except (IndexError, ValueError):
        await call.answer("Invalid callback data.", show_alert=True)
        return

    user_id = call.from_user.id

    async with Database().session() as s:
        order_item = await get_order_item_by_id(s, order_item_id)
        if not order_item:
            await call.answer("Order item not found.", show_alert=True)
            return

        order = await get_order_by_id(s, order_item.order_id)
        if not order or order.user_id != user_id:
            await log_audit("order_buy_again_forbidden", user_id=user_id, resource_id=order_item_id, level="WARNING")
            await call.answer("Order not found.", show_alert=True)
            return

        if not order_item.item_id:
            await log_audit("order_buy_again_missing_item", user_id=user_id, resource_id=order_item_id, level="INFO")
            await call.answer(localize("shop.item.not_found", default="Product is no longer available."), show_alert=True)
            return

        goods = (await s.execute(select(Goods).where(Goods.id == order_item.item_id))).scalar_one_or_none()
        if not goods:
            await log_audit("order_buy_again_missing_item", user_id=user_id, resource_id=order_item_id, level="INFO")
            await call.answer(localize("shop.item.not_found", default="Product is no longer available."), show_alert=True)
            return

    await log_audit("order_buy_again_opened", user_id=user_id, resource_id=order_item_id, level="INFO")

    # Open the canonical product page using the item's internal ID.
    from bot.handlers.user.shop_and_goods import _render_item_page_by_id
    await _render_item_page_by_id(call, state, goods.id, back_data='menu', user_id=user_id, send_new=True)
    await call.answer()

@router.callback_query(F.data.startswith("orders:submitted:"))
async def order_submitted_handler(call: CallbackQuery):
    try:
        order_id = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer("Invalid callback data.", show_alert=True)
        return

    user_id = call.from_user.id

    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order or order.user_id != user_id:
            await call.answer("Order not found.", show_alert=True)
            return

        items = await get_order_items(s, order.id)
        if not items:
            await call.answer("No items found.", show_alert=True)
            return

        item = items[0]
        inputs = (await s.execute(
            select(OrderCustomerInput).where(OrderCustomerInput.order_item_id == item.id).order_by(OrderCustomerInput.id.asc())
        )).scalars().all()

        if not inputs:
            await call.answer("No submitted information found.", show_alert=True)
            return

        language = current_locale.get()
        msg_parts = ["Submitted Information\n"]
        if item.quantity == 1:
            for inp in inputs:
                label = get_localized_label(inp.label_i18n_snapshot, language) or inp.field_key_snapshot
                if inp.field_type_snapshot == 'secret':
                    val = "Submitted ✅"
                elif '@' in inp.masked_preview:
                    val = "*@" + inp.masked_preview.split('@')[-1]
                else:
                    val = inp.masked_preview
                msg_parts.append(f"{label}:\n{val}\n")
        else:
            by_unit = {}
            for inp in inputs:
                idx = inp.unit_index if inp.scope_snapshot == 'per_unit' else 0
                by_unit.setdefault(idx, []).append(inp)
            if 0 in by_unit:
                for inp in by_unit[0]:
                    label = get_localized_label(inp.label_i18n_snapshot, language) or inp.field_key_snapshot
                    if inp.field_type_snapshot == 'secret':
                        val = "Submitted ✅"
                    elif '@' in inp.masked_preview:
                        val = "*@" + inp.masked_preview.split('@')[-1]
                    else:
                        val = inp.masked_preview
                    msg_parts.append(f"{label}: {val}")
                msg_parts.append("")
            for idx in sorted([k for k in by_unit.keys() if k != 0]):
                msg_parts.append(f"Item {idx}")
                for inp in by_unit[idx]:
                    label = get_localized_label(inp.label_i18n_snapshot, language) or inp.field_key_snapshot
                    if inp.field_type_snapshot == 'secret':
                        val = "Submitted ✅"
                    elif '@' in inp.masked_preview:
                        val = "*@" + inp.masked_preview.split('@')[-1]
                    else:
                        val = inp.masked_preview
                    msg_parts.append(f"{label}: {val}")
                msg_parts.append("")

        alert_text = "\n".join(msg_parts).strip()
        if len(alert_text) > 195:
            alert_text = alert_text[:192] + "..."
        await call.answer(alert_text, show_alert=True)

async def render_order_receipt(session: AsyncSession, order_id: int) -> tuple[str, InlineKeyboardMarkup]:
    from sqlalchemy.future import select
    from sqlalchemy.orm import selectinload
    from bot.database.models.main import Order, Goods

    from bot.misc.validators import sanitize_html
    from bot.misc.env import EnvKeys
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from aiogram.enums import ButtonStyle

    order = (await session.execute(
        select(Order).options(selectinload(Order.items)).where(Order.id == order_id)
    )).scalar_one_or_none()

    if not order or not order.items:
        return "Order not found.", InlineKeyboardMarkup(inline_keyboard=[])

    item = order.items[0]
    is_ar = (current_locale.get() or "en") == "ar"
    icon_html = await _resolve_order_item_icon_html(session, item)
    eta = "—"
    if order.status == "processing":
        goods = (await session.execute(select(Goods).where(Goods.id == item.item_id))).scalar_one_or_none()
        if goods and goods.fulfillment_eta_minutes:
            eta = f"~{goods.fulfillment_eta_minutes} min"

    cur = order.currency or EnvKeys.PAY_CURRENCY or "USD"
    status_txt = get_status_label(order.status, is_ar=is_ar)
    if is_ar:
        card_lines = [
            f"{icon_html} <b>{sanitize_html(item.product_name_snapshot)}</b>",
            f"🧾 رقم الطلب: <code>{sanitize_html(order.public_id)}</code>",
            f"💳 الدفع: <b>مؤكّد ✅</b>  ·  الحالة: <b>{status_txt}</b>",
            f"🔢 الكمية: <b>{item.quantity}</b>  ·  💰 الإجمالي: <code>{_fmt_order_money(order.total, cur)}</code>",
        ]
        if eta != "—":
            card_lines.append(f"⏳ التسليم المتوقع: <b>{eta}</b>")
        note = localize(
            "intake.processing_details",
            default="تم استلام طلبك وجاري تجهيزه الآن. سيصلك إشعار فور اكتماله.",
        )
        text = (
            f"📦 <b>{localize('intake.success.title', default='تم استلام الطلب')}</b>\n\n"
            f"<blockquote>" + "\n".join(card_lines) + f"</blockquote>\n\n<i>{note}</i>"
        )
    else:
        card_lines = [
            f"{icon_html} <b>{sanitize_html(item.product_name_snapshot)}</b>",
            f"🧾 Order ID: <code>{sanitize_html(order.public_id)}</code>",
            f"💳 Payment: <b>Confirmed ✅</b>  ·  Status: <b>{status_txt}</b>",
            f"🔢 Qty: <b>{item.quantity}</b>  ·  💰 Total: <code>{_fmt_order_money(order.total, cur)}</code>",
        ]
        if eta != "—":
            card_lines.append(f"⏳ Estimated Delivery: <b>{eta}</b>")
        note = localize(
            "intake.processing_details",
            default="Your order has been received and is now being prepared. You will be notified as soon as it is ready.",
        )
        text = (
            f"📦 <b>{localize('intake.success.title', default='Order Received')}</b>\n\n"
            f"<blockquote>" + "\n".join(card_lines) + f"</blockquote>\n\n<i>{note}</i>"
        )

    rows = [
        [
            InlineKeyboardButton(
                text=localize("btn.view_order", default="📄 عرض الطلب" if is_ar else "📄 View Order"),
                callback_data=f"orders:view:{order.id}:r",
                style=ButtonStyle.PRIMARY,
            )
        ],
        [
            InlineKeyboardButton(
                text="🆘 الدعم الفني" if is_ar else "🆘 Support",
                callback_data=f"support_order:{order.public_id}",
            ),
            InlineKeyboardButton(
                text=localize("btn.to_menu", default="🏠 Home"),
                callback_data="back_to_menu",
            ),
        ],
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return text, kb

@router.callback_query(F.data.startswith("orders:receipt:"))
async def order_receipt_handler(call: CallbackQuery):
    try:
        order_id = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer("Invalid order.", show_alert=True)
        return

    user_id = call.from_user.id
    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order:
            await call.answer("Order not found.", show_alert=True)
            return
        if order.user_id != user_id:
            from bot.database.methods import check_role
            from bot.database.models.main import Permission
            role_perms = await check_role(user_id) or 0
            if not Permission.has_any_admin_perm(role_perms):
                await call.answer("Order not found.", show_alert=True)
                return

    from bot.handlers.user.renderers import render_purchase_success_from_order
    text, kb = await render_purchase_success_from_order(call.message, order_id)
    if text and kb:
        await safe_edit_or_send(call, text, reply_markup=kb, parse_mode='HTML')
    await call.answer()

@router.callback_query(F.data.startswith("orders:active:"))
async def order_active_warning_handler(call: CallbackQuery):
    order_id = int(call.data.split(":")[2])
    user_id = call.from_user.id
    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order or order.user_id != user_id:
            await call.answer("Order not found.", show_alert=True)
            return

        default_msg = f"You already have an order being processed for this product.\n\nOrder:\n{order.public_id}\n\nStatus:\nProcessing"
        msg = (
            f"<b>{localize('intake.active_order.title', default='⚠️ Existing Order')}</b>\n\n" +
            f"{localize('intake.active_order.body', order_id=order.public_id, default=default_msg)}"
        )
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from aiogram.enums import ButtonStyle
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=localize("btn.view_order"), callback_data=f"orders:view:{order.id}:a")],
            [InlineKeyboardButton(text=localize("intake.btn.buy_another", default="Buy Another"), callback_data="intake_buy_another")],
            [InlineKeyboardButton(text=localize("btn.back", default="🔙 Back"), callback_data="shop")]
        ])
        await safe_edit_or_send(call, msg, reply_markup=kb, parse_mode="HTML")
        await call.answer()


# --- Recover Order (Flagship UX) ---

from aiogram.fsm.state import StatesGroup, State
from aiogram.types import Message as TgMessage, InlineKeyboardButton
from aiogram.enums import ButtonStyle
from sqlalchemy import func
from bot.database.models.main import Order, OrderItem


class RecoverOrderStates(StatesGroup):
    waiting_order_id = State()


async def _format_recovered_order_delivery(session, order: Order, locale: str) -> tuple[str, bool]:
    is_ar = locale == "ar"
    bought_goods = (
        await session.execute(
            select(BoughtGoods).where(BoughtGoods.order_id == order.id).order_by(BoughtGoods.id.asc())
        )
    ).scalars().all()

    if bought_goods:
        header = (
            f"🔑 <b>تم استرجاع الطلب <code>{sanitize_html(order.public_id)}</code></b>\n\n<code>\n"
            if is_ar
            else f"🔑 <b>Recovered Order <code>{sanitize_html(order.public_id)}</code></b>\n\n<code>\n"
        )
        body = "".join(f"{i}) {sanitize_html(bg.value)}\n" for i, bg in enumerate(bought_goods, 1))
        footer = (
            "</code>\n\n⚠️ احفظ هذه الرسالة في مكان آمن."
            if is_ar
            else "</code>\n\n⚠️ Keep this message secure."
        )
        return header + body + footer, True

    items = await get_order_items(session, order.id)
    notes = [
        getattr(it, "fulfillment_notes", None) or getattr(it, "delivery_note", None)
        for it in items
        if getattr(it, "fulfillment_notes", None) or getattr(it, "delivery_note", None)
    ]
    if notes:
        joined = "\n".join(sanitize_html(str(n)) for n in notes)
        header = (
            f"📦 <b>بيانات تسليم الطلب <code>{sanitize_html(order.public_id)}</code></b>\n\n"
            if is_ar
            else f"📦 <b>Delivery Details for <code>{sanitize_html(order.public_id)}</code></b>\n\n"
        )
        return header + f"<code>{joined}</code>", True

    if is_ar:
        return (
            f"📦 <b>الطلب <code>{sanitize_html(order.public_id)}</code></b>\n"
            f"الحالة: <b>{sanitize_html(order.status)}</b>\n\n"
            "لا توجد أكواد تسليم رقمية محفوظة لهذا الطلب (قد يكون طلباً يدوياً أو ما زال قيد المعالجة).",
            False,
        )
    return (
        f"📦 <b>Order <code>{sanitize_html(order.public_id)}</code></b>\n"
        f"Status: <b>{sanitize_html(order.status)}</b>\n\n"
        "No stored digital keys were found for this order (it may be a manual activation or still processing).",
        False,
    )


@router.callback_query(F.data == "recover_order")
async def recover_order_menu_handler(call: CallbackQuery, state: FSMContext):
    await state.clear()
    from bot.handlers.user.main import delete_main_menu_hero_safe
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)

    user_id = call.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    async with Database().session() as s:
        completed_orders = list(
            (
                await s.execute(
                    select(Order)
                    .where(Order.user_id == user_id, Order.status == "completed")
                    .order_by(Order.created_at.desc())
                    .limit(8)
                )
            )
            .scalars()
            .all()
        )
        qty_map: dict[int, int] = {}
        if completed_orders:
            o_ids = [o.id for o in completed_orders]
            rows = (
                await s.execute(
                    select(OrderItem.order_id, func.coalesce(func.sum(OrderItem.quantity), 1))
                    .where(OrderItem.order_id.in_(o_ids))
                    .group_by(OrderItem.order_id)
                )
            ).all()
            qty_map = {int(oid): int(q or 1) for oid, q in rows}

    if is_ar:
        lines = [
            "🧾 <b>استرجاع طلب</b>",
            "",
            "فقدت رسالة التسليم؟ اختر أي طلب بالأسفل وسنعيد إرسال الأكواد/الحسابات فوراً.",
        ]
    else:
        lines = [
            "🧾 <b>Recover Order</b>",
            "",
            "Lost the message? Pick an order below and the same delivered items will be sent again.",
        ]

    kb = InlineKeyboardBuilder()
    if completed_orders:
        lines.append("")
        for o in completed_orders:
            qty = qty_map.get(o.id, 1)
            dt_str = o.created_at.strftime("%Y-%m-%d %H:%M") if o.created_at else ""
            lines.append(f"<code>{sanitize_html(o.public_id)}</code> · {qty} × ${float(o.total or 0):.2f} · {dt_str}")
            btn_text = (
                f"📦 إعادة إرسال {o.public_id} ({qty})"
                if is_ar
                else f"📦 Re-send {o.public_id} ({qty})"
            )
            kb.row(
                InlineKeyboardButton(
                    text=btn_text,
                    callback_data=f"recover_order:send:{o.id}",
                    style=ButtonStyle.PRIMARY,
                )
            )
    else:
        lines.append("")
        lines.append(
            "لا توجد طلبات مكتملة حالياً، أو يمكنك إدخال رقم الطلب يدوياً بالأسفل."
            if is_ar
            else "No completed orders found yet, or you can enter an Order ID manually below."
        )

    kb.row(
        InlineKeyboardButton(
            text="📋 إدخال رقم الطلب يدوياً" if is_ar else "📋 Enter Order ID",
            callback_data="recover_order:enter_id",
            style=ButtonStyle.SUCCESS,
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=localize("btn.to_menu", default="🏠 Back to Menu"),
            callback_data="back_to_menu",
        )
    )

    await safe_edit_or_send(call, "\n".join(lines), reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data.startswith("recover_order:send:"))
async def recover_order_resend_handler(call: CallbackQuery):
    try:
        order_id = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer("Invalid order.", show_alert=True)
        return

    user_id = call.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order or order.user_id != user_id:
            await call.answer("الطلب غير موجود." if is_ar else "Order not found.", show_alert=True)
            return
        text, _ = await _format_recovered_order_delivery(s, order, locale)

    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="📄 عرض تفاصيل الطلب" if is_ar else "📄 View Full Order",
            callback_data=f"orders:view:{order_id}",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="🔙 رجوع لاسترجاع الطلبات" if is_ar else "🔙 Back to Recover Order",
            callback_data="recover_order",
        ),
        InlineKeyboardButton(
            text=localize("btn.to_menu", default="🏠 Menu"),
            callback_data="back_to_menu",
        ),
    )
    await safe_edit_or_send(call, text, reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data == "recover_order:enter_id")
async def recover_order_enter_id_handler(call: CallbackQuery, state: FSMContext):
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"
    await state.set_state(RecoverOrderStates.waiting_order_id)

    prompt = (
        "📋 <b>أدخل رقم الطلب</b>\n\nأرسل رقم الطلب (مثال: <code>FGK-...</code>) وسأتحقق منه وأعيد إرسال محتوياته فوراً."
        if is_ar
        else "📋 <b>Enter Order ID</b>\n\nSend your Order ID (e.g. <code>FGK-...</code>) and I will verify ownership and re-send your items."
    )
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=localize("btn.cancel", default="❌ Cancel"),
            callback_data="recover_order",
        )
    )
    await safe_edit_or_send(call, prompt, reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.message(RecoverOrderStates.waiting_order_id)
async def recover_order_lookup_message(message: TgMessage, state: FSMContext):
    raw_id = (message.text or "").strip()
    user_id = message.from_user.id
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    if not raw_id:
        return

    async with Database().session() as s:
        order = (
            await s.execute(
                select(Order).where(
                    Order.user_id == user_id,
                    func.lower(Order.public_id) == raw_id.lower(),
                )
            )
        ).scalar_one_or_none()

        if not order:
            kb = InlineKeyboardBuilder()
            kb.row(
                InlineKeyboardButton(
                    text="🔙 رجوع" if is_ar else "🔙 Back",
                    callback_data="recover_order",
                )
            )
            await message.answer(
                "❌ لم يتم العثور على طلب بهذا الرقم في حسابك. تأكد من الرقم وحاول مرة أخرى."
                if is_ar
                else "❌ No order with that ID was found on your account. Please double-check and try again.",
                reply_markup=kb.as_markup(),
                parse_mode="HTML",
            )
            return

        text, _ = await _format_recovered_order_delivery(s, order, locale)
        order_id = order.id

    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="📄 عرض تفاصيل الطلب" if is_ar else "📄 View Full Order",
            callback_data=f"orders:view:{order_id}",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text="🔄 استرجاع طلب آخر" if is_ar else "🔄 Recover Another",
            callback_data="recover_order",
        ),
        InlineKeyboardButton(
            text=localize("btn.to_menu", default="🏠 Menu"),
            callback_data="back_to_menu",
        ),
    )
    await message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
