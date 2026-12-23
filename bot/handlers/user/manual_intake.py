import asyncio
from typing import Optional

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ButtonStyle
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from bot.database import Database
from bot.database.methods import get_item_info_cached, get_store_settings
from bot.database.methods.read import get_active_product_fields
from bot.database.methods.intake_drafts import (
    get_or_create_draft, get_expected_steps, save_draft_answer, get_draft_by_token
)
from bot.database.methods.transactions import buy_item_transaction
from bot.misc.intake_validator import validate_field_input, IntakeValidationError
from bot.misc import encryption
from bot.misc.customer_fields import get_localized_label
from bot.misc.utils import safe_edit_or_send, answer_callback_safe, ensure_utc
from bot.i18n import localize
from bot.misc.env import EnvKeys
from bot.keyboards.inline import simple_buttons

router = Router()

class ManualIntakeStates(StatesGroup):
    WAITING_FOR_ANSWER = State()

def get_intake_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=localize("intake.btn.cancel_draft", default="❌ Cancel"), callback_data="intake_cancel", style=ButtonStyle.DANGER)]
    ])

def get_intake_skip_cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=localize("intake.btn.skip", default="⏭ Skip"), callback_data="intake_skip")],
        [InlineKeyboardButton(text=localize("intake.btn.cancel_draft", default="❌ Cancel"), callback_data="intake_cancel", style=ButtonStyle.DANGER)]
    ])

def get_intake_select_keyboard(options: list, language: str) -> InlineKeyboardMarkup:
    buttons = []
    for opt in options:
        label = get_localized_label(opt.get("label_i18n", {}), language) or opt.get("key", "Unknown")
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"intake_sel:{opt['key']}")])
    buttons.append([InlineKeyboardButton(text=localize("intake.btn.cancel_draft", default="❌ Cancel"), callback_data="intake_cancel", style=ButtonStyle.DANGER)])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

async def _render_step(message, state: FSMContext, draft, active_fields, quantity: int, language: str, is_new: bool = False, item_name: str = "", intro_text: str = ""):
    steps = get_expected_steps(active_fields, quantity)
    
    if draft.current_step >= len(steps):
        # All answered, show review
        await _render_review(message, state, draft, steps, language)
        return

    step = steps[draft.current_step]
    field = step["field"]
    unit_index = step["unit_index"]
    
    label = get_localized_label(field.label_i18n, language) or field.field_key
    help_text = get_localized_label(field.help_text_i18n, language) if field.help_text_i18n else ""
    
    step_msg = ""
    if is_new:
        if intro_text:
            step_msg += f"{intro_text}\n\n"
        step_msg += f"📝 <b>Order Information</b>\n\n"
        step_msg += f"Product:\n{item_name}\n\n"
        step_msg += f"Quantity:\n{quantity}\n\n"
        step_msg += f"Please enter the {label.lower()}.\n"
        if field.is_sensitive:
            step_msg += f"\nSecurity:\nNever send OTP or recovery codes.\n\n"
    else:
        step_msg += f"<b>{localize('intake.step_progress', current=draft.current_step+1, total=len(steps))}</b>\n\n"
        if field.scope == 'per_unit':
            step_msg += f"📦 <b>Item #{unit_index}</b>\n\n"
            
        step_msg += f"<b>{label}</b>\n"
        if help_text:
            step_msg += f"<i>{help_text}</i>\n"
            
        if field.is_sensitive:
            step_msg += f"\n{localize('intake.secret_warning')}\n"
        
    if field.field_type == 'select':
        kb = get_intake_select_keyboard(field.select_options_i18n, language)
        sent_msg = await message.answer(step_msg, reply_markup=kb, parse_mode="HTML")
    else:
        kb = get_intake_skip_cancel_keyboard() if not field.required else get_intake_cancel_keyboard()
        step_msg += f"\n{localize('intake.send_answer')}"
        sent_msg = await message.answer(step_msg, reply_markup=kb, parse_mode="HTML")
        
    await state.update_data(
        intake_draft_id=draft.id,
        intake_current_field_id=field.id,
        intake_question_msg_id=sent_msg.message_id
    )
    await state.set_state(ManualIntakeStates.WAITING_FOR_ANSWER)


