import asyncio
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message, PreCheckoutQuery, SuccessfulPayment
from bot.misc.utils import answer_callback_safe
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from bot.database.methods import buy_item_transaction, process_payment_with_referral, create_pending_payment
from bot.misc.utils import safe_edit_or_send
from bot.keyboards import back, payment_menu, close, get_payment_choice
from bot.logger_mesh import logger
from bot.database.methods.audit import log_audit
from bot.misc import EnvKeys, ItemPurchaseRequest, validate_telegram_id, validate_money_amount, PaymentRequest, \
    sanitize_html
from bot.handlers.other import _any_payment_method_enabled, is_safe_item_name
from bot.misc.metrics import get_metrics
from bot.misc.services import CryptoPayAPI, CryptoPayAPIError, send_stars_invoice, send_fiat_invoice
from bot.misc.services.payment import _minor_units_for
from bot.filters import ValidAmountFilter
from bot.i18n import localize
from bot.states import BalanceStates

router = Router()

_INFLIGHT_PURCHASE_USERS: set[int] = set()


@router.callback_query((F.data == "replenish_balance") | F.data.startswith("replenish_balance:"))
async def replenish_balance_callback_handler(call: CallbackQuery, state: FSMContext):
    """Step 1 of Top-Up: Show all enabled payment methods FIRST, preserving return target when coming from Checkout."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from aiogram.enums import ButtonStyle
    from bot.i18n.main import current_locale
    from bot.misc.services.payment_core import get_enabled_providers

    direct_providers = await get_enabled_providers()
    legacy_ok = _any_payment_method_enabled()
    if not legacy_ok and not direct_providers:
        await answer_callback_safe(call, localize("payments.not_configured"), show_alert=True)
        return

    await answer_callback_safe(call)

    # Determine where Back should return (exact Product Checkout / Manual Intake Review / Wallet)
    prev_data = await state.get_data()
    raw_cb = call.data or "replenish_balance"
    if raw_cb.startswith("replenish_balance:checkout:"):
        item_id_part = raw_cb.split(":", 2)[2]
        return_cb = f"checkout:{item_id_part}"
    elif raw_cb.startswith("replenish_balance:intake:"):
        return_cb = "intake_start"
    elif raw_cb == "replenish_balance:back":
        return_cb = prev_data.get("topup_return_cb") or "wallet"
    else:
        return_cb = "wallet"

    # Preserve checkout/intake context while clearing only active input state
    await state.set_state(None)
    await state.update_data(topup_return_cb=return_cb)

    is_ar = current_locale.get() == "ar"
    rows: list[list[InlineKeyboardButton]] = []
    grid_provs: list[dict] = []
    for p in direct_providers:
        if p["provider_key"] in ("binance_pay", "usdt_bep20"):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=p["display_name"],
                        callback_data=f"topup_method:{p['provider_key']}",
                        style=ButtonStyle.SUCCESS,
                    )
                ]
            )
        else:
            grid_provs.append(p)

    row_buf: list[InlineKeyboardButton] = []
    for p in grid_provs:
        row_buf.append(
            InlineKeyboardButton(
                text=p["display_name"],
                callback_data=f"topup_method:{p['provider_key']}",
                style=ButtonStyle.PRIMARY,
            )
        )
        if len(row_buf) == 2:
            rows.append(row_buf)
            row_buf = []
    if row_buf:
        rows.append(row_buf)

    # Legacy CryptoPay / Telegram Pay fallback if configured and not already covered by Payment Center
    enabled_keys = {p["provider_key"] for p in direct_providers}
    if EnvKeys.CRYPTO_PAY_TOKEN and "cryptobot" not in enabled_keys:
        rows.append([InlineKeyboardButton(text="💎 CryptoBot (CryptoPay)", callback_data="topup_method:legacy_cryptopay")])
    if EnvKeys.TELEGRAM_PROVIDER_TOKEN:
        rows.append([InlineKeyboardButton(text="💳 Card (Telegram Pay)", callback_data="topup_method:legacy_fiat")])

    rows.append([
        InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data=return_cb),
        InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
    ])

    from bot.misc.services.growth_service import get_growth_settings, format_topup_bonus_banner
    g_cfg = await get_growth_settings()
    promo_banner = format_topup_bonus_banner(
        g_cfg,
        locale="ar" if is_ar else "en",
        currency=EnvKeys.PAY_CURRENCY or "USD",
    )
    banner_block = f"\n\n{promo_banner}" if promo_banner else ""

    header = (
        f"💳 <b>شحن رصيد المحفظة</b>{banner_block}\n\nاختر طريقة الدفع المناسبة لك أولاً:"
        if is_ar
        else f"💳 <b>Add Funds to Wallet</b>{banner_block}\n\nChoose your preferred payment method first:"
    )
    await safe_edit_or_send(call, header, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


async def _prompt_topup_amount_for_provider(call: CallbackQuery, state: FSMContext, provider_key: str) -> None:
    """Step 2 of Top-Up: Show provider limits + quick preset buttons + allow typing any custom amount."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from aiogram.enums import ButtonStyle
    from bot.i18n.main import current_locale
    from bot.misc.services.payment_core import get_enabled_providers

    is_ar = current_locale.get() == "ar"
    cur = EnvKeys.PAY_CURRENCY or "USD"

    if provider_key.startswith("legacy_"):
        display_name = "💎 CryptoBot (CryptoPay)" if provider_key == "legacy_cryptopay" else "💳 Card (Telegram Pay)"
        min_amt = Decimal(str(EnvKeys.MIN_AMOUNT or "1"))
        max_amt = Decimal(str(EnvKeys.MAX_AMOUNT or "10000"))
    else:
        providers = await get_enabled_providers()
        match = next((p for p in providers if p["provider_key"] == provider_key), None)
        if not match:
            await answer_callback_safe(call, "This payment method is currently unavailable.", show_alert=True)
            return
        display_name = match["display_name"]
        min_amt = Decimal(str(match.get("min_amount") or "0.10"))
        max_amt = Decimal(str(match.get("max_amount") or "10000"))

    await answer_callback_safe(call)
    await state.update_data(
        topup_provider_key=provider_key,
        topup_min_amount=str(min_amt),
        topup_max_amount=str(max_amt),
        topup_display_name=display_name,
    )
    await state.set_state(BalanceStates.waiting_amount)

    presets = [Decimal("3"), Decimal("5"), Decimal("10"), Decimal("25"), Decimal("50"), Decimal("100")]
    valid_presets = [v for v in presets if min_amt <= v <= max_amt]
    if not valid_presets and min_amt <= max_amt:
        valid_presets = [min_amt]

    from bot.misc.services.growth_service import get_growth_settings, compute_topup_bonus, format_topup_bonus_banner
    g_cfg = await get_growth_settings()
    promo_banner = format_topup_bonus_banner(g_cfg, locale="ar" if is_ar else "en", currency=cur)
    pct_val = Decimal(str(getattr(g_cfg, "topup_bonus_percent", 0) or 0))
    pct_badge = f"{pct_val.normalize():f}%" if pct_val > 0 else ""

    rows: list[list[InlineKeyboardButton]] = []
    row_buf: list[InlineKeyboardButton] = []
    for val in valid_presets:
        base_lbl = f"💵 ${val:g}" if cur == "USD" else f"💵 {val:g} {cur}"
        qualifies = compute_topup_bonus(val, g_cfg) > Decimal("0.00")
        lbl = f"{base_lbl} (+{pct_badge})" if (qualifies and pct_badge) else base_lbl
        row_buf.append(
            InlineKeyboardButton(
                text=lbl,
                callback_data=f"topup_preset:{val:g}",
                style=ButtonStyle.SUCCESS,
            )
        )
        if len(row_buf) == 3:
            rows.append(row_buf)
            row_buf = []
    if row_buf:
        rows.append(row_buf)

    custom_lbl = "✍️ إدخال مبلغ مخصّص" if is_ar else "✍️ Enter Custom Amount"
    rows.append([InlineKeyboardButton(text=custom_lbl, callback_data="topup_custom_prompt", style=ButtonStyle.PRIMARY)])
    rows.append([
        InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="replenish_balance:back"),
        InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
    ])

    min_s = f"{min_amt.quantize(Decimal('0.01')):,.2f}"
    max_s = f"{max_amt.quantize(Decimal('0.01')):,.2f}"
    banner_block = f"\n\n{promo_banner}" if promo_banner else ""
    if is_ar:
        text = (
            f"<b>{sanitize_html(display_name)}</b>\n\n"
            f"💎 <b>الحد الأدنى:</b> <code>{min_s} {cur}</code>\n"
            f"💎 <b>الحد الأقصى:</b> <code>{max_s} {cur}</code>{banner_block}\n\n"
            f"👇 اختر مبلغاً من الأزرار أو <b>اكتب أي مبلغ</b> في المحادثة:"
        )
    else:
        text = (
            f"<b>{sanitize_html(display_name)}</b>\n\n"
            f"💎 <b>Min Deposit:</b> <code>{min_s} {cur}</code>\n"
            f"💎 <b>Max Deposit:</b> <code>{max_s} {cur}</code>{banner_block}\n\n"
            f"👇 Tap a quick amount below or <b>type any custom amount</b>:"
        )
    await safe_edit_or_send(call, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")


@router.callback_query(F.data.startswith("topup_method:"))
async def choose_topup_method_handler(call: CallbackQuery, state: FSMContext):
    provider_key = call.data.split(":", 1)[1]
    await _prompt_topup_amount_for_provider(call, state, provider_key)


async def _launch_topup_invoice(target: CallbackQuery | Message, state: FSMContext, provider_key: str, amount: Decimal) -> None:
    """Step 3 of Top-Up: Generate the payment invoice immediately for the chosen method & amount."""
    from bot.handlers.user.direct_payment import (
        DirectPaymentStates,
        _cryptobot_invoice_kb,
        _invoice_cancel_kb,
        _render_cryptobot_invoice_text,
        _render_invoice_text,
        _send_stars_payment_intent_invoice,
    )
    from bot.misc.services.payment_core import calculate_stars_amount, create_payment_intent

    user_id = target.from_user.id
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    if provider_key.startswith("legacy_"):
        min_legacy = Decimal(str(EnvKeys.MIN_AMOUNT or "1"))
        max_legacy = Decimal(str(EnvKeys.MAX_AMOUNT or "10000"))
        if amount < min_legacy or amount > max_legacy:
            err_range = f"Amount must be between {min_legacy} and {max_legacy} {EnvKeys.PAY_CURRENCY}."
            if isinstance(target, CallbackQuery):
                await answer_callback_safe(target, err_range, show_alert=True)
            else:
                await target.answer(f"❌ {err_range}", reply_markup=back("replenish_balance"))
            return
        await state.update_data(amount=int(amount))
        await state.set_state(BalanceStates.waiting_payment)
        cb_key = "pay_cryptopay" if provider_key == "legacy_cryptopay" else "pay_fiat"
        if isinstance(target, CallbackQuery):
            target_call = target
            # Show single confirmation button to invoke legacy handler cleanly
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"💳 Proceed ({amount} {EnvKeys.PAY_CURRENCY})", callback_data=cb_key)],
                    [InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="replenish_balance")],
                ]
            )
            await safe_edit_or_send(target_call, f"💵 Confirm top-up amount: <b>{amount} {EnvKeys.PAY_CURRENCY}</b>", reply_markup=kb, parse_mode="HTML")
        else:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"💳 Proceed ({amount} {EnvKeys.PAY_CURRENCY})", callback_data=cb_key)],
                    [InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="replenish_balance")],
                ]
            )
            await target.answer(f"💵 Confirm top-up amount: <b>{amount} {EnvKeys.PAY_CURRENCY}</b>", reply_markup=kb, parse_mode="HTML")
        return

    ok, err, intent = await create_payment_intent(
        user_id=user_id,
        provider_key=provider_key,
        purpose="wallet_topup",
        expected_amount=amount.quantize(Decimal("0.01")),
        currency="USDT",
    )
    if not ok or not intent:
        msg_err = err or "Unable to start payment."
        if isinstance(target, CallbackQuery):
            await answer_callback_safe(target, msg_err, show_alert=True)
        else:
            await target.answer(f"❌ {sanitize_html(msg_err)}", reply_markup=back("replenish_balance"), parse_mode="HTML")
        return

    if provider_key == "telegram_stars":
        await state.clear()
        if isinstance(target, CallbackQuery):
            await answer_callback_safe(target)
        await _send_stars_payment_intent_invoice(target, intent)
        return

    if provider_key == "cryptobot":
        await state.clear()
        cb_text = _render_cryptobot_invoice_text(intent)
        cb_kb = _cryptobot_invoice_kb(
            intent["id"],
            intent.get("cryptobot_pay_url", ""),
            str(intent["expected_amount"]),
        )
        if isinstance(target, CallbackQuery):
            await answer_callback_safe(target)
            await safe_edit_or_send(target, cb_text, reply_markup=cb_kb, parse_mode="HTML")
        else:
            await target.answer(cb_text, reply_markup=cb_kb, parse_mode="HTML")
        return

    await state.update_data(active_payment_intent_id=intent["id"])
    await state.set_state(DirectPaymentStates.waiting_tx_reference)
    inv_text = _render_invoice_text(intent)
    inv_kb = _invoice_cancel_kb(
        intent["id"],
        destination=intent["destination"],
        expected_amount=str(intent["expected_amount"]),
        provider_key=intent["provider_key"],
    )
    if isinstance(target, CallbackQuery):
        await answer_callback_safe(target)
        await safe_edit_or_send(target, inv_text, reply_markup=inv_kb, parse_mode="HTML")
    else:
        await target.answer(inv_text, reply_markup=inv_kb, parse_mode="HTML")


