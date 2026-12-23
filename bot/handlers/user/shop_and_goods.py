import re
from bot.misc.utils import answer_callback_safe
from decimal import Decimal
from functools import partial

from aiogram import Router, F
from aiogram.enums import ButtonStyle
from aiogram.types import CallbackQuery, Message, InputMediaPhoto
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Filter

from bot.database.methods import (
    get_bought_item_info, check_value, query_categories, query_user_bought_items, get_item_info_cached,
    select_item_values_amount_cached
)
from bot.database.methods.read import (
    get_item_avg_rating, has_purchased_item, validate_promo_for_item,
    get_user_review, get_item_info,
    get_store_settings, get_category_by_id,
)
from bot.database.methods.create import create_review
from bot.database.methods.lazy_queries import query_item_reviews
from bot.database.methods.transactions import redeem_balance_promo
from bot.database.methods.audit import log_audit
from bot.misc.utils import safe_edit_or_send
from bot.misc.validators import sanitize_html
from bot.keyboards import item_info, back, lazy_paginated_keyboard
from bot.keyboards.inline import simple_buttons, rating_keyboard
from bot.i18n import localize
from bot.misc import EnvKeys, LazyPaginator
from bot.misc.brand_icons import (
    format_brand_icon_html,
    match_brand_icon,
    resolve_category_brand_emoji,
    resolve_item_brand_emoji,
)
from bot.misc.metrics import get_metrics
from bot.states import ShopStates
from bot.states.review_state import ReviewFSM
from bot.states.promo_state import PromoFSM

router = Router()


# --- Product Image Registry ---

from bot.logger_mesh import logger
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

product_image_registry: dict[tuple[int, int], int] = {}

async def store_product_image_message(chat_id: int, user_id: int, message_id: int) -> None:
    logger.info(f"Storing product image message_id {message_id} for user {user_id} in chat {chat_id}")
    product_image_registry[(chat_id, user_id)] = message_id

async def delete_product_image_safe(bot, chat_id: int, user_id: int) -> None:
    image_message_id = product_image_registry.get((chat_id, user_id))
    if not image_message_id:
        return

    try:
        await bot.delete_message(chat_id=chat_id, message_id=image_message_id)
        logger.info(f"Successfully deleted product image message_id {image_message_id}")
    except TelegramBadRequest as e:
        logger.warning(f"TelegramBadRequest deleting product image message_id {image_message_id}: {e}")
    except TelegramForbiddenError as e:
        logger.warning(f"TelegramForbiddenError deleting product image message_id {image_message_id}: {e}")
    finally:
        product_image_registry.pop((chat_id, user_id), None)


# --- Shared helper: render item page ---

async def _render_item_page(target, state: FSMContext, item_name: str, back_data: str = None, user_id: int = None, send_new: bool = False):
    """
    Render the item detail page for quantity selection.
    """
    data = await state.get_data()
    if not back_data:
        back_data = data.get('item_back_data', 'gp_0')

    current_quantity = data.get('item_quantity', 1)

    item_info_data = await get_item_info_cached(item_name)
    if not item_info_data or not item_info_data.get("is_enabled", True):
        if isinstance(target, CallbackQuery):
            await target.answer(localize("shop.item.not_found"), show_alert=True)
        else:
            await target.answer(localize("shop.item.not_found"))
        return

    quantity = await select_item_values_amount_cached(item_name)
    has_infinite = await check_value(item_name)
    stock = -1 if has_infinite else quantity

    if stock == 0:
        quantity_line = localize("shop.out_of_stock")
    else:
        quantity_line = (
            localize("shop.unlimited_stock")
            if has_infinite
            else localize("shop.available_stock", stock=quantity)
        )

    reviews_enabled = EnvKeys.REVIEWS_ENABLED == "1"
    avg_rating = None
    review_count_val = 0

    if reviews_enabled:
        avg_rating = await get_item_avg_rating(item_name)
        review_count_val = await query_item_reviews(item_name, count_only=True)

    from bot.misc.pricing import calculate_order_pricing, format_bulk_tiers_block, resolve_tiered_unit_price
    from bot.misc.services.followup_worker import get_active_direct_offer_for_user_item
    from bot.misc.services.sale_service import get_item_sale_pricing
    from bot.i18n.main import get_locale as _get_loc

    user_identifier = user_id
    if not user_identifier and hasattr(target, 'from_user'):
        user_identifier = target.from_user.id

    item_id = data.get('item_id') or item_info_data.get('id')
    from bot.misc.services.digital_supplier_service import get_supplier_product_constraints
    sup_constraints = await get_supplier_product_constraints(int(item_id)) if item_id else {}
    fixed_qty = sup_constraints.get("quantity_fixed")
    if fixed_qty and current_quantity != int(fixed_qty):
        current_quantity = int(fixed_qty)
        await state.update_data(item_quantity=current_quantity)
    if sup_constraints.get("unlimited_stock") and stock > 0:
        has_infinite = True
        stock = -1
        quantity_line = localize("shop.unlimited_stock")

    base_unit_price = Decimal(str(item_info_data["price"]))
    raw_tiers = item_info_data.get("price_tiers")
    tiered_unit_price, active_tier = resolve_tiered_unit_price(base_unit_price, raw_tiers, current_quantity)
    sale_info = await get_item_sale_pricing(item_id, item_info_data.get("category_id"), tiered_unit_price)
    unit_price = sale_info["effective_price"]
    total_price = (unit_price * current_quantity).quantize(Decimal("0.01"))
    is_ar_item = _get_loc() == "ar"
    cur_sym = "$" if (EnvKeys.PAY_CURRENCY or "USD").upper() in ("USD", "USDT") else f"{EnvKeys.PAY_CURRENCY} "
    has_bulk_discount = tiered_unit_price < base_unit_price

    # Auto-detect & keep active Special Direct Price offer for this user + product so it NEVER vanishes on Back!
    direct_offer_discount = Decimal("0.00")
    direct_offer_total = total_price
    if user_identifier and item_id and (not sale_info["has_sale"] or sale_info["allow_promo_stacking"]):
        active_offer = await get_active_direct_offer_for_user_item(int(user_identifier), int(item_id))
        if active_offer:
            if not data.get("applied_promo") or data.get("applied_promo_silent"):
                await state.update_data(applied_promo=active_offer["code"], applied_promo_silent=True)
            _, direct_offer_discount, direct_offer_total = calculate_order_pricing(
                unit_price, current_quantity, active_offer["discount_type"], active_offer["discount_value"]
            )

    bulk_tiers_block = format_bulk_tiers_block(
        base_unit_price,
        raw_tiers,
        quantity=current_quantity,
        currency=EnvKeys.PAY_CURRENCY or "USD",
        locale="ar" if is_ar_item else "en",
        sale_percent=sale_info["discount_percent"] if sale_info["has_sale"] else None,
    )

    if direct_offer_discount > Decimal("0.00"):
        orig_tot_s = f"{cur_sym}{total_price:,.2f}"
        new_tot_s = f"{cur_sym}{direct_offer_total:,.2f}"
        save_s = f"{cur_sym}{direct_offer_discount:,.2f}"
        unit_s = f"{cur_sym}{unit_price:,.2f}"
        if is_ar_item:
            if current_quantity == 1:
                price_line = (
                    f"🏷️ <b>سعرك الخاص:</b> <s>{orig_tot_s}</s> ➜ <b>{new_tot_s}</b>\n"
                    f"{quantity_line}\n"
                    f"🔢 <b>الكمية المختارة:</b> {current_quantity}\n"
                    f"💰 <b>الإجمالي:</b> <b>{new_tot_s}</b>"
                )
            else:
                price_line = (
                    f"💵 <b>سعر الحبة:</b> <code>{unit_s}</code>  (🏷️ خصمك الخاص: <b>-{save_s}</b>)\n"
                    f"{quantity_line}\n"
                    f"🔢 <b>الكمية المختارة:</b> {current_quantity}\n"
                    f"💰 <b>الإجمالي:</b> <s>{orig_tot_s}</s> ➜ <b>{new_tot_s}</b>"
                )
        else:
            if current_quantity == 1:
                price_line = (
                    f"🏷️ <b>Your Special Price:</b> <s>{orig_tot_s}</s> ➜ <b>{new_tot_s}</b>\n"
                    f"{quantity_line}\n"
                    f"🔢 <b>Selected Quantity:</b> {current_quantity}\n"
                    f"💰 <b>Total:</b> <b>{new_tot_s}</b>"
                )
            else:
                price_line = (
                    f"💵 <b>Unit Price:</b> <code>{unit_s}</code>  (🏷️ Special Offer: <b>-{save_s}</b>)\n"
                    f"{quantity_line}\n"
                    f"🔢 <b>Selected Quantity:</b> {current_quantity}\n"
                    f"💰 <b>Total:</b> <s>{orig_tot_s}</s> ➜ <b>{new_tot_s}</b>"
                )
    elif sale_info["has_sale"]:
        from bot.misc.ui_theme import SALE_FIRE_HTML
        pct_s = sale_info["percent_str"]
        orig_ref = base_unit_price if has_bulk_discount else sale_info["base_price"]
        orig_s = f"{cur_sym}{orig_ref:,.2f}"
        eff_s = f"{cur_sym}{unit_price:,.2f}"
        tot_s = f"{cur_sym}{total_price:,.2f}"
        if is_ar_item:
            tag = f"{SALE_FIRE_HTML} عرض (-{pct_s}%) + ⭐ جملة" if has_bulk_discount else f"{SALE_FIRE_HTML} عرض خاص (-{pct_s}%)"
            sale_hdr = f"<b>{tag}:</b> <s>{orig_s}</s> ➜ <b>{eff_s}</b>"
            if sale_info.get("ends_at"):
                sale_hdr += f"\n⏳ <i>ينتهي:</i> <code>{sale_info['ends_at'].strftime('%Y-%m-%d %H:%M UTC')}</code>"
            price_line = (
                f"{sale_hdr}\n"
                f"{quantity_line}\n"
                f"🔢 <b>الكمية المختارة:</b> {current_quantity}\n"
                f"💰 <b>الإجمالي:</b> <b>{tot_s}</b>"
            )
        else:
            tag = f"{SALE_FIRE_HTML} Flash Sale (-{pct_s}%) + ⭐ Bulk" if has_bulk_discount else f"{SALE_FIRE_HTML} Flash Sale (-{pct_s}% OFF)"
            sale_hdr = f"<b>{tag}:</b> <s>{orig_s}</s> ➜ <b>{eff_s}</b>"
            if sale_info.get("ends_at"):
                sale_hdr += f"\n⏳ <i>Ends:</i> <code>{sale_info['ends_at'].strftime('%Y-%m-%d %H:%M UTC')}</code>"
            price_line = (
                f"{sale_hdr}\n"
                f"{quantity_line}\n"
                f"🔢 <b>Selected Quantity:</b> {current_quantity}\n"
                f"💰 <b>Total:</b> <b>{tot_s}</b>"
            )
    elif has_bulk_discount:
        orig_s = f"{cur_sym}{base_unit_price:,.2f}"
        eff_s = f"{cur_sym}{unit_price:,.2f}"
        tot_s = f"{cur_sym}{total_price:,.2f}"
        if is_ar_item:
            price_line = (
                f"⭐ <b>سعر الجملة:</b> <s>{orig_s}</s> ➜ <b>{eff_s}</b> للحبة\n"
                f"{quantity_line}\n"
                f"🔢 <b>الكمية المختارة:</b> {current_quantity}\n"
                f"💰 <b>الإجمالي:</b> <b>{tot_s}</b>"
            )
        else:
            price_line = (
                f"⭐ <b>Bulk Price:</b> <s>{orig_s}</s> ➜ <b>{eff_s}</b> each\n"
                f"{quantity_line}\n"
                f"🔢 <b>Selected Quantity:</b> {current_quantity}\n"
                f"💰 <b>Total:</b> <b>{tot_s}</b>"
            )
    else:
        price_line = (
            localize("shop.unit_price", price=unit_price, currency=EnvKeys.PAY_CURRENCY) + "\n" +
            f"{quantity_line}\n" +
            localize("shop.selected_quantity", quantity=current_quantity) + "\n" +
            localize("shop.total", total=total_price, currency=EnvKeys.PAY_CURRENCY)
        )
    from bot.misc.services.smm_service import get_smm_mapping_for_item
    smm_mapping = await get_smm_mapping_for_item(int(item_id)) if item_id else None

    if smm_mapping:
        from aiogram.enums import ButtonStyle
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from bot.i18n.main import get_locale

        is_ar = get_locale() == "ar"
        if is_ar:
            price_line = (
                f"💵 <b>السعر:</b> <code>{unit_price} {EnvKeys.PAY_CURRENCY}</code> / 1,000\n"
                f"🔢 <b>الكمية:</b> {smm_mapping['min_quantity']:,} – {smm_mapping['max_quantity']:,}\n"
                f"⚡ <b>التنفيذ:</b> تلقائي فوري"
            )
            order_btn_text = "🚀 اطلب الآن (الرابط والكمية)"
        else:
            price_line = (
                f"💵 <b>Price:</b> <code>{unit_price} {EnvKeys.PAY_CURRENCY}</code> / 1,000\n"
                f"🔢 <b>Limits:</b> {smm_mapping['min_quantity']:,} – {smm_mapping['max_quantity']:,}\n"
                f"⚡ <b>Delivery:</b> Instant Automated"
            )
            order_btn_text = "🚀 Order Now (Link & Quantity)"

        kb_rows = [
            [
                InlineKeyboardButton(
                    text=order_btn_text,
                    callback_data=f"checkout:{item_id}",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(text=localize("btn.back"), callback_data=back_data),
                InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu"),
            ],
        ]
        markup = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    else:
        has_active_sub = False
        if stock == 0 and user_identifier and item_id:
            from bot.database.methods.restock_subscriptions import is_restock_subscription_active
            has_active_sub = await is_restock_subscription_active(user_identifier, item_id)

        markup = item_info(
            item_name, back_data,
            avg_rating=avg_rating, review_count=review_count_val,
            has_purchased=False, applied_promo=None,
            reviews_enabled=reviews_enabled, quantity=current_quantity,
            stock=stock, item_id=item_id,
            has_active_restock_sub=has_active_sub,
            fixed_quantity=fixed_qty,
        )

    from bot.i18n.dynamic import get_localized_field
    from bot.database.methods.read import get_category_icon_map
    from aiogram.types import LinkPreviewOptions
    import re as _re

    loc_item_name = get_localized_field(item_info_data, "name") or item_name
    loc_item_desc = (get_localized_field(item_info_data, "description") or item_info_data.get('description', '') or '').strip()

    item_eid = str(item_info_data.get("icon_custom_emoji_id") or "").strip()
    if not item_eid.isdigit():
        item_eid = match_brand_icon(item_name, item_info_data.get("name_en"), item_info_data.get("name_ar")) or ""
    if not item_eid.isdigit() and item_info_data.get("category_id"):
        _c_map = await get_category_icon_map([item_info_data.get("category_id")])
        item_eid = _c_map.get(int(item_info_data["category_id"]), "")
    item_icon_html = format_brand_icon_html(item_eid, "📦")

    text_lines = [
        f"{item_icon_html} <b>{loc_item_name}</b>",
    ]
    if bulk_tiers_block and not smm_mapping:
        text_lines.append("")
        text_lines.append(bulk_tiers_block)
    text_lines.extend([
        "",
        f"<blockquote>{price_line}</blockquote>",
    ])
    if loc_item_desc:
        text_lines.append("")
        text_lines.append(loc_item_desc)
    if reviews_enabled and avg_rating is not None:
        text_lines.append("")
        text_lines.append(localize("review.avg_rating", rating=avg_rating, count=review_count_val))

    text = "\n".join(text_lines)

    # Enable rich YouTube / video preview player cleanly at the bottom of the product card when description has a video/link!
    yt_match = _re.search(r"https?://(?:www\.)?(?:youtu\.be/|youtube\.com/watch\?v=|youtube\.com/shorts/)[^\s<>\"']+", loc_item_desc)
    any_url_match = yt_match or _re.search(r"https?://[^\s<>\"']+", loc_item_desc)
    if yt_match:
        item_link_preview = LinkPreviewOptions(
            is_disabled=False,
            url=yt_match.group(0),
            prefer_large_media=True,
            show_above_text=False,
        )
    elif any_url_match:
        item_link_preview = LinkPreviewOptions(
            is_disabled=False,
            url=any_url_match.group(0),
            prefer_small_media=True,
            show_above_text=False,
        )
    else:
        item_link_preview = LinkPreviewOptions(is_disabled=True)

    async def _send_photo():
        image_path = item_info_data.get('image_path')
        import logging
        from bot.misc.utils import resolve_product_image_path

        full_path = resolve_product_image_path(image_path)
        logging.info(f"Image display requested for Goods ID {item_id}. Reference exists: {bool(image_path)}. Resolution succeeded: {bool(full_path)}.")

        if not full_path:
            return

        from aiogram.types import FSInputFile

        bot = getattr(target, "bot", None)
        if hasattr(target, "message"):
            chat_id = target.message.chat.id
            user_id = target.from_user.id
            send_method = target.message.answer_photo
        else:
            chat_id = target.chat.id
            user_id = target.from_user.id
            send_method = target.answer_photo

        if not bot:
            return

        try:
            await delete_product_image_safe(bot, chat_id, user_id)
            photo_msg = await send_method(FSInputFile(full_path))
            await store_product_image_message(chat_id, user_id, photo_msg.message_id)
            return True
        except TelegramBadRequest as e:
            import logging
            logging.warning(f"Failed to send product image for item ID {item_id}: {e}. Falling back to text-only.")
            await delete_product_image_safe(bot, chat_id, user_id)
            return False

    from bot.misc.utils import _send_with_emoji_fallback
    try:
        if send_new:
            success = await _send_photo()
            if hasattr(target, 'message'):
                await _send_with_emoji_fallback(target.bot, target.message.chat.id, text, reply_markup=markup, parse_mode="HTML", link_preview_options=item_link_preview)
            else:
                await _send_with_emoji_fallback(target.bot, target.chat.id, text, reply_markup=markup, parse_mode="HTML", link_preview_options=item_link_preview)
        elif hasattr(target, 'message') and hasattr(target.message, 'edit_text'):
            # Check if we transitioned into this item page
            state_data = await state.get_data()
            if state_data.get('image_sent_for') != item_name:
                has_image = False
                image_path = item_info_data.get('image_path')
                if image_path:
                    from bot.misc.utils import resolve_product_image_path
                    full_path = resolve_product_image_path(image_path)
                    if full_path:
                        has_image = True

                if has_image:
                    try:
                        await target.message.delete()
                    except Exception:
                        pass
                    success = await _send_photo()
                    if success:
                        await state.update_data(image_sent_for=item_name)
                        await _send_with_emoji_fallback(target.bot, target.message.chat.id, text, reply_markup=markup, parse_mode="HTML", link_preview_options=item_link_preview)
                    else:
                        await state.update_data(image_sent_for=item_name)
                        await safe_edit_or_send(target, text, reply_markup=markup, link_preview_options=item_link_preview)
                else:
                    await state.update_data(image_sent_for=item_name)
                    await safe_edit_or_send(target, text, reply_markup=markup, link_preview_options=item_link_preview)
            else:
                await safe_edit_or_send(target, text, reply_markup=markup, link_preview_options=item_link_preview)
        else:
            await _send_with_emoji_fallback(target.bot, target.chat.id, text, reply_markup=markup, parse_mode="HTML", link_preview_options=item_link_preview)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


# --- Shop / categories / items ---

from bot.database.methods.lazy_queries import check_category_has_subcategories, get_category_parent_id

@router.callback_query(F.data == "shop")
async def shop_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    from bot.handlers.user.main import delete_main_menu_hero_safe
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)
    """
    Show list of shop top-level categories.
    """
    metrics = get_metrics()
    if metrics:
        metrics.track_conversion("purchase_funnel", "view_shop", call.from_user.id)

    await _render_category_page(call, state, parent_id=None, page=0)