async def _render_review(message, state: FSMContext, draft, steps, language: str, *, show_direct_pay: bool = False):
    from decimal import Decimal
    import html as _html
    from bot.database.methods import check_user_cached
    from bot.database.methods.read import validate_promo_for_item
    from bot.misc.services.payment_core import get_enabled_providers

    payload = encryption.decrypt_json(draft.encrypted_payload, draft.encryption_version)
    answers = payload.get("answers", [])
    state_data = await state.get_data()
    item_name = state_data.get("intake_item_name") or ""
    quantity = int(state_data.get("intake_quantity") or getattr(draft, "quantity", 1) or 1)
    applied_promo = state_data.get("intake_applied_promo")
    goods_id = getattr(draft, "goods_id", None) or int(state_data.get("intake_item_id_str") or 0)

    item_info = await get_item_info_cached(item_name) if item_name else None
    if not item_info and goods_id:
        from bot.database.methods.read import get_item_info_by_id
        item_info = await get_item_info_by_id(int(goods_id))
        if item_info:
            item_name = item_info["name"]

    from bot.misc.pricing import calculate_order_pricing, resolve_tiered_unit_price
    from bot.misc.services.sale_service import get_item_sale_pricing

    base_unit_price = Decimal(str(item_info["price"])) if item_info else Decimal("0.00")
    tiered_unit_price, _ = (
        resolve_tiered_unit_price(base_unit_price, item_info.get("price_tiers"), quantity)
        if item_info
        else (base_unit_price, None)
    )
    sale_info = (
        await get_item_sale_pricing(goods_id, item_info.get("category_id"), tiered_unit_price)
        if item_info
        else {"has_sale": False, "effective_price": tiered_unit_price, "allow_promo_stacking": True, "percent_str": ""}
    )
    unit_price = sale_info["effective_price"]
    promo_type = None
    promo_val = None
    if applied_promo and item_name and (not sale_info["has_sale"] or sale_info["allow_promo_stacking"]):
        valid, _, promo_data = await validate_promo_for_item(applied_promo, item_name, draft.user_id)
        if valid:
            promo_type = promo_data.get("discount_type")
            promo_val = promo_data.get("discount_value", 0)
    subtotal, discount, total = calculate_order_pricing(unit_price, quantity, promo_type, promo_val)

    user_info = await check_user_cached(draft.user_id)
    balance_dec = Decimal(str(user_info.get("balance", 0))) if user_info else Decimal("0.00")
    can_purchase = balance_dec >= total

    from bot.misc.services.growth_service import (
        get_growth_settings,
        format_binance_bep20_min,
        format_topup_bonus_banner,
        format_topup_bonus_badge,
    )
    from bot.i18n.main import current_locale as _cur_loc

    _loc = _cur_loc.get() or language or "en"
    _is_ar = _loc == "ar"
    _cur = (EnvKeys.PAY_CURRENCY or "USD").upper()

    def _fmt_amt(val: Decimal) -> str:
        q = val.quantize(Decimal("0.01"))
        return f"${q:,.2f}" if _cur in ("USD", "USDT") else f"{q:,.2f} {_cur}"

    pay_needed = (total - balance_dec).quantize(Decimal("0.01")) if (not can_purchase and balance_dec > Decimal("0.00")) else total
    direct_providers = await get_enabled_providers(amount=pay_needed) if pay_needed > 0 else []
    if not direct_providers and balance_dec > Decimal("0.00") and not can_purchase and total > 0:
        direct_providers = await get_enabled_providers(amount=total)
    has_binance_pay = any(p.get("provider_key") == "binance_pay" for p in direct_providers)

    _g_cfg = await get_growth_settings()
    _topup_banner = format_topup_bonus_banner(
        _g_cfg,
        locale=_loc,
        currency=EnvKeys.PAY_CURRENCY or "USD",
        order_total=pay_needed,
    )
    _bonus_badge = format_topup_bonus_badge(_g_cfg)

    text = f"🛒 <b>{localize('intake.review.title')}</b>\n\n"
    if item_name:
        _has_bulk = tiered_unit_price < base_unit_price
        _card = [f"📦 <b>{_html.escape(str(item_name))}</b>"]
        if _is_ar:
            if sale_info["has_sale"]:
                from bot.misc.ui_theme import SALE_FIRE_HTML
                _b = f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b> + ⭐ جملة" if _has_bulk else f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b>"
                _card.append(f"• السعر: <s>{_fmt_amt(base_unit_price)}</s> ➜ <code>{_fmt_amt(unit_price)}</code>  ({_b})")
            elif _has_bulk:
                _card.append(f"• السعر: <s>{_fmt_amt(base_unit_price)}</s> ➜ <code>{_fmt_amt(unit_price)}</code>  (⭐ <b>سعر الجملة</b>)")
            if discount > Decimal("0.00"):
                _card.append(f"• الكمية: <b>{quantity}</b> × <code>{_fmt_amt(unit_price)}</code>  =  <code>{_fmt_amt(subtotal)}</code>")
                _card.append(f"• 🏷️ الخصم: <b>-{_fmt_amt(discount)}</b>")
            else:
                _card.append(f"• الكمية: <b>{quantity}</b>" + (f" × <code>{_fmt_amt(unit_price)}</code>" if not sale_info["has_sale"] and not _has_bulk else ""))
            text += f"<blockquote>{chr(10).join(_card)}</blockquote>\n\n"
            text += f"💰 <b>الإجمالي:</b> <code>{_fmt_amt(total)}</code>\n\n"
            if can_purchase:
                text += f"💳 <b>المحفظة:</b> <code>{_fmt_amt(balance_dec)}</code>  ←  المتبقي: <code>{_fmt_amt(balance_dec - total)}</code> ✅\n"
            elif balance_dec > Decimal("0.00"):
                text += f"💳 <b>المحفظة:</b> <code>{_fmt_amt(balance_dec)}</code>  ·  ⚠️ <b>ناقصك {_fmt_amt(total - balance_dec)}</b>\n"
            else:
                text += f"💳 <b>المحفظة:</b> <code>{_fmt_amt(balance_dec)}</code>  ·  <i>اختر طريقة الدفع بالأسفل</i>\n"
        else:
            if sale_info["has_sale"]:
                from bot.misc.ui_theme import SALE_FIRE_HTML
                _b = f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b> + ⭐ Bulk" if _has_bulk else f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b>"
                _card.append(f"• Price: <s>{_fmt_amt(base_unit_price)}</s> ➜ <code>{_fmt_amt(unit_price)}</code>  ({_b})")
            elif _has_bulk:
                _card.append(f"• Price: <s>{_fmt_amt(base_unit_price)}</s> ➜ <code>{_fmt_amt(unit_price)}</code>  (⭐ <b>Bulk Tier</b>)")
            if discount > Decimal("0.00"):
                _card.append(f"• Qty: <b>{quantity}</b> × <code>{_fmt_amt(unit_price)}</code>  =  <code>{_fmt_amt(subtotal)}</code>")
                _card.append(f"• 🏷️ Discount: <b>-{_fmt_amt(discount)}</b>")
            else:
                _card.append(f"• Qty: <b>{quantity}</b>" + (f" × <code>{_fmt_amt(unit_price)}</code>" if not sale_info["has_sale"] and not _has_bulk else ""))
            text += f"<blockquote>{chr(10).join(_card)}</blockquote>\n\n"
            text += f"💰 <b>Total:</b> <code>{_fmt_amt(total)}</code>\n\n"
            if can_purchase:
                text += f"💳 <b>Wallet:</b> <code>{_fmt_amt(balance_dec)}</code>  →  After: <code>{_fmt_amt(balance_dec - total)}</code> ✅\n"
            elif balance_dec > Decimal("0.00"):
                text += f"💳 <b>Wallet:</b> <code>{_fmt_amt(balance_dec)}</code>  ·  ⚠️ <b>Need {_fmt_amt(total - balance_dec)} more</b>\n"
            else:
                text += f"💳 <b>Wallet:</b> <code>{_fmt_amt(balance_dec)}</code>  ·  <i>Select a payment method below</i>\n"

        if not can_purchase:
            _pay_s = _fmt_amt(pay_needed)
            _has_polygon = any(p.get("provider_key") == "usdt_polygon" for p in direct_providers)
            _bep_min_dec, _bep_min_s = format_binance_bep20_min(_g_cfg)
            if has_binance_pay:
                if _is_ar:
                    text += (
                        f"\n💡 <b>معلومة:</b> ادفع <b>{_pay_s}</b> بالضبط <b>بدون عمولة</b> عبر "
                        "<b>Binance Pay</b> أو CryptoBot أو Bybit.\n\n"
                    )
                else:
                    text += (
                        f"\n💡 <b>Tip:</b> Pay exact <b>{_pay_s}</b> with <b>0 fees</b> via "
                        "<b>Binance Pay</b>, CryptoBot, or Bybit.\n\n"
                    )
            elif pay_needed < _bep_min_dec:
                if _has_polygon and pay_needed < Decimal("3.00"):
                    if _is_ar:
                        text += (
                            f"\n💡 <b>معلومة:</b> لمستخدمي Binance: السحب يبدأ من <b>$3 على Polygon (الأرخص)</b> "
                            f"أو <b>${_bep_min_s} على BEP20</b> — وأي مبلغ إضافي فوق سعر المنتج يُحفظ تلقائياً برصيد محفظتك! "
                            f"أو ادفع <b>{_pay_s}</b> بالضبط عبر <b>CryptoBot / Bybit</b>.\n\n"
                        )
                    else:
                        text += (
                            f"\n💡 <b>Tip:</b> Using Binance? Withdrawals start at <b>$3 on Polygon (cheapest)</b> "
                            f"or <b>${_bep_min_s} on BEP20</b> — any extra above the product price is automatically saved to your wallet! "
                            f"Or pay exact <b>{_pay_s}</b> via <b>CryptoBot / Bybit</b>.\n\n"
                        )
                elif _has_polygon:
                    if _is_ar:
                        text += (
                            f"\n💡 <b>معلومة:</b> لمستخدمي Binance: ادفع <b>{_pay_s}</b> بالضبط عبر "
                            f"<b>Polygon (أرخص عمولة)</b> أو <b>TON</b> — أو عبر BEP20 (<b>${_bep_min_s}+</b> وأي زيادة تُحفظ بمحفظتك تلقائياً).\n\n"
                        )
                    else:
                        text += (
                            f"\n💡 <b>Tip:</b> Using Binance? Pay exact <b>{_pay_s}</b> via "
                            f"<b>Polygon (lowest fee)</b> or <b>TON</b> — or use BEP20 (<b>${_bep_min_s}+</b> and any extra auto-saves to your wallet).\n\n"
                        )
                else:
                    if _is_ar:
                        text += (
                            f"\n💡 <b>معلومة:</b> السحب من Binance عبر BEP20 يبدأ من <b>${_bep_min_s}</b> "
                            f"(لو حوّلت أكثر من سعر المنتج، الباقي يُحفظ تلقائياً بمحفظتك) — "
                            f"أو ادفع <b>{_pay_s}</b> بالضبط عبر <b>CryptoBot / TON / Bybit</b>.\n\n"
                        )
                    else:
                        text += (
                            f"\n💡 <b>Tip:</b> Binance BEP20 withdrawal starts at <b>${_bep_min_s}</b> "
                            f"(any extra above the product price auto-saves to your wallet) — "
                            f"or pay exact <b>{_pay_s}</b> via <b>CryptoBot / TON / Bybit</b>.\n\n"
                        )
            else:
                text += "\n"
        else:
            text += "\n"

    if _topup_banner:
        text += f"{_topup_banner}\n\n"

    if answers:
        text += f"{localize('intake.review.instructions')}\n\n"
        for ans in answers:
            if ans.get("field_type") == 'secret':
                val = "********"
            else:
                val = ans.get("value", "") or "—"
            field_match = next((s["field"] for s in steps if s["field"].id == ans.get("field_id")), None)
            label = get_localized_label(field_match.label_i18n, language) if field_match else ans.get("field_key")
            if ans.get("scope") == 'per_unit':
                label = f"[#{ans.get('unit_index')}] {label}"
            text += localize('intake.review.item', label=_html.escape(str(label or "")), value=_html.escape(str(val))) + "\n"

    rows: list[list[InlineKeyboardButton]] = []
    if can_purchase:
        rows.append([InlineKeyboardButton(text=localize("intake.btn.confirm_pay"), callback_data="intake_confirm", style=ButtonStyle.SUCCESS)])

    expand_direct = show_direct_pay or (not can_purchase)
    if not expand_direct:
        rows.append([InlineKeyboardButton(text="💳 Pay Directly / Add Funds", callback_data="intake_direct_pay", style=ButtonStyle.PRIMARY)])
    else:
        grid_provs = []
        for prov in direct_providers:
            if prov["provider_key"] in ("binance_pay", "usdt_bep20"):
                rows.append([
                    InlineKeyboardButton(
                        text=prov["display_name"],
                        callback_data=f"direct_pay:{prov['provider_key']}:{goods_id}",
                        style=ButtonStyle.PRIMARY,
                    )
                ])
            else:
                grid_provs.append(prov)
        row_buf: list[InlineKeyboardButton] = []
        for prov in grid_provs:
            row_buf.append(
                InlineKeyboardButton(
                    text=prov["display_name"],
                    callback_data=f"direct_pay:{prov['provider_key']}:{goods_id}",
                    style=ButtonStyle.PRIMARY if not can_purchase else None,
                )
            )
            if len(row_buf) == 2:
                rows.append(row_buf)
                row_buf = []
        if row_buf:
            rows.append(row_buf)
        _topup_btn_label = localize("btn.replenish")
        if _bonus_badge:
            _topup_btn_label = f"{_topup_btn_label} ({_bonus_badge})"
        rows.append([
            InlineKeyboardButton(
                text=_topup_btn_label,
                callback_data=f"replenish_balance:intake:{goods_id}",
                style=ButtonStyle.SUCCESS if not can_purchase else None,
            )
        ])

    rows.append([InlineKeyboardButton(text=localize("intake.btn.cancel_draft"), callback_data="intake_cancel", style=ButtonStyle.DANGER)])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    await state.update_data(intake_draft_id=draft.id, item_id=goods_id, item_quantity=quantity, csrf_item=item_name)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")
    await state.set_state(None)


