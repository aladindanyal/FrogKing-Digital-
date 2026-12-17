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
        return "⚠️ <b>Network: BNB Smart Chain (BEP20) ONLY</b>\n❌ Sending via TRC20, Polygon, or ERC20 will lose funds."
    if provider_key == "usdt_polygon":
        return "⚠️ <b>Network: Polygon (PoS) ONLY</b>\n❌ Sending via BEP20, TRC20, or ERC20 will lose funds."
    if provider_key == "usdt_ton":
        return "⚠️ <b>Network: TON (USDT Jetton) ONLY</b>\n💡 Works with Telegram Wallet, Tonkeeper, Trust Wallet &amp; Binance (TON).\n❌ Sending via BEP20 or TRC20 will lose funds."
    if provider_key == "usdt_trc20":
        return "⚠️ <b>Network: TRON (TRC20) ONLY</b>\n❌ Sending via BEP20 or ERC20 will lose funds."
    if provider_key == "binance_pay":
        return "ℹ️ Send via <b>Binance Pay (Internal Transfer)</b> to the UID above, then paste your <b>Order ID</b>."
    if provider_key == "bybit_uid":
        return "ℹ️ Send via <b>Bybit Internal Transfer</b> to the UID above, then paste your <b>Transaction ID</b>."
    return ""


def _render_cryptobot_invoice_text(intent: dict) -> str:
    lines = [f"<b>{html.escape(intent['display_name'])}</b>", ""]
    if intent["purpose"] == "direct_order":
        lines.append(f"📦 <b>Product:</b> {html.escape(str(intent['item_name']))} × {intent['quantity']}")
    else:
        lines.append("💳 <b>Wallet Top-Up</b>")
    lines.append(f"🧾 <b>Invoice:</b> <code>{html.escape(intent['public_id'])}</code>")
    lines.append(f"💵 <b>Amount:</b> <code>${intent['expected_amount']} USD</code>")
    lines.append("")
    lines.append("✨ <b>Instant 1-Tap Payment</b> — pay with USDT, TON, BTC, LTC, USDC, ETH, BNB or TRX inside @CryptoBot (no TxID copy-paste needed!).")
    if intent.get("instructions"):
        lines.append("")
        lines.append(html.escape(intent["instructions"]))
    lines.append("")
    lines.append(
        f"1️⃣ Tap <b>Pay via CryptoBot</b> below\n"
        f"2️⃣ Complete payment in @CryptoBot\n"
        f"3️⃣ Return here and tap <b>✅ I Paid — Verify Instantly</b>\n\n"
        f"⏳ Valid for <b>{intent['expiry_minutes']} minutes</b>."
    )
    if intent["purpose"] == "direct_order":
        lines.append("💡 If stock sells out during payment, funds are automatically added to your wallet.")
    return "\n".join(lines)


def _cryptobot_invoice_kb(intent_id: int, pay_url: str, expected_amount: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if pay_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"💳 Pay ${expected_amount} via CryptoBot",
                    url=pay_url,
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="✅ I Paid — Verify Instantly",
                callback_data=f"direct_pay_check:{intent_id}",
                style=ButtonStyle.PRIMARY,
            )
        ]
    )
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


def _render_invoice_text(intent: dict) -> str:
    lines = [f"<b>{html.escape(intent['display_name'])}</b>", ""]
    if intent["purpose"] == "direct_order":
        lines.append(f"📦 <b>Product:</b> {html.escape(str(intent['item_name']))} × {intent['quantity']}")
    else:
        lines.append("💳 <b>Wallet Top-Up</b>")
    lines.append(f"🧾 <b>Invoice:</b> <code>{html.escape(intent['public_id'])}</code>")
    if intent["purpose"] == "direct_order":
        lines.append(f"💵 <b>Amount due:</b> <code>{intent['expected_amount']} {html.escape(intent['currency'])}</code>")
    else:
        lines.append(f"💵 <b>Send amount:</b> <code>{intent['expected_amount']} {html.escape(intent['currency'])}</code>")
    lines.append("")
    lines.append(f"📍 <b>To Address / UID:</b>\n<code>{html.escape(intent['destination'])}</code>")
    lines.append("")
    warn = _network_warning_block(intent["provider_key"])
    if warn:
        lines.append(warn)
        lines.append("")
    if intent["purpose"] == "direct_order":
        lines.append(
            "💰 <b>Sending more (e.g. $3 min from Binance)?</b>\n"
            "No worries! Your order delivers instantly and <b>any extra change is automatically saved to your Wallet Balance</b>."
        )
        lines.append("")
    if intent.get("instructions"):
        lines.append(html.escape(intent["instructions"]))
        lines.append("")
    lines.append(
        f"⏳ Valid for <b>{intent['expiry_minutes']} minutes</b>. Each TxID / Order ID can only be used once."
    )
    if intent["purpose"] == "direct_order":
        lines.append("🛡️ If stock sells out during payment, your full amount is safely added to your wallet.")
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