@router.callback_query(F.data.startswith('cpage:'))
async def navigate_categories(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    """
    Pagination across shop categories.
    Format: cpage:{parent_id_or_None}:{page}
    """
    parts = call.data.split(':')
    parent_id_str = parts[1]
    parent_id = int(parent_id_str) if parent_id_str != 'None' else None
    page = int(parts[2]) if len(parts) > 2 else 0

    await _render_category_page(call, state, parent_id, page)
async def _edit_message_safe(call: CallbackQuery, message, text: str, reply_markup):
    await answer_callback_safe(call)
    await safe_edit_or_send(call, text, reply_markup=reply_markup)



def _resolve_product_columns(settings, cat_info: dict | None = None) -> int:
    if cat_info:
        cat_prod_cols = cat_info.get("product_buttons_per_row")
        if cat_prod_cols in (1, 2, 3):
            return int(cat_prod_cols)
    val = getattr(settings, "product_columns", 1) if settings else 1
    return int(val) if val in (1, 2, 3) else 1


def _fmt_btn_price(val: Decimal | float | str) -> str:
    d = Decimal(str(val or 0)).quantize(Decimal("0.01"))
    cur = (EnvKeys.PAY_CURRENCY or "USD").upper()
    return f"${d:.2f}" if cur in ("USD", "USDT") else f"{d:.2f} {cur}"


# Proportional advance widths in 1/100 em calibrated against Telegram iOS (SF Pro Semibold),
# Android (Roboto Medium), and Desktop (Segoe UI Semibold).
_CHAR_WIDTH_100: dict[str, int] = {
    " ": 27, "\u2002": 50, "\u2003": 100, "\u2007": 60, "\u2009": 20, "\u200A": 10,
    ".": 27, ",": 27, ":": 28, ";": 28, "!": 30, "'": 24, "`": 28, "|": 28,
    "│": 62, "·": 32, "-": 40, "–": 55, "—": 85, "_": 52, "/": 38, "\\": 38,
    "(": 34, ")": 34, "[": 34, "]": 34, "{": 36, "}": 36, "\"": 42,
    "+": 60, "=": 60, "*": 46, "#": 62, "$": 60, "%": 84, "&": 72, "@": 92,
    "?": 52, "~": 60, "^": 56, "<": 60, ">": 60, "»": 58, "×": 56, "…": 92, "∞": 84,
    "0": 60, "1": 60, "2": 60, "3": 60, "4": 60, "5": 60, "6": 60, "7": 60, "8": 60, "9": 60,
    "A": 68, "B": 66, "C": 70, "D": 72, "E": 60, "F": 58, "G": 74, "H": 74,
    "I": 30, "J": 52, "K": 66, "L": 56, "M": 88, "N": 74, "O": 76, "P": 64,
    "Q": 76, "R": 66, "S": 63, "T": 62, "U": 73, "V": 66, "W": 96, "X": 66,
    "Y": 64, "Z": 62,
    "a": 55, "b": 59, "c": 53, "d": 59, "e": 55, "f": 35, "g": 59, "h": 58,
    "i": 26, "j": 26, "k": 54, "l": 26, "m": 88, "n": 58, "o": 58, "p": 59,
    "q": 59, "r": 38, "s": 51, "t": 36, "u": 58, "v": 53, "w": 77, "x": 53,
    "y": 53, "z": 51,
}

_BTN_ARROW = " 🔹 "
_BTN_ARROW_W = 188
_BTN_SEP = " | "
_BTN_SEP_W = 82
# Empirically calibrated from real iPhone Telegram screenshots (2055u fits cleanly; 2248u clips!)
_BTN_FULL_W = 2070
_BTN_OUT_W = 2030
_BTN_PRICE_GUARD_W = 2040


def _resolve_product_stock_mode(settings) -> str:
    raw = str(getattr(settings, "product_button_stock_mode", "hidden") or "hidden").strip().lower()
    return raw if raw in ("hidden", "clean", "icon") else "hidden"


def _char_visual_units(ch: str) -> int:
    cp = ord(ch)
    if (
        cp in (0xFE0E, 0xFE0F, 0x200D, 0x200B, 0x200C, 0x200E, 0x200F, 0x2060)
        or (0x1F3FB <= cp <= 0x1F3FF)
        or (0x0300 <= cp <= 0x036F)
        or (0x064B <= cp <= 0x065F)
    ):
        return 0
    w = _CHAR_WIDTH_100.get(ch)
    if w is not None:
        return w
    if 0x1F1E6 <= cp <= 0x1F1FF:
        return 67
    if (0x0600 <= cp <= 0x06FF) or (0x0750 <= cp <= 0x077F) or (0xFB50 <= cp <= 0xFDFF) or (0xFE70 <= cp <= 0xFEFF):
        return 48
    if (0x4E00 <= cp <= 0x9FFF) or (0x3000 <= cp <= 0x30FF) or (0xAC00 <= cp <= 0xD7AF):
        return 100
    if cp >= 0x2600:
        return 134
    return 66 if ch.isupper() else 55


def _visual_units(s: str) -> int:
    """Proportional visual width of a Telegram button string in 1/100 em units."""
    total = 0
    skip_zwj = False
    for ch in s:
        cp = ord(ch)
        if cp == 0x200D:
            skip_zwj = True
            continue
        w = _char_visual_units(ch)
        if w == 0:
            continue
        if skip_zwj:
            skip_zwj = False
            continue
        total += w
    return total


def _has_rtl(s: str) -> bool:
    for ch in s:
        cp = ord(ch)
        if (0x0590 <= cp <= 0x08FF) or (0xFB50 <= cp <= 0xFDFF) or (0xFE70 <= cp <= 0xFEFF):
            return True
    return False


def _visual_len(s: str) -> int:
    return max(0, (_visual_units(s) + 30) // 60)


def _truncate_name_to_units(name: str, budget_units: int) -> str:
    budget_units = max(280, budget_units)
    if _visual_units(name) <= budget_units:
        return name
    ell_w = _CHAR_WIDTH_100["…"]
    limit = budget_units - ell_w
    out: list[str] = []
    used = 0
    skip_zwj = False
    for ch in name:
        cp = ord(ch)
        if cp == 0x200D:
            if out:
                out.append(ch)
                skip_zwj = True
            continue
        w = _char_visual_units(ch)
        if skip_zwj:
            out.append(ch)
            if w > 0:
                skip_zwj = False
            continue
        if w > 0 and used + w > limit:
            break
        out.append(ch)
        used += w
    cleaned = "".join(out).rstrip(" ·-,|([/\u200D\uFE0F")
    if cleaned and 0x1F1E6 <= ord(cleaned[-1]) <= 0x1F1FF:
        ri_run = 0
        for ch in reversed(cleaned):
            if 0x1F1E6 <= ord(ch) <= 0x1F1FF:
                ri_run += 1
            else:
                break
        if ri_run % 2 == 1:
            cleaned = cleaned[:-1].rstrip(" ·-,|([/")
    return cleaned + "…"


def _truncate_name_to_budget(name: str, budget: int) -> str:
    return _truncate_name_to_units(name, max(6, budget) * 60)


def _clean_product_button_name(raw_name: str) -> str:
    """Normalize whitespace while preserving supplier/admin highlight emojis (🔥, ⚡, ❤️‍🔥, etc.)."""
    return " ".join(str(raw_name or "").split())


def _compact_product_specs(s: str) -> str:
    """Losslessly compact verbose duration/warranty boilerplate while preserving every commercial spec."""
    reps = (
        (r"(?i)\b(\d+)\s*[-–]\s*(\d+[dhmy])\b", r"\1-\2"),
        (r"(?i)\bwith\s+full\s+warranty\b", "Full W."),
        (r"(?i)\bfull\s+warranty\b", "Full W."),
        (r"(?i)\bfull\s+coverage\b", "Full Cov."),
        (r"(?i)\bnot\s+under\s+warranty\b", "No W."),
        (r"(?i)\bnot\s+guaranteed\b", "No W."),
        (r"(?i)\bwithout\s+warranty\b", "No W."),
        (r"(?i)\bnot\s+warranty\b", "No W."),
        (r"(?i)\bno\s+warranty\b", "No W."),
        (r"(?i)\b(\d+\s*-\s*\d+|\d+)\s*days?\s+warranty\b", r"\1D W."),
        (r"(?i)\b(\d+\s*-\s*\d+|\d+)\s*hours?\s+warranty\b", r"\1H W."),
        (r"(?i)\b(\d+\s*-\s*\d+|\d+)\s*months?\s+warranty\b", r"\1M W."),
        (r"(?i)\b(\d+[dhmy])\s+warranty\b", r"\1 W."),
        (r"(?i)\bwarranty\s+(\d+)\s*months?\b", r"\1M W."),
        (r"(?i)\bwarranty\s+(\d+[dhmy])\b", r"\1 W."),
        (r"(?i)\bfor\s+(\d+)\s+months?\b", r"\1M"),
        (r"(?i)\b(\d+)\s+to\s+(\d+)\s+months?\b", r"\1-\2M"),
        (r"(?i)\b(\d+)\s*-\s*(\d+)\s+months?\b", r"\1-\2M"),
        (r"(?i)\b(\d+)\s*-\s*month\s+limit\b", r"\1M"),
        (r"(?i)\b(\d+)\s*-\s*month\b", r"\1M"),
        (r"(?i)\b(\d+)\s+months?\b", r"\1M"),
        (r"(?i)\b(\d+)\s*-\s*(\d+)\s+days?\b", r"\1-\2D"),
        (r"(?i)\b(\d+)\s*-\s*day\s+limit\b", r"\1D"),
        (r"(?i)\b(\d+)\s+days?\b", r"\1D"),
        (r"(?i)\b(\d+)\s*-\s*hour\s+warranty\b", r"\1H W."),
        (r"(?i)\b(\d+)\s+years?\b", r"\1Y"),
        (r"(?i)\bfor\s+(\d+Y)\b", r"\1"),
        (r"(?i)\bwith\s+(\d+[DHMY]\s+W\.)", r"\1"),
        (r"(?i)\bvalid\s+for\s+", ""),
        (r"(?i)\blink\s+to\s+get\s+", ""),
        (r"(?i)\bupgrade\s+to\s+", ""),
        (r"(?i)\bhas\s+a\s+", ""),
        (r"(?i)\bavailable\s+in\s+", ""),
        (r"(?i)\(\s*1080p\s+available\s*\)", "(1080p)"),
        (r"(?i)\bchannel/group\s+members\s+on\s+telegram,?\s*", "Members "),
        (r"(?i)\bchannel/telegram\s+group\s+", "Group "),
        (r"(?i)\bchannel/group\s+telegram\s+members\s*", "Members "),
        (r"(?i)\btelegram\s+channel/group\s+members\s*", "Members "),
        (r"(?i)\s+[-–—]\s+", " · "),
        (r"\s+", " "),
    )
    for pat, repl in reps:
        s = re.sub(pat, repl, s).strip()
    return s


_LEAD_EMOJI_RE = r"(?:[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+\s*)*"


def _strip_redundant_category_token(name: str, category_name: str | None) -> str:
    """When inside a category whose header + brand icon already identify the brand,
    strip the repeated brand name ONLY if needed while keeping leading highlight emojis intact."""
    if not category_name:
        return name
    tokens = [category_name.strip()] + [
        p.strip() for p in re.split(r"[/|·]", category_name) if len(p.strip()) >= 3
    ]
    for token in tokens:
        if len(token) < 3:
            continue
        m = re.match(
            rf"(?i)^({_LEAD_EMOJI_RE}(?:(?:\[[^\]]+\]\s*|(?:Slot|Personal)\s+){_LEAD_EMOJI_RE})?){re.escape(token)}\b[\s:\-·]+(.+)$",
            name,
        )
        if m:
            rest = m.group(2).strip()
            if len(rest) >= 6 and rest[0] not in "+/&|-":
                prefix = (m.group(1) or "").strip()
                if not prefix and rest[0].islower():
                    rest = rest[0].upper() + rest[1:]
                return f"{prefix} {rest}".strip() if prefix else rest
        words = [w for w in token.split() if len(w) >= 3]
        if len(words) == 2:
            rev = f"{words[1]} {words[0]}"
            m2 = re.match(rf"(?i)^({_LEAD_EMOJI_RE}(?:\[[^\]]+\]\s*)?){re.escape(rev)}\b[\s:\-·]+(.+)$", name)
            if m2:
                rest = m2.group(2).strip()
                if len(rest) >= 6 and rest[0] not in "+/&|-":
                    prefix = (m2.group(1) or "").strip()
                    return f"{prefix} {rest}".strip() if prefix else rest
    return name


def _fit_commercial_product_name(
    raw_name: str,
    name_budget: int,
    category_name: str | None = None,
) -> str:
    """Fit product name to `name_budget` using progressive lossless compaction before any ellipsis."""
    cand = _clean_product_button_name(raw_name)
    if _visual_units(cand) <= name_budget:
        return cand
    cand = _compact_product_specs(cand)
    if _visual_units(cand) <= name_budget:
        return cand
    if category_name:
        cand = _strip_redundant_category_token(cand, category_name)
        if _visual_units(cand) <= name_budget:
            return cand
    no_tag = re.sub(rf"^({_LEAD_EMOJI_RE})\[[^\]]{{2,14}}\]\s*", r"\1", cand).strip()
    if len(no_tag) >= 6 and _visual_units(no_tag) <= name_budget:
        return no_tag
    if len(no_tag) >= 6 and _visual_units(no_tag) < _visual_units(cand):
        cand = no_tag
    if _visual_units(cand) <= name_budget:
        return cand
    return _truncate_name_to_units(cand, name_budget)


def _format_product_list_button(
    item: tuple,
    stock: int,
    row_width: int = 1,
    sale_info: dict | None = None,
    category_name: str | None = None,
    stock_mode: str = "hidden",
    layout: dict[str, int] | None = None,  # kept optional for backwards compatibility
) -> str:
    """Build full-width, commercially prioritized product button:
    Name (full specs) » $Price [| ⚡-XX%] [| ×Qty or | 📦 Qty] [| ⛔ when sold out]

    Uses 100% of mobile & desktop button width, preserves key specs at first glance,
    uses sleek `»` between product name & price and `|` between badges, and guarantees
    Price & Discount never get clipped on iPhone or Desktop.
    """
    from bot.i18n.dynamic import get_localized_field

    raw_name = str(get_localized_field(item, "name") or item[1]).strip()
    fulfillment_mode = item[2] if len(item) > 2 else "instant"
    raw_price = getattr(item, "price", None)

    has_sale = bool(sale_info and sale_info.get("has_sale"))
    if has_sale:
        eff_price = sale_info["effective_price"]
        pct_str = sale_info.get("percent_str", "")
    else:
        eff_price = raw_price
        pct_str = ""

    is_out = (
        (fulfillment_mode == "manual" and not EnvKeys.MANUAL_CHECKOUT_ENABLED)
        or stock == 0
    )
    is_unlimited = (
        (fulfillment_mode == "manual" and EnvKeys.MANUAL_CHECKOUT_ENABLED and stock == -1)
        or (fulfillment_mode != "manual" and stock == -1)
    )

    if row_width == 3:
        # Ultra-compact 3-column button: Name $Price (or Name ⛔)
        parts3: list[str] = []
        if is_out:
            parts3.append("⛔")
        elif eff_price is not None:
            d_p = Decimal(str(eff_price or 0)).quantize(Decimal("0.01"))
            p_short = f"${int(d_p)}" if d_p == int(d_p) else f"${d_p:.2f}".rstrip("0").rstrip(".")
            parts3.append(p_short)
        suffix3 = (" " + " ".join(parts3)) if parts3 else ""
        name_budget3 = max(340, 800 - _visual_units(suffix3))
        short3 = _fit_commercial_product_name(raw_name, name_budget3, category_name)
        return f"{short3}{suffix3}"

    if row_width == 2:
        # Compact 2-column button: Name 🔹 $Price [🔥-XX%] [⛔]
        parts2: list[str] = []
        if eff_price is not None:
            parts2.append(_fmt_btn_price(eff_price))
        if has_sale and pct_str:
            parts2.append(f"🔥-{pct_str}%")
        if is_out:
            parts2.append("⛔")
        suffix2 = (_BTN_ARROW + " ".join(parts2)) if parts2 else ""
        name_budget2 = max(420, 1080 - _visual_units(suffix2))
        short2 = _fit_commercial_product_name(raw_name, name_budget2, category_name)
        return f"{short2}{suffix2}"

    # Full-width 1-column button (strict priority: Discount + Price + SoldOut NEVER clip on iPhone!):
    # Name 🔹 $Price [🔥-XX%] [| ×Qty or | 📦 Qty] [⛔]
    price_str = _fmt_btn_price(eff_price) if eff_price is not None else ""
    discount_str = f"🔥-{pct_str}%" if (has_sale and pct_str) else ""

    mode = (stock_mode or "hidden").strip().lower()
    stock_part = ""
    if not is_out:
        if mode == "icon":
            stock_part = "📦\u2009∞" if is_unlimited else f"📦\u2009{stock}"
        elif mode == "clean":
            stock_part = "∞" if is_unlimited else f"×{stock}"

    # Price + Discount separated by clean space (no `|` clutter!), optional stock separated by `|`
    price_and_disc = " ".join(p for p in (price_str, discount_str) if p)
    if is_out:
        right_str = f"{price_and_disc} ⛔".strip() if price_and_disc else "⛔"
    elif stock_part and price_and_disc:
        right_str = f"{price_and_disc}{_BTN_SEP}{stock_part}"
    else:
        right_str = price_and_disc or stock_part

    if not right_str:
        return _fit_commercial_product_name(raw_name, _BTN_FULL_W, category_name)

    # Always reserve FULL right_str width FIRST so Price, 🔥-XX%, and ⛔ NEVER clip on iPhone!
    total_cap = _BTN_OUT_W if is_out else _BTN_FULL_W
    name_budget = max(560, total_cap - _BTN_ARROW_W - _visual_units(right_str))

    display_name = _fit_commercial_product_name(raw_name, name_budget, category_name)
    if _has_rtl(display_name):
        return f"\u200E{display_name}\u200E{_BTN_ARROW}{right_str}"
    return f"{display_name}{_BTN_ARROW}{right_str}"


def _get_product_list_style(item: tuple, stock: int) -> ButtonStyle | None:
    fulfillment_mode = item[2] if len(item) > 2 else "instant"
    is_available = (
        (EnvKeys.MANUAL_CHECKOUT_ENABLED and stock != 0) if fulfillment_mode == "manual" else stock != 0
    )
    if not is_available:
        return ButtonStyle.DANGER
    raw = str(getattr(item, "button_style", "auto") or "auto").strip().lower()
    if raw == "success":
        return ButtonStyle.SUCCESS
    if raw == "default":
        return None
    # Default / auto / primary -> clean Blue so products stand out cleanly from Green categories
    return ButtonStyle.PRIMARY


async def _render_uncategorized_goods_page(call: CallbackQuery, state: FSMContext, page: int):
    await answer_callback_safe(call)
    await state.update_data(image_sent_for=None)
    await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
    await state.update_data(current_category_id=None, goods_back_prefix="ugp_")

    from bot.database.methods.lazy_queries import query_uncategorized_items
    from bot.database.methods.read import get_stock_for_items
    from bot.i18n.dynamic import get_localized_field

    settings = await get_store_settings()
    prod_row_width = _resolve_product_columns(settings)
    prod_stock_mode = _resolve_product_stock_mode(settings)
    per_page = 24 if prod_row_width == 3 else (20 if prod_row_width == 2 else 14)

    query_func = partial(query_uncategorized_items, include_fulfillment_mode=True)
    paginator = LazyPaginator(query_func, per_page=per_page)
    page_items = await paginator.get_page(page)
    item_ids = [item[0] for item in page_items]
    stock_by_item_id = await get_stock_for_items(item_ids)

    items_index = {item[0]: i for i, item in enumerate(page_items)}
    await state.update_data(goods_page_items=list(page_items))

    from bot.misc.services.sale_service import get_active_sales_context, compute_sale_for_item
    active_sales, cat_parents = await get_active_sales_context()
    sale_by_item_id = {
        it[0]: compute_sale_for_item(it[0], getattr(it, "category_id", None), getattr(it, "price", 0), active_sales, cat_parents)
        for it in page_items
    }

    from bot.misc.utils import escape_preserving_tg_emoji
    title_val = get_localized_field(settings, "shop_root_title") if settings else ""
    title = escape_preserving_tg_emoji(title_val if title_val else localize("shop.categories.title"))
    description = escape_preserving_tg_emoji(get_localized_field(settings, "shop_root_description") if settings else "")
    display_text = f"<b>{title}</b>\n\n{description}".strip() if description else f"<b>{title}</b>"

    markup = await lazy_paginated_keyboard(
        paginator=paginator,
        item_text=lambda item: _format_product_list_button(
            item,
            stock_by_item_id.get(item[0], 0),
            prod_row_width,
            sale_info=sale_by_item_id.get(item[0]),
            stock_mode=prod_stock_mode,
        ),
        item_callback=lambda item: f"itm:{items_index[item[0]]}:{page}",
        page=page,
        back_cb="back_to_menu",
        nav_cb_prefix="ugp_",
        row_width=prod_row_width,
        item_style=lambda item: _get_product_list_style(item, stock_by_item_id.get(item[0], 0)),
        item_emoji_id=lambda item: resolve_item_brand_emoji(item),
    )

    from aiogram.types import InlineKeyboardMarkup
    markup = _insert_row_above_nav_footer(markup, [_build_shop_search_button(settings)])

    await _edit_message_safe(call, call.message, display_text, markup)
    await state.set_state(ShopStates.viewing_goods)


@router.callback_query(F.data.startswith('ugp_'))
async def navigate_uncategorized_goods(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    try:
        target_page = int(call.data[4:])
    except ValueError:
        target_page = 0
    await _render_uncategorized_goods_page(call, state, page=target_page)


async def _render_category_page(call: CallbackQuery, state: FSMContext, parent_id: int | None, page: int):
    await answer_callback_safe(call)
    await state.update_data(image_sent_for=None)

    settings = await get_store_settings()
    cat_info = await get_category_by_id(parent_id) if parent_id is not None else None

    # determine row_width (1, 2, or 3 buttons per row) BEFORE paginating so 3-col uses 12/page cleanly!
    if parent_id is None:
        rc_col = getattr(settings, 'root_category_columns', None) if settings else None
        rc_btn = getattr(settings, 'root_category_buttons_per_row', None) if settings else None
        row_width = int(rc_col) if rc_col in (1, 2, 3) else (int(rc_btn) if rc_btn in (1, 2, 3) else 1)
    else:
        cat_cols = cat_info.get("children_buttons_per_row") if cat_info else None
        sub_cols = getattr(settings, "subcategory_columns", None) if settings else None
        row_width = int(cat_cols) if cat_cols in (1, 2, 3) else (int(sub_cols) if sub_cols in (1, 2, 3) else 1)

    # +5 extra rows per page before paginating: 3-col = 13 rows (39), 2-col = 15 rows (30), 1-col = 17 rows (17)
    per_page = 39 if row_width == 3 else (30 if row_width == 2 else 17)
    paginator = LazyPaginator(partial(query_categories, parent_id), per_page=per_page)
    page_items = await paginator.get_page(page)

    from bot.database.methods.lazy_queries import query_uncategorized_items
    uncat_count = await query_uncategorized_items(count_only=True) if parent_id is None else 0

    # If no top-level categories exist at all, show direct (uncategorized) products right inside Shop!
    if parent_id is None and not page_items and page == 0 and uncat_count > 0:
        return await _render_uncategorized_goods_page(call, state, page=0)

    has_image = False
    image_path = None

    if parent_id is None:
        back_cb = "back_to_menu"

        from bot.i18n.dynamic import get_localized_field
        from bot.misc.utils import escape_preserving_tg_emoji
        title_val = get_localized_field(settings, "shop_root_title") if settings else ""
        title = title_val if title_val else localize("shop.categories.title")
        description = get_localized_field(settings, "shop_root_description") if settings else ""

        safe_t = escape_preserving_tg_emoji(title)
        safe_d = escape_preserving_tg_emoji(description) if description else ""
        display_text = f"<b>{safe_t}</b>\n\n{safe_d}".strip() if safe_d else f"<b>{safe_t}</b>"
    else:
        grandparent_id = await get_category_parent_id(parent_id)
        back_cb = f"cpage:{grandparent_id}:0" if grandparent_id is not None else "cpage:None:0"

        # Subcategory text
        if cat_info:
            from bot.i18n.dynamic import get_localized_field
            from bot.misc.utils import escape_preserving_tg_emoji
            loc_cat_name = escape_preserving_tg_emoji(get_localized_field(cat_info, "name") or cat_info['name'])
            cat_eid = str(cat_info.get("icon_custom_emoji_id") or "").strip()
            if not cat_eid.isdigit():
                cat_eid = match_brand_icon(cat_info.get("name"), cat_info.get("name_en"), cat_info.get("name_ar")) or ""
            display_text = f"{format_brand_icon_html(cat_eid, '📂')} <b>{loc_cat_name}</b>" if cat_eid.isdigit() else f"<b>{loc_cat_name}</b>"
            loc_cat_desc = get_localized_field(cat_info, "description")
            if loc_cat_desc:
                display_text += f"\n\n{escape_preserving_tg_emoji(loc_cat_desc)}"
            image_path = cat_info.get("image_path")
            if image_path:
                from bot.misc.utils import resolve_category_image_path
                full_path = resolve_category_image_path(image_path)
                if full_path:
                    has_image = True
        else:
            display_text = localize("shop.categories.title")

    def _get_category_style(cat) -> ButtonStyle | None:
        raw = str(getattr(cat, "button_style", "auto") or "auto").strip().lower()
        if raw == "success":
            return ButtonStyle.SUCCESS
        if raw == "primary":
            return ButtonStyle.PRIMARY
        if raw == "danger":
            return ButtonStyle.DANGER
        if raw == "default":
            return None
        return ButtonStyle.SUCCESS if parent_id is None else ButtonStyle.PRIMARY

    from bot.i18n.dynamic import get_localized_field
    from bot.i18n.main import current_locale
    from bot.misc.services.sale_service import (
        get_active_sales_context,
        get_category_sale_badges,
        get_storefront_sale_summary,
    )
    from bot.misc.ui_theme import format_sale_banner_html

    cur_loc = current_locale.get() or "en"
    cat_active_sales, cat_sale_parents = await get_active_sales_context()
    cat_sale_badges: dict[int, dict] = {}
    if cat_active_sales and page_items:
        cat_sale_badges = await get_category_sale_badges(
            [cat[0] for cat in page_items],
            cat_active_sales,
            cat_sale_parents,
        )

    # Show animated SALE! banner in Shop Root or Parent Category description when active!
    if cat_active_sales:
        if parent_id is None:
            shop_sale = await get_storefront_sale_summary()
            banner = format_sale_banner_html(shop_sale, locale=cur_loc, variant="shop", allow_custom_emojis=True)
            if banner:
                display_text += f"\n\n{banner}"
        else:
            parent_badge_map = await get_category_sale_badges([parent_id], cat_active_sales, cat_sale_parents)
            p_sale = parent_badge_map.get(int(parent_id))
            if p_sale:
                banner = format_sale_banner_html(p_sale, locale=cur_loc, variant="category", allow_custom_emojis=True)
                if banner:
                    display_text += f"\n\n{banner}"

    show_cat_stock = bool(getattr(settings, "show_category_stock_count", True)) if settings else True
    cat_stock_totals: dict[int, tuple[int, bool]] = {}
    if show_cat_stock and page_items:
        from bot.database.methods.read import get_stock_totals_for_categories
        cat_stock_totals = await get_stock_totals_for_categories([cat[0] for cat in page_items])

    def _format_cat_label(cat) -> str:
        base = str(get_localized_field(cat, "name") or cat[1]).strip()
        sale_b = cat_sale_badges.get(int(cat[0]))
        stock_str = ""
        if show_cat_stock:
            total_units, has_unlim = cat_stock_totals.get(cat[0], (0, False))
            if has_unlim and total_units == 0:
                stock_str = "(∞)"
            elif has_unlim and total_units > 0:
                stock_str = f"({total_units}+)"
            else:
                stock_str = f"({total_units})"

        if sale_b:
            pct = sale_b["percent_str"]
            if row_width == 3:
                tag3 = f"-{pct}%"
                b3 = _truncate_name_to_units(base, max(280, 660 - _visual_units(tag3)))
                return f"{b3} {tag3}"
            sale_tag = f"🔥-{pct}%"
            if row_width == 2:
                # In 2-column mobile grid, show stock + 🔥-XX% if compact, else prioritize Name + 🔥-XX% so badge NEVER clips!
                if stock_str:
                    both = f"{base} {stock_str} {sale_tag}"
                    if _visual_units(both) <= 980:
                        return both
                max_base = max(360, 980 - _visual_units(f" {sale_tag}"))
                return f"{_truncate_name_to_units(base, max_base)} {sale_tag}"
            # 1-column category button
            if stock_str:
                return f"{base} {stock_str} 🔹 {sale_tag}"
            return f"{base} 🔹 {sale_tag}"

        return f"{base} {stock_str}" if stock_str else base

    # item is (id, name) wrapped in NormalizedDynamicItem
    markup = await lazy_paginated_keyboard(
        paginator=paginator,
        item_text=_format_cat_label,
        item_callback=lambda cat: f"cat:{cat[0]}",
        page=page,
        back_cb=back_cb,
        nav_cb_prefix=f"cpage:{parent_id}:",
        row_width=row_width,
        home_cb="back_to_menu",
        item_style=_get_category_style,
        item_emoji_id=resolve_category_brand_emoji,
    )

    # When both top-level categories AND direct uncategorized products exist,
    # append uncategorized products neatly below the categories using product_columns (1 or 2).
    if parent_id is None and uncat_count > 0:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from bot.database.methods.read import get_stock_for_items
        uncat_items = await query_uncategorized_items(offset=0, limit=20, include_fulfillment_mode=True)
        if uncat_items:
            uncat_ids = [item[0] for item in uncat_items]
            uncat_stock = await get_stock_for_items(uncat_ids)
            prod_row_width = _resolve_product_columns(settings)
            prod_stock_mode = _resolve_product_stock_mode(settings)
            from bot.misc.services.sale_service import get_active_sales_context, compute_sale_for_item
            active_sales, cat_parents = await get_active_sales_context()
            uncat_sales = {
                it[0]: compute_sale_for_item(it[0], getattr(it, "category_id", None), getattr(it, "price", 0), active_sales, cat_parents)
                for it in uncat_items
            }
            await state.update_data(
                goods_page_items=list(uncat_items),
                goods_back_prefix="shop_root",
                current_category_id=None,
            )
            prod_rows: list[list[InlineKeyboardButton]] = []
            cur_row: list[InlineKeyboardButton] = []
            for idx, item in enumerate(uncat_items):
                st = uncat_stock.get(item[0], 0)
                btn_kwargs = {}
                raw_eid = str(resolve_item_brand_emoji(item) or "").strip()
                if raw_eid.isdigit():
                    btn_kwargs["icon_custom_emoji_id"] = raw_eid
                s_info = uncat_sales.get(item[0])
                cur_row.append(
                    InlineKeyboardButton(
                        text=_format_product_list_button(item, st, prod_row_width, sale_info=s_info, stock_mode=prod_stock_mode),
                        callback_data=f"itm:{idx}:{page}",
                        style=_get_product_list_style(item, st),
                        **btn_kwargs,
                    )
                )
                if len(cur_row) >= prod_row_width:
                    prod_rows.append(cur_row)
                    cur_row = []
            if cur_row:
                prod_rows.append(cur_row)
            if uncat_count > len(uncat_items):
                prod_rows.append([
                    InlineKeyboardButton(
                        text=f"📦 More Direct Products ({uncat_count}) →",
                        callback_data="ugp_0",
                        style=ButtonStyle.PRIMARY,
                    )
                ])
            # Insert direct products right before the trailing Back/Home/Pagination rows
            base_rows = list(markup.inline_keyboard)
            footer_rows = []
            while base_rows and any(
                (b.callback_data or "").startswith(("cpage:", "back_to_menu"))
                or b.callback_data == "noop"
                for b in base_rows[-1]
            ):
                footer_rows.insert(0, base_rows.pop())
            markup = InlineKeyboardMarkup(inline_keyboard=base_rows + prod_rows + footer_rows)

    # Inject Quick Product Search bar INSIDE Shop root directly above the trailing Back / Home row!
    if parent_id is None:
        markup = _insert_row_above_nav_footer(markup, [_build_shop_search_button(settings)])

    async def _send_photo():
        if not has_image:
            return False
        from bot.misc.utils import resolve_category_image_path
        from aiogram.types import FSInputFile
        from aiogram.exceptions import TelegramBadRequest
        import logging

        full_path = resolve_category_image_path(image_path)
        logging.info(f"Category image display requested: category_id={parent_id} image reference exists={bool(image_path)} resolution succeeded={bool(full_path)}")
        if not full_path:
            return False

        bot = call.bot
        chat_id = call.message.chat.id
        user_id = call.from_user.id
        send_method = call.message.answer_photo

        try:
            await delete_product_image_safe(bot, chat_id, user_id)
            photo_msg = await send_method(FSInputFile(full_path))
            await store_product_image_message(chat_id, user_id, photo_msg.message_id)
            return True
        except TelegramBadRequest as e:
            logging.warning(f"Failed to send category image for category ID {parent_id}: {e}. Falling back to text-only.")
            await delete_product_image_safe(bot, chat_id, user_id)
            return False

    try:
        # Category view typically uses edit_message_safe.
        # To handle photos, if there is a photo, we need to send a new message with the photo
        # and delete the previous message.
        state_data = await state.get_data()
        current_state = await state.get_state()

        # If we already have a category image sent for this specific category, we might edit the text
        # But for simplicity in category pages, we can just delete the old image (handled inside delete_product_image_safe)
        if has_image:
            success = await _send_photo()
            if success:
                from bot.misc.utils import _send_with_emoji_fallback
                await _send_with_emoji_fallback(call.bot, call.message.chat.id, display_text, reply_markup=markup, parse_mode="HTML")
                await state.update_data(image_sent_for=f"cat_{parent_id}")
                # delete the old message since we sent a new one
                try:
                    await call.bot.delete_message(chat_id=call.message.chat.id, message_id=call.message.message_id)
                except Exception:
                    pass
            else:
                await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
                await _edit_message_safe(call, call.message, display_text, markup)
        else:
            await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
            await _edit_message_safe(call, call.message, display_text, markup)
    except Exception as e:
        logger.error(f"Error rendering category page: {e}")
        await _edit_message_safe(call, call.message, display_text, markup)

    await state.set_state(ShopStates.viewing_categories)


_DEFAULT_SEARCH_EMOJI_ID = "5332618260703624145"  # IconsEmoji_JABA #157 — glowing cyan globe


def _insert_row_above_nav_footer(
    markup: "InlineKeyboardMarkup",
    extra_row: list["InlineKeyboardButton"],
) -> "InlineKeyboardMarkup":
    """Insert a button row directly above the trailing Back / Home navigation row."""
    from aiogram.types import InlineKeyboardMarkup

    rows = list(markup.inline_keyboard)
    if rows and any((b.callback_data or "") in ("back_to_menu", "shop") or "🏠" in (b.text or "") or "⬅" in (b.text or "") for b in rows[-1]):
        rows.insert(len(rows) - 1, extra_row)
    else:
        rows.append(extra_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_shop_search_button(settings) -> "InlineKeyboardButton":
    """Build the full-width Blue Quick Search button displayed ONLY inside Shop."""
    from aiogram.types import InlineKeyboardButton
    from bot.i18n.main import current_locale

    is_ar = (current_locale.get() or "en") == "ar"
    raw_eid = str(getattr(settings, "shop_search_emoji_id", "") or "").strip() if settings else ""
    if raw_eid.lower() in ("none", "off", "hide", "-"):
        eid = ""
    elif raw_eid.isdigit():
        eid = raw_eid
    else:
        eid = _DEFAULT_SEARCH_EMOJI_ID

    label = "بحث سريع عن منتج" if is_ar else "Quick Product Search"
    kwargs = {}
    if eid:
        kwargs["icon_custom_emoji_id"] = eid
    else:
        label = f"🔍 {label}"

    return InlineKeyboardButton(
        text=label,
        callback_data="shop:search",
        style=ButtonStyle.PRIMARY,
        **kwargs,
    )


_SEARCH_ALIASES: dict[str, str] = {
    "شات": "chatgpt",
    "جي بي تي": "chatgpt",
    "تجات": "chatgpt",
    "كاب كات": "capcut",
    "كابكات": "capcut",
    "جيميني": "gemini",
    "جميني": "gemini",
    "كلود": "claude",
    "جروك": "grok",
    "غروك": "grok",
    "اليفن": "elevenlabs",
    "ايلفن": "elevenlabs",
    "ايليفن": "elevenlabs",
    "ديسكورد": "discord",
    "ديولينجو": "duolingo",
    "دولينجو": "duolingo",
    "تلجرام": "telegram",
    "تيليجرام": "telegram",
    "تيليغرام": "telegram",
    "ادوبي": "adobe",
    "أدوبي": "adobe",
    "برايم": "prime",
    "امازون": "prime",
    "أمازون": "prime",
    "جيميل": "gmail",
    "ايميل": "mail",
    "إيميل": "mail",
    "هوتميل": "hotmail",
    "بروتون": "proton",
    "في بي ان": "vpn",
    "اكسبريس": "express",
    "ديب سيك": "deepseek",
    "ديبسيك": "deepseek",
    "نتفلكس": "netflix",
    "نتفليكس": "netflix",
    "كانفا": "canva",
    "سبوتيفاي": "spotify",
    "يوتيوب": "youtube",
    "كيرسر": "cursor",
    "ميوز": "muse",
}


def _normalize_search_query(raw_query: str) -> tuple[str, list[str]]:
    """Normalize query & expand common Arabic brand spellings into searchable English tokens."""
    q_clean = " ".join((raw_query or "").strip().split())[:80]
    q_mapped = q_clean.lower()
    for ar_term, en_term in _SEARCH_ALIASES.items():
        if ar_term in q_mapped:
            q_mapped = q_mapped.replace(ar_term, en_term)
    tokens = [t for t in q_mapped.split(" ") if t]
    return q_clean, tokens


async def _render_shop_search_results(
    target: CallbackQuery | Message,
    state: FSMContext,
    query_text: str,
) -> None:
    """Execute instant case-insensitive + typo/Arabic-aware search across active Goods & Categories.
    Keeps user in `ShopStates.searching_products` so they can type another search immediately
    without ever needing to go back first.
    """
    from difflib import SequenceMatcher
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from sqlalchemy import or_, select
    from bot.database import Database
    from bot.database.models.main import Categories, Goods
    from bot.database.methods.read import get_category_icon_map, get_stock_for_items
    from bot.i18n.dynamic import NormalizedDynamicItem
    from bot.i18n.main import current_locale
    from bot.misc.services.sale_service import compute_sale_for_item, get_active_sales_context
    import html as _html

    is_ar = (current_locale.get() or "en") == "ar"
    q_clean, tokens = _normalize_search_query(query_text)
    settings = await get_store_settings()
    fuzzy_matched = False

    async with Database().session() as s:
        stmt = (
            select(Goods)
            .outerjoin(Categories, Goods.category_id == Categories.id)
            .where(Goods.is_enabled.is_(True))
        )
        for tok in tokens[:5]:
            pat = f"%{tok}%"
            stmt = stmt.where(
                or_(
                    Goods.name.ilike(pat),
                    Goods.name_en.ilike(pat),
                    Goods.name_ar.ilike(pat),
                    Goods.description.ilike(pat),
                    Categories.name.ilike(pat),
                    Categories.name_en.ilike(pat),
                    Categories.name_ar.ilike(pat),
                )
            )
        stmt = stmt.order_by(Goods.name.asc()).limit(24)
        matched_goods = list((await s.execute(stmt)).scalars().all()) if tokens else []

        # Space-insensitive & light typo-tolerant fallback (e.g. "cap cut" -> CapCut, "chatgtp" -> ChatGPT)
        if not matched_goods and tokens:
            compact_q = "".join(tokens)
            all_rows = (
                await s.execute(
                    select(Goods, Categories.name)
                    .outerjoin(Categories, Goods.category_id == Categories.id)
                    .where(Goods.is_enabled.is_(True))
                )
            ).all()
            scored: list[tuple[float, Goods]] = []
            for g_obj, cat_name in all_rows:
                haystack = f"{g_obj.name or ''} {g_obj.name_en or ''} {g_obj.name_ar or ''} {cat_name or ''}".lower()
                hay_compact = re.sub(r"\s+", "", haystack)
                if len(compact_q) >= 3 and compact_q in hay_compact:
                    scored.append((1.0, g_obj))
                    continue
                words = [w for w in re.split(r"[^a-z0-9\u0600-\u06FF]+", haystack) if len(w) >= 3]
                if not words:
                    continue
                tok_scores = []
                for tok in tokens[:4]:
                    if len(tok) < 3:
                        continue
                    best_tok = max((SequenceMatcher(None, tok, w).ratio() for w in words), default=0.0)
                    tok_scores.append(best_tok)
                if tok_scores:
                    avg_sc = sum(tok_scores) / len(tok_scores)
                    if avg_sc >= 0.72 and min(tok_scores) >= 0.65:
                        scored.append((avg_sc, g_obj))
            if scored:
                scored.sort(key=lambda pair: (-pair[0], (pair[1].name or "").lower()))
                matched_goods = [g_obj for _, g_obj in scored[:20]]
                fuzzy_matched = scored[0][0] < 0.99

    if not matched_goods:
        if is_ar:
            msg = (
                f"🔍 <b>نتائج البحث عن:</b> <code>{_html.escape(q_clean)}</code>\n\n"
                f"<blockquote>لم يتم العثور على منتجات مطابقة.\n"
                f"💡 اكتب اسم منتج آخر <b>مباشرة هنا الآن</b> بدون الحاجة للرجوع!\n"
                f"مثال: <code>ChatGPT</code> · <code>CapCut</code> · <code>Claude</code> · <code>VPN</code> · <code>Gemini</code></blockquote>"
            )
        else:
            msg = (
                f"🔍 <b>Search Results:</b> <code>{_html.escape(q_clean)}</code>\n\n"
                f"<blockquote>No matching products found.\n"
                f"💡 Just type another keyword <b>directly here</b> to search again — no need to go back!\n"
                f"Examples: <code>ChatGPT</code> · <code>CapCut</code> · <code>Claude</code> · <code>VPN</code> · <code>Gemini</code></blockquote>"
            )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="shop"),
                    InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
                ],
            ]
        )
        await safe_edit_or_send(target, msg, reply_markup=kb, parse_mode="HTML")
        # Stay actively in search mode so the user can immediately type a new keyword!
        await state.set_state(ShopStates.searching_products)
        return

    ids = [g.id for g in matched_goods]
    stock_map = await get_stock_for_items(ids)
    cat_ids = list({g.category_id for g in matched_goods if g.category_id})
    cat_icon_map = await get_category_icon_map(cat_ids) if cat_ids else {}
    active_sales, cat_parents = await get_active_sales_context()

    # Sort In-Stock first, Sold-Out last
    def _is_avail(g) -> bool:
        st = stock_map.get(g.id, 0)
        if g.fulfillment_mode == "manual" and not EnvKeys.MANUAL_CHECKOUT_ENABLED:
            return False
        return st != 0

    matched_goods.sort(key=lambda g: (0 if _is_avail(g) else 1, (g.name or "").lower()))
    matched_goods = matched_goods[:16]

    # Store NormalizedDynamicItem tuples (id, name, fulfillment_mode) so `itm:{idx}:0` opens seamlessly!
    page_items = [
        NormalizedDynamicItem(
            (g.id, g.name, g.fulfillment_mode),
            {
                "id": g.id,
                "name": g.name,
                "name_en": g.name_en,
                "name_ar": g.name_ar,
                "name_ru": g.name_ru,
                "name_zh": g.name_zh,
                "name_vi": g.name_vi,
                "name_tr": g.name_tr,
                "name_es": g.name_es,
                "price": g.price,
                "category_id": g.category_id,
                "fulfillment_mode": g.fulfillment_mode,
                "button_style": g.button_style,
                "icon_custom_emoji_id": g.icon_custom_emoji_id,
            },
        )
        for g in matched_goods
    ]
    await state.update_data(
        goods_page_items=page_items,
        goods_back_prefix="shop_search",
        last_search_query=q_clean,
        current_category_id=None,
    )

    prod_row_width = _resolve_product_columns(settings)
    prod_stock_mode = _resolve_product_stock_mode(settings)
    search_sales = {
        it[0]: compute_sale_for_item(it[0], getattr(it, "category_id", None), getattr(it, "price", 0), active_sales, cat_parents)
        for it in page_items
    }
    rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    for idx, item in enumerate(page_items):
        st = stock_map.get(item[0], 0)
        inh_eid = cat_icon_map.get(int(item.category_id)) if getattr(item, "category_id", None) else None
        raw_eid = str(resolve_item_brand_emoji(item, inh_eid) or "").strip()
        b_kw = {"icon_custom_emoji_id": raw_eid} if raw_eid.isdigit() else {}
        s_info = search_sales.get(item[0])
        cur_row.append(
            InlineKeyboardButton(
                text=_format_product_list_button(item, st, prod_row_width, sale_info=s_info, stock_mode=prod_stock_mode),
                callback_data=f"itm:{idx}:0",
                style=_get_product_list_style(item, st),
                **b_kw,
            )
        )
        if len(cur_row) >= prod_row_width:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    rows.append(
        [
            InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="shop"),
            InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
        ]
    )

    if is_ar:
        note = " (أقرب نتائج مطابقة)" if fuzzy_matched else ""
        header = (
            f"🔍 <b>نتائج البحث عن:</b> <code>{_html.escape(q_clean)}</code>{note}\n"
            f"<blockquote>تم العثور على <b>{len(page_items)}</b> منتج — اختر للطلب الفوري، أو اكتب كلمة أخرى للبحث مباشرة:</blockquote>"
        )
    else:
        note = " (closest matches)" if fuzzy_matched else ""
        header = (
            f"🔍 <b>Search Results:</b> <code>{_html.escape(q_clean)}</code>{note}\n"
            f"<blockquote>Found <b>{len(page_items)}</b> product(s) — tap to order, or type another keyword directly to search again:</blockquote>"
        )

    await safe_edit_or_send(target, header, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    # Stay in searching_products so user can either tap a product OR type a new query immediately!
    await state.set_state(ShopStates.searching_products)


@router.callback_query(F.data == "shop:search")
async def shop_search_prompt_handler(call: CallbackQuery, state: FSMContext):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.i18n.main import current_locale

    await answer_callback_safe(call)
    await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
    is_ar = (current_locale.get() or "en") == "ar"
    if is_ar:
        prompt = (
            "🔍 <b>البحث السريع في المتجر</b>\n\n"
            "<blockquote>أرسل اسم المنتج أو الخدمة التي تبحث عنها الآن:\n"
            "مثال: <code>ChatGPT</code> · <code>CapCut</code> · <code>Claude</code> · <code>VPN</code> · <code>Gemini</code></blockquote>"
        )
    else:
        prompt = (
            "🔍 <b>Quick Store Search</b>\n\n"
            "<blockquote>Type the product or brand name you're looking for:\n"
            "Examples: <code>ChatGPT</code> · <code>CapCut</code> · <code>Claude</code> · <code>VPN</code> · <code>Gemini</code></blockquote>"
        )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=localize("btn.back", default="⬅️ Back"), callback_data="shop"),
                InlineKeyboardButton(text=localize("btn.to_menu", default="🏠 Home"), callback_data="back_to_menu"),
            ]
        ]
    )
    await safe_edit_or_send(call, prompt, reply_markup=kb, parse_mode="HTML")
    await state.set_state(ShopStates.searching_products)