@router.callback_query(F.data == "intake_direct_pay")
async def handle_intake_expand_direct_pay(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    data = await state.get_data()
    draft_id = data.get("intake_draft_id")
    item_name = data.get("intake_item_name")
    quantity = int(data.get("intake_quantity") or 1)
    language = data.get("language", "en")
    if not draft_id:
        await safe_edit_or_send(call, localize("intake.draft_invalidated", default="Draft expired or invalid."))
        return
    async with Database().session() as session:
        from bot.database.models.main import CheckoutIntakeDraft
        from sqlalchemy import select
        draft = await session.scalar(select(CheckoutIntakeDraft).where(CheckoutIntakeDraft.id == draft_id, CheckoutIntakeDraft.user_id == call.from_user.id))
        if not draft or draft.status != "pending":
            await safe_edit_or_send(call, localize("intake.draft_invalidated", default="Draft expired or invalid."))
            return
        active_fields = await get_active_product_fields(session, draft.goods_id)
        steps = get_expected_steps(active_fields, quantity)
    await _render_review(call.message, state, draft, steps, language, show_direct_pay=True)


async def start_manual_intake(event: CallbackQuery | Message, state: FSMContext, item_name: str, item_id_str: str, user_id: int, bypass_active_check: bool = False):
    """Entry point for manual product checkout."""
    data = await state.get_data()
    quantity = data.get('item_quantity', 1)
    
    # Store minimal intent
    await state.update_data(
        intake_item_name=item_name,
        intake_item_id_str=item_id_str,
        intake_quantity=quantity,
        intake_applied_promo=data.get('applied_promo')
    )
    
    language = data.get("language", "en")
    

    async with Database().session() as session:
        item_info = await get_item_info_cached(item_name)
        
        if not bypass_active_check:
            from bot.database.models import Order, OrderItem
            from sqlalchemy import select
            
            active_order = await session.scalar(
                select(Order)
                .join(OrderItem, Order.id == OrderItem.order_id)
                .where(
                    Order.user_id == user_id,
                    Order.paid_at.isnot(None),
                    Order.status == 'processing',
                    OrderItem.item_id == item_info['id']
                )
                .limit(1)
            )
            
            if active_order:
                default_msg = f"You already have an order being processed for this product.\n\nOrder: {active_order.public_id}\nStatus: Processing"
                msg = (
                    f"<b>{localize('intake.active_order.title', default='Active Order Found')}</b>\n\n"
                    f"{localize('intake.active_order.body', order_id=active_order.public_id, default=default_msg)}"
                )
                from bot.keyboards.inline import back
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=localize("btn.view_order"), callback_data=f"orders:view:{active_order.id}:a")],
                    [InlineKeyboardButton(text=localize("intake.btn.buy_another", default="Buy Another"), callback_data="intake_buy_another")],
                    [InlineKeyboardButton(text=localize("btn.back", default="Back"), callback_data="shop")]
                ])
                await safe_edit_or_send(event, msg, reply_markup=kb)
                return

        active_fields = await get_active_product_fields(session, item_info['id'])
        
        draft, draft_reason = await get_or_create_draft(session, user_id, item_info['id'], quantity, active_fields)
        await session.commit()
        
        message_obj = event.message if isinstance(event, CallbackQuery) else event

    if draft_reason == 'expired':
        await message_obj.answer(localize("intake.error.expired"))
    elif draft_reason == 'mismatched':
        await message_obj.answer(localize("intake.error.mismatched"))

    if not active_fields:
        # Zero fields edge case: skip intake, go straight to review/payment
        await _render_review(message_obj, state, draft, [], language)
        return

    if draft.current_step == 0 or draft_reason is not None:
        # New draft (or previously started but no questions answered): Jump straight to question 1
        intro_text = get_localized_label(item_info.get("customer_input_intro_i18n"), language)
        await _render_step(message_obj, state, draft, active_fields, quantity, language, is_new=True, item_name=item_name, intro_text=intro_text)
    else:
        # Resume or Start Over
        msg = f"<b>{localize('intake.resume_title')}</b>\n\n{localize('intake.resume_body', product_name=item_name)}"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=localize("intake.btn.resume"), callback_data="intake_start", style=ButtonStyle.PRIMARY)],
            [InlineKeyboardButton(text=localize("intake.btn.start_over"), callback_data="intake_start_over")]
        ])
        await safe_edit_or_send(event, msg, reply_markup=kb)