@router.callback_query(F.data == "topup_custom_prompt")
async def topup_custom_prompt_handler(call: CallbackQuery, state: FSMContext):
    """Explicit prompt when customer taps Enter Custom Amount so they know any amount in range is allowed."""
    from bot.i18n.main import current_locale
    data = await state.get_data()
    if not data.get("topup_provider_key"):
        await answer_callback_safe(call, "Session expired. Please select a payment method again.", show_alert=True)
        return
    await answer_callback_safe(call)
    min_s = f"{Decimal(str(data.get('topup_min_amount') or '0.10')).quantize(Decimal('0.01'))}"
    max_s = f"{Decimal(str(data.get('topup_max_amount') or '10000')).quantize(Decimal('0.01'))}"
    cur = EnvKeys.PAY_CURRENCY or "USD"
    is_ar = current_locale.get() == "ar"
    prompt = (
        f"✍️ <b>أدخل المبلغ الذي تريد شحنه الآن</b>\n\n"
        f"📏 الحد المسموح: من <code>{min_s}</code> إلى <code>{max_s} {cur}</code>\n"
        f"مثال: <code>7</code> أو <code>12.50</code>"
        if is_ar
        else f"✍️ <b>Type the exact amount you want to top up</b>\n\n"
        f"📏 Allowed range: <code>{min_s}</code> – <code>{max_s} {cur}</code>\n"
        f"Example: <code>7</code> or <code>12.50</code>"
    )
    await safe_edit_or_send(call, prompt, reply_markup=back("replenish_balance"), parse_mode="HTML")
    await state.set_state(BalanceStates.waiting_amount)