@router.callback_query(F.data == "shop:search:results")
async def shop_search_back_results_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
    data = await state.get_data()
    last_q = str(data.get("last_search_query") or "").strip()
    if last_q:
        await _render_shop_search_results(call, state, last_q)
    else:
        await _render_category_page(call, state, parent_id=None, page=0)


@router.message(ShopStates.searching_products, F.text, ~F.text.startswith("/"))
async def shop_search_query_message_handler(message: Message, state: FSMContext):
    raw_q = (message.text or "").strip()
    if not raw_q:
        return
    await _render_shop_search_results(message, state, raw_q)


@router.callback_query(F.data.startswith('cat:'))
async def category_selected_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    """
    Handle category selection.
    Format: cat:{category_id}
    """
    parts = call.data.split(':')
    cat_id = int(parts[1])

    has_subcats = await check_category_has_subcategories(cat_id)
    if has_subcats:
        return await _render_category_page(call, state, parent_id=cat_id, page=0)

    return await _render_goods_page(call, state, cat_id, page=0)


async def _render_goods_page(call: CallbackQuery, state: FSMContext, category_id: int, page: int):
    await answer_callback_safe(call)
    await state.update_data(image_sent_for=None)
    await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
    await state.update_data(current_category_id=category_id, goods_back_prefix="gp_")

    settings = await get_store_settings()
    cat_info = await get_category_by_id(category_id)
    prod_row_width = _resolve_product_columns(settings, cat_info)
    per_page = 24 if prod_row_width == 3 else (20 if prod_row_width == 2 else 14)

    from bot.database.methods.lazy_queries import query_items_in_category
    query_func = partial(query_items_in_category, category_id, include_fulfillment_mode=True)
    paginator = LazyPaginator(query_func, per_page=per_page)

    page_items = await paginator.get_page(page)
    item_ids = [item[0] for item in page_items]
    from bot.database.methods.read import get_stock_for_items
    stock_by_item_id = await get_stock_for_items(item_ids)

    items_index = {item[0]: i for i, item in enumerate(page_items)}
    await state.update_data(goods_page_items=list(page_items))

    parent_id = await get_category_parent_id(category_id)
    back_cb = f"cpage:{parent_id}:0" if parent_id is not None else "cpage:None:0"

    # Category text
    has_image = False
    image_path = None
    if cat_info:
        from bot.i18n.dynamic import get_localized_field
        loc_cat_name = get_localized_field(cat_info, "name") or cat_info['name']
        cat_eid = str(cat_info.get("icon_custom_emoji_id") or "").strip()
        if not cat_eid.isdigit():
            cat_eid = match_brand_icon(cat_info.get("name"), cat_info.get("name_en"), cat_info.get("name_ar")) or ""
        display_text = f"{format_brand_icon_html(cat_eid, '📂')} <b>{loc_cat_name}</b>" if cat_eid.isdigit() else f"<b>{loc_cat_name}</b>"
        loc_cat_desc = get_localized_field(cat_info, "description")
        if loc_cat_desc:
            display_text += f"\n\n{loc_cat_desc}"
        image_path = cat_info.get("image_path")
        if image_path:
            from bot.misc.utils import resolve_category_image_path
            full_path = resolve_category_image_path(image_path)
            if full_path:
                has_image = True
    else:
        display_text = localize("shop.goods.choose")

    from bot.misc.services.sale_service import get_active_sales_context, compute_sale_for_item, get_category_sale_badges
    from bot.misc.ui_theme import format_sale_banner_html
    from bot.i18n.main import current_locale
    from bot.database.methods.read import get_category_icon_map
    active_sales, cat_parents = await get_active_sales_context()
    cat_icon_map = await get_category_icon_map([category_id])
    inherited_cat_emoji = cat_icon_map.get(int(category_id))
    sale_by_item_id = {
        it[0]: compute_sale_for_item(it[0], getattr(it, "category_id", None), getattr(it, "price", 0), active_sales, cat_parents)
        for it in page_items
    }
    if active_sales:
        cur_cat_badge = (await get_category_sale_badges([category_id], active_sales, cat_parents)).get(int(category_id))
        if cur_cat_badge:
            cat_sale_banner = format_sale_banner_html(
                cur_cat_badge,
                locale=current_locale.get() or "en",
                variant="category",
                allow_custom_emojis=True,
            )
            if cat_sale_banner:
                display_text += f"\n\n{cat_sale_banner}"
    current_cat_name = str(cat_info.get("name") or "").strip() if cat_info else None
    prod_stock_mode = _resolve_product_stock_mode(settings)

    markup = await lazy_paginated_keyboard(
        paginator=paginator,
        item_text=lambda item: _format_product_list_button(
            item,
            stock_by_item_id.get(item[0], 0),
            prod_row_width,
            sale_info=sale_by_item_id.get(item[0]),
            category_name=current_cat_name,
            stock_mode=prod_stock_mode,
        ),
        item_callback=lambda item: f"itm:{items_index[item[0]]}:{page}",
        page=page,
        back_cb=back_cb,
        nav_cb_prefix="gp_",
        row_width=prod_row_width,
        item_style=lambda item: _get_product_list_style(item, stock_by_item_id.get(item[0], 0)),
        item_emoji_id=lambda item: resolve_item_brand_emoji(item, inherited_cat_emoji),
    )

    async def _send_photo():
        if not has_image:
            return False
        from bot.misc.utils import resolve_category_image_path
        from aiogram.types import FSInputFile
        from aiogram.exceptions import TelegramBadRequest
        import logging

        full_path = resolve_category_image_path(image_path)
        logging.info(f"Category image display requested: category_id={category_id} image reference exists={bool(image_path)} resolution succeeded={bool(full_path)}")
        if not full_path:
            return False

        bot = call.bot
        chat_id = call.message.chat.id
        user_id = call.from_user.id
        send_method = call.message.answer_photo

        try:
            await delete_product_image_safe(bot, chat_id, user_id)
            photo_msg = await send_method(FSInputFile(full_path))
            await store_product_image_message(chat_id, user_id, photo_msg.message_id)
            return True
        except TelegramBadRequest as e:
            logging.warning(f"Failed to send category image for category ID {category_id}: {e}. Falling back to text-only.")
            await delete_product_image_safe(bot, chat_id, user_id)
            return False

    try:
        state_data = await state.get_data()

        if has_image:
            success = await _send_photo()
            if success:
                from bot.misc.utils import _send_with_emoji_fallback
                await _send_with_emoji_fallback(call.bot, call.message.chat.id, display_text, reply_markup=markup, parse_mode="HTML")
                await state.update_data(image_sent_for=f"cat_{category_id}")
                try:
                    await call.bot.delete_message(chat_id=call.message.chat.id, message_id=call.message.message_id)
                except Exception:
                    pass
            else:
                await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
                await _edit_message_safe(call, call.message, display_text, markup)
        else:
            await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)
            await _edit_message_safe(call, call.message, display_text, markup)
    except Exception as e:
        import logging
        logging.error(f"Error rendering goods page: {e}")
        await _edit_message_safe(call, call.message, display_text, markup)

    await state.set_state(ShopStates.viewing_goods)


