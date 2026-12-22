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


def _fmt_limit(val: Decimal | float | str | None) -> str:
    try:
        return f"{Decimal(str(val or 0)).quantize(Decimal('0.01')):,.2f}"
    except Exception:
        return str(val or "0.00")


def _destination_heading(provider_key: str, is_ar: bool) -> str:
    if provider_key == "binance_pay":
        return "📍 <b>معرّف Binance UID:</b>" if is_ar else "📍 <b>Binance UID:</b>"
    if provider_key == "bybit_uid":
        return "📍 <b>معرّف Bybit UID:</b>" if is_ar else "📍 <b>Bybit UID:</b>"
    net_map = {
        "usdt_bep20": "BEP20",
        "usdt_polygon": "Polygon",
        "usdt_ton": "TON",
        "usdt_trc20": "TRC20",
    }
    net = net_map.get(provider_key)
    if net:
        return f"📍 <b>العنوان ({net} فقط):</b>" if is_ar else f"📍 <b>Address ({net} ONLY):</b>"
    return "📍 <b>العنوان / المعرّف:</b>" if is_ar else "📍 <b>To Address / UID:</b>"


def _network_quote_lines(provider_key: str, is_ar: bool) -> list[str]:
    if provider_key == "usdt_bep20":
        return [
            "⚠️ <b>شبكة BEP20 (BSC) فقط</b> — التحويل على شبكة أخرى يضيع الرصيد."
            if is_ar
            else "⚠️ <b>BEP20 (BSC) network only</b> — wrong network loses funds."
        ]
    if provider_key == "usdt_polygon":
        return [
            "⚠️ <b>شبكة Polygon (PoS) فقط</b> — التحويل على شبكة أخرى يضيع الرصيد."
            if is_ar
            else "⚠️ <b>Polygon (PoS) network only</b> — wrong network loses funds."
        ]
    if provider_key == "usdt_ton":
        return [
            "⚠️ <b>شبكة TON (USDT) فقط</b> — تدعم Telegram Wallet و Tonkeeper و Trust و Binance."
            if is_ar
            else "⚠️ <b>TON (USDT) network only</b> — works with Telegram Wallet, Tonkeeper, Trust &amp; Binance."
        ]
    if provider_key == "usdt_trc20":
        return [
            "⚠️ <b>شبكة TRON (TRC20) فقط</b> — التحويل على شبكة أخرى يضيع الرصيد."
            if is_ar
            else "⚠️ <b>TRON (TRC20) network only</b> — wrong network loses funds."
        ]
    if provider_key == "binance_pay":
        return [
            "ℹ️ حوّل عبر <b>Binance Pay</b> للـ UID أعلاه، ثم انسخ <b>Order ID</b> (18 رقم من سجل Pay)."
            if is_ar
            else "ℹ️ Send via <b>Binance Pay</b> to the UID above, then paste your <b>18-digit Order ID</b> (under Pay History)."
        ]
    if provider_key == "bybit_uid":
        return [
            "ℹ️ حوّل عبر <b>Bybit Internal Transfer</b> للـ UID أعلاه، ثم الصق <b>Transaction ID</b>."
            if is_ar
            else "ℹ️ Send via <b>Bybit Internal Transfer</b> to the UID above, then paste your <b>Transaction ID</b>."
        ]
    return []