@router.callback_query(F.data.startswith("topup_preset:"))
async def topup_preset_amount_handler(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    provider_key = data.get("topup_provider_key")
    if not provider_key:
        await answer_callback_safe(call, "Session expired. Please choose a payment method again.", show_alert=True)
        return
    try:
        amount = Decimal(call.data.split(":", 1)[1]).quantize(Decimal("0.01"))
    except Exception:
        await answer_callback_safe(call, "Invalid preset amount.", show_alert=True)
        return
    min_amt = Decimal(str(data.get("topup_min_amount") or EnvKeys.MIN_AMOUNT or "0.10"))
    max_amt = Decimal(str(data.get("topup_max_amount") or EnvKeys.MAX_AMOUNT or "10000"))
    if amount <= 0 or amount < min_amt or amount > max_amt:
        await answer_callback_safe(
            call,
            f"Amount must be between {min_amt} and {max_amt} {EnvKeys.PAY_CURRENCY}.",
            show_alert=True,
        )
        return
    await _launch_topup_invoice(call, state, provider_key, amount)


@router.message(BalanceStates.waiting_amount)
async def replenish_balance_amount(message: Message, state: FSMContext):
    """Validate custom typed amount (supports decimals!) against the selected payment method's real limits."""
    from bot.i18n.main import current_locale
    data = await state.get_data()
    provider_key = data.get("topup_provider_key")
    min_amt = Decimal(str(data.get("topup_min_amount") or EnvKeys.MIN_AMOUNT or "0.10"))
    max_amt = Decimal(str(data.get("topup_max_amount") or EnvKeys.MAX_AMOUNT or "10000"))
    cur = EnvKeys.PAY_CURRENCY or "USD"
    is_ar = current_locale.get() == "ar"

    raw = (message.text or "").strip().replace(",", ".").replace("$", "")
    try:
        amount = Decimal(raw).quantize(Decimal("0.01"))
        if amount < min_amt or amount > max_amt:
            raise ValueError("Out of range")
    except Exception:
        min_s = f"{min_amt.quantize(Decimal('0.01'))}"
        max_s = f"{max_amt.quantize(Decimal('0.01'))}"
        err_msg = (
            f"❌ مبلغ غير صالح. الرجاء إدخال رقم بين <b>{min_s}</b> و <b>{max_s} {cur}</b>."
            if is_ar
            else f"❌ Invalid amount. Enter a number between <b>{min_s}</b> and <b>{max_s} {cur}</b>."
        )
        await message.answer(err_msg, reply_markup=back("replenish_balance"), parse_mode="HTML")
        return

    if provider_key:
        await _launch_topup_invoice(message, state, provider_key, amount)
        return

    # Legacy fallback if state came from old flow without topup_provider_key
    await state.update_data(amount=str(amount))
    from bot.misc.services.payment_core import get_enabled_providers
    extra_providers = await get_enabled_providers(amount=amount)
    await message.answer(
        localize("payments.method_choose"),
        reply_markup=get_payment_choice(extra_providers=extra_providers),
    )
    await state.set_state(BalanceStates.waiting_payment)


@router.callback_query(
    BalanceStates.waiting_payment,
    F.data.in_(["pay_cryptopay", "pay_stars", "pay_fiat"])
)
async def process_replenish_balance(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    """Create an invoice for the chosen payment method."""
    data = await state.get_data()
    amount = data.get('amount')

    if amount is None:
        await answer_callback_safe(call, localize("payments.session_expired"), show_alert=True)
        await safe_edit_or_send(call, localize("menu.title"), reply_markup=back('back_to_menu'))
        await state.clear()
        return

    # Map callback data to provider
    provider_map = {
        "pay_cryptopay": "cryptopay",
        "pay_stars": "stars",
        "pay_fiat": "fiat"
    }
    provider = provider_map.get(call.data)

    try:
        # Validate payment request
        payment_request = PaymentRequest(
            amount=Decimal(amount),
            currency=EnvKeys.PAY_CURRENCY,
            provider=provider
        )

        amount_dec = payment_request.amount
        ttl_seconds = int(EnvKeys.PAYMENT_TIME)

        if call.data == "pay_cryptopay":
            if not EnvKeys.CRYPTO_PAY_TOKEN:
                await answer_callback_safe(call, localize("payments.not_configured"), show_alert=True)
                return

            try:
                crypto = CryptoPayAPI()
                invoice = await crypto.create_invoice(
                    amount=float(amount_dec),
                    expires_in=ttl_seconds,
                    currency=payment_request.currency,
                    accepted_assets="TON,USDT,BTC,ETH",
                    payload=str(call.from_user.id),
                )
            except CryptoPayAPIError as e:
                await log_audit("cryptopay_error", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=f"[{e.code}] {e.name}")
                await answer_callback_safe(call, localize("payments.crypto.api_error", error=e.name), show_alert=True)
                return
            except Exception as e:
                await log_audit("cryptopay_invoice_fail", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=str(e))
                await answer_callback_safe(call, localize("payments.crypto.create_fail", error=str(e)), show_alert=True)
                return

            pay_url = invoice.get("mini_app_invoice_url")
            invoice_id = invoice.get("invoice_id")

            await create_pending_payment(
                provider="cryptopay",
                external_id=str(invoice_id),
                user_id=call.from_user.id,
                amount=int(amount_dec),
                currency=payment_request.currency,
            )

            await state.update_data(invoice_id=invoice_id, payment_type="cryptopay")

            await safe_edit_or_send(call,
                localize("payments.invoice.summary",
                         amount=int(amount_dec),
                         minutes=int(ttl_seconds / 60),
                         button=localize("btn.check_payment"),
                         currency=payment_request.currency),
                reply_markup=payment_menu(pay_url)
            )

        elif call.data == "pay_stars":
            if EnvKeys.STARS_PER_VALUE > 0:
                try:
                    await send_stars_invoice(
                        bot=call.message.bot,
                        chat_id=call.from_user.id,
                        amount=int(amount_dec),
                    )
                except Exception as e:
                    await log_audit("stars_invoice_fail", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=str(e))
                    await answer_callback_safe(call, localize("payments.stars.create_fail", error=str(e)), show_alert=True)
                    return
                await state.clear()
            else:
                await answer_callback_safe(call, localize("payments.not_configured"), show_alert=True)
                return

        elif call.data == "pay_fiat":
            if not EnvKeys.TELEGRAM_PROVIDER_TOKEN:
                await answer_callback_safe(call, localize("payments.not_configured"), show_alert=True)
                return

            try:
                await send_fiat_invoice(
                    bot=call.message.bot,
                    chat_id=call.from_user.id,
                    amount=int(amount_dec),
                )
            except Exception as e:
                await log_audit("fiat_invoice_fail", level="ERROR", user_id=call.from_user.id, resource_type="Payment", details=str(e))
                await answer_callback_safe(call, localize("payments.fiat.create_fail", error=str(e)), show_alert=True)
                return
            await state.clear()

    except Exception as e:
        logger.error(f"Payment processing error: {e}")
        await state.clear()
        await answer_callback_safe(call, localize("errors.something_wrong"), show_alert=True)


@router.callback_query(F.data == "check")
async def checking_payment(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    """
    Check CryptoPay invoice status and credit balance if paid.
    """
    user_id = call.from_user.id
    data = await state.get_data()
    payment_type = data.get("payment_type")

    if not payment_type:
        await answer_callback_safe(call, localize("payments.no_active_invoice"), show_alert=True)
        return

    if payment_type == "cryptopay":
        invoice_id = data.get("invoice_id")
        if not invoice_id:
            await answer_callback_safe(call, localize("payments.invoice_not_found"), show_alert=True)
            await state.clear()
            return

        try:
            crypto = CryptoPayAPI()
            info = await crypto.get_invoice(invoice_id)
        except CryptoPayAPIError as e:
            await log_audit("cryptopay_check_error", level="ERROR", user_id=user_id, resource_type="Payment", details=f"[{e.code}] {e.name}")
            await answer_callback_safe(call, localize("payments.crypto.api_error", error=e.name), show_alert=True)
            return
        except Exception as e:
            await log_audit("cryptopay_get_fail", level="ERROR", user_id=user_id, resource_type="Payment", details=str(e))
            await answer_callback_safe(call, localize("payments.crypto.check_fail", error=str(e)), show_alert=True)
            return

        status = info.get("status")
        if status == "paid":
            balance_amount = int(Decimal(str(info.get("amount", "0"))).quantize(Decimal("1.")))

            # Use transactional payment processing
            success, error_msg = await process_payment_with_referral(
                user_id=user_id,
                amount=Decimal(balance_amount),
                provider="cryptopay",
                external_id=str(invoice_id),
                referral_percent=EnvKeys.REFERRAL_PERCENT
            )

            if not success:
                if error_msg == "already_processed":
                    await answer_callback_safe(call, localize("payments.already_processed"), show_alert=True)
                else:
                    await answer_callback_safe(call, localize("errors.general_error", e=error_msg), show_alert=True)
                return

            metrics = get_metrics()
            if metrics:
                metrics.track_event("payment", user_id, {"amount": balance_amount, "provider": "cryptopay"})

            await safe_edit_or_send(call,
                localize("payments.topped_simple",
                         amount=balance_amount,
                         currency=EnvKeys.PAY_CURRENCY),
                reply_markup=back('profile')
            )
            await state.clear()

            from bot.database.methods.cache_utils import safe_create_task
            from bot.misc.services.owner_alerts import notify_owner_wallet_topup
            safe_create_task(
                notify_owner_wallet_topup(
                    user_id=user_id,
                    amount=Decimal(balance_amount),
                    currency=EnvKeys.PAY_CURRENCY,
                    payment_label="🤖 CryptoPay",
                    reference=str(invoice_id),
                    user_first_name=getattr(call.from_user, "first_name", None),
                    user_username=getattr(call.from_user, "username", None),
                    bot=call.bot,
                )
            )

            # Audit log
            try:
                user_info = await call.bot.get_chat(user_id)
                await log_audit(
                    "balance_replenish",
                    user_id=user_id,
                    resource_type="Payment",
                    details=f"name={user_info.first_name}, amount={balance_amount} {EnvKeys.PAY_CURRENCY}, provider=cryptopay",
                )
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                await log_audit("balance_replenish", level="ERROR", user_id=user_id, resource_type="Payment", details=f"log_failed: {e}")

        elif status == "active":
            await answer_callback_safe(call, localize("payments.not_paid_yet"))
        else:
            await answer_callback_safe(call, localize("payments.expired"), show_alert=True)


@router.pre_checkout_query()
async def pre_checkout_handler(query: PreCheckoutQuery):
    """Validate the payment before Telegram processes it."""
    try:
        payload = json.loads(query.invoice_payload or "{}")
    except Exception:
        await query.answer(ok=False, error_message="Invalid payload")
        return

    if payload.get("op") == "payment_intent_stars":
        try:
            intent_id = int(payload.get("intent_id", 0))
        except Exception:
            await query.answer(ok=False, error_message="Invalid payment intent")
            return
        if intent_id <= 0 or (query.currency or "").upper() != "XTR":
            await query.answer(ok=False, error_message="Invalid Stars payment intent")
            return

        from sqlalchemy import select
        from bot.database.main import Database
        from bot.database.models.main import PaymentIntent, PaymentProviderSettings
        from bot.misc.services.payment_core import _ensure_utc, calculate_stars_amount

        async with Database().session() as s:
            intent = await s.get(PaymentIntent, intent_id)
            prov = (
                await s.execute(
                    select(PaymentProviderSettings).where(
                        PaymentProviderSettings.provider_key == "telegram_stars"
                    )
                )
            ).scalar_one_or_none()

        if (
            not intent
            or intent.user_id != query.from_user.id
            or intent.provider_key != "telegram_stars"
            or intent.status != "awaiting_tx"
            or _ensure_utc(intent.expires_at) <= datetime.now(timezone.utc)
        ):
            await query.answer(ok=False, error_message="This payment invoice has expired or is no longer active.")
            return

        if not prov or not prov.is_enabled or not (prov.destination and prov.destination.strip()):
            await query.answer(ok=False, error_message="Telegram Stars payments are currently unavailable.")
            return

        try:
            expected_stars = calculate_stars_amount(Decimal(str(intent.expected_amount)), prov.destination)
        except Exception:
            await query.answer(ok=False, error_message="Stars rate configuration error.")
            return

        if int(query.total_amount) != expected_stars:
            await query.answer(ok=False, error_message="Stars payment amount mismatch. Please create a new invoice.")
            return

        await query.answer(ok=True)
        return

    amount = int(payload.get("amount", 0) or payload.get("amount_rub", 0))
    if amount <= 0:
        await query.answer(ok=False, error_message="Invalid amount")
        return

    if amount > int(EnvKeys.MAX_AMOUNT):
        await query.answer(ok=False, error_message="Amount exceeds maximum")
        return

    await query.answer(ok=True)


@router.message(F.successful_payment)
async def successful_payment_handler(message: Message):
    """
    Handle successful payment:
    - XTR (Stars) PaymentIntent: settles direct order or wallet top-up via Phase 7 Payment Core.
    - XTR (Stars) legacy top-up: total_amount is ⭐. take CURRENCY from payload (amount) or convert ⭐ → CURRENCY.
    - Fiat: total_amount is minor units; divide by 100 (or 1 for JPY/KRW).
    """
    sp: SuccessfulPayment = message.successful_payment
    user_id = message.from_user.id

    payload = {}
    try:
        if sp.invoice_payload:
            payload = json.loads(sp.invoice_payload)
    except Exception:
        payload = {}

    if sp.currency == "XTR" and payload.get("op") == "payment_intent_stars" and payload.get("intent_id"):
        import html as _html
        from sqlalchemy import select
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from bot.database.main import Database
        from bot.database.models.main import PaymentIntent, PaymentProviderSettings
        from bot.misc.services.payment_core import calculate_stars_amount, settle_confirmed_payment_intent

        try:
            intent_id = int(payload["intent_id"])
        except Exception:
            await message.answer("⚠️ Invalid Stars payment invoice.", reply_markup=close())
            return

        async with Database().session() as s:
            intent = await s.get(PaymentIntent, intent_id)
            prov = (
                await s.execute(
                    select(PaymentProviderSettings).where(
                        PaymentProviderSettings.provider_key == "telegram_stars"
                    )
                )
            ).scalar_one_or_none()

        if (
            not intent
            or intent.user_id != user_id
            or intent.provider_key != "telegram_stars"
            or intent.status in ("cancelled", "expired", "failed")
            or not prov
            or not (prov.destination and prov.destination.strip())
        ):
            await log_audit(
                "stars_payment_intent_rejected",
                level="WARNING",
                user_id=user_id,
                resource_type="PaymentIntent",
                resource_id=str(intent_id),
                details=f"total_amount={sp.total_amount}",
            )
            await message.answer("⚠️ Payment verification failed. Please contact support with your receipt.", reply_markup=close())
            return

        expected_stars = calculate_stars_amount(Decimal(str(intent.expected_amount)), prov.destination)
        if int(sp.total_amount) != expected_stars:
            await log_audit(
                "stars_amount_mismatch",
                level="WARNING",
                user_id=user_id,
                resource_type="PaymentIntent",
                resource_id=str(intent_id),
                details=f"paid_stars={sp.total_amount}, expected_stars={expected_stars}",
            )
            await message.answer("⚠️ Stars amount mismatch detected. Please contact support.", reply_markup=close())
            return

        tx_ref = sp.telegram_payment_charge_id or sp.provider_payment_charge_id or f"xtr:{user_id}:{uuid.uuid4().hex}"
        received_dec = Decimal(str(intent.expected_amount)).quantize(Decimal("0.01"))
        outcome, msg, details = await settle_confirmed_payment_intent(
            intent_id=intent_id,
            tx_reference=tx_ref,
            received_amount=received_dec,
        )
        if outcome == "fulfilled":
            buy_details = (details or {}).get("buy_details") or {}
            values = buy_details.get("delivered_values") or []
            delivered_block = "\n".join(f"<code>{_html.escape(str(v))}</code>" for v in values) if values else ""
            text = f"✅ <b>{_html.escape(msg)}</b>"
            if delivered_block:
                text += f"\n\n📦 <b>Delivered:</b>\n{delivered_block}"
            await message.answer(
                text,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu")]]
                ),
            )
        elif outcome == "credited_wallet":
            await message.answer(
                f"✅ <b>{_html.escape(msg)}</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🛒 Shop", callback_data="shop")],
                        [InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu")],
                    ]
                ),
            )
        else:
            await message.answer(f"⚠️ {_html.escape(msg)}", reply_markup=close())
        return

    amount = 0

    if sp.currency == "XTR":
        # Stars
        if "amount" in payload:
            amount = int(payload["amount"])
        else:
            amount = int(
                (Decimal(int(sp.total_amount)) / Decimal(str(EnvKeys.STARS_PER_VALUE)))
                .to_integral_value(rounding=ROUND_HALF_UP)
            )
    else:
        # Fiat
        currency = sp.currency.upper()
        multiplier = _minor_units_for(currency)
        amount = int(Decimal(sp.total_amount) / Decimal(multiplier))

    if amount <= 0:
        await message.answer(localize("payments.unable_determine_amount"), reply_markup=close())
        return

    # Idempotence
    provider = "telegram" if sp.currency != "XTR" else "stars"
    external_id = sp.telegram_payment_charge_id or sp.provider_payment_charge_id or f"{provider}:{user_id}:{uuid.uuid4().hex}"

    success, error_msg = await process_payment_with_referral(
        user_id=user_id,
        amount=Decimal(amount),
        provider=provider,
        external_id=external_id,
        referral_percent=EnvKeys.REFERRAL_PERCENT
    )

    if not success:
        if error_msg == "already_processed":
            await message.answer(localize("payments.already_processed"), reply_markup=close())
        else:
            await message.answer(localize("payments.processing_error"), reply_markup=close())
        return

    metrics = get_metrics()
    if metrics:
        metrics.track_event("payment", user_id, {"amount": amount, "provider": provider})

    suffix = localize("payments.success_suffix.stars") if sp.currency == "XTR" else localize(
        "payments.success_suffix.tg")
    await message.answer(
        localize('payments.topped_with_suffix', amount=amount, suffix=suffix, currency=EnvKeys.PAY_CURRENCY),
        reply_markup=back('profile')
    )

    from bot.database.methods.cache_utils import safe_create_task
    from bot.misc.services.owner_alerts import notify_owner_wallet_topup
    safe_create_task(
        notify_owner_wallet_topup(
            user_id=user_id,
            amount=Decimal(amount),
            currency=EnvKeys.PAY_CURRENCY,
            payment_label="⭐ Telegram Stars" if sp.currency == "XTR" else "💳 Telegram Payment",
            reference=str(external_id)[:40],
            user_first_name=getattr(message.from_user, "first_name", None),
            user_username=getattr(message.from_user, "username", None),
            bot=message.bot,
        )
    )

    # audit log
    try:
        user_info = await message.bot.get_chat(user_id)
        await log_audit(
            "balance_replenish",
            user_id=user_id,
            resource_type="Payment",
            details=f"name={user_info.first_name}, amount={amount} {EnvKeys.PAY_CURRENCY}, provider={suffix}",
        )
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        await log_audit("balance_replenish", level="ERROR", user_id=user_id, resource_type="Payment", details=f"log_failed: {e}")