async def _send_stars_payment_intent_invoice(target: CallbackQuery | Message, intent: dict) -> None:
    """Send a helpful @PremiumBot savings tip + native Telegram Stars (XTR) invoice tied to a PaymentIntent."""
    from bot.i18n.main import current_locale

    stars_count = calculate_stars_amount(intent["expected_amount"], intent["destination"])
    is_ar = current_locale.get() == "ar"
    custom_note = (intent.get("instructions") or "").strip()

    if is_ar:
        tip_lines = [
            f"⭐ <b>الدفع عبر نجوم تيليغرام ({stars_count} ⭐)</b>",
            "",
            "💡 <b>وفّر حتى 25% عند شراء النجوم بالفيزا!</b>",
            "• شراء النجوم من تطبيق الآيفون أو أندرويد يضيف عمولة Apple/Google.",
            "• لشراء نجوم أرخص بالفيزا (<b>Visa / Mastercard</b>): افتح <b>@PremiumBot</b> من <b>الكمبيوتر أو متصفح الويب (web.telegram.org)</b> ثم ارجع واضغط <b>دفع</b>! <i>(تطبيق الآيفون يمنع @PremiumBot بسبب قيود أبل)</i>",
            "• الدفع بالكريبتو (<b>USDT / CryptoBot</b>) أوفر دائماً بدون رسوم المتاجر.",
        ]
        if custom_note:
            tip_lines.extend(["", html.escape(custom_note)])
        btn_label = "⭐ شراء نجوم أرخص (@PremiumBot)"
    else:
        tip_lines = [
            f"⭐ <b>Pay with Telegram Stars ({stars_count} ⭐)</b>",
            "",
            "💡 <b>Save ~25% when buying Stars with Visa/Mastercard!</b>",
            "• Buying Stars inside iPhone/Android adds Apple/Google fees.",
            "• Open <b>@PremiumBot</b> on <b>Telegram Desktop or Web (web.telegram.org)</b> to buy Stars at the official lower card rate, then return &amp; tap <b>Pay</b>! <i>(Apple blocks @PremiumBot inside the iOS app)</i>",
            "• Crypto (<b>USDT / CryptoBot</b>) is always cheaper — Telegram Stars include Apple/Google fees.",
        ]
        if custom_note:
            tip_lines.extend(["", html.escape(custom_note)])
        btn_label = "⭐ Buy Cheaper Stars (@PremiumBot)"

    tip_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=btn_label,
                    url="https://t.me/PremiumBot",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        ]
    )
    await target.bot.send_message(
        chat_id=target.from_user.id,
        text="\n".join(tip_lines),
        reply_markup=tip_kb,
        parse_mode="HTML",
    )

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
    await target.bot.send_invoice(
        chat_id=target.from_user.id,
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
    if not item or not item.get("is_enabled", True):
        await answer_callback_safe(call, "Product not found.", show_alert=True)
        return

    # Block SMM products from generic direct-order payment (SMM requires target link + service quantity flow)
    from bot.misc.services.smm_service import get_smm_mapping_for_item
    smm_mapping = await get_smm_mapping_for_item(item_id)
    if smm_mapping:
        await answer_callback_safe(call, "Please top up your wallet to order SMM services.", show_alert=True)
        return

    data = await state.get_data()
    quantity = min(max(1, int(data.get("item_quantity", 1) or 1)), 1000)
    applied_promo = data.get("applied_promo")

    from bot.misc.pricing import calculate_order_pricing, resolve_tiered_unit_price
    from bot.misc.services.sale_service import get_item_sale_pricing
    tiered_unit_price, _ = resolve_tiered_unit_price(item["price"], item.get("price_tiers"), quantity)
    sale_info = await get_item_sale_pricing(item_id, item.get("category_id"), tiered_unit_price)
    unit_price = sale_info["effective_price"]
    promo_type = None
    promo_val = None
    if applied_promo:
        if sale_info["has_sale"] and not sale_info["allow_promo_stacking"]:
            applied_promo = None
        else:
            valid, _, promo_data = await validate_promo_for_item(applied_promo, item["name"], call.from_user.id)
            if valid:
                promo_type = promo_data.get("discount_type")
                promo_val = promo_data.get("discount_value", 0)
            else:
                applied_promo = None

    subtotal, discount, total = calculate_order_pricing(unit_price, quantity, promo_type, promo_val)
    if total <= Decimal("0.00"):
        await answer_callback_safe(call, "Order total is 0. Please complete using the Confirm button.", show_alert=True)
        return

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

    if provider_key == "cryptobot":
        await state.clear()
        await safe_edit_or_send(
            call,
            _render_cryptobot_invoice_text(intent),
            reply_markup=_cryptobot_invoice_kb(
                intent["id"],
                intent.get("cryptobot_pay_url", ""),
                str(intent["expected_amount"]),
            ),
            parse_mode="HTML",
        )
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

    if provider_key == "cryptobot":
        await state.clear()
        await safe_edit_or_send(
            call,
            _render_cryptobot_invoice_text(intent),
            reply_markup=_cryptobot_invoice_kb(
                intent["id"],
                intent.get("cryptobot_pay_url", ""),
                str(intent["expected_amount"]),
            ),
            parse_mode="HTML",
        )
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


async def _deliver_fulfilled_direct_payment(
    bot,
    user_id: int,
    intent_id: int,
    msg: str,
    details: dict | None,
    *,
    buyer_first_name: str | None = None,
    buyer_username: str | None = None,
    payment_label: str = "Direct Pay · Instant",
) -> None:
    """Unified 1-message delivery (Branded Receipt Card PNG + Keys + Growth Engine) for confirmed direct orders."""
    buy_details = (details or {}).get("buy_details") or {}
    order_ref = str(buy_details.get("public_order_id") or buy_details.get("unique_id") or intent_id)
    values = buy_details.get("delivered_values") or []

    # Manual-fulfillment order paid directly: send rich Manual Order receipt + ETA + Support
    if not values and buy_details.get("order_id") and buy_details.get("fulfillment_mode") == "manual":
        from bot.database.main import Database
        from bot.handlers.user.orders import render_order_receipt
        async with Database().session() as receipt_session:
            receipt_msg, receipt_kb = await render_order_receipt(receipt_session, buy_details["order_id"])
        await bot.send_message(chat_id=user_id, text=receipt_msg, reply_markup=receipt_kb, parse_mode="HTML")
        from bot.misc.services.growth_service import process_completed_order_growth
        await process_completed_order_growth(
            bot,
            user_id=user_id,
            order_id=buy_details.get("order_id"),
            paid_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
            item_id=buy_details.get("item_id"),
            product_name=str(buy_details.get("item_name") or "Digital Product"),
            quantity=int(buy_details.get("quantity") or 1),
            currency=str(buy_details.get("currency") or "USD"),
            payment_label=payment_label,
            buyer_first_name=buyer_first_name,
            buyer_username=buyer_username,
        )
        return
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
            bot,
            user_id,
            order_ref=order_ref,
            product_name=str(buy_details.get("item_name") or "Digital Product"),
            quantity=int(buy_details.get("quantity") or 1),
            total_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
            currency=str(buy_details.get("currency") or "USD"),
            payment_label=payment_label,
            caption=unified_caption,
            reply_markup=direct_kb,
        )
    else:
        await send_branded_receipt_card(
            bot,
            user_id,
            order_ref=order_ref,
            product_name=str(buy_details.get("item_name") or "Digital Product"),
            quantity=int(buy_details.get("quantity") or 1),
            total_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
            currency=str(buy_details.get("currency") or "USD"),
            payment_label=payment_label,
        )
    if not card_sent:
        await bot.send_message(
            chat_id=user_id,
            text=unified_caption,
            parse_mode="HTML",
            reply_markup=direct_kb,
        )
    from bot.misc.services.growth_service import process_completed_order_growth
    await process_completed_order_growth(
        bot,
        user_id=user_id,
        order_id=buy_details.get("order_id"),
        paid_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
        item_id=buy_details.get("item_id"),
        product_name=str(buy_details.get("item_name") or "Digital Product"),
        quantity=int(buy_details.get("quantity") or 1),
        currency=str(buy_details.get("currency") or "USD"),
        payment_label=payment_label,
        buyer_first_name=buyer_first_name,
        buyer_username=buyer_username,
    )


