"""Phase 7A User Handlers for Direct Order Payment and Automated Crypto/Exchange Wallet Top-Up."""

from __future__ import annotations

from decimal import Decimal
import html
import json

from aiogram import F, Router
from aiogram.enums import ButtonStyle
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message

from bot.database.methods import get_item_info_by_id
from bot.database.methods.read import validate_promo_for_item
from bot.misc.env import EnvKeys
from bot.misc.services.payment_core import (
    calculate_stars_amount,
    cancel_payment_intent,
    create_payment_intent,
    submit_and_verify_payment_intent,
)
from bot.misc.utils import answer_callback_safe, safe_edit_or_send

router = Router()


class DirectPaymentStates(StatesGroup):
    waiting_tx_reference = State()


def _network_warning_block(provider_key: str) -> str:
    if provider_key == "usdt_bep20":
        return "⚠️ <b>Network: BNB Smart Chain (BEP20) ONLY</b>\n❌ Sending via TRC20 or ERC20 will lose funds."
    if provider_key == "usdt_trc20":
        return "⚠️ <b>Network: TRON (TRC20) ONLY</b>\n❌ Sending via BEP20 or ERC20 will lose funds."
    if provider_key == "binance_pay":
        return "ℹ️ Send via <b>Binance Pay (Internal Transfer)</b> to the UID above, then paste your <b>Order ID</b>."
    if provider_key == "bybit_uid":
        return "ℹ️ Send via <b>Bybit Internal Transfer</b> to the UID above, then paste your <b>Transaction ID</b>."
    return ""


def _render_invoice_text(intent: dict) -> str:
    lines = [f"<b>{html.escape(intent['display_name'])}</b>", ""]
    if intent["purpose"] == "direct_order":
        lines.append(f"📦 <b>Product:</b> {html.escape(str(intent['item_name']))} × {intent['quantity']}")
    else:
        lines.append("💳 <b>Wallet Top-Up</b>")
    lines.append(f"🧾 <b>Invoice:</b> <code>{html.escape(intent['public_id'])}</code>")
    lines.append(f"💵 <b>Send exactly:</b> <code>{intent['expected_amount']} {html.escape(intent['currency'])}</code>")
    lines.append("")
    lines.append(f"📍 <b>To Address / UID:</b>\n<code>{html.escape(intent['destination'])}</code>")
    lines.append("")
    warn = _network_warning_block(intent["provider_key"])
    if warn:
        lines.append(warn)
        lines.append("")
    if intent.get("instructions"):
        lines.append(html.escape(intent["instructions"]))
        lines.append("")
    lines.append(
        f"⏳ Valid for <b>{intent['expiry_minutes']} minutes</b>. Each TxID / Order ID can only be used once."
    )
    if intent["purpose"] == "direct_order":
        lines.append("💡 If stock sells out or the amount differs, funds are automatically added to your wallet.")
    lines.append("")
    lines.append("👇 <b>After sending, paste your Transaction Hash (TxID) or Order ID here:</b>")
    return "\n".join(lines)