@router.callback_query(F.data == "buy")
async def legacy_buy_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call, "This menu is outdated. Please return to the shop and try again.", show_alert=True)

@router.callback_query(F.data.startswith("confirm_purchase:"))
async def buy_item_callback_handler(call: CallbackQuery, state: FSMContext):
    from bot.handlers.user.shop_and_goods import delete_product_image_safe
    await delete_product_image_safe(call.bot, call.from_user.id, call.from_user.id)
    await answer_callback_safe(call)
    """Processing the purchase of goods with full transactional security."""
    try:
        item_id_str = call.data.split(':')[1]

        # Get item name from state (stored when viewing item info)
        data = await state.get_data()
        raw_item_name = data.get('csrf_item')

        if not raw_item_name or str(data.get('item_id')) != item_id_str:
            await safe_edit_or_send(call, localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
            return

        from bot.database.methods import get_item_info_cached
        item_info_data = await get_item_info_cached(raw_item_name)
        if not item_info_data:
            await safe_edit_or_send(call, localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
            return

        if item_info_data.get("fulfillment_mode") == "manual":
            # Stage 4C-3A Readiness Guard
            msg = localize("shop.item.manual_unavailable_guard", default="This product requires manual fulfillment and is temporarily unavailable while configuration is being completed.")
            await answer_callback_safe(call, msg, show_alert=True)
            return

        metrics = get_metrics()

        current_qty = data.get('item_quantity', 1)

        # Validation via Pydantic
        purchase_request = ItemPurchaseRequest(
            item_name=raw_item_name,
            user_id=call.from_user.id,
            quantity=current_qty
        )

        # Additional check for SQL injection
        if not is_safe_item_name(purchase_request.item_name):
            await call.answer(
                localize("errors.invalid_item_name"),
                show_alert=True
            )
            await log_audit("suspicious_item_name", level="WARNING", user_id=call.from_user.id, resource_type="Item", details=raw_item_name)
            return

        # User_id validation
        try:
            user_id = validate_telegram_id(call.from_user.id)
        except ValueError as e:
            await answer_callback_safe(call, localize("errors.invalid_user"), show_alert=True)
            return

        # Double-tap / concurrent checkout guard BEFORE awaiting transaction or supplier HTTP calls
        if user_id in _INFLIGHT_PURCHASE_USERS:
            await answer_callback_safe(call, localize("shop.purchase.processing"))
            return
        _INFLIGHT_PURCHASE_USERS.add(user_id)
        try:
            # Consume checkout token BEFORE running buy_item_transaction so rapid double-clicks cannot double-buy
            await state.update_data(csrf_item=None)

            # Show the processing indicator
            await answer_callback_safe(call, localize("shop.purchase.processing"))

            # Get promo code from state if applied
            promo_code = data.get('applied_promo')

            # Execute a transactional purchase
            success, message, purchase_data = await buy_item_transaction(
                user_id,
                purchase_request.item_name,
                promo_code=promo_code,
                quantity=purchase_request.quantity,
            )
        finally:
            _INFLIGHT_PURCHASE_USERS.discard(user_id)

        if not success:
            if message == "supplier_temporarily_unavailable":
                from bot.i18n.main import current_locale
                is_ar = current_locale.get() == "ar"
                polite_msg = (
                    "⏳ <b>جاري إعادة توفير هذا المنتج حالياً!</b>\n\n"
                    "✅ لم يتم خصم أي مبلغ من رصيدك.\n"
                    "🔔 أضفناك تلقائياً لقائمة الإشعارات وسنبلغك فوراً أول ما يتوفر مرة أخرى!"
                    if is_ar
                    else "⏳ <b>This product is temporarily being restocked!</b>\n\n"
                    "✅ Your wallet balance has been kept completely safe.\n"
                    "🔔 We added you to our priority alert list and will notify you the moment it's back!"
                )
                await safe_edit_or_send(call, polite_msg, reply_markup=back("shop"), parse_mode="HTML")
                await state.clear()
                return

            # Error handling
            error_messages = {
                "user_not_found": "shop.purchase.fail.user_not_found",
                "item_not_found": "shop.item.not_found",
                "insufficient_funds": "shop.insufficient_funds",
                "out_of_stock": "shop.out_of_stock"
            }

            error_text = localize(
                error_messages.get(message, "shop.purchase.fail.general"),
                message=message
            )

            await safe_edit_or_send(call,
                error_text,
                reply_markup=back('back_to_item')
            )

            if message not in error_messages:
                await log_audit("purchase_error", level="ERROR", user_id=user_id, resource_type="Item", resource_id=purchase_request.item_name, details=message)
            return

        # Successful purchase - sanitize the output

        if metrics:
            metrics.track_event("purchase", call.from_user.id, {
                "item": purchase_request.item_name,
                "price": purchase_data['price']
            })
            metrics.track_conversion("purchase_funnel", "purchase", call.from_user.id)

        try:
            await call.message.delete()
        except TelegramBadRequest:
            pass

        unit_price = Decimal(str(purchase_data['unit_price'])).quantize(Decimal("0.01"))
        total_discount = Decimal(str(purchase_data.get('discount_total', 0))).quantize(Decimal("0.01"))
        total_paid = Decimal(str(purchase_data['total'])).quantize(Decimal("0.01"))
        currency = purchase_data.get('currency', EnvKeys.PAY_CURRENCY)

        from datetime import datetime
        dt = datetime.fromisoformat(purchase_data['purchase_timestamp'])
        purchased_time = dt.strftime("%Y-%m-%d %H:%M:%S")

        public_order_id = purchase_data.get('public_order_id', purchase_data['unique_id'])

        receipt_header = (
            localize("shop.order_completed") + "\n\n" +
            localize("shop.order_id", id=f"<code>{public_order_id}</code>") + "\n" +
            localize("shop.product", name=sanitize_html(purchase_request.item_name)) + "\n" +
            localize("shop.selected_quantity", quantity=purchase_data['quantity']) + "\n" +
            localize("shop.unit_price", price=unit_price, currency=currency) + "\n"
        )
        if total_discount > 0:
            receipt_header += localize("shop.discount", discount=total_discount, currency=currency) + "\n"

        receipt_header += (
            localize("shop.total_paid", total=total_paid, currency=currency) + "\n" +
            localize("shop.purchased_at", purchased_time=purchased_time) + "\n\n"
        )

        delivered_values = purchase_data.get('delivered_values', [purchase_data.get('value', '')])
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from aiogram.enums import ButtonStyle
        from bot.i18n.main import current_locale

        is_ar = current_locale.get() == "ar"
        order_id_val = purchase_data.get('order_id')
        order_item_id_val = purchase_data.get('order_item_id')
        item_id_val = purchase_data.get('item_id')

        # Compact 2-row action keyboard (zero clutter!)
        row1 = []
        if item_id_val:
            row1.append(
                InlineKeyboardButton(
                    text="🔁 شراء مجدداً" if is_ar else "🔁 Buy Again",
                    callback_data=f"buy_again:{item_id_val}",
                    style=ButtonStyle.SUCCESS,
                )
            )
        if order_id_val and order_item_id_val:
            row1.append(
                InlineKeyboardButton(
                    text="⭐ تقييم" if is_ar else "⭐ Review",
                    callback_data=f"review:start:{order_item_id_val}:p:{order_id_val}",
                    style=ButtonStyle.PRIMARY,
                )
            )
        row2 = [
            InlineKeyboardButton(
                text="🆘 الدعم" if is_ar else "🆘 Support",
                callback_data=f"support_order:{public_order_id}",
            ),
            InlineKeyboardButton(
                text=localize("btn.to_menu", default="🏠 Home"),
                callback_data="back_to_menu",
            ),
        ]
        compact_kb = InlineKeyboardMarkup(inline_keyboard=[r for r in (row1, row2) if r])

        if purchase_data['quantity'] > 1:
            keys_body = "\n".join(f"{i}) {sanitize_html(v)}" for i, v in enumerate(delivered_values, 1))
        else:
            keys_body = sanitize_html(delivered_values[0] if delivered_values else purchase_data.get('value', ''))

        from bot.misc.brand_icons import format_brand_icon_html, match_brand_icon
        from bot.misc.utils import _send_with_emoji_fallback

        deliv_eid = match_brand_icon(purchase_request.item_name) or ""
        deliv_icon = format_brand_icon_html(deliv_eid, "📦")

        if is_ar:
            unified_caption = (
                f"✅ <b>تم التسليم بنجاح</b>\n\n"
                f"<blockquote>{deliv_icon} <b>{sanitize_html(purchase_request.item_name)}</b>\n"
                f"🧾 رقم الطلب: <code>{public_order_id}</code>\n\n"
                f"🔑 <b>بيانات المنتج:</b>\n<code>{keys_body}</code></blockquote>\n\n"
                f"⚠️ <i>اضغط على الكود للنسخ واحفظه بأمان.</i>"
            )
        else:
            unified_caption = (
                f"✅ <b>Order Delivered</b>\n\n"
                f"<blockquote>{deliv_icon} <b>{sanitize_html(purchase_request.item_name)}</b>\n"
                f"🧾 Order ID: <code>{public_order_id}</code>\n\n"
                f"🔑 <b>Your Item(s):</b>\n<code>{keys_body}</code></blockquote>\n\n"
                f"⚠️ <i>Tap to copy &amp; keep safe.</i>"
            )

        from bot.misc.services.receipt_card import send_branded_receipt_card
        # Single unified luxury Receipt Card + Keys + compact buttons when keys fit Telegram's 1024-char caption limit
        if len(unified_caption) <= 980:
            card_sent = await send_branded_receipt_card(
                call.bot,
                user_id,
                order_ref=str(public_order_id),
                product_name=purchase_request.item_name,
                quantity=int(purchase_data['quantity']),
                total_amount=total_paid,
                currency=currency,
                purchased_at=purchased_time,
                payment_label="Wallet · Instant",
                caption=unified_caption,
                reply_markup=compact_kb,
                item_id=item_id_val,
            )
            if not card_sent:
                await _send_with_emoji_fallback(call.bot, user_id, unified_caption, reply_markup=compact_kb, parse_mode='HTML')
        else:
            # Large bulk order (>980 chars): Receipt Card + chunked delivered keys with buttons on the last chunk
            await send_branded_receipt_card(
                call.bot,
                user_id,
                order_ref=str(public_order_id),
                product_name=purchase_request.item_name,
                quantity=int(purchase_data['quantity']),
                total_amount=total_paid,
                currency=currency,
                purchased_at=purchased_time,
                payment_label="Wallet · Instant",
                item_id=item_id_val,
            )
            messages_to_send = []
            current_msg = f"🔑 <b>Delivered Items · <code>{public_order_id}</code></b>\n<blockquote><code>\n"
            for i, val in enumerate(delivered_values, 1):
                val_str = f"{i}) {sanitize_html(val)}\n"
                if len(current_msg) + len(val_str) + 140 > 4000:
                    current_msg += "</code></blockquote>"
                    messages_to_send.append(current_msg)
                    current_msg = f"🔑 <b>Delivered Items (Continued):</b>\n<blockquote><code>\n{val_str}"
                else:
                    current_msg += val_str
            current_msg += "</code></blockquote>\n\n⚠️ <i>Tap to copy &amp; keep safe.</i>"
            messages_to_send.append(current_msg)
            for idx, msg in enumerate(messages_to_send):
                rm = compact_kb if idx == len(messages_to_send) - 1 else None
                await _send_with_emoji_fallback(call.bot, user_id, msg, reply_markup=rm, parse_mode='HTML')

        # Group 2 Growth Engine: Instant Cashback, VIP Rank Upgrade, Subscription Expiry & Live Sales Proof Feed
        from bot.misc.services.growth_service import process_completed_order_growth
        await process_completed_order_growth(
            call.bot,
            user_id=user_id,
            order_id=purchase_data.get('order_id'),
            paid_amount=total_paid,
            item_id=purchase_data.get('item_id'),
            product_name=purchase_request.item_name,
            quantity=int(purchase_data['quantity']),
            currency=currency,
            payment_label="Wallet · Instant",
            buyer_first_name=getattr(call.from_user, "first_name", None),
            buyer_username=getattr(call.from_user, "username", None),
        )

        # Secure logging
        try:
            user_info = await call.bot.get_chat(user_id)
            await log_audit(
                "purchase",
                user_id=user_id,
                resource_type="Item",
                resource_id=purchase_request.item_name[:100],
                details=f"name={user_info.first_name[:50]}, price={purchase_data['price']} {EnvKeys.PAY_CURRENCY}, qty={purchase_request.quantity}, unique_id={purchase_data['unique_id']}",
            )
        except Exception as e:
            await log_audit("purchase", level="ERROR", user_id=user_id, resource_type="Item", details=f"log_failed: {e}")

    except Exception as e:
        logger.error(f"Critical error in purchase handler: {e}")
        await call.answer(
            localize("errors.something_wrong"),
            show_alert=True
        )