@router.callback_query(F.data.startswith("direct_pay_check:"))
async def check_cryptobot_payment_handler(call: CallbackQuery, state: FSMContext):
    """1-tap instant verification button for @CryptoBot invoices."""
    try:
        intent_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await answer_callback_safe(call, "Invalid payment session.", show_alert=True)
        return

    from bot.database.main import Database
    from bot.database.models.main import PaymentIntent
    from sqlalchemy import select

    async with Database().session() as session:
        intent = (
            await session.execute(
                select(PaymentIntent).where(
                    PaymentIntent.id == intent_id,
                    PaymentIntent.user_id == call.from_user.id,
                )
            )
        ).scalar_one_or_none()

    if not intent:
        await answer_callback_safe(call, "Payment session not found.", show_alert=True)
        return

    bound_dest = (intent.destination or "").strip()
    inv_id = bound_dest[3:].split("|", 1)[0].strip() if bound_dest.startswith("cb:") else ""
    if not inv_id:
        await answer_callback_safe(call, "Missing CryptoBot invoice reference.", show_alert=True)
        return

    outcome, msg, details = await submit_and_verify_payment_intent(
        intent_id=intent_id,
        user_id=call.from_user.id,
        tx_reference=f"cb:{inv_id}",
    )

    if outcome == "fulfilled":
        await answer_callback_safe(call, "✅ Payment verified!")
        await state.clear()
        try:
            await call.message.edit_text(
                f"✅ <b>CryptoBot payment confirmed!</b>\nDelivering your order now...",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await _deliver_fulfilled_direct_payment(
            call.bot,
            call.from_user.id,
            intent_id,
            msg,
            details,
            buyer_first_name=getattr(call.from_user, "first_name", None),
            buyer_username=getattr(call.from_user, "username", None),
            payment_label="CryptoBot · Instant",
        )
    elif outcome == "credited_wallet":
        await answer_callback_safe(call, "✅ Balance credited!")
        await state.clear()
        await safe_edit_or_send(
            call,
            f"✅ <b>{html.escape(msg)}</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🛒 Shop", callback_data="shop")],
                    [InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu")],
                ]
            ),
        )
    elif outcome == "pending":
        await answer_callback_safe(call, f"⏳ {msg}", show_alert=True)
    elif outcome == "expired":
        await answer_callback_safe(call, "⌛ Invoice expired.", show_alert=True)
        await state.clear()
        await safe_edit_or_send(
            call,
            f"⌛ {html.escape(msg)}",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu")]]
            ),
        )
    else:
        await answer_callback_safe(call, f"❌ {msg[:180]}", show_alert=True)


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
        await _deliver_fulfilled_direct_payment(
            message.bot,
            message.from_user.id,
            int(intent_id),
            msg,
            details,
            buyer_first_name=getattr(message.from_user, "first_name", None),
            buyer_username=getattr(message.from_user, "username", None),
            payment_label="Direct Pay · Instant",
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