def _invoice_cancel_kb(
    intent_id: int,
    *,
    destination: str = "",
    expected_amount: str = "",
    provider_key: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if destination:
        copy_label = "📋 Copy UID" if provider_key in ("binance_pay", "bybit_uid") else "📋 Copy Address"
        copy_row = [
            InlineKeyboardButton(
                text=copy_label,
                copy_text=CopyTextButton(text=str(destination)),
                style=ButtonStyle.PRIMARY,
            )
        ]
        if expected_amount:
            copy_row.append(
                InlineKeyboardButton(
                    text=f"💵 Copy {expected_amount}",
                    copy_text=CopyTextButton(text=str(expected_amount)),
                    style=ButtonStyle.SUCCESS,
                )
            )
        rows.append(copy_row)
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ Cancel Payment",
                callback_data=f"direct_pay_cancel:{intent_id}",
                style=ButtonStyle.DANGER,
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_stars_payment_intent_invoice(call: CallbackQuery, intent: dict) -> None:
    """Send a native Telegram Stars (XTR) invoice tied to a PaymentIntent."""
    stars_count = calculate_stars_amount(intent["expected_amount"], intent["destination"])
    if intent["purpose"] == "direct_order":
        title = f"{intent['item_name']} × {intent['quantity']}"[:32]
        description = (
            f"Direct order payment for {intent['item_name']} × {intent['quantity']} "
            f"(${intent['expected_amount']} = {stars_count} ⭐). Invoice: {intent['public_id']}"
        )[:255]
    else:
        title = f"Wallet Top-Up (${intent['expected_amount']})"[:32]
        description = (
            f"Add ${intent['expected_amount']} to your shop wallet ({stars_count} ⭐). "
            f"Invoice: {intent['public_id']}"
        )[:255]

    payload = json.dumps(
        {
            "op": "payment_intent_stars",
            "intent_id": intent["id"],
            "amount": str(intent["expected_amount"]),
            "stars": stars_count,
        }
    )
    await call.bot.send_invoice(
        chat_id=call.from_user.id,
        title=title,
        description=description,
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{stars_count} ⭐", amount=stars_count)],
    )


@router.callback_query(F.data.startswith("direct_pay:"))
async def start_direct_order_payment(call: CallbackQuery, state: FSMContext):
    """Create a direct-order PaymentIntent right from the product checkout screen."""
    parts = call.data.split(":")
    if len(parts) != 3:
        await answer_callback_safe(call, "Invalid payment request.", show_alert=True)
        return

    provider_key = parts[1]
    try:
        item_id = int(parts[2])
    except ValueError:
        await answer_callback_safe(call, "Invalid product.", show_alert=True)
        return

    item = await get_item_info_by_id(item_id)
    if not item:
        await answer_callback_safe(call, "Product not found.", show_alert=True)
        return

    data = await state.get_data()
    quantity = max(1, int(data.get("item_quantity", 1) or 1))
    applied_promo = data.get("applied_promo")

    unit_price = Decimal(str(item["price"]))
    subtotal = unit_price * quantity
    discount = Decimal("0.00")
    if applied_promo:
        valid, _, promo_data = await validate_promo_for_item(applied_promo, item["name"], call.from_user.id)
        if valid:
            if promo_data.get("discount_type") == "percent":
                disc_unit = unit_price * Decimal(str(promo_data.get("discount_value", 0))) / 100
            else:
                disc_unit = min(Decimal(str(promo_data.get("discount_value", 0))), unit_price)
            discount = (disc_unit * quantity).quantize(Decimal("0.01"))
        else:
            applied_promo = None

    total = max(subtotal - discount, Decimal("0.01")).quantize(Decimal("0.01"))

    ok, err, intent = await create_payment_intent(
        user_id=call.from_user.id,
        provider_key=provider_key,
        purpose="direct_order",
        expected_amount=total,
        currency="USDT",
        item_id=item_id,
        item_name_snapshot=item["name"],
        quantity=quantity,
        promo_code=applied_promo,
    )
    if not ok or not intent:
        await answer_callback_safe(call, err or "Unable to start payment.", show_alert=True)
        return

    await answer_callback_safe(call)
    if provider_key == "telegram_stars":
        await state.clear()
        await _send_stars_payment_intent_invoice(call, intent)
        return

    await state.update_data(active_payment_intent_id=intent["id"])
    await state.set_state(DirectPaymentStates.waiting_tx_reference)
    await safe_edit_or_send(
        call,
        _render_invoice_text(intent),
        reply_markup=_invoice_cancel_kb(
            intent["id"],
            destination=intent["destination"],
            expected_amount=str(intent["expected_amount"]),
            provider_key=intent["provider_key"],
        ),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("topup_pay:"))
async def start_wallet_topup_payment(call: CallbackQuery, state: FSMContext):
    """Create a wallet_topup PaymentIntent from the Add Funds screen."""
    provider_key = call.data.split(":", 1)[1]
    data = await state.get_data()
    raw_amount = data.get("amount")
    if not raw_amount:
        await answer_callback_safe(call, "Please enter a top-up amount first.", show_alert=True)
        return

    amount = Decimal(str(raw_amount)).quantize(Decimal("0.01"))
    ok, err, intent = await create_payment_intent(
        user_id=call.from_user.id,
        provider_key=provider_key,
        purpose="wallet_topup",
        expected_amount=amount,
        currency="USDT",
    )
    if not ok or not intent:
        await answer_callback_safe(call, err or "Unable to start payment.", show_alert=True)
        return

    await answer_callback_safe(call)
    if provider_key == "telegram_stars":
        await state.clear()
        await _send_stars_payment_intent_invoice(call, intent)
        return

    await state.update_data(active_payment_intent_id=intent["id"])
    await state.set_state(DirectPaymentStates.waiting_tx_reference)
    await safe_edit_or_send(
        call,
        _render_invoice_text(intent),
        reply_markup=_invoice_cancel_kb(
            intent["id"],
            destination=intent["destination"],
            expected_amount=str(intent["expected_amount"]),
            provider_key=intent["provider_key"],
        ),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("direct_pay_cancel:"))
async def cancel_direct_payment_handler(call: CallbackQuery, state: FSMContext):
    try:
        intent_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await answer_callback_safe(call)
        return

    await cancel_payment_intent(intent_id, call.from_user.id)
    await state.clear()
    from bot.i18n import localize
    await answer_callback_safe(call, "Payment cancelled.")
    await safe_edit_or_send(
        call,
        "❌ Payment cancelled.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=localize("btn.shop"), callback_data="shop")],
                [InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu")],
            ]
        ),
    )