def _render_cryptobot_invoice_text(intent: dict) -> str:
    from bot.i18n.main import current_locale

    is_ar = current_locale.get() == "ar"
    cur = html.escape(str(intent.get("currency") or "USD"))
    min_s = _fmt_limit(intent.get("min_amount", "0.10"))
    max_s = _fmt_limit(intent.get("max_amount", "5000.00"))
    wallet_applied = Decimal(str(intent.get("wallet_applied") or 0)).quantize(Decimal("0.01"))
    order_total = Decimal(str(intent.get("order_total") or intent["expected_amount"])).quantize(Decimal("0.01"))

    lines = [f"<b>{html.escape(intent['display_name'])}</b>", ""]
    if is_ar:
        lines.append(f"💎 <b>الحد الأدنى:</b> <code>{min_s} {cur}</code>")
        lines.append(f"💎 <b>الحد الأقصى:</b> <code>{max_s} {cur}</code>")
    else:
        lines.append(f"💎 <b>Min Deposit:</b> <code>{min_s} {cur}</code>")
        lines.append(f"💎 <b>Max Deposit:</b> <code>{max_s} {cur}</code>")
    lines.append("")

    pub = html.escape(intent["public_id"])
    if intent["purpose"] == "direct_order":
        lines.append(f"📦 <b>{html.escape(str(intent['item_name']))} × {intent['quantity']}</b> · <code>{pub}</code>")
        if wallet_applied > Decimal("0.00"):
            if is_ar:
                lines.append(f"💵 <b>الإجمالي:</b> <code>${order_total}</code>  (💳 المحفظة: <code>-${wallet_applied}</code>)")
                lines.append(f"💰 <b>المتبقي للدفع:</b> <code>${intent['expected_amount']} USD</code>")
            else:
                lines.append(f"💵 <b>Total:</b> <code>${order_total}</code>  (💳 Wallet: <code>-${wallet_applied}</code>)")
                lines.append(f"💰 <b>Amount to Pay:</b> <code>${intent['expected_amount']} USD</code>")
        else:
            lbl = "المطلوب دفعه" if is_ar else "Amount to Pay"
            lines.append(f"💵 <b>{lbl}:</b> <code>${intent['expected_amount']} USD</code>")
    else:
        hdr = "شحن المحفظة" if is_ar else "Wallet Top-Up"
        lbl = "المبلغ" if is_ar else "Send Amount"
        lines.append(f"💳 <b>{hdr}</b> · <code>{pub}</code>")
        lines.append(f"💵 <b>{lbl}:</b> <code>${intent['expected_amount']} USD</code>")

    quote_lines: list[str] = []
    if is_ar:
        quote_lines.append("✨ <b>دفع فوري بضغطة زر</b> — ادفع بـ USDT أو TON أو BTC أو ETH داخل @CryptoBot بدون نسخ TxID.")
        if intent["purpose"] == "direct_order":
            quote_lines.append("🛡️ <b>نفد المخزون؟</b> يضاف المبلغ كاملاً لمحفظتك تلقائياً.")
    else:
        quote_lines.append("✨ <b>Instant 1-Tap Pay</b> — pay with USDT, TON, BTC, ETH or TRX inside @CryptoBot (no TxID needed).")
        if intent["purpose"] == "direct_order":
            quote_lines.append("🛡️ <b>Sold out?</b> Full amount auto-credits to your wallet.")
    if intent.get("instructions"):
        quote_lines.append(html.escape(intent["instructions"]))

    lines.append("")
    lines.append(f"<blockquote>{chr(10).join(quote_lines)}</blockquote>")
    lines.append("")
    if is_ar:
        lines.append(
            f"1️⃣ اضغط <b>Pay via CryptoBot</b> وأتمم الدفع\n"
            f"2️⃣ ارجع هنا واضغط <b>✅ I Paid — Verify Instantly</b>\n"
            f"⏳ صالحة لمدة <b>{intent['expiry_minutes']} دقيقة</b>."
        )
    else:
        lines.append(
            f"1️⃣ Tap <b>Pay via CryptoBot</b> &amp; complete payment\n"
            f"2️⃣ Return here &amp; tap <b>✅ I Paid — Verify Instantly</b>\n"
            f"⏳ Valid <b>{intent['expiry_minutes']} min</b>."
        )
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
    from bot.i18n.main import current_locale

    is_ar = current_locale.get() == "ar"
    pkey = str(intent.get("provider_key") or "")
    cur = html.escape(str(intent.get("currency") or "USDT"))
    min_s = _fmt_limit(intent.get("min_amount", "0.10"))
    max_s = _fmt_limit(intent.get("max_amount", "10000.00"))
    wallet_applied = Decimal(str(intent.get("wallet_applied") or 0)).quantize(Decimal("0.01"))
    order_total = Decimal(str(intent.get("order_total") or intent["expected_amount"])).quantize(Decimal("0.01"))
    pub = html.escape(intent["public_id"])

    lines = [f"<b>{html.escape(intent['display_name'])}</b>", ""]
    if is_ar:
        lines.append(f"💎 <b>الحد الأدنى:</b> <code>{min_s} {cur}</code>")
        lines.append(f"💎 <b>الحد الأقصى:</b> <code>{max_s} {cur}</code>")
    else:
        lines.append(f"💎 <b>Min Deposit:</b> <code>{min_s} {cur}</code>")
        lines.append(f"💎 <b>Max Deposit:</b> <code>{max_s} {cur}</code>")
    lines.append("")

    if intent["purpose"] == "direct_order":
        lines.append(f"📦 <b>{html.escape(str(intent['item_name']))} × {intent['quantity']}</b> · <code>{pub}</code>")
        if wallet_applied > Decimal("0.00"):
            if is_ar:
                lines.append(f"💵 <b>الإجمالي:</b> <code>{order_total} {cur}</code>  (💳 المحفظة: <code>-{wallet_applied}</code>)")
                lines.append(f"💰 <b>المتبقي للدفع:</b> <code>{intent['expected_amount']} {cur}</code>")
            else:
                lines.append(f"💵 <b>Total:</b> <code>{order_total} {cur}</code>  (💳 Wallet: <code>-{wallet_applied}</code>)")
                lines.append(f"💰 <b>Amount to Pay:</b> <code>{intent['expected_amount']} {cur}</code>")
        else:
            lbl = "المطلوب دفعه" if is_ar else "Amount to Pay"
            lines.append(f"💵 <b>{lbl}:</b> <code>{intent['expected_amount']} {cur}</code>")
    else:
        hdr = "شحن المحفظة" if is_ar else "Wallet Top-Up"
        lbl = "المبلغ" if is_ar else "Send Amount"
        lines.append(f"💳 <b>{hdr}</b> · <code>{pub}</code>")
        lines.append(f"💵 <b>{lbl}:</b> <code>{intent['expected_amount']} {cur}</code>")

    lines.append("")
    lines.append(f"{_destination_heading(pkey, is_ar)}\n<code>{html.escape(intent['destination'])}</code>")

    quote_lines = _network_quote_lines(pkey, is_ar)
    if intent["purpose"] == "direct_order":
        is_onchain = pkey in ("usdt_bep20", "usdt_polygon", "usdt_ton", "usdt_trc20")
        bep_min_s = "3" if pkey in ("usdt_polygon", "usdt_ton") else html.escape(str(intent.get("binance_bep20_min") or "5"))
        if is_ar:
            if is_onchain:
                quote_lines.append(f"💰 <b>حوّلت أكثر من سعر المنتج (مثل ${bep_min_s} حد Binance)؟</b> الباقي يُحفظ تلقائياً في رصيد محفظتك.")
            else:
                quote_lines.append("💰 <b>حوّلت أكثر من سعر المنتج؟</b> الباقي يُحفظ تلقائياً في رصيد محفظتك.")
            quote_lines.append("🛡️ <b>نفد المخزون؟</b> يضاف المبلغ كاملاً لمحفظتك تلقائياً.")
        else:
            if is_onchain:
                quote_lines.append(f"💰 <b>Sent more than the order price (e.g. ${bep_min_s} Binance min)?</b> Extra change auto-saves to your wallet.")
            else:
                quote_lines.append("💰 <b>Sent more than the order price?</b> Extra change auto-saves to your wallet.")
            quote_lines.append("🛡️ <b>Sold out?</b> Full amount auto-credits to your wallet.")
    if intent.get("instructions"):
        quote_lines.append(html.escape(intent["instructions"]))

    if quote_lines:
        lines.append("")
        lines.append(f"<blockquote>{chr(10).join(quote_lines)}</blockquote>")

    if pkey == "binance_pay":
        ref_word = "Order ID"
        prompt = "👇 <b>الصق رقم الطلب (Order ID) هنا للتحقق الفوري:</b>" if is_ar else "👇 <b>Paste your Binance Pay Order ID below to verify:</b>"
    elif pkey == "bybit_uid":
        ref_word = "Transaction ID"
        prompt = "👇 <b>الصق رقم العملية (Transaction ID) هنا للتحقق الفوري:</b>" if is_ar else "👇 <b>Paste your Bybit Transaction ID below to verify:</b>"
    else:
        ref_word = "TxID"
        prompt = "👇 <b>الصق رمز التحويل (TxID) هنا للتحقق الفوري:</b>" if is_ar else "👇 <b>Paste your TxID below to verify instantly:</b>"

    lines.append("")
    if is_ar:
        lines.append(f"⏳ صالحة <b>{intent['expiry_minutes']} دقيقة</b> · {ref_word} يُستخدم مرة واحدة")
    else:
        lines.append(f"⏳ Valid <b>{intent['expiry_minutes']} min</b> · Single-use {ref_word}")
    lines.append(prompt)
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

    wallet_applied = Decimal(str(intent.get("wallet_applied") or 0)).quantize(Decimal("0.01"))
    if intent["purpose"] == "direct_order":
        title = f"{intent['item_name']} × {intent['quantity']}"[:32]
        w_note = f" (Wallet -${wallet_applied} applied)" if wallet_applied > Decimal("0.00") else ""
        description = (
            f"Pay remaining ${intent['expected_amount']} ({stars_count} ⭐){w_note} for "
            f"{intent['item_name']} × {intent['quantity']}. Invoice: {intent['public_id']}"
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
    quantity = min(max(1, int(data.get("item_quantity") or data.get("intake_quantity") or 1)), 1000)
    applied_promo = data.get("applied_promo") or data.get("intake_applied_promo")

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

    # Deduct customer's existing wallet balance so they only pay the remaining difference!
    from bot.database.main import Database
    from bot.database.models.main import PaymentProviderSettings, User
    from sqlalchemy import select as sa_select

    wallet_balance = Decimal("0.00")
    prov_min_amt = Decimal("0.10")
    async with Database().session() as s_bal:
        u_row = await s_bal.get(User, call.from_user.id)
        if u_row and u_row.balance is not None:
            wallet_balance = max(Decimal("0.00"), Decimal(str(u_row.balance)).quantize(Decimal("0.01")))
        p_row = (
            await s_bal.execute(
                sa_select(PaymentProviderSettings).where(PaymentProviderSettings.provider_key == provider_key)
            )
        ).scalar_one_or_none()
        if p_row and p_row.min_amount is not None:
            prov_min_amt = Decimal(str(p_row.min_amount)).quantize(Decimal("0.01"))

    if wallet_balance >= total:
        from bot.i18n.main import current_locale
        already_msg = (
            "✅ رصيد محفظتك يغطي الطلب بالكامل! اضغط تأكيد الشراء لإتمام الطلب فوراً."
            if current_locale.get() == "ar"
            else "✅ Your wallet balance already covers this order! Tap Confirm / Buy Now to pay instantly."
        )
        await answer_callback_safe(call, already_msg, show_alert=True)
        return

    wallet_applied = Decimal("0.00")
    amount_to_pay = total
    if wallet_balance > Decimal("0.00"):
        wallet_applied = wallet_balance
        diff = (total - wallet_applied).quantize(Decimal("0.01"))
        # If remaining difference is tiny (< provider min, e.g. $0.05 < $0.10), use provider min (extra cents auto-save to wallet)
        amount_to_pay = max(diff, prov_min_amt)

    ok, err, intent = await create_payment_intent(
        user_id=call.from_user.id,
        provider_key=provider_key,
        purpose="direct_order",
        expected_amount=amount_to_pay,
        currency="USDT",
        item_id=item_id,
        item_name_snapshot=item["name"],
        quantity=quantity,
        promo_code=applied_promo,
    )
    if not ok or not intent:
        await answer_callback_safe(call, err or "Unable to start payment.", show_alert=True)
        return
    from bot.misc.services.growth_service import format_binance_bep20_min, get_growth_settings
    _g_set = await get_growth_settings()
    _, _bep_min_str = format_binance_bep20_min(_g_set)
    intent["order_total"] = total
    intent["wallet_applied"] = wallet_applied
    intent["binance_bep20_min"] = _bep_min_str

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
        if buy_details.get("order_status") != "processing":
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
    from bot.misc.brand_icons import format_brand_icon_html, match_brand_icon
    from bot.misc.utils import _send_with_emoji_fallback

    prod_label_dp = str(buy_details.get("item_name") or "Digital Product")
    dp_eid = match_brand_icon(prod_label_dp) or ""
    dp_icon = format_brand_icon_html(dp_eid, "📦")
    unified_caption = (
        f"✅ <b>Order Delivered</b>\n\n"
        f"<blockquote>{dp_icon} <b>{html.escape(prod_label_dp)}</b>\n"
        f"🧾 Order ID: <code>{html.escape(order_ref)}</code>\n\n"
        f"🔑 <b>Your Item(s):</b>\n<code>{keys_body}</code></blockquote>\n\n"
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
            product_name=prod_label_dp,
            quantity=int(buy_details.get("quantity") or 1),
            total_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
            currency=str(buy_details.get("currency") or "USD"),
            payment_label=payment_label,
            caption=unified_caption,
            reply_markup=direct_kb,
            item_id=buy_details.get("item_id"),
        )
    else:
        await send_branded_receipt_card(
            bot,
            user_id,
            order_ref=order_ref,
            product_name=prod_label_dp,
            quantity=int(buy_details.get("quantity") or 1),
            total_amount=buy_details.get("total") or buy_details.get("price") or "0.00",
            currency=str(buy_details.get("currency") or "USD"),
            payment_label=payment_label,
            item_id=buy_details.get("item_id"),
        )
    if not card_sent:
        await _send_with_emoji_fallback(
            bot,
            user_id,
            unified_caption,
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
