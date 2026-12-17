"""Phase 8B User Bot Handlers: Automated SMM Service Checkout (Link -> Quantity -> Confirm -> Submit)."""

from __future__ import annotations

from decimal import Decimal
import html

from aiogram import F, Router
from aiogram.enums import ButtonStyle
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.database.methods import check_user_cached
from bot.i18n import localize
from bot.i18n.main import get_locale
from bot.misc.services.smm_service import (
    calculate_smm_cost,
    get_smm_mapping_for_item,
    place_smm_order,
)
from bot.misc.utils import answer_callback_safe, safe_edit_or_send

router = Router()

_INFLIGHT_SMM_USERS: set[int] = set()


def _is_ar() -> bool:
    return get_locale() == "ar"


def _tr(en: str, ar: str) -> str:
    return ar if _is_ar() else en


class SmmCheckoutStates(StatesGroup):
    waiting_link = State()
    waiting_quantity = State()


def _smm_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_tr("❌ Cancel", "❌ إلغاء"),
                    callback_data="smm_cancel",
                    style=ButtonStyle.DANGER,
                )
            ]
        ]
    )


async def start_smm_checkout(event: CallbackQuery | Message, state: FSMContext, smm_mapping: dict) -> None:
    """Entry point called from continue_product_checkout when a product is mapped to an SMM service."""
    if isinstance(event, CallbackQuery):
        await answer_callback_safe(event)

    await state.update_data(
        smm_item_id=smm_mapping["item_id"],
        smm_item_name=smm_mapping["item_name"],
        smm_price_per_1000=str(smm_mapping["price_per_1000"]),
        smm_min_qty=smm_mapping["min_quantity"],
        smm_max_qty=smm_mapping["max_quantity"],
    )
    await state.set_state(SmmCheckoutStates.waiting_link)

    text = _tr(
        (
            f"🚀 <b>{html.escape(smm_mapping['item_name'])}</b>\n\n"
            f"💵 <b>Price:</b> <code>${smm_mapping['price_per_1000']}</code> / 1,000\n"
            f"🔢 <b>Limits:</b> {smm_mapping['min_quantity']:,} – {smm_mapping['max_quantity']:,}\n\n"
            f"🔗 <b>Step 1/2:</b> Send the target <b>Link or Username</b>:"
        ),
        (
            f"🚀 <b>{html.escape(smm_mapping['item_name'])}</b>\n\n"
            f"💵 <b>السعر:</b> <code>${smm_mapping['price_per_1000']}</code> / 1,000\n"
            f"🔢 <b>الحدود:</b> {smm_mapping['min_quantity']:,} – {smm_mapping['max_quantity']:,}\n\n"
            f"🔗 <b>الخطوة 1/2:</b> أرسل <b>الرابط أو اسم الحساب</b> المطلوب:"
        ),
    )
    await safe_edit_or_send(event, text, reply_markup=_smm_cancel_kb(), parse_mode="HTML")


@router.callback_query(F.data == "smm_cancel")
async def smm_cancel_handler(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await answer_callback_safe(call, _tr("Cancelled.", "تم الإلغاء."))
    await safe_edit_or_send(
        call,
        _tr("❌ Order cancelled.", "❌ تم إلغاء الطلب."),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=localize("btn.shop"), callback_data="shop")],
                [InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu")],
            ]
        ),
    )