@router.callback_query(F.data == "intake_buy_another")
async def handle_intake_buy_another(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    data = await state.get_data()
    item_name = data.get('intake_item_name')
    item_id_str = data.get('intake_item_id_str')
    
    if not item_name or not item_id_str:
        from bot.keyboards.inline import back
        await safe_edit_or_send(call, "Session expired.", reply_markup=back("shop"))
        return
        
    try:
        await call.message.delete()
    except Exception:
        pass
        
        
    await start_manual_intake(call, state, item_name, item_id_str, call.from_user.id, bypass_active_check=True)

@router.callback_query(F.data == "intake_start")
async def handle_intake_start(call: CallbackQuery, state: FSMContext):
    from bot.handlers.user.shop_and_goods import delete_product_image_safe
    await delete_product_image_safe(call.bot, call.from_user.id, call.from_user.id)
    await answer_callback_safe(call)
    data = await state.get_data()
    item_name = data.get('intake_item_name')
    quantity = data.get('intake_quantity', 1)
    
    language = data.get("language", "en")
    

    async with Database().session() as session:
        item_info = await get_item_info_cached(item_name)
        active_fields = await get_active_product_fields(session, item_info['id'])
        draft, _ = await get_or_create_draft(session, call.from_user.id, item_info['id'], quantity, active_fields)
        steps = get_expected_steps(active_fields, quantity)
        
    if draft.current_step >= len(steps):
        await _render_review(call.message, state, draft, steps, language)
    else:
        await _render_step(call.message, state, draft, active_fields, quantity, language)


@router.callback_query(F.data == "intake_start_over")
async def handle_intake_start_over(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    data = await state.get_data()
    item_name = data.get('intake_item_name')
    quantity = data.get('intake_quantity', 1)
    
    language = data.get("language", "en")
    
    async with Database().session() as session:
        item_info = await get_item_info_cached(item_name)
        active_fields = await get_active_product_fields(session, item_info['id'])
        from bot.database.models.main import CheckoutIntakeDraft
        from sqlalchemy import update
        from sqlalchemy.sql import func
        from datetime import datetime, timezone
        
        await session.execute(
            update(CheckoutIntakeDraft)
            .where(CheckoutIntakeDraft.user_id == call.from_user.id, CheckoutIntakeDraft.goods_id == item_info['id'], CheckoutIntakeDraft.status == 'pending')
            .values(status='invalidated', invalidated_at=datetime.now(timezone.utc))
        )
        await state.set_state(None) # Clear old FSM context
        draft, _ = await get_or_create_draft(session, call.from_user.id, item_info['id'], quantity, active_fields)
        await session.commit()
        
        intro_text = get_localized_label(item_info.get("customer_input_intro_i18n"), language)
        
    await _render_step(call.message, state, draft, active_fields, quantity, language, is_new=True, item_name=item_name, intro_text=intro_text)


@router.callback_query(F.data == "intake_cancel")
async def handle_intake_cancel(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    
    data = await state.get_data()
    draft_id = data.get('intake_draft_id')
    item_id_str = data.get('intake_item_id_str', '0')
    item_name = data.get('intake_item_name')
    if draft_id:
        async with Database().session() as session:
            from bot.database.models.main import CheckoutIntakeDraft
            from sqlalchemy import select
            from datetime import datetime, timezone
            
            draft = await session.scalar(select(CheckoutIntakeDraft).where(CheckoutIntakeDraft.id == draft_id, CheckoutIntakeDraft.user_id == call.from_user.id))
            if draft and draft.status == 'pending':
                draft.status = 'cancelled'
                draft.cancelled_at = datetime.now(timezone.utc)
                session.add(draft)
                await session.commit()
    
    await state.set_state(None)
    
    if item_name:
        from bot.handlers.user.shop_and_goods import _render_item_page
        await _render_item_page(call, state, item_name, user_id=call.from_user.id)
    else:
        from bot.keyboards.inline import back
        from bot.misc.utils import safe_edit_or_send
        await safe_edit_or_send(call, localize("shop.goods.choose"), reply_markup=back("shop"))


@router.callback_query(F.data == "intake_skip")
async def handle_intake_skip(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    await process_draft_answer(call.message, state, call.from_user.id, "")


@router.callback_query(F.data.startswith("intake_sel:"))
async def handle_intake_select(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    selected_key = call.data.split(":", 1)[1]
    await process_draft_answer(call.message, state, call.from_user.id, selected_key)


@router.message(ManualIntakeStates.WAITING_FOR_ANSWER)
async def handle_intake_text(message: Message, state: FSMContext):
    await process_draft_answer(message, state, message.from_user.id, message.text or "")


async def process_draft_answer(message_or_call_msg, state: FSMContext, user_id: int, answer_text: str):
    data = await state.get_data()
    item_name = data.get('intake_item_name')
    quantity = data.get('intake_quantity', 1)
    draft_id = data.get('intake_draft_id')
    
    language = data.get("language", "en")
    

    async with Database().session() as session:
        from bot.database.models.main import CheckoutIntakeDraft
        from sqlalchemy import select
        draft = await session.scalar(select(CheckoutIntakeDraft).where(CheckoutIntakeDraft.id == draft_id, CheckoutIntakeDraft.user_id == user_id))
        
        if not draft or draft.status != 'pending':
            await state.set_state(None)
            await message_or_call_msg.answer(localize("intake.draft_invalidated"))
            return
            
        item_info = await get_item_info_cached(item_name)
        active_fields = await get_active_product_fields(session, item_info['id'])
        steps = get_expected_steps(active_fields, quantity)
        
        if draft.current_step >= len(steps):
            await _render_review(message_or_call_msg, state, draft, steps, language)
            return
            
        step = steps[draft.current_step]
        field = step["field"]
        
        try:
            validated_val = validate_field_input(field, answer_text)
        except IntakeValidationError as e:
            await message_or_call_msg.answer(localize("intake.invalid_answer", error=str(e)))
            return

        # Enforce unique account identifiers per unit for multi-unit upgrade_account supplier orders
        if field.field_key == "customer_account" and field.scope == "per_unit" and validated_val:
            cur_payload = encryption.decrypt_json(draft.encrypted_payload, draft.encryption_version)
            prev_vals = {
                str(a.get("value") or "").strip().lower()
                for a in (cur_payload.get("answers") or [])
                if a.get("field_key") == "customer_account" and a.get("unit_index") != step["unit_index"]
            }
            if validated_val.strip().lower() in prev_vals:
                dup_err = (
                    "هذا الحساب تم إدخاله مسبقاً لوحدة أخرى. يرجى إدخال حساب مختلف."
                    if language == "ar"
                    else "This account was already entered for another unit. Please enter a different account."
                )
                await message_or_call_msg.answer(localize("intake.invalid_answer", error=dup_err))
                return
            
        question_msg_id = data.get('intake_question_msg_id')
        if question_msg_id:
            try:
                await message_or_call_msg.bot.edit_message_reply_markup(
                    chat_id=message_or_call_msg.chat.id,
                    message_id=question_msg_id,
                    reply_markup=None
                )
            except Exception:
                pass
                
        # Secret message deletion best-effort
        if field.is_sensitive and isinstance(message_or_call_msg, Message):
            try:
                await message_or_call_msg.delete()
            except Exception:
                pass
            
            if field.field_type == 'secret':
                temp_msg = await message_or_call_msg.answer("Password received ✅")
                await asyncio.sleep(1)
                try:
                    await temp_msg.delete()
                except Exception:
                    pass
                
        await save_draft_answer(session, draft, step, validated_val)
        await session.commit()
        
    await _render_step(message_or_call_msg, state, draft, active_fields, quantity, language, item_name=item_name)


@router.callback_query(F.data == "intake_confirm")
async def handle_intake_confirm(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    item_name = data.get('intake_item_name')
    quantity = data.get('intake_quantity', 1)
    promo_code = data.get('intake_applied_promo')
    draft_id = data.get('intake_draft_id')
    
    if not draft_id:
        await answer_callback_safe(call, localize("intake.draft_invalidated", default="Draft expired or invalid."), show_alert=True)
        return
        
    await answer_callback_safe(call, localize("shop.purchase.processing", default="⏳ Processing..."))
    
    # 1. Guard check before buy_item_transaction
    async with Database().session() as session:
        from bot.database.models.main import CheckoutIntakeDraft
        from bot.misc.intake_validator import compute_schema_fingerprint
        from sqlalchemy import select
        from datetime import datetime, timezone
        
        draft = await session.scalar(select(CheckoutIntakeDraft).where(CheckoutIntakeDraft.id == draft_id, CheckoutIntakeDraft.user_id == call.from_user.id))
        
        def _get_start_over_kb():
            return InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=localize("intake.btn.start_over", default="Start Over"), callback_data="intake_start_over")]
            ])

        if not draft or draft.status != 'pending':
            await state.set_state(None)
            await safe_edit_or_send(call, localize("intake.draft_invalidated", default="Draft expired or invalid."), reply_markup=_get_start_over_kb())
            return
            
        now = datetime.now(timezone.utc)
        if ensure_utc(draft.expires_at) <= now:
            draft.status = 'expired'
            draft.invalidated_at = now
            session.add(draft)
            await session.commit()
            await state.set_state(None)
            await safe_edit_or_send(call, localize("intake.error.expired", default="Your saved order information has expired. A new form will be started."), reply_markup=_get_start_over_kb())
            return

        item_info = await get_item_info_cached(item_name)
        active_fields = await get_active_product_fields(session, item_info['id'])
        fingerprint = compute_schema_fingerprint(active_fields)

        if draft.schema_fingerprint != fingerprint or draft.quantity != quantity:
            draft.status = 'invalidated'
            draft.invalidated_at = now
            session.add(draft)
            await session.commit()
            await state.set_state(None)
            await safe_edit_or_send(call, localize("intake.error.mismatched", default="The required product information has changed. A new form will be started."), reply_markup=_get_start_over_kb())
            return
            
        draft_token = draft.public_token
        
        steps = get_expected_steps(active_fields, quantity)
        
        if draft.current_step < len(steps):
            await safe_edit_or_send(call, localize("intake.incomplete", default="Please complete all required fields."))
            return

    success, error_key, details = await buy_item_transaction(
        telegram_id=call.from_user.id,
        item_name=item_name,
        promo_code=promo_code,
        quantity=quantity,
        draft_public_token=draft_token
    )
    
    if success:
        await state.set_state(None)

        # Instant auto-invited slot / completed supplier order -> deliver immediate confirmation + growth rewards!
        if details and details.get("order_status") == "completed" and details.get("delivered_values"):
            import html as _html
            from bot.misc.services.growth_service import process_completed_order_growth

            order_ref = str(details.get("public_order_id") or details.get("order_id") or "")
            vals = details.get("delivered_values") or []
            body = "\n\n".join(_html.escape(str(v)) for v in vals)
            msg = (
                f"✅ <b>Order Completed · <code>{_html.escape(order_ref)}</code></b>\n\n"
                f"🛍 <b>Product:</b> {_html.escape(str(details.get('item_name') or item_name))}\n"
                f"💰 <b>Total:</b> <code>${float(details.get('total') or 0):.2f} {details.get('currency') or 'USD'}</code>\n\n"
                f"<blockquote>{body}</blockquote>"
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=localize("btn.view_order", default="📄 View Order"), callback_data=f"orders:view:{details.get('order_id')}:r", style=ButtonStyle.PRIMARY)],
                [
                    InlineKeyboardButton(text=localize("btn.support", default="🆘 Support"), callback_data=f"support_order:{order_ref}"),
                    InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
                ],
            ])
            await safe_edit_or_send(call, msg, reply_markup=kb, parse_mode="HTML")
            await process_completed_order_growth(
                call.bot,
                user_id=call.from_user.id,
                order_id=details.get("order_id"),
                paid_amount=details.get("total") or details.get("price") or "0.00",
                item_id=details.get("item_id"),
                product_name=str(details.get("item_name") or item_name),
                quantity=int(details.get("quantity") or quantity),
                currency=str(details.get("currency") or "USD"),
                payment_label="Wallet · Instant",
                buyer_first_name=getattr(call.from_user, "first_name", None),
                buyer_username=getattr(call.from_user, "username", None),
            )
            return

        from bot.handlers.user.orders import render_order_receipt
        async with Database().session() as receipt_session:
            msg, kb = await render_order_receipt(receipt_session, details.get('order_id'))
        await safe_edit_or_send(call, msg, reply_markup=kb)
    else:
        if error_key == "supplier_temporarily_unavailable":
            from bot.i18n.main import current_locale
            from bot.keyboards.inline import back as _back_kb
            is_ar = (current_locale.get() or data.get("language") or "en") == "ar"
            polite_msg = (
                "⏳ <b>جاري إعادة توفير هذا المنتج حالياً!</b>\n\n"
                "✅ لم يتم خصم أي مبلغ من رصيدك (تمت إعادة المبلغ بالكامل لمحفظتك).\n"
                "🔔 أضفناك تلقائياً لقائمة الإشعارات وسنبلغك فوراً أول ما يتوفر مرة أخرى!"
                if is_ar
                else "⏳ <b>This product is temporarily being restocked!</b>\n\n"
                "✅ Your wallet balance has been kept completely safe.\n"
                "🔔 We added you to our priority alert list and will notify you the moment it's back!"
            )
            await state.set_state(None)
            await safe_edit_or_send(call, polite_msg, reply_markup=_back_kb("shop"), parse_mode="HTML")
            return
        err_lower = str(error_key or "").lower()
        if "balance" in err_lower or "insufficient" in err_lower or "funds" in err_lower:
            language = data.get("language", "en")
            await _render_review(call.message, state, draft, steps, language, show_direct_pay=True)
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=localize("btn.replenish"), callback_data="replenish_balance", style=ButtonStyle.SUCCESS)],
            [InlineKeyboardButton(text=localize("intake.btn.resume", default="Resume Order"), callback_data="intake_start", style=ButtonStyle.PRIMARY)],
        ])
        await safe_edit_or_send(call, localize(error_key, default=f"Error: {error_key}"), reply_markup=kb)