@router.callback_query(F.data.startswith('gp_'), ShopStates.viewing_goods)
async def navigate_goods(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    """
    Pagination for items inside selected category.
    Format: gp_{page}
    """
    current_index = int(call.data[3:])
    data = await state.get_data()
    category_id = data.get('current_category_id')
    if category_id is None:
        return await _render_uncategorized_goods_page(call, state, page=current_index)
    await _render_goods_page(call, state, category_id, page=current_index)


@router.callback_query(F.data.startswith('itm:'))
async def item_info_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    """
    Show detailed information about the item.
    Format: itm:{index}:{page}
    """
    parts = call.data.split(':')
    idx = int(parts[1])
    goods_page = int(parts[2]) if len(parts) > 2 else 0

    data = await state.get_data()
    goods_page_items = data.get('goods_page_items', [])

    if idx < 0 or idx >= len(goods_page_items):
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    item_tuple = goods_page_items[idx]
    if isinstance(item_tuple, (list, tuple)):
        item_id = item_tuple[0]
        item_name = item_tuple[1]
    else:
        item_name = item_tuple
        item_id = None

    goods_back_prefix = data.get('goods_back_prefix') or 'gp_'
    if goods_back_prefix == 'shop_root':
        back_data = f"cpage:None:{goods_page}"
    elif goods_back_prefix == 'shop_search':
        back_data = "shop:search:results"
    elif goods_back_prefix == 'ugp_':
        back_data = f"ugp_{goods_page}"
    else:
        back_data = f"gp_{goods_page}"

    metrics = get_metrics()
    if metrics:
        metrics.track_conversion("purchase_funnel", "view_item", call.from_user.id)

    # Save item name, back_data and reset quantity in state (exit searching_products so promo/qty inputs never collide)
    await state.set_state(ShopStates.viewing_goods)
    await state.update_data(
        csrf_item=item_name,
        item_id=item_id,
        item_back_data=back_data,
        item_quantity=1
    )

    await _render_item_page(call, state, item_name, back_data, user_id=call.from_user.id)


async def _render_popular_deals_page(call: CallbackQuery, state: FSMContext, page: int):
    await answer_callback_safe(call)
    await state.update_data(image_sent_for=None)
    await delete_product_image_safe(call.bot, call.message.chat.id, call.from_user.id)

    settings = await get_store_settings()
    prod_row_width = _resolve_product_columns(settings)
    per_page = 24 if prod_row_width == 3 else (20 if prod_row_width == 2 else 14)

    from bot.database.methods.lazy_queries import query_popular_deals
    query_func = partial(query_popular_deals, include_fulfillment_mode=True)
    paginator = LazyPaginator(query_func, per_page=per_page)

    page_items = await paginator.get_page(page)
    item_ids = [item[0] for item in page_items]
    from bot.database.methods.read import get_stock_for_items
    stock_by_item_id = await get_stock_for_items(item_ids)

    items_index = {item[0]: i for i, item in enumerate(page_items)}
    await state.update_data(goods_page_items=list(page_items))

    display_text = f"<b>🔥 {localize('shop.popular_deals', default='Popular Deals')}</b>\n\n{localize('shop.popular_deals_desc', default='Here are our hottest products right now!')}"

    if not page_items and page == 0:
        display_text = f"<b>🔥 {localize('shop.popular_deals', default='Popular Deals')}</b>\n\n{localize('shop.no_deals', default='There are no popular deals available at the moment.')}"

    from bot.misc.services.sale_service import get_active_sales_context, compute_sale_for_item
    from bot.database.methods.read import get_category_icon_map
    active_sales, cat_parents = await get_active_sales_context()
    pd_cat_icons = await get_category_icon_map([getattr(it, "category_id", None) for it in page_items])
    pd_sales = {
        it[0]: compute_sale_for_item(it[0], getattr(it, "category_id", None), getattr(it, "price", 0), active_sales, cat_parents)
        for it in page_items
    }
    prod_stock_mode = _resolve_product_stock_mode(settings)

    markup = await lazy_paginated_keyboard(
        paginator=paginator,
        item_text=lambda item: _format_product_list_button(
            item,
            stock_by_item_id.get(item[0], 0),
            prod_row_width,
            sale_info=pd_sales.get(item[0]),
            stock_mode=prod_stock_mode,
        ),
        item_callback=lambda item: f"pdtm:{items_index[item[0]]}:{page}",
        page=page,
        back_cb="back_to_menu",
        nav_cb_prefix="pd_",
        row_width=prod_row_width,
        item_style=lambda item: _get_product_list_style(item, stock_by_item_id.get(item[0], 0)),
        item_emoji_id=lambda item: resolve_item_brand_emoji(item, pd_cat_icons.get(getattr(item, "category_id", None))),
    )

    await _edit_message_safe(call, call.message, display_text, markup)
    await state.set_state(ShopStates.viewing_goods)


@router.callback_query(F.data == 'popular_deals')
async def popular_deals_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    from bot.handlers.user.main import delete_main_menu_hero_safe
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)

    metrics = get_metrics()
    if metrics:
        metrics.track_conversion("purchase_funnel", "view_popular_deals", call.from_user.id)
    await _render_popular_deals_page(call, state, page=0)