def _smm_qty_presets_kb(min_qty: int, max_qty: int) -> InlineKeyboardMarkup:
    presets = [q for q in (100, 500, 1000, 2500, 5000, 10000) if min_qty <= q <= max_qty]
    if min_qty not in presets:
        presets.insert(0, min_qty)
    rows = []
    row = []
    for q in presets[:6]:
        row.append(InlineKeyboardButton(text=f"🔢 {q:,}", callback_data=f"smm_qty:{q}", style=ButtonStyle.PRIMARY))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(
                text=_tr(f"✏️ Custom Quantity (up to {max_qty:,})", f"✏️ كمية مخصصة (حتى {max_qty:,})"),
                callback_data="smm_custom_qty",
                style=ButtonStyle.SUCCESS,
            )
        ]
    )
    rows.append([InlineKeyboardButton(text=_tr("❌ Cancel", "❌ إلغاء"), callback_data="smm_cancel", style=ButtonStyle.DANGER)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render_smm_summary(event: Message | CallbackQuery, state: FSMContext, qty: int) -> None:
    data = await state.get_data()
    item_id = int(data["smm_item_id"])
    item_name = str(data.get("smm_item_name", "SMM Service"))
    link = str(data.get("smm_target_link", ""))
    price_per_1000 = Decimal(str(data.get("smm_price_per_1000", "0")))
    total_cost = calculate_smm_cost(price_per_1000, qty)

    await state.update_data(smm_quantity=qty, smm_total_cost=str(total_cost))

    user = await check_user_cached(event.from_user.id)
    user_balance = Decimal(str(user.get("balance", 0) if user else 0)).quantize(Decimal("0.01"))

    buttons = []
    if user_balance >= total_cost:
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"✅ Confirm & Pay ${total_cost}",
                    callback_data=f"smm_confirm:{item_id}",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    else:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="💳 Add Funds to Wallet",
                    callback_data="replenish_balance",
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(
                text="❌ Cancel",
                callback_data="smm_cancel",
                style=ButtonStyle.DANGER,
            )
        ]
    )

    summary = (
        f"📋 <b>SMM Order Summary</b>\n\n"
        f"📦 <b>Service:</b> {html.escape(item_name)}\n"
        f"🔗 <b>Link:</b> <code>{html.escape(link)}</code>\n"
        f"🔢 <b>Quantity:</b> {qty:,}\n"
        f"💵 <b>Total Cost:</b> <code>${total_cost}</code>\n"
        f"💰 <b>Your Balance:</b> <code>${user_balance}</code>"
    )
    if user_balance < total_cost:
        summary += "\n\n⚠️ <i>Insufficient balance. Please top up your wallet first.</i>"

    await safe_edit_or_send(event, summary, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.message(SmmCheckoutStates.waiting_link, F.text)
async def smm_receive_link(message: Message, state: FSMContext):
    link = (message.text or "").strip()
    if len(link) < 3 or len(link) > 1000:
        await message.answer("⚠️ Please send a valid link or username (3–1000 chars).", reply_markup=_smm_cancel_kb())
        return

    data = await state.get_data()
    min_qty = int(data.get("smm_min_qty", 10))
    max_qty = int(data.get("smm_max_qty", 100000))
    price_per_1000 = data.get("smm_price_per_1000", "0")

    await state.update_data(smm_target_link=link)
    await state.set_state(SmmCheckoutStates.waiting_quantity)

    await message.answer(
        f"✅ Link saved: <code>{html.escape(link)}</code>\n\n"
        f"🔢 <b>Step 2/2:</b> Choose a preset quantity below or type any custom number\n"
        f"(Min: <b>{min_qty:,}</b> | Max: <b>{max_qty:,}</b> | Rate: <b>${price_per_1000}</b> / 1,000):",
        parse_mode="HTML",
        reply_markup=_smm_qty_presets_kb(min_qty, max_qty),
    )


@router.callback_query(SmmCheckoutStates.waiting_quantity, F.data == "smm_custom_qty")
async def smm_custom_qty_prompt(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    min_qty = int(data.get("smm_min_qty", 10))
    max_qty = int(data.get("smm_max_qty", 100000))
    await answer_callback_safe(call)
    await call.message.answer(
        f"✏️ <b>Type your custom quantity now</b> (any number between <b>{min_qty:,}</b> and <b>{max_qty:,}</b>) and send it:",
        parse_mode="HTML",
        reply_markup=_smm_cancel_kb(),
    )


@router.callback_query(SmmCheckoutStates.waiting_quantity, F.data.startswith("smm_qty:"))
async def smm_select_preset_quantity(call: CallbackQuery, state: FSMContext):
    raw = call.data.split(":", 1)[1]
    if not raw.isdigit():
        await answer_callback_safe(call, "Invalid quantity.", show_alert=True)
        return
    qty = int(raw)
    await answer_callback_safe(call)
    await _render_smm_summary(call, state, qty)


@router.message(SmmCheckoutStates.waiting_quantity, F.text)
async def smm_receive_quantity(message: Message, state: FSMContext):
    raw = (message.text or "").strip().replace(",", "")
    if not raw.isdigit():
        await message.answer("⚠️ Please enter a whole number for quantity.", reply_markup=_smm_cancel_kb())
        return

    qty = int(raw)
    data = await state.get_data()
    min_qty = int(data.get("smm_min_qty", 10))
    max_qty = int(data.get("smm_max_qty", 100000))
    if qty < min_qty or qty > max_qty:
        await message.answer(
            f"⚠️ Quantity must be between <b>{min_qty:,}</b> and <b>{max_qty:,}</b>.",
            parse_mode="HTML",
            reply_markup=_smm_qty_presets_kb(min_qty, max_qty),
        )
        return

    await _render_smm_summary(message, state, qty)


@router.callback_query(F.data.startswith("smm_confirm:"))
async def smm_confirm_order(call: CallbackQuery, state: FSMContext):
    user_id = call.from_user.id
    if user_id in _INFLIGHT_SMM_USERS:
        await answer_callback_safe(call, _tr("Processing your order...", "جاري معالجة طلبك..."))
        return

    data = await state.get_data()
    item_id = data.get("smm_item_id")
    link = data.get("smm_target_link")
    qty = data.get("smm_quantity")

    if not item_id or not link or not qty:
        await answer_callback_safe(call, "Session expired. Please select the service again.", show_alert=True)
        await state.clear()
        return

    _INFLIGHT_SMM_USERS.add(user_id)
    try:
        # Clear FSM checkout state BEFORE external SMM provider HTTP call to prevent double-tap duplicate orders
        await state.clear()

        # Verify mapping is still active
        mapping = await get_smm_mapping_for_item(int(item_id))
        if not mapping:
            await answer_callback_safe(call, "This SMM service is no longer available.", show_alert=True)
            return

        ok, msg, details = await place_smm_order(
            user_id=user_id,
            item_id=int(item_id),
            target_link=str(link),
            quantity=int(qty),
        )
    finally:
        _INFLIGHT_SMM_USERS.discard(user_id)
    await answer_callback_safe(call)

    if not ok and details and details.get("provider_error"):
        # Notify the shop owner immediately on Telegram (e.g. provider out of funds!)
        from bot.misc.env import EnvKeys
        try:
            owner_alert = (
                f"🚨 <b>SMM Provider Order Failed</b>\n\n"
                f"🧾 <b>Order:</b> <code>{html.escape(str(details.get('public_id', '-')))}</code>\n"
                f"👤 <b>Customer:</b> <code>{call.from_user.id}</code>\n"
                f"📦 <b>Service:</b> {html.escape(str(details.get('item_name', '-')))} (×{qty})\n"
                f"🏢 <b>Provider:</b> {html.escape(str(details.get('provider_name', '-')))}\n"
                f"⚠️ <b>Provider Error:</b> <code>{html.escape(str(details.get('provider_error', '-')))}</code>\n"
                f"💰 <b>Auto-Refunded to Customer:</b> <code>${details.get('refunded', '0.00')}</code>\n\n"
                f"👉 <i>Please check your provider balance in SMM Center!</i>"
            )
            await call.bot.send_message(EnvKeys.OWNER_ID, owner_alert, parse_mode="HTML")
        except Exception:
            pass

    if ok and details:
        from bot.database.methods.cache_utils import safe_create_task
        from bot.misc.env import EnvKeys
        from bot.misc.services.owner_alerts import notify_owner_new_order
        safe_create_task(
            notify_owner_new_order(
                buyer_id=user_id,
                product_name=str(details["item_name"]),
                quantity=int(details["quantity"]),
                total_amount=details["total_cost"],
                currency=EnvKeys.PAY_CURRENCY or "USD",
                order_ref=str(details["public_id"]),
                payment_label="💳 Wallet · SMM",
                fulfillment_mode="smm",
                buyer_first_name=getattr(call.from_user, "first_name", None),
                buyer_username=getattr(call.from_user, "username", None),
                extra_note=(
                    f"🔗 <b>Target:</b> <code>{html.escape(str(details['target_link'])[:160])}</code>\n"
                    f"🆔 <b>Provider Ref:</b> <code>{html.escape(str(details['provider_order_id']))}</code>"
                ),
                bot=call.bot,
            )
        )
        text = (
            f"✅ <b>{html.escape(msg)}</b>\n\n"
            f"🧾 <b>Order ID:</b> <code>{html.escape(details['public_id'])}</code>\n"
            f"🆔 <b>Provider Ref:</b> <code>{html.escape(details['provider_order_id'])}</code>\n"
            f"📦 <b>Service:</b> {html.escape(details['item_name'])}\n"
            f"🔗 <b>Link:</b> <code>{html.escape(details['target_link'])}</code>\n"
            f"🔢 <b>Quantity:</b> {details['quantity']}\n"
            f"💵 <b>Charged:</b> <code>${details['total_cost']}</code>\n\n"
            f"🔔 <i>We'll notify you automatically when it completes (or auto-refund if canceled/partial).</i>"
        )
    else:
        prefix = "⏳" if (details and details.get("provider_error")) else "❌"
        text = f"{prefix} <b>{html.escape(msg)}</b>"

    await safe_edit_or_send(
        call,
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🛒 Shop", callback_data="shop")],
                [InlineKeyboardButton(text="🏠 Home", callback_data="back_to_menu")],
            ]
        ),
    )