@router.message(DirectPaymentStates.waiting_tx_reference, F.text)
async def handle_tx_reference_submission(message: Message, state: FSMContext):
    data = await state.get_data()
    intent_id = data.get("active_payment_intent_id")
    if not intent_id:
        await state.clear()
        await message.answer("⚠️ No active payment session found. Please start again.")
        return

    tx_ref = (message.text or "").strip()
    outcome, msg, details = await submit_and_verify_payment_intent(
        intent_id=int(intent_id),
        user_id=message.from_user.id,
        tx_reference=tx_ref,
    )

    if outcome == "fulfilled":
        await state.clear()
        buy_details = (details or {}).get("buy_details") or {}
        order_ref = str(buy_details.get("public_order_id") or buy_details.get("unique_id") or intent_id)
        values = buy_details.get("delivered_values") or []
        keys_body = (
            "\n".join(f"{i}) {html.escape(str(v))}" for i, v in enumerate(values, 1))
            if len(values) > 1
            else (html.escape(str(values[0])) if values else "")
        )
        unified_caption = (
            f"✅ <b>Order Delivered · <code>{html.escape(order_ref)}</code></b>\n\n"
            f"🔑 <b>Your Item(s):</b>\n<code>{keys_body}</code>\n\n"
            f"⚠️ <i>Tap to copy &amp; keep safe.</i>"
            if keys_body
            else f"✅ <b>{html.escape(msg)}</b>"
        )
        direct_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🆘 Support", callback_data=f"support_order:{order_ref}"),
                    InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu"),
                ]
            ]
        )
        from bot.misc.services.receipt_card import send_branded_receipt_card
        card_sent = False
        if len(unified_caption) <= 980:
            card_sent = await send_branded_receipt_card(
                message.bot,
                message.from_user.id,
                order_ref=order_ref,
                product_name=str(buy_details.get("item_name") or "Digital Product"),
                quantity=int(buy_details.get("quantity") or 1),
                total_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
                currency=str(buy_details.get("currency") or "USD"),
                payment_label="Direct Pay · Instant",
                caption=unified_caption,
                reply_markup=direct_kb,
            )
        else:
            await send_branded_receipt_card(
                message.bot,
                message.from_user.id,
                order_ref=order_ref,
                product_name=str(buy_details.get("item_name") or "Digital Product"),
                quantity=int(buy_details.get("quantity") or 1),
                total_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
                currency=str(buy_details.get("currency") or "USD"),
                payment_label="Direct Pay · Instant",
            )
        if not card_sent:
            await message.answer(
                unified_caption,
                parse_mode="HTML",
                reply_markup=direct_kb,
            )
        from bot.misc.services.growth_service import process_completed_order_growth
        await process_completed_order_growth(
            message.bot,
            user_id=message.from_user.id,
            order_id=buy_details.get("order_id"),
            paid_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
            item_id=buy_details.get("item_id"),
            product_name=str(buy_details.get("item_name") or "Digital Product"),
            quantity=int(buy_details.get("quantity") or 1),
            currency=str(buy_details.get("currency") or "USD"),
            payment_label="Direct Pay · Instant",
            buyer_first_name=getattr(message.from_user, "first_name", None),
            buyer_username=getattr(message.from_user, "username", None),
        )
    elif outcome == "credited_wallet":
        await state.clear()
        await message.answer(
            f"✅ <b>{html.escape(msg)}</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🛒 Shop", callback_data="shop")],
                    [InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu")],
                ]
            ),
        )
    elif outcome in ("pending", "not_configured"):
        await message.answer(
            f"⏳ {html.escape(msg)}",
            reply_markup=_invoice_cancel_kb(int(intent_id)),
        )
    elif outcome == "expired":
        await state.clear()
        await message.answer(
            f"⌛ {html.escape(msg)}",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu")]]
            ),
        )
    else:
        await message.answer(
            f"❌ {html.escape(msg)}\n\nPlease double-check and paste the correct TxID / Order ID, or tap Cancel.",
            reply_markup=_invoice_cancel_kb(int(intent_id)),
        )