@router.callback_query(F.data.startswith('pd_'), ShopStates.viewing_goods)
async def navigate_popular_deals(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    current_index = int(call.data[3:])
    await _render_popular_deals_page(call, state, page=current_index)


@router.callback_query(F.data.startswith('pdtm:'))
async def pd_item_info_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    parts = call.data.split(':')
    idx = int(parts[1])
    goods_page = int(parts[2]) if len(parts) > 2 else 0

    data = await state.get_data()
    goods_page_items = data.get('goods_page_items', [])

    if idx < 0 or idx >= len(goods_page_items):
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    item_tuple = goods_page_items[idx]
    if isinstance(item_tuple, (list, tuple)):
        item_id = item_tuple[0]
        item_name = item_tuple[1]
    else:
        item_name = item_tuple
        item_id = None

    back_data = f"pd_{goods_page}"

    metrics = get_metrics()
    if metrics:
        metrics.track_conversion("purchase_funnel", "view_item", call.from_user.id)

    # Save item name, back_data and reset quantity in state (exit searching_products so promo/qty inputs never collide)
    await state.set_state(ShopStates.viewing_goods)
    await state.update_data(
        csrf_item=item_name,
        item_id=item_id,
        item_back_data=back_data,
        item_quantity=1
    )

    await _render_item_page(call, state, item_name, back_data, user_id=call.from_user.id)

# --- Quantity Selection ---

@router.callback_query(F.data.startswith("qty:quick:"))
async def qty_quick_handler(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(':')
    item_id_str = parts[2]
    requested_qty = int(parts[3])

    data = await state.get_data()
    item_name = data.get('csrf_item')

    # Validation
    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    from bot.database.methods import check_value, select_item_values_amount_cached
    is_infinity = await check_value(item_name)
    stock = await select_item_values_amount_cached(item_name)

    if not is_infinity and requested_qty > stock:
        await answer_callback_safe(call, localize("shop.qty_exceeds_stock", stock=stock), show_alert=True)
        return

    await answer_callback_safe(call)
    await state.update_data(item_quantity=requested_qty)
    await _render_item_page(call, state, item_name, user_id=call.from_user.id)

@router.callback_query(F.data.startswith("qty:keypad:"))
async def qty_keypad_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    item_id_str = call.data.split(':')[2]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await safe_edit_or_send(call, localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
        return

    await state.update_data(item_quantity=0)
    await _render_keypad_page(call, state, item_name, 0, item_id_str)

async def _render_keypad_page(call: CallbackQuery, state: FSMContext, item_name: str, qty: int, item_id_str: str):
    from bot.keyboards.inline import numeric_keypad
    from bot.database.methods import get_item_info_cached, check_value, select_item_values_amount_cached

    item_info_data = await get_item_info_cached(item_name)
    if not item_info_data:
        return

    unit_price = Decimal(str(item_info_data["price"]))
    total_price = unit_price * qty

    is_infinity = await check_value(item_name)
    stock = await select_item_values_amount_cached(item_name)
    stock_line = localize("shop.unlimited") if is_infinity else str(stock)

    text = (
        f"📦 <b>{item_name}</b>\n\n" +
        localize("shop.unit_price", price=unit_price, currency=EnvKeys.PAY_CURRENCY) + "\n" +
        localize("shop.available_stock", stock=stock_line) + "\n\n" +
        localize("shop.entered_quantity", quantity=qty) + "\n" +
        localize("shop.total", total=total_price, currency=EnvKeys.PAY_CURRENCY)
    )

    await safe_edit_or_send(call, text, reply_markup=numeric_keypad(int(item_id_str)))

@router.callback_query(F.data.startswith("qty:digit:"))
async def qty_digit_handler(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(':')
    item_id_str = parts[2]
    digit = parts[3]

    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    qty = data.get('item_quantity', 0)
    if qty == 0:
        new_qty = int(digit)
    else:
        new_qty = int(str(qty) + digit)

    if len(str(new_qty)) > 4:
        await answer_callback_safe(call, "Maximum 4 digits allowed.", show_alert=True)
        return

    await answer_callback_safe(call)
    await state.update_data(item_quantity=new_qty)
    await _render_keypad_page(call, state, item_name, new_qty, item_id_str)

@router.callback_query(F.data.startswith("qty:backspace:"))
async def qty_backspace_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[2]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    qty_str = str(data.get('item_quantity', 0))
    new_str = qty_str[:-1]
    new_qty = int(new_str) if new_str else 0

    await answer_callback_safe(call)
    await state.update_data(item_quantity=new_qty)
    await _render_keypad_page(call, state, item_name, new_qty, item_id_str)

@router.callback_query(F.data.startswith("qty:clear:"))
async def qty_clear_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[2]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    await answer_callback_safe(call)
    await state.update_data(item_quantity=0)
    await _render_keypad_page(call, state, item_name, 0, item_id_str)

@router.callback_query(F.data.startswith("qty:keypad_continue:"))
async def qty_keypad_continue_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[2]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    qty = data.get('item_quantity', 0)

    if qty <= 0:
        await answer_callback_safe(call, localize("shop.qty_must_be_greater_than_zero", default="Quantity must be greater than zero."), show_alert=True)
        return

    await continue_product_checkout(call, state, int(item_id_str), qty)

@router.callback_query(F.data.startswith("qty:keypad_back:"))
async def qty_keypad_back_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[2]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    await answer_callback_safe(call)
    await state.update_data(item_quantity=1)
    await _render_item_page(call, state, item_name, user_id=call.from_user.id)


# --- Checkout & Promo Code Flow ---

async def continue_product_checkout(event: CallbackQuery | Message, state: FSMContext, goods_id: int, quantity: int):
    from bot.database.methods.read import get_item_info_by_id
    from bot.database.methods import check_value, select_item_values_amount_cached
    from bot.misc.env import EnvKeys
    from bot.i18n import localize
    from bot.handlers.user.manual_intake import start_manual_intake
    from bot.keyboards.inline import back
    from bot.misc.utils import safe_edit_or_send

    item_info_data = await get_item_info_by_id(goods_id)
    if not item_info_data:
        if isinstance(event, CallbackQuery):
            await answer_callback_safe(event)
        await safe_edit_or_send(event, localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
        return

    # Phase 8B: Route SMM-mapped products straight to Link + Quantity SMM checkout (no local stock needed)
    from bot.misc.services.smm_service import get_smm_mapping_for_item
    from bot.handlers.user.smm_checkout import start_smm_checkout
    smm_mapping = await get_smm_mapping_for_item(int(goods_id))
    if smm_mapping:
        await start_smm_checkout(event, state, smm_mapping)
        return

    # Enforce supplier fixed-quantity constraints (e.g. email slot products require quantity=1)
    from bot.misc.services.digital_supplier_service import get_supplier_product_constraints
    sup_c = await get_supplier_product_constraints(int(goods_id))
    if sup_c.get("quantity_fixed") and int(quantity) != int(sup_c["quantity_fixed"]):
        quantity = int(sup_c["quantity_fixed"])
        await state.update_data(item_quantity=quantity)

    item_name = item_info_data['name']
    is_infinity = await check_value(item_name)
    stock = await select_item_values_amount_cached(item_name)

    if not is_infinity and quantity > stock:
        if isinstance(event, CallbackQuery):
            await answer_callback_safe(event, f"Only {stock} items are currently available.", show_alert=True)
        else:
            await event.answer(f"Only {stock} items are currently available.")
        return

    if is_infinity and quantity > 1000:
        if isinstance(event, CallbackQuery):
            await answer_callback_safe(event, localize("shop.qty_max_unlimited"), show_alert=True)
        else:
            await event.answer(localize("shop.qty_max_unlimited"))
        return

    # Phase 6D-3: Record high-intent product/quantity selection for abandoned checkout recovery
    from bot.misc.services.followup_worker import record_purchase_intent
    await record_purchase_intent(event.from_user.id, int(goods_id), int(quantity))

    if item_info_data.get("fulfillment_mode") == "manual":
        if EnvKeys.MANUAL_CHECKOUT_ENABLED:
            if isinstance(event, CallbackQuery):
                await answer_callback_safe(event)
            # Update state with identity for continuity
            await state.update_data(item_id=goods_id, item_quantity=quantity, csrf_item=item_name)
            await start_manual_intake(event, state, item_name, str(goods_id), user_id=event.from_user.id)
            return
        else:
            msg = localize("shop.item.manual_unavailable_guard", default="This product requires manual fulfillment and is temporarily unavailable while configuration is being completed.")
            if isinstance(event, CallbackQuery):
                await answer_callback_safe(event, msg, show_alert=True)
            else:
                await event.answer(msg)
            return

    if isinstance(event, CallbackQuery):
        await answer_callback_safe(event)
    await state.update_data(item_id=goods_id, item_quantity=quantity, csrf_item=item_name)
    await _render_checkout_page(event, state, item_name, str(goods_id), user_id=event.from_user.id)

@router.callback_query(F.data.startswith("checkout:"))
async def checkout_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[1]
    await state.update_data(awaiting_promo=False, promo_prompt_msg_id=None)

    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        from bot.database.methods.read import get_item_info_by_id
        try:
            item_row = await get_item_info_by_id(int(item_id_str))
        except ValueError:
            item_row = None
        if not item_row:
            await answer_callback_safe(call)
            await safe_edit_or_send(call, localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
            return
        item_name = item_row["name"]
        await state.update_data(csrf_item=item_name, item_id=item_row["id"])

    quantity = data.get('item_quantity', 1)
    await continue_product_checkout(call, state, int(item_id_str), quantity)

async def _render_checkout_page(event: CallbackQuery | Message, state: FSMContext, item_name: str, item_id_str: str, user_id: int, *, show_direct_pay: bool = False, notice: str | None = None):
    from bot.keyboards.inline import checkout_confirmation_keyboard
    from bot.database.methods import get_item_info_cached, check_user_cached
    from bot.database.methods import check_value, select_item_values_amount_cached
    from bot.database.methods.read import validate_promo_for_item

    data = await state.get_data()
    current_quantity = data.get('item_quantity', 1)
    applied_promo = data.get('applied_promo')
    applied_promo_silent = bool(data.get('applied_promo_silent', False))

    item_info_data = await get_item_info_cached(item_name)
    if not item_info_data:
        return

    is_infinity = await check_value(item_name)
    stock = await select_item_values_amount_cached(item_name)

    if not is_infinity and current_quantity > stock:
        current_quantity = stock
        await state.update_data(item_quantity=stock)

    from bot.misc.pricing import calculate_order_pricing, resolve_tiered_unit_price
    from bot.misc.services.sale_service import get_item_sale_pricing

    base_unit_price = Decimal(str(item_info_data["price"]))
    tiered_unit_price, _ = resolve_tiered_unit_price(
        base_unit_price, item_info_data.get("price_tiers"), current_quantity
    )
    has_bulk_tier = tiered_unit_price < base_unit_price
    sale_info = await get_item_sale_pricing(
        item_info_data.get("id") or int(item_id_str),
        item_info_data.get("category_id"),
        tiered_unit_price,
    )
    unit_price = sale_info["effective_price"]
    promo_type = None
    promo_val = None

    if applied_promo:
        if sale_info["has_sale"] and not sale_info["allow_promo_stacking"]:
            applied_promo = None
            applied_promo_silent = False
            await state.update_data(applied_promo=None, applied_promo_silent=False)
        else:
            valid, _, promo_data = await validate_promo_for_item(applied_promo, item_name, user_id)
            if valid:
                promo_type = promo_data.get('discount_type')
                promo_val = promo_data.get('discount_value', 0)
            else:
                applied_promo = None
                applied_promo_silent = False
                await state.update_data(applied_promo=None, applied_promo_silent=False)

    # Auto-restore active direct-price recovery offer if none is currently applied
    if not applied_promo and (not sale_info["has_sale"] or sale_info["allow_promo_stacking"]):
        from bot.misc.services.followup_worker import get_active_direct_offer_for_user_item
        _gid_check = item_info_data.get("id") or int(item_id_str)
        _active_direct = await get_active_direct_offer_for_user_item(user_id, int(_gid_check))
        if _active_direct:
            applied_promo = _active_direct["code"]
            applied_promo_silent = True
            promo_type = _active_direct["discount_type"]
            promo_val = _active_direct["discount_value"]
            await state.update_data(applied_promo=applied_promo, applied_promo_silent=True)

    subtotal, discount, total = calculate_order_pricing(
        unit_price, current_quantity, promo_type, promo_val
    )

    user_info = await check_user_cached(user_id)
    balance_dec = Decimal(str(user_info.get('balance', 0))) if user_info else Decimal("0.00")
    balance_after = balance_dec - total

    can_purchase = balance_after >= 0

    import html as _html
    from bot.i18n.main import current_locale
    from bot.misc.services.payment_core import get_enabled_providers
    from bot.misc.services.growth_service import (
        get_growth_settings,
        format_binance_bep20_min,
        format_topup_bonus_banner,
        format_topup_bonus_badge,
    )

    locale = current_locale.get() or "en"
    is_ar = locale == "ar"
    cur = (EnvKeys.PAY_CURRENCY or "USD").upper()

    def _fmt_price(val: Decimal) -> str:
        q = val.quantize(Decimal("0.01"))
        return f"${q:,.2f}" if cur in ("USD", "USDT") else f"{q:,.2f} {cur}"

    pay_needed = (total - balance_dec).quantize(Decimal("0.01")) if (not can_purchase and balance_dec > Decimal("0.00")) else total
    direct_providers = await get_enabled_providers(amount=pay_needed)
    if not direct_providers and balance_dec > Decimal("0.00") and not can_purchase:
        direct_providers = await get_enabled_providers(amount=total)
    has_binance_pay = any(p.get("provider_key") == "binance_pay" for p in direct_providers)
    has_discount = discount > Decimal("0.00")

    g_settings = await get_growth_settings()
    topup_banner = format_topup_bonus_banner(
        g_settings,
        locale=locale,
        currency=EnvKeys.PAY_CURRENCY or "USD",
        order_total=pay_needed,
    )
    bonus_badge = format_topup_bonus_badge(g_settings)

    safe_name = _html.escape(str(item_name))
    header = "🛒 <b>تأكيد الطلب</b>" if is_ar else "🛒 <b>Confirm Your Order</b>"
    lines = []
    if notice:
        lines.append(notice)
        lines.append("")
    lines.append(header)
    lines.append("")

    chk_eid = str(item_info_data.get("icon_custom_emoji_id") or "").strip() if isinstance(item_info_data, dict) else ""
    if not chk_eid.isdigit():
        chk_eid = match_brand_icon(
            item_name,
            item_info_data.get("name_en") if isinstance(item_info_data, dict) else None,
            item_info_data.get("name_ar") if isinstance(item_info_data, dict) else None,
        ) or ""
    if not chk_eid.isdigit() and isinstance(item_info_data, dict) and item_info_data.get("category_id"):
        from bot.database.methods.read import get_category_icon_map
        _chk_cm = await get_category_icon_map([item_info_data.get("category_id")])
        chk_eid = _chk_cm.get(int(item_info_data["category_id"]), "")
    card_lines = [f"{format_brand_icon_html(chk_eid, '📦')} <b>{safe_name}</b>"]
    if is_ar:
        if applied_promo_silent and has_discount and current_quantity == 1:
            card_lines.append(
                f"• السعر: <s>{_fmt_price(unit_price)}</s> ➜ <code>{_fmt_price(total)}</code>  (🏷️ <b>سعر خاص</b>)"
            )
            card_lines.append("• الكمية: <b>1</b>")
        else:
            if sale_info["has_sale"]:
                from bot.misc.ui_theme import SALE_FIRE_HTML
                badge_ar = f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b> + ⭐ جملة" if has_bulk_tier else f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b>"
                card_lines.append(
                    f"• السعر: <s>{_fmt_price(base_unit_price)}</s> ➜ <code>{_fmt_price(unit_price)}</code>  ({badge_ar})"
                )
                card_lines.append(f"• الكمية: <b>{current_quantity}</b>" + (f"  =  <code>{_fmt_price(subtotal)}</code>" if has_discount else ""))
            elif has_bulk_tier:
                card_lines.append(
                    f"• السعر: <s>{_fmt_price(base_unit_price)}</s> ➜ <code>{_fmt_price(unit_price)}</code>  (⭐ <b>سعر الجملة</b>)"
                )
                card_lines.append(f"• الكمية: <b>{current_quantity}</b>" + (f"  =  <code>{_fmt_price(subtotal)}</code>" if has_discount else ""))
            elif has_discount:
                card_lines.append(f"• الكمية: <b>{current_quantity}</b> × <code>{_fmt_price(unit_price)}</code>  =  <code>{_fmt_price(subtotal)}</code>")
            else:
                card_lines.append(f"• الكمية: <b>{current_quantity}</b> × <code>{_fmt_price(unit_price)}</code>")
            if has_discount:
                if applied_promo_silent:
                    card_lines.append(f"• 🏷️ العرض الخاص: <b>-{_fmt_price(discount)}</b>")
                else:
                    promo_lbl = f" (<code>{_html.escape(str(applied_promo))}</code>)" if applied_promo else ""
                    card_lines.append(f"• 🎟️ الخصم{promo_lbl}: <b>-{_fmt_price(discount)}</b>")
        lines.append(f"<blockquote>{chr(10).join(card_lines)}</blockquote>")
        lines.append("")
        lines.append(f"💰 <b>الإجمالي:</b> <code>{_fmt_price(total)}</code>")
        lines.append("")
        if can_purchase:
            lines.append(f"💳 <b>المحفظة:</b> <code>{_fmt_price(balance_dec)}</code>  ←  المتبقي: <code>{_fmt_price(balance_after)}</code> ✅")
        elif balance_dec > Decimal("0.00"):
            short_by = (total - balance_dec).quantize(Decimal("0.01"))
            lines.append(f"💳 <b>المحفظة:</b> <code>{_fmt_price(balance_dec)}</code>  ·  ⚠️ <b>ناقصك {_fmt_price(short_by)}</b>")
        else:
            lines.append(f"💳 <b>المحفظة:</b> <code>{_fmt_price(balance_dec)}</code>  ·  <i>اختر طريقة الدفع بالأسفل</i>")
    else:
        if applied_promo_silent and has_discount and current_quantity == 1:
            card_lines.append(
                f"• Price: <s>{_fmt_price(unit_price)}</s> ➜ <code>{_fmt_price(total)}</code>  (🏷️ <b>Special Offer</b>)"
            )
            card_lines.append("• Qty: <b>1</b>")
        else:
            if sale_info["has_sale"]:
                from bot.misc.ui_theme import SALE_FIRE_HTML
                badge_en = f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b> + ⭐ Bulk" if has_bulk_tier else f"{SALE_FIRE_HTML} <b>-{sale_info['percent_str']}%</b>"
                card_lines.append(
                    f"• Price: <s>{_fmt_price(base_unit_price)}</s> ➜ <code>{_fmt_price(unit_price)}</code>  ({badge_en})"
                )
                card_lines.append(f"• Qty: <b>{current_quantity}</b>" + (f"  =  <code>{_fmt_price(subtotal)}</code>" if has_discount else ""))
            elif has_bulk_tier:
                card_lines.append(
                    f"• Price: <s>{_fmt_price(base_unit_price)}</s> ➜ <code>{_fmt_price(unit_price)}</code>  (⭐ <b>Bulk Tier</b>)"
                )
                card_lines.append(f"• Qty: <b>{current_quantity}</b>" + (f"  =  <code>{_fmt_price(subtotal)}</code>" if has_discount else ""))
            elif has_discount:
                card_lines.append(f"• Qty: <b>{current_quantity}</b> × <code>{_fmt_price(unit_price)}</code>  =  <code>{_fmt_price(subtotal)}</code>")
            else:
                card_lines.append(f"• Qty: <b>{current_quantity}</b> × <code>{_fmt_price(unit_price)}</code>")
            if has_discount:
                if applied_promo_silent:
                    card_lines.append(f"• 🏷️ Special Offer: <b>-{_fmt_price(discount)}</b>")
                else:
                    promo_lbl = f" (<code>{_html.escape(str(applied_promo))}</code>)" if applied_promo else ""
                    card_lines.append(f"• 🎟️ Discount{promo_lbl}: <b>-{_fmt_price(discount)}</b>")
        lines.append(f"<blockquote>{chr(10).join(card_lines)}</blockquote>")
        lines.append("")
        lines.append(f"💰 <b>Total:</b> <code>{_fmt_price(total)}</code>")
        lines.append("")
        if can_purchase:
            lines.append(f"💳 <b>Wallet:</b> <code>{_fmt_price(balance_dec)}</code>  →  After: <code>{_fmt_price(balance_after)}</code> ✅")
        elif balance_dec > Decimal("0.00"):
            short_by = (total - balance_dec).quantize(Decimal("0.01"))
            lines.append(f"💳 <b>Wallet:</b> <code>{_fmt_price(balance_dec)}</code>  ·  ⚠️ <b>Need {_fmt_price(short_by)} more</b>")
        else:
            lines.append(f"💳 <b>Wallet:</b> <code>{_fmt_price(balance_dec)}</code>  ·  <i>Select a payment method below</i>")

    text = "\n".join(lines)

    if not can_purchase:
        pay_str = _fmt_price(pay_needed)
        has_polygon = any(p.get("provider_key") == "usdt_polygon" for p in direct_providers)
        _bep_min_dec, _bep_min_s = format_binance_bep20_min(g_settings)
        if has_binance_pay:
            if is_ar:
                text += (
                    f"\n\n💡 <b>معلومة:</b> ادفع <b>{pay_str}</b> بالضبط <b>بدون عمولة</b> عبر "
                    "<b>Binance Pay</b> أو CryptoBot أو Bybit."
                )
            else:
                text += (
                    f"\n\n💡 <b>Tip:</b> Pay exact <b>{pay_str}</b> with <b>0 fees</b> via "
                    "<b>Binance Pay</b>, CryptoBot, or Bybit."
                )
        elif pay_needed < _bep_min_dec:
            if has_polygon and pay_needed < Decimal("3.00"):
                if is_ar:
                    text += (
                        f"\n\n💡 <b>معلومة:</b> لمستخدمي Binance: السحب يبدأ من <b>$3 على Polygon (الأرخص)</b> "
                        f"أو <b>${_bep_min_s} على BEP20</b> — وأي مبلغ إضافي فوق سعر المنتج يُحفظ تلقائياً برصيد محفظتك! "
                        f"أو ادفع <b>{pay_str}</b> بالضبط عبر <b>CryptoBot / Bybit</b>."
                    )
                else:
                    text += (
                        f"\n\n💡 <b>Tip:</b> Using Binance? Withdrawals start at <b>$3 on Polygon (cheapest)</b> "
                        f"or <b>${_bep_min_s} on BEP20</b> — any extra above the product price is automatically saved to your wallet! "
                        f"Or pay exact <b>{pay_str}</b> via <b>CryptoBot / Bybit</b>."
                    )
            elif has_polygon:
                if is_ar:
                    text += (
                        f"\n\n💡 <b>معلومة:</b> لمستخدمي Binance: ادفع <b>{pay_str}</b> بالضبط عبر "
                        f"<b>Polygon (أرخص عمولة)</b> أو <b>TON</b> — أو عبر BEP20 (<b>${_bep_min_s}+</b> وأي زيادة تُحفظ بمحفظتك تلقائياً)."
                    )
                else:
                    text += (
                        f"\n\n💡 <b>Tip:</b> Using Binance? Pay exact <b>{pay_str}</b> via "
                        f"<b>Polygon (lowest fee)</b> or <b>TON</b> — or use BEP20 (<b>${_bep_min_s}+</b> and any extra auto-saves to your wallet)."
                    )
            else:
                if is_ar:
                    text += (
                        f"\n\n💡 <b>معلومة:</b> السحب من Binance عبر BEP20 يبدأ من <b>${_bep_min_s}</b> "
                        f"(لو حوّلت أكثر من سعر المنتج، الباقي يُحفظ تلقائياً بمحفظتك) — "
                        f"أو ادفع <b>{pay_str}</b> بالضبط عبر <b>CryptoBot / TON / Bybit</b>."
                    )
                else:
                    text += (
                        f"\n\n💡 <b>Tip:</b> Binance BEP20 withdrawal starts at <b>${_bep_min_s}</b> "
                        f"(any extra above the product price auto-saves to your wallet) — "
                        f"or pay exact <b>{pay_str}</b> via <b>CryptoBot / TON / Bybit</b>."
                    )

    if topup_banner:
        text += f"\n\n{topup_banner}"

    await safe_edit_or_send(
        event,
        text,
        reply_markup=checkout_confirmation_keyboard(
            int(item_id_str),
            can_purchase,
            applied_promo,
            direct_pay_providers=direct_providers,
            show_direct_pay=show_direct_pay,
            bonus_badge=bonus_badge,
            applied_promo_silent=applied_promo_silent,
        ),
    )


@router.callback_query(F.data.startswith("checkout_direct:"))
async def checkout_expand_direct_pay_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(":", 1)[1]
    data = await state.get_data()
    item_name = data.get("csrf_item")
    if not item_name or str(data.get("item_id")) != item_id_str:
        from bot.database.methods import get_item_info_by_id
        try:
            item = await get_item_info_by_id(int(item_id_str))
        except ValueError:
            item = None
        if not item:
            await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
            return
        item_name = item["name"]
        await state.update_data(csrf_item=item_name, item_id=item["id"])
    await answer_callback_safe(call)
    await _render_checkout_page(call, state, item_name, item_id_str, user_id=call.from_user.id, show_direct_pay=True)

@router.callback_query(F.data.startswith("checkout_change_qty:"))
async def checkout_change_qty_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[1]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    await answer_callback_safe(call)
    await _render_item_page(call, state, item_name, user_id=call.from_user.id)

@router.callback_query(F.data.startswith("apply_promo:"))
async def apply_promo_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[1]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    from bot.misc.services.sale_service import get_item_sale_pricing
    from bot.i18n.main import current_locale
    item_info_data = await get_item_info_cached(item_name)
    if item_info_data:
        sale_info = await get_item_sale_pricing(
            item_info_data.get("id") or int(item_id_str),
            item_info_data.get("category_id"),
            item_info_data.get("price", 0),
        )
        if sale_info["has_sale"] and not sale_info["allow_promo_stacking"]:
            msg_alert = (
                f"🔥 هذا المنتج عليه خصم حملة (-{sale_info['percent_str']}%) حالياً ولا يمكن دمج كوبون إضافي معه."
                if current_locale.get() == "ar"
                else f"🔥 This item already has an active -{sale_info['percent_str']}% Flash Sale! Promo codes cannot be stacked on it."
            )
            await answer_callback_safe(call, msg_alert, show_alert=True)
            return

    await answer_callback_safe(call)
    sent = await safe_edit_or_send(call, localize("promo.enter_code"), reply_markup=back(f"checkout:{item_id_str}"))
    prompt_msg_id = getattr(sent, "message_id", None) or (getattr(call.message, "message_id", None) if call.message else None)
    await state.update_data(awaiting_promo=True, promo_prompt_msg_id=prompt_msg_id)

@router.callback_query(F.data.startswith("remove_promo:"))
async def remove_promo_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[1]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    await answer_callback_safe(call)
    await state.update_data(applied_promo=None, applied_promo_silent=False)
    await _render_checkout_page(call, state, item_name, item_id_str, user_id=call.from_user.id)


# --- Balance Promo Redemption (from profile) ---

@router.callback_query(F.data.startswith("redeem_promo"))
async def redeem_promo_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)

    parts = call.data.split(":")
    source = parts[1] if len(parts) > 1 else "profile"

    from bot.handlers.user.main import delete_main_menu_hero_safe
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)
    await safe_edit_or_send(call, localize("promo.enter_redeem_code"), reply_markup=back(source))
    await state.set_state(PromoFSM.waiting_redeem_code)
    await state.update_data(promo_source=source)


@router.message(PromoFSM.waiting_redeem_code, F.text)
async def redeem_promo_code_handler(message: Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    success, error_key, amount = await redeem_balance_promo(code, message.from_user.id)

    data = await state.get_data()
    source = data.get("promo_source", "profile")

    if success:
        await message.answer(
            localize("promo.balance_redeemed", code=code, amount=amount, currency=EnvKeys.PAY_CURRENCY),
            reply_markup=back(source),
        )
        await log_audit(
            "promo_redeem", user_id=message.from_user.id,
            resource_type="PromoCode", resource_id=code,
        )
    else:
        await message.answer(localize(error_key), reply_markup=back(source))

    await state.clear()


# --- Review Handlers ---

from bot.database.methods.read import get_eligible_order_item_for_review

@router.callback_query(F.data.startswith("review:start:"))
async def start_review_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    if EnvKeys.REVIEWS_ENABLED != "1":
        await call.message.answer(localize("review.disabled"))
        return

    parts = call.data.split(":")
    if len(parts) < 5:
        await call.message.answer("Invalid callback data")
        return

    try:
        order_item_id = int(parts[2])
        origin = parts[3]
        order_id = int(parts[4])
    except ValueError:
        await call.message.answer("Invalid IDs")
        return

    result = await get_eligible_order_item_for_review(call.from_user.id, order_item_id)
    if not result:
        await call.message.answer("Item not eligible for review.")
        return

    order_item, order, goods = result

    from bot.database.methods.read import get_review_by_order_item
    existing = await get_review_by_order_item(order_item_id)
    if existing:
        await call.message.answer(localize("review.already_exists"))
        return

    prod_name = sanitize_html(getattr(order_item, 'product_name_snapshot', goods.name))

    await state.update_data(
        review_order_item_id=order_item_id,
        review_order_id=order_id,
        review_origin=origin,
        review_product_id=goods.id,
        review_product_name=prod_name
    )

    from bot.keyboards.inline import rating_keyboard
    await log_audit("review_start_received", user_id=call.from_user.id, resource_type="OrderItem", resource_id=str(order_item_id))
    await safe_edit_or_send(call,
        localize("review.prompt_rating", name=prod_name),
        reply_markup=rating_keyboard(),
    )
    await state.set_state(ReviewFSM.waiting_rating)

@router.callback_query(F.data.startswith("review:rate:"), ReviewFSM.waiting_rating)
@router.callback_query(F.data.startswith("review:rate:"), ReviewFSM.waiting_confirm)
async def receive_rating_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    try:
        rating = int(call.data.split(":")[2])
    except (ValueError, IndexError):
        return
    if not (1 <= rating <= 5):
        return

    await state.update_data(review_rating=rating)
    data = await state.get_data()

    await log_audit("review_rating_selected", user_id=call.from_user.id, resource_type="Rating", resource_id=str(rating))

    if await state.get_state() == ReviewFSM.waiting_confirm:
        await show_review_preview(call, state)
        return

    from bot.keyboards.inline import review_text_keyboard
    await safe_edit_or_send(call,
        localize("review.prompt_text"),
        reply_markup=review_text_keyboard(),
    )
    await state.set_state(ReviewFSM.waiting_text)

@router.callback_query(F.data == "review:skip", ReviewFSM.waiting_text)
async def skip_review_text_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.update_data(review_text="")
    await show_review_preview(call, state)

@router.message(ReviewFSM.waiting_text, F.text)
async def receive_review_text_handler(message: Message, state: FSMContext):
    text = (message.text or "")[:500].strip()
    await state.update_data(review_text=text)
    await show_review_preview(message, state)

@router.callback_query(F.data == "review:edit", ReviewFSM.waiting_confirm)
async def edit_review_text_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    from bot.keyboards.inline import review_text_keyboard
    await safe_edit_or_send(call,
        localize("review.prompt_text"),
        reply_markup=review_text_keyboard(),
    )
    await state.set_state(ReviewFSM.waiting_text)

@router.callback_query(F.data == "review:change_rating", ReviewFSM.waiting_confirm)
async def change_rating_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    from bot.keyboards.inline import rating_keyboard
    await safe_edit_or_send(call,
        localize("review.prompt_rating", name=data.get('review_product_name')),
        reply_markup=rating_keyboard(),
    )

async def show_review_preview(event, state: FSMContext):
    data = await state.get_data()
    rating = data.get('review_rating', 5)
    text = data.get('review_text', '')
    prod_name = data.get('review_product_name', 'Product')

    stars = "⭐" * rating
    preview = f"📋 <b>Review Preview</b>\n\n🛍 <b>Product:</b> {prod_name}\n🌟 <b>Rating:</b> {stars}"
    if text:
        preview += f"\n💬 <b>Comment:</b> {sanitize_html(text)}"

    preview += "\n\n✅ <i>Verified Purchase</i>"

    from bot.keyboards.inline import review_preview_keyboard

    if isinstance(event, CallbackQuery):
        await safe_edit_or_send(event, preview, reply_markup=review_preview_keyboard())
    else:
        await event.answer(preview, reply_markup=review_preview_keyboard(), parse_mode='HTML')

    await state.set_state(ReviewFSM.waiting_confirm)

@router.callback_query(F.data == "review:submit", ReviewFSM.waiting_confirm)
async def submit_review_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()

    order_item_id = data.get('review_order_item_id')
    order_id = data.get('review_order_id')
    product_id = data.get('review_product_id')
    rating = data.get('review_rating', 5)
    text = data.get('review_text', '')
    origin = data.get('review_origin', 'm')

    result = await get_eligible_order_item_for_review(call.from_user.id, order_item_id)
    if not result:
        await call.answer("Item no longer eligible.", show_alert=True)
        return

    from bot.database.methods.read import get_review_by_order_item
    existing = await get_review_by_order_item(order_item_id)
    if existing:
        await call.answer("Review already exists.", show_alert=True)
        return

    await create_review(
        user_id=call.from_user.id,
        product_id=product_id,
        order_id=order_id,
        order_item_id=order_item_id,
        item_name=data.get('review_product_name'),
        rating=rating,
        comment=text if text else None
    )

    await log_audit("review_submit_received", user_id=call.from_user.id, resource_type="Review", resource_id=str(order_item_id))

    await review_return_to_source(call, state, origin, order_id)
    await state.clear()

@router.callback_query(F.data == "review:cancel", ReviewFSM.waiting_rating)
@router.callback_query(F.data == "review:cancel", ReviewFSM.waiting_text)
@router.callback_query(F.data == "review:cancel", ReviewFSM.waiting_confirm)
async def cancel_review_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    origin = data.get('review_origin', 'm')
    order_id = data.get('review_order_id')

    await log_audit("review_cancelled", user_id=call.from_user.id, resource_type="ReviewFlow", resource_id=str(order_id))

    await review_return_to_source(call, state, origin, order_id)
    await state.clear()

async def review_return_to_source(call: CallbackQuery, state: FSMContext, origin: str, order_id: int):
    if not order_id:
        await safe_edit_or_send(call, "Done.", reply_markup=back("back_to_menu"))
        return

    if origin == "p":
        from bot.handlers.user.renderers import render_purchase_success_from_order
        text, kb = await render_purchase_success_from_order(call.message, order_id)
        if text and kb:
            await safe_edit_or_send(call, text, reply_markup=kb, parse_mode='HTML')
    else:
        call.data = f"orders:view:{order_id}:{origin}"
        from bot.handlers.user.orders import order_view_handler
        await order_view_handler(call)



# --- View Single Review ---

@router.callback_query(F.data.startswith("review_view:"))
async def review_view_handler(call: CallbackQuery):
    await call.answer()
    try:
        order_item_id = int(call.data.split(":")[1])
    except (IndexError, ValueError):
        await call.message.answer("Invalid review data.")
        return

    from bot.database.methods.read import get_review_by_order_item
    review = await get_review_by_order_item(order_item_id)
    if not review or (review.status != "approved" and review.user_id != call.from_user.id):
        await safe_edit_or_send(call, localize("review.list_empty"))
        return

    stars = "⭐" * review.rating + "☆" * (5 - review.rating)
    lines = [
        f"<b>{localize('orders.verified_purchase')}</b>",
        f"📦 {sanitize_html(review.item_name or 'Product')}",
        f"{stars} ({review.rating}/5)",
    ]
    if review.comment:
        lines.append(f"\n💬 {sanitize_html(review.comment)}")
    lines.append(f"\n🕐 {review.created_at.strftime('%Y-%m-%d %H:%M')}")
    if review.status == "pending":
        lines.append(f"⏳ {localize('orders.awaiting_approval')}")
    if review.admin_reply:
        lines.append(f"\n💼 <b>{localize('orders.admin_reply')}</b>:\n{sanitize_html(review.admin_reply)}")

    from bot.keyboards.inline import back
    await safe_edit_or_send(call, "\n".join(lines), reply_markup=back("back_to_menu"), parse_mode="HTML")


# --- View Reviews ---

@router.callback_query(F.data.startswith("reviews:"))
async def view_reviews_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    if EnvKeys.REVIEWS_ENABLED != "1":
        await answer_callback_safe(call, localize("review.disabled"), show_alert=True)
        return

    parts = call.data.split(":")
    item_name = parts[1]
    page = int(parts[2]) if len(parts) > 2 else 0

    paginator = LazyPaginator(
        partial(query_item_reviews, item_name),
        per_page=5,
    )

    reviews = await paginator.get_page(page)
    total_pages = await paginator.get_total_pages()

    if not reviews:
        await safe_edit_or_send(call,
            localize("review.list_empty"),
            reply_markup=back("back_to_item"),
        )
        return

    lines = [localize("review.list_title", name=item_name), ""]
    for r in reviews:
        if r.get('text'):
            lines.append(localize("review.item", rating=r['rating'], text=r['text'][:100]))
        else:
            lines.append(localize("review.item_no_text", rating=r['rating']))

    # Navigation
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    from aiogram.types import InlineKeyboardButton
    from aiogram.enums import ButtonStyle
    kb = InlineKeyboardBuilder()
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton(text="◀️", callback_data=f"reviews:{item_name}:{page - 1}"))
    if total_pages > 1:
        nav_buttons.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton(text="▶️", callback_data=f"reviews:{item_name}:{page + 1}"))
    if nav_buttons:
        kb.row(*nav_buttons)
    kb.row(InlineKeyboardButton(text=localize("btn.back"), callback_data="back_to_item"))

    await safe_edit_or_send(call, "\n".join(lines), reply_markup=kb.as_markup())


# --- Legacy Purchases Fallback ---

@router.callback_query(F.data == "bought_items")
@router.callback_query(F.data.startswith('bought-goods-page_'))
@router.callback_query(F.data.startswith('bought-item:'))
@router.callback_query(F.data == "orders:legacy")
async def legacy_bought_items_redirect(call: CallbackQuery):
    from bot.i18n import localize
    from bot.handlers.user.orders import orders_list_handler
    await call.answer(
        localize("orders.legacy_redirect", default="This legacy purchase history is no longer available. Please use My Orders."),
        show_alert=True
    )
    call.data = "orders:list:0"
    await orders_list_handler(call, answer_callback=False)


# --- Stock Refresh Handlers ---

@router.callback_query(F.data.startswith('refresh:goods:'))
async def refresh_goods_handler(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(':')
    category_id = int(parts[2])
    page = int(parts[3])

    await _render_goods_page(call, state, category_id, page)

@router.callback_query(F.data.startswith('refresh:item:'))
async def refresh_item_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[2]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await safe_edit_or_send(call, localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
        return

    from bot.database.methods.read import invalidate_item_cache, select_item_values_amount, check_value
    await invalidate_item_cache(item_name)

    quantity = await select_item_values_amount(item_name)
    has_infinite = await check_value(item_name)
    stock = -1 if has_infinite else quantity

    current_quantity = data.get('item_quantity', 1)

    alert_text = None
    if stock == 0:
        await state.update_data(item_quantity=1, keypad_value='0')
        if current_quantity > 0:
            alert_text = "Stock changed. The item is now out of stock."
    elif stock != -1 and current_quantity > stock:
        await state.update_data(item_quantity=stock, keypad_value=str(stock))
        alert_text = localize("shop.qty_adjusted_max", stock=stock)

    if alert_text:
        await answer_callback_safe(call, alert_text, show_alert=True)
    else:
        await answer_callback_safe(call)

    await _render_item_page(call, state, item_name, user_id=call.from_user.id)


@router.callback_query(F.data.startswith('restock:subscribe:'))
async def restock_subscribe_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[2]
    item_id = int(item_id_str)

    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await answer_callback_safe(call, localize("shop.item.not_found"), show_alert=True)
        return

    from bot.database.methods.restock_subscriptions import subscribe_to_restock
    result = await subscribe_to_restock(call.from_user.id, item_id)

    if result == "available_now":
        await answer_callback_safe(call, localize("shop.restock.available_now", default="This product is available now."), show_alert=True)
    elif result in ("subscribed", "already_active"):
        await answer_callback_safe(call, localize("shop.restock.subscribed", default="You’ll be notified when this product is available again."), show_alert=True)
    elif result == "item_missing":
        await answer_callback_safe(call, localize("shop.restock.missing", default="Product no longer exists."), show_alert=True)
    elif result == "unlimited":
        await answer_callback_safe(call, localize("shop.restock.available_now", default="This product is available now."), show_alert=True)
    else:
        await answer_callback_safe(call, localize("shop.restock.error", default="Unable to update the alert right now."), show_alert=True)

    await _render_item_page(call, state, item_name, user_id=call.from_user.id)


@router.callback_query(F.data.startswith('restock:cancel:'))
async def restock_cancel_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[2]
    item_id = int(item_id_str)

    data = await state.get_data()
    item_name = data.get('csrf_item')

    from bot.database.methods.restock_subscriptions import cancel_restock_subscription
    await cancel_restock_subscription(call.from_user.id, item_id)

    await answer_callback_safe(call, localize("shop.restock.cancelled", default="Restock alert cancelled."), show_alert=True)

    if item_name and str(data.get('item_id')) == item_id_str:
        await _render_item_page(call, state, item_name, user_id=call.from_user.id)


# --- Post-Purchase Action Panel Handlers ---

@router.callback_query(F.data.startswith("buy_again:"))
async def buy_again_handler(call: CallbackQuery, state: FSMContext):
    item_id_str = call.data.split(':')[1]
    data = await state.get_data()
    item_name = data.get('csrf_item')

    if not item_name or str(data.get('item_id')) != item_id_str:
        await safe_edit_or_send(call, localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
        return

    await answer_callback_safe(call)
    await state.update_data(item_quantity=1, keypad_value='0')
    await _render_item_page(call, state, item_name, user_id=call.from_user.id)


# --- Promo code text input (catch-all, must be AFTER state-specific message handlers) ---

class AwaitingPromoFilter(Filter):
    async def __call__(self, message: Message, state: FSMContext) -> bool:
        txt = (message.text or "").strip()
        if not txt or txt.startswith("/"):
            return False
        data = await state.get_data()
        return bool(data.get('awaiting_promo'))

@router.message(F.text, AwaitingPromoFilter())
async def promo_code_text_handler(message: Message, state: FSMContext):
    """Handle promo code text input when awaiting_promo is set."""
    import html as _html
    from bot.i18n.main import current_locale

    data = await state.get_data()
    if not data.get('awaiting_promo'):
        return  # Not awaiting promo input — skip

    item_name = data.get('csrf_item')
    if not item_name:
        await state.update_data(awaiting_promo=False, promo_prompt_msg_id=None)
        return

    code = (message.text or "").strip().upper()
    valid, error_key, promo_data = await validate_promo_for_item(code, item_name, message.from_user.id)

    item_id = data.get('item_id')
    prompt_msg_id = data.get('promo_prompt_msg_id')
    is_ar = (current_locale.get() == "ar")

    # Clean up the previous prompt message & user's typed code for a tidy UX (best-effort)
    try:
        await message.delete()
    except Exception:
        pass
    if prompt_msg_id:
        try:
            await message.bot.delete_message(chat_id=message.chat.id, message_id=int(prompt_msg_id))
        except Exception:
            pass

    if not valid:
        err_text = localize(error_key)
        prefix = "" if err_text.lstrip().startswith("❌") else "❌ "
        retry_hint = (
            "جرّب إدخال كود آخر مباشرة، أو اضغط <b>رجوع</b> للعودة للطلب."
            if is_ar
            else "Send another code to try again, or tap <b>Back</b> to return to your order."
        )
        err_msg = await message.answer(
            f"{prefix}<b>{_html.escape(err_text)}</b>\n\n<i>{retry_hint}</i>",
            reply_markup=back(f"checkout:{item_id}"),
            parse_mode="HTML",
        )
        # Stay in awaiting_promo=True so the user can retry immediately without extra clicks
        await state.update_data(awaiting_promo=True, promo_prompt_msg_id=err_msg.message_id)
        return

    # Store promo data for discounted price display
    await state.update_data(
        applied_promo=code,
        applied_promo_silent=False,
        applied_promo_data={
            'discount_type': promo_data.get('discount_type'),
            'discount_value': str(promo_data.get('discount_value', 0)),
        },
        awaiting_promo=False,
        promo_prompt_msg_id=None,
    )

    notice = (
        f"✅ تم تطبيق كود الخصم <code>{_html.escape(code)}</code> بنجاح!"
        if is_ar
        else f"✅ Promo code <code>{_html.escape(code)}</code> applied!"
    )
    # Immediately display the updated discounted checkout page
    await _render_checkout_page(
        message,
        state,
        item_name,
        str(item_id),
        user_id=message.from_user.id,
        notice=notice,
    )
async def _render_item_page_by_id(event, state: FSMContext, item_id: int, *, back_data: str = "shop", user_id: int, send_new: bool = False):
    from bot.database.methods.read import get_item_info_by_id
    item = await get_item_info_by_id(item_id)
    if not item:
        if isinstance(event, CallbackQuery):
            if send_new:
                await event.message.answer(localize("shop.item.not_found"), reply_markup=back(back_data))
            else:
                await safe_edit_or_send(event, localize("shop.item.not_found"), reply_markup=back(back_data))
        else:
            await event.answer(localize("shop.item.not_found"), reply_markup=back(back_data))
        return

    await state.update_data(
        item_quantity=1,
        keypad_value='0',
        item_id=item_id,
        csrf_item=item['name'],
        item_back_data=back_data,
        applied_promo_silent=False,
    )
    await _render_item_page(event, state, item['name'], back_data=back_data, user_id=user_id, send_new=send_new)


@router.callback_query(F.data.startswith("direct_item:"))
async def direct_item_handler(call: CallbackQuery, state: FSMContext):
    item_id = int(call.data.split(':')[1])
    await answer_callback_safe(call)
    await _render_item_page_by_id(call, state, item_id, back_data='back_to_menu', user_id=call.from_user.id, send_new=True)


@router.callback_query(F.data.startswith("abandoned_claim:"))
async def abandoned_claim_offer_handler(call: CallbackQuery, state: FSMContext):
    """1-tap direct special-price claim from Abandoned Checkout Recovery (auto-applies private promo silently)."""
    from bot.database.methods.read import get_item_info_by_id, validate_promo_for_item
    from bot.i18n.main import current_locale

    parts = call.data.split(":", 2)
    if len(parts) < 3 or not parts[1].isdigit():
        await answer_callback_safe(call, "Invalid offer.", show_alert=True)
        return

    item_id = int(parts[1])
    promo_code = parts[2].strip()
    is_ar = current_locale.get() == "ar"

    item = await get_item_info_by_id(item_id)
    if not item or not item.get("is_enabled", True):
        await answer_callback_safe(
            call,
            "هذا المنتج غير متوفر حالياً." if is_ar else "This product is currently unavailable.",
            show_alert=True,
        )
        return

    valid, _, _ = await validate_promo_for_item(promo_code, item["name"], call.from_user.id)
    if not valid:
        await answer_callback_safe(
            call,
            localize(
                "abandoned.claim_expired",
                default="⏳ This special price offer has expired or was already used.",
            ),
            show_alert=True,
        )
        await _render_item_page_by_id(call, state, item_id, back_data="back_to_menu", user_id=call.from_user.id, send_new=True)
        return

    await state.update_data(
        item_quantity=1,
        keypad_value="0",
        item_id=item["id"],
        csrf_item=item["name"],
        item_back_data="back_to_menu",
        applied_promo=promo_code,
        applied_promo_silent=True,
    )
    await answer_callback_safe(
        call,
        localize(
            "abandoned.claim_applied",
            default="✅ Your special price has been applied!",
        ),
    )
    await continue_product_checkout(call, state, item["id"], 1)
