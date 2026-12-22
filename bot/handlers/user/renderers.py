import logging
from decimal import Decimal
from aiogram.types import Message
from bot.database import Database
from bot.database.methods.orders import get_order_by_id, get_order_items
from bot.database.models.main import BoughtGoods
from sqlalchemy import select
from bot.i18n.main import localize
from html import escape
from bot.misc import EnvKeys
from bot.keyboards.inline import simple_buttons
from bot.database.methods.read import get_user_language_cached

logger = logging.getLogger(__name__)

async def render_purchase_success_from_order(message: Message, order_id: int):
    """Reconstructs and renders the exact purchase-success screen from an Order."""
    user_locale = await get_user_language_cached(message.chat.id)
    async with Database().session() as s:
        order = await get_order_by_id(s, order_id)
        if not order:
            await message.answer("Order not found.", show_alert=True)
            return None, None

        items = await get_order_items(s, order_id)
        if not items:
            await message.answer("Order items not found.", show_alert=True)
            return None, None
            
        order_item = items[0]
        
        bought_goods = (await s.execute(
            select(BoughtGoods).where(BoughtGoods.order_id == order.id).order_by(BoughtGoods.id.asc())
        )).scalars().all()

        delivered_values = [bg.value for bg in bought_goods] if bought_goods else []

    purchased_time = order.paid_at.strftime("%Y-%m-%d %H:%M:%S") if order.paid_at else order.created_at.strftime("%Y-%m-%d %H:%M:%S")
    public_order_id = order.public_id
    
    currency = order.currency or EnvKeys.PAY_CURRENCY
    unit_price = Decimal(str(order_item.unit_price)).quantize(Decimal("0.01"))
    total_paid = Decimal(str(order.total)).quantize(Decimal("0.01"))
    total_discount = Decimal(str(order.discount_total)).quantize(Decimal("0.01"))

    product_name = getattr(order_item, 'product_name_snapshot', None)
    if not product_name and 'item' in order_item.__dict__ and order_item.item:
        product_name = getattr(order_item.item, 'name', None)
    if not product_name:
        product_name = localize("shop.product_plain", _locale=user_locale)

    from aiogram.enums import ButtonStyle
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.handlers.user.orders import _fmt_order_money, _resolve_order_item_icon_html

    is_ar = (user_locale == "ar")
    async with Database().session() as s_ic:
        icon_html = await _resolve_order_item_icon_html(s_ic, order_item)

    if is_ar:
        card_lines = [
            f"{icon_html} <b>{escape(product_name)}</b>",
            f"🧾 رقم الطلب: <code>{public_order_id}</code>",
            f"🔢 الكمية: <b>{order_item.quantity}</b> × <code>{_fmt_order_money(unit_price, currency)}</code>",
        ]
        if total_discount > 0:
            card_lines.append(f"🎟️ الخصم: <b>-{_fmt_order_money(total_discount, currency)}</b>")
        card_lines.append(f"🕒 الوقت: <code>{purchased_time}</code>")
        receipt_header = (
            f"{localize('shop.order_completed', _locale=user_locale)}\n\n"
            f"<blockquote>" + "\n".join(card_lines) + "</blockquote>\n\n"
            f"💰 <b>الإجمالي المدفوع:</b> <code>{_fmt_order_money(total_paid, currency)}</code>"
        )
    else:
        card_lines = [
            f"{icon_html} <b>{escape(product_name)}</b>",
            f"🧾 Order ID: <code>{public_order_id}</code>",
            f"🔢 Quantity: <b>{order_item.quantity}</b> × <code>{_fmt_order_money(unit_price, currency)}</code>",
        ]
        if total_discount > 0:
            card_lines.append(f"🎟️ Discount: <b>-{_fmt_order_money(total_discount, currency)}</b>")
        card_lines.append(f"🕒 Purchased: <code>{purchased_time}</code>")
        receipt_header = (
            f"{localize('shop.order_completed', _locale=user_locale)}\n\n"
            f"<blockquote>" + "\n".join(card_lines) + "</blockquote>\n\n"
            f"💰 <b>Total Paid:</b> <code>{_fmt_order_money(total_paid, currency)}</code>"
        )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=localize("btn.view_order", _locale=user_locale),
                callback_data=f"orders:view:{order.id}:p",
                style=ButtonStyle.PRIMARY,
            )
        ]
    ]

    row2: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text=localize("btn.buy_again", _locale=user_locale),
            callback_data=f"buy_again:{items[0].item_id}",
            style=ButtonStyle.SUCCESS,
        )
    ]

    # Review eligibility
    if order.status == "completed":
        from bot.database.methods.read import get_review_by_order_item
        eligible_items = [i for i in items if i.fulfillment_status == "delivered"]
        unreviewed_items = []
        for item in eligible_items:
            existing = await get_review_by_order_item(item.id)
            if not existing:
                unreviewed_items.append(item)

        if len(unreviewed_items) == 1:
            row2.append(
                InlineKeyboardButton(
                    text="⭐ تقييم" if is_ar else "⭐ Review",
                    callback_data=f"review:start:{unreviewed_items[0].id}:p:{order.id}",
                )
            )
        elif len(unreviewed_items) > 1:
            row2.append(
                InlineKeyboardButton(
                    text="⭐ تقييم" if is_ar else "⭐ Review",
                    callback_data=f"orders:view:{order.id}:p",
                )
            )

    rows.append(row2)
    rows.append(
        [
            InlineKeyboardButton(
                text="🆘 الدعم الفني" if is_ar else "🆘 Support",
                callback_data=f"support_order:{public_order_id}",
            ),
            InlineKeyboardButton(
                text=localize("btn.to_menu", _locale=user_locale),
                callback_data="back_to_menu",
            ),
        ]
    )

    return receipt_header, InlineKeyboardMarkup(inline_keyboard=rows)
