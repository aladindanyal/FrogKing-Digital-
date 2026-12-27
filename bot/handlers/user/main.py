from typing import Union
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, FSInputFile
from bot.misc.utils import answer_callback_safe
from aiogram.enums.chat_type import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

import datetime

from bot.database.methods import (
    select_max_role_id, create_user, check_role, check_user,
    select_user_operations, select_user_items, check_user_cached
)
from bot.database.methods.read import get_cart_count, get_store_settings, get_referral_percent
from bot.database.methods.lazy_queries import query_user_operations_history
from bot.handlers.other import check_sub_channel, _parse_channel_username
from bot.keyboards import main_menu, back, profile_keyboard, check_sub
from bot.keyboards.inline import simple_buttons, lazy_paginated_keyboard
from bot.misc import EnvKeys
from bot.misc.utils import safe_edit_or_send
from bot.misc.metrics import get_metrics
from bot.i18n import localize
from bot.logger_mesh import logger

router = Router()

hero_message_registry: dict[tuple[int, int], int] = {}

async def store_main_menu_hero(chat_id: int, user_id: int, message_id: int) -> None:
    logger.info(f"Storing hero message_id {message_id} for user {user_id} in chat {chat_id}")
    hero_message_registry[(chat_id, user_id)] = message_id

async def delete_main_menu_hero_safe(bot, chat_id: int, user_id: int) -> None:
    hero_message_id = hero_message_registry.get((chat_id, user_id))
    if not hero_message_id:
        logger.info(f"No tracked hero message for user {user_id} in chat {chat_id} to delete.")
        return

    logger.info(f"Attempting to delete tracked hero message_id {hero_message_id} for user {user_id} in chat {chat_id}.")
    try:
        await bot.delete_message(chat_id=chat_id, message_id=hero_message_id)
        logger.info(f"Successfully deleted hero message_id {hero_message_id}")
    except TelegramBadRequest as e:
        logger.warning(f"TelegramBadRequest deleting hero message_id {hero_message_id}: {e}")
    except TelegramForbiddenError as e:
        logger.warning(f"TelegramForbiddenError deleting hero message_id {hero_message_id}: {e}")
    finally:
        hero_message_registry.pop((chat_id, user_id), None)

def _render_menu_icon(
    raw_value,
    default_glyph: str = "",
    *,
    allow_custom_emojis: bool = True,
) -> str:
    """Render an icon slot accepting: empty (default), 'none'/'-'/'off' (hide), unicode emoji, 19-digit custom_emoji_id, or 'id|fallback'."""
    import html as _html

    raw = str(raw_value or "").strip()
    if not raw:
        return default_glyph
    if raw.lower() in ("none", "off", "hide", "-"):
        return ""
    if "|" in raw:
        eid_part, fb_part = raw.split("|", 1)
        eid_part = eid_part.strip()
        fb = _html.escape(fb_part.strip()) or default_glyph or "✨"
        if eid_part.isdigit():
            if allow_custom_emojis:
                return f'<tg-emoji emoji-id="{eid_part}">{fb}</tg-emoji>'
            return fb
    if raw.isdigit():
        fb = default_glyph or "✨"
        if allow_custom_emojis:
            return f'<tg-emoji emoji-id="{raw}">{fb}</tg-emoji>'
        return fb
    return _html.escape(raw)


def _with_icon(icon: str, text: str) -> str:
    return f"{icon} {text}" if icon else text


def _format_social_proof_line(
    stats: dict | None,
    locale: str | None,
    *,
    settings=None,
    allow_custom_emojis: bool = True,
) -> str:
    if not stats:
        return ""
    orders = int(stats.get("completed_orders") or 0)
    reviews = int(stats.get("review_count") or 0)
    avg = float(stats.get("avg_rating") or 0.0)
    is_ar = (locale == "ar")

    ic_orders = _render_menu_icon(
        getattr(settings, "proof_orders_emoji", None) if settings else None,
        "⚡",
        allow_custom_emojis=allow_custom_emojis,
    )
    ic_instant = _render_menu_icon(
        getattr(settings, "proof_instant_emoji", None) if settings else None,
        "🛡️",
        allow_custom_emojis=allow_custom_emojis,
    )
    ic_support = _render_menu_icon(
        getattr(settings, "proof_support_emoji", None) if settings else None,
        "💬",
        allow_custom_emojis=allow_custom_emojis,
    )

    if reviews > 0 and orders > 0:
        if is_ar:
            return f"⭐ <b>{avg}/5</b> ({reviews})  ·  {_with_icon(ic_orders, f'<b>{orders:,}+</b> طلب')}  ·  {_with_icon(ic_instant, 'فوري')}"
        return f"⭐ <b>{avg}/5</b> ({reviews})  ·  {_with_icon(ic_orders, f'<b>{orders:,}+</b> Orders')}  ·  {_with_icon(ic_instant, 'Instant')}"
    if orders > 0:
        if is_ar:
            return f"{_with_icon(ic_orders, f'<b>{orders:,}+</b> طلب')}  ·  {_with_icon(ic_instant, 'فوري')}  ·  {_with_icon(ic_support, '24/7')}"
        return f"{_with_icon(ic_orders, f'<b>{orders:,}+</b> Orders')}  ·  {_with_icon(ic_instant, 'Instant')}  ·  {_with_icon(ic_support, '24/7')}"
    if is_ar:
        return f"{_with_icon(ic_instant, 'متجر موثّق')}  ·  {_with_icon(ic_orders, 'فوري')}  ·  {_with_icon(ic_support, '24/7')}"
    return f"{_with_icon(ic_instant, 'Verified')}  ·  {_with_icon(ic_orders, 'Instant')}  ·  {_with_icon(ic_support, '24/7')}"


def _fmt_money_display(amount, currency: str | None = None) -> str:
    try:
        val = float(amount or 0)
    except (TypeError, ValueError):
        val = 0.0
    cur = (currency or EnvKeys.PAY_CURRENCY or "USD").upper()
    if cur in ("USD", "USDT"):
        return f"${val:,.2f}"
    return f"{val:,.2f} {cur}"


def _build_rank_line_for_menu(
    total_spent,
    growth_cfg,
    settings,
    *,
    locale: str | None = None,
    allow_custom_emojis: bool = True,
) -> str:
    from bot.misc.services.growth_service import format_rank_badge

    if not growth_cfg:
        return ""
    raw_rank = str(getattr(settings, "rank_emoji", "") or "").strip() if settings else ""
    rank_override = (
        _render_menu_icon(raw_rank, "👑", allow_custom_emojis=allow_custom_emojis)
        if raw_rank
        else None
    )
    raw_cb = str(getattr(settings, "cashback_emoji", "") or "").strip() if settings else ""
    cb_override = (
        _render_menu_icon(raw_cb, "💸", allow_custom_emojis=allow_custom_emojis)
        if raw_cb
        else None
    )
    return format_rank_badge(
        total_spent,
        growth_cfg,
        locale=locale,
        rank_icon_override=rank_override,
        cashback_icon_override=cb_override,
    )


def build_main_menu_text(
    settings,
    *,
    social_proof_stats: dict | None = None,
    locale: str | None = None,
    allow_custom_emojis: bool = True,
    rank_badge_line: str | None = None,
    user_name: str | None = None,
    user_id: int | None = None,
    balance=None,
    currency: str | None = None,
    sale_summary: dict | None = None,
) -> str:
    import html
    from bot.i18n import localize
    from bot.i18n.dynamic import get_localized_field

    is_ar = (locale == "ar")
    title_val = get_localized_field(settings, "main_menu_title") if settings else ""
    title = title_val if title_val else localize("menu.title")

    desc_val = get_localized_field(settings, "main_menu_description") if settings else ""
    desc = desc_val if desc_val else ""

    footer_val = get_localized_field(settings, "main_menu_footer") if settings else ""
    footer = footer_val if footer_val else ""

    title_icon = _render_menu_icon(
        getattr(settings, "welcome_emoji_id", None) if settings else None,
        "🟢",
        allow_custom_emojis=allow_custom_emojis,
    )
    greeting_icon = _render_menu_icon(
        getattr(settings, "greeting_emoji", None) if settings else None,
        "👋",
        allow_custom_emojis=allow_custom_emojis,
    )
    tg_id_icon = _render_menu_icon(
        getattr(settings, "telegram_id_emoji", None) if settings else None,
        "💳",
        allow_custom_emojis=allow_custom_emojis,
    )
    bal_icon = _render_menu_icon(
        getattr(settings, "balance_emoji", None) if settings else None,
        "💰",
        allow_custom_emojis=allow_custom_emojis,
    )
    footer_icon = _render_menu_icon(
        getattr(settings, "footer_emoji", None) if settings else None,
        "",
        allow_custom_emojis=allow_custom_emojis,
    )

    from bot.misc.utils import escape_preserving_tg_emoji

    safe_title = escape_preserving_tg_emoji(title, allow_custom_emojis=allow_custom_emojis)
    text = _with_icon(title_icon, f"<b>{safe_title}</b>")
    if user_name:
        greeting_core = (
            f"أهلاً بك، <b>{html.escape(str(user_name))}</b>!"
            if is_ar
            else f"Hello, <b>{html.escape(str(user_name))}</b>!"
        )
        text += f"\n{_with_icon(greeting_icon, greeting_core)}"

    card_style = str(getattr(settings, "welcome_card_style", "quote") or "quote").strip().lower() if settings else "quote"

    def _wrap_card(lines_list: list[str]) -> str:
        body = "\n".join(lines_list)
        if card_style == "blue_frame":
            return f"🔹 ─────────────────\n{body}\n🔹 ─────────────────"
        return f"<blockquote>{body}</blockquote>"

    if user_id is not None:
        bal_str = _fmt_money_display(balance, currency)
        if is_ar:
            acc_lines = [
                _with_icon(tg_id_icon, f"المعرّف: <code>{user_id}</code>"),
                _with_icon(bal_icon, f"الرصيد: <b>{bal_str}</b>"),
            ]
        else:
            acc_lines = [
                _with_icon(tg_id_icon, f"Telegram ID: <code>{user_id}</code>"),
                _with_icon(bal_icon, f"Balance: <b>{bal_str}</b>"),
            ]
        if rank_badge_line:
            acc_lines.append(rank_badge_line)
        text += "\n\n" + _wrap_card(acc_lines)
    elif rank_badge_line:
        text += "\n\n" + _wrap_card([rank_badge_line])

    if sale_summary:
        from bot.misc.ui_theme import format_sale_banner_html
        sale_banner = format_sale_banner_html(
            sale_summary,
            locale=locale or "en",
            variant="home",
            allow_custom_emojis=allow_custom_emojis,
        )
        if sale_banner:
            text += f"\n\n{sale_banner}"

    if desc:
        text += f"\n\n{escape_preserving_tg_emoji(desc, allow_custom_emojis=allow_custom_emojis)}"

    if settings is None or getattr(settings, "social_proof_enabled", True):
        proof_line = _format_social_proof_line(
            social_proof_stats,
            locale,
            settings=settings,
            allow_custom_emojis=allow_custom_emojis,
        )
        if proof_line:
            text += f"\n\n{proof_line}"

    if footer:
        footer_html = f"<b>{escape_preserving_tg_emoji(footer, allow_custom_emojis=allow_custom_emojis)}</b>"
        if footer_icon:
            footer_html = f"{footer_html} {footer_icon}"
        text += f"\n\n{footer_html}"
    elif footer_icon:
        text += f"\n\n{footer_icon}"
    return text

async def send_fresh_main_menu(
    call: CallbackQuery,
    role_data: int,
    channel_username: str,
    user_id: int,
    *,
    delete_source_if_safe: bool = True,
    include_image: bool = False,
) -> None:
    from bot.database.methods.read import get_main_menu_buttons, get_live_social_proof_stats
    from bot.misc.services.growth_service import get_growth_settings, format_rank_badge
    from bot.i18n.main import current_locale
    from bot.handlers.user.shop_and_goods import delete_product_image_safe
    import os

    settings = await get_store_settings()
    locale = current_locale.get()
    proof_stats = await get_live_social_proof_stats() if (settings is None or getattr(settings, "social_proof_enabled", True)) else None
    miniapp_url = getattr(settings, "miniapp_url", None) if settings else None

    u_info = None
    growth_cfg = None
    rank_line = ""
    fallback_rank_line = ""
    try:
        growth_cfg = await get_growth_settings()
        u_info = await check_user_cached(user_id)
        total_spent_val = (u_info or {}).get("total_spent", 0)
        rank_line = _build_rank_line_for_menu(
            total_spent_val, growth_cfg, settings, locale=locale, allow_custom_emojis=True
        )
        fallback_rank_line = _build_rank_line_for_menu(
            total_spent_val, growth_cfg, settings, locale=locale, allow_custom_emojis=False
        )
    except Exception:
        rank_line = ""
        fallback_rank_line = ""

    display_name = (
        getattr(call.from_user, "first_name", None)
        or (u_info or {}).get("first_name")
        or getattr(call.from_user, "username", None)
        or "Guest"
    )
    user_balance = (u_info or {}).get("balance", 0)

    await delete_product_image_safe(call.bot, user_id, user_id)

    from bot.misc.services.sale_service import get_storefront_sale_summary
    sale_summary = None
    try:
        sale_summary = await get_storefront_sale_summary()
    except Exception:
        sale_summary = None

    buttons = await get_main_menu_buttons()
    text = build_main_menu_text(
        settings,
        social_proof_stats=proof_stats,
        locale=locale,
        allow_custom_emojis=True,
        rank_badge_line=rank_line,
        user_name=display_name,
        user_id=user_id,
        balance=user_balance,
        currency=EnvKeys.PAY_CURRENCY,
        sale_summary=sale_summary,
    )
    markup = main_menu(role=role_data, buttons_config=buttons, locale=locale, helper=EnvKeys.HELPER_ID, miniapp_url=miniapp_url, allow_custom_emojis=True)

    msg = call.message
    if delete_source_if_safe and msg:
        can_delete = True
        if getattr(msg, "photo", None) or getattr(msg, "video", None) or getattr(msg, "document", None) or getattr(msg, "animation", None) or getattr(msg, "audio", None) or getattr(msg, "voice", None):
            can_delete = False
        elif getattr(msg, "date", 0) == 0:  # InaccessibleMessage
            can_delete = False
        elif msg.text and ("Receipt" in msg.text or "Order Reference" in msg.text):
            can_delete = False

        if can_delete:
            try:
                await msg.delete()
            except TelegramBadRequest:
                pass
            except TelegramForbiddenError:
                pass

    image_path = settings.main_menu_image_path if settings else None
    if include_image and image_path and os.path.exists(image_path):
        await delete_main_menu_hero_safe(call.bot, user_id, user_id)
        try:
            hero_msg = await call.bot.send_photo(chat_id=user_id, photo=FSInputFile(image_path))
            await store_main_menu_hero(user_id, user_id, hero_msg.message_id)
        except Exception as e:
            logger.warning(f"Failed to send main menu hero image: {e}")

    try:
        await call.bot.send_message(
            chat_id=user_id,
            text=text,
            reply_markup=markup,
            parse_mode='HTML'
        )
    except TelegramBadRequest:
        # Fallback cleanly if a custom_emoji_id was configured without Telegram Premium active
        fallback_text = build_main_menu_text(
            settings,
            social_proof_stats=proof_stats,
            locale=locale,
            allow_custom_emojis=False,
            rank_badge_line=fallback_rank_line,
            user_name=display_name,
            user_id=user_id,
            balance=user_balance,
            currency=EnvKeys.PAY_CURRENCY,
            sale_summary=sale_summary,
        )
        fallback_markup = main_menu(role=role_data, buttons_config=buttons, locale=locale, helper=EnvKeys.HELPER_ID, miniapp_url=miniapp_url, allow_custom_emojis=False)
        await call.bot.send_message(
            chat_id=user_id,
            text=fallback_text,
            reply_markup=fallback_markup,
            parse_mode='HTML'
        )

async def render_main_menu(message: Message, role_data: int, channel_username: str, user_id: int, *, include_image: bool = False):
    from bot.database.methods.read import get_main_menu_buttons, get_live_social_proof_stats
    from bot.misc.services.growth_service import get_growth_settings, format_rank_badge
    from bot.i18n.main import current_locale
    import os

    settings = await get_store_settings()
    locale = current_locale.get()
    proof_stats = await get_live_social_proof_stats() if (settings is None or getattr(settings, "social_proof_enabled", True)) else None
    miniapp_url = getattr(settings, "miniapp_url", None) if settings else None

    u_info = None
    growth_cfg = None
    rank_line = ""
    fallback_rank_line = ""
    try:
        growth_cfg = await get_growth_settings()
        u_info = await check_user_cached(user_id)
        total_spent_val = (u_info or {}).get("total_spent", 0)
        rank_line = _build_rank_line_for_menu(
            total_spent_val, growth_cfg, settings, locale=locale, allow_custom_emojis=True
        )
        fallback_rank_line = _build_rank_line_for_menu(
            total_spent_val, growth_cfg, settings, locale=locale, allow_custom_emojis=False
        )
    except Exception:
        rank_line = ""
        fallback_rank_line = ""

    display_name = (
        getattr(message.from_user, "first_name", None)
        or (u_info or {}).get("first_name")
        or getattr(message.from_user, "username", None)
        or "Guest"
    )
    user_balance = (u_info or {}).get("balance", 0)

    from bot.misc.services.sale_service import get_storefront_sale_summary
    sale_summary = None
    try:
        sale_summary = await get_storefront_sale_summary()
    except Exception:
        sale_summary = None

    buttons = await get_main_menu_buttons()
    text = build_main_menu_text(
        settings,
        social_proof_stats=proof_stats,
        locale=locale,
        allow_custom_emojis=True,
        rank_badge_line=rank_line,
        user_name=display_name,
        user_id=user_id,
        balance=user_balance,
        currency=EnvKeys.PAY_CURRENCY,
        sale_summary=sale_summary,
    )
    markup = main_menu(role=role_data, buttons_config=buttons, locale=locale, helper=EnvKeys.HELPER_ID, miniapp_url=miniapp_url, allow_custom_emojis=True)
    image_path = settings.main_menu_image_path if settings else None

    if image_path and not os.path.exists(image_path):
        logger.warning(f"Main menu image path exists but file is missing: {image_path}")
        image_path = None

    if include_image and image_path:
        await delete_main_menu_hero_safe(message.bot, message.chat.id, user_id)
        try:
            hero_msg = await message.answer_photo(photo=FSInputFile(image_path))
            await store_main_menu_hero(message.chat.id, user_id, hero_msg.message_id)
        except Exception as e:
            logger.warning(f"Failed to send main menu image: {e}")

    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    except TelegramForbiddenError:
        pass
    try:
        await message.answer(text, reply_markup=markup, parse_mode='HTML')
    except TelegramBadRequest:
        fallback_text = build_main_menu_text(
            settings,
            social_proof_stats=proof_stats,
            locale=locale,
            allow_custom_emojis=False,
            rank_badge_line=fallback_rank_line,
            user_name=display_name,
            user_id=user_id,
            balance=user_balance,
            currency=EnvKeys.PAY_CURRENCY,
            sale_summary=sale_summary,
        )
        fallback_markup = main_menu(role=role_data, buttons_config=buttons, locale=locale, helper=EnvKeys.HELPER_ID, miniapp_url=miniapp_url, allow_custom_emojis=False)
        await message.answer(fallback_text, reply_markup=fallback_markup, parse_mode='HTML')



@router.message(F.text.func(lambda t: bool(t) and t.strip().lower().startswith('/start')))
async def start(message: Message, state: FSMContext):
    """
    Handle /start:
    - Ensure user exists (register if new)
    - (Optional) Check channel subscription
    - Show the main menu
    """
    if message.chat.type != ChatType.PRIVATE:
        return

    user_id = message.from_user.id
    await state.clear()

    owner_max_role = await select_max_role_id()
    raw_payload = (message.text or "").strip()[7:].strip() if len((message.text or "").strip()) > 7 else ""
    deep_link_item_id = None
    referral_id = None
    campaign_code = None
    acquisition_source = None
    if raw_payload.startswith("item_") and raw_payload[5:].isdigit():
        deep_link_item_id = int(raw_payload[5:])
        acquisition_source = f"item_{deep_link_item_id}"
    elif raw_payload.lower().startswith(("ad_", "camp_")):
        import re as _re
        raw_slug = raw_payload.split("_", 1)[1].strip().lower()
        clean_slug = _re.sub(r"[^a-z0-9_-]", "", raw_slug)[:48]
        if clean_slug:
            campaign_code = clean_slug
            acquisition_source = f"ad_{clean_slug}"
    elif raw_payload.isdigit() and raw_payload != str(user_id):
        referral_id = raw_payload
        acquisition_source = "referral"
    user_role = owner_max_role if user_id == EnvKeys.OWNER_ID else 1

    is_new_user = (await check_user(user_id)) is None

    from bot.database.methods.profile import normalize_profile
    username, first_name, last_name = normalize_profile(
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        last_name=message.from_user.last_name
    )

    # registration_date is DateTime
    await create_user(
        telegram_id=int(user_id),
        registration_date=datetime.datetime.now(datetime.timezone.utc),
        referral_id=int(referral_id) if referral_id else None,
        role=user_role,
        telegram_username=username,
        first_name=first_name,
        last_name=last_name,
        acquisition_source=acquisition_source,
    )

    # Record click on TrafficCampaign (auto-creating ad-hoc campaign rows so zero ad traffic is ever lost!)
    if campaign_code:
        try:
            from sqlalchemy import select as _sa_sel
            from bot.database import Database as _Db
            from bot.database.models.main import TrafficCampaign
            async with _Db().session() as _cs:
                camp = (
                    await _cs.execute(_sa_sel(TrafficCampaign).where(TrafficCampaign.code == campaign_code))
                ).scalar_one_or_none()
                if camp is None:
                    camp = TrafficCampaign(
                        code=campaign_code,
                        name=campaign_code.replace("_", " ").replace("-", " ").title(),
                        total_clicks=1,
                        is_active=True,
                    )
                    _cs.add(camp)
                else:
                    camp.total_clicks = int(camp.total_clicks or 0) + 1
                await _cs.commit()
        except Exception as _camp_exc:
            logger.warning("Failed to record campaign click for code=%s: %s", campaign_code, _camp_exc)

    if is_new_user:
        metrics = get_metrics()
        if metrics:
            metrics.track_event("registration", user_id)

    # Non-blocking background check of official channel membership for Store Intelligence analytics
    async def _bg_check_channel_sub(_bot, _uid: int) -> None:
        try:
            from bot.database import Database as _CDb
            from bot.database.models.main import GrowthSettings as _GS, User as _U
            from bot.misc.services.growth_service import _normalize_channel_target as _norm_ch

            async with _CDb().session() as _s:
                _gs = await _s.get(_GS, 1)
                _raw_ch = str(getattr(_gs, "sales_feed_channel", "") or "").strip() if _gs else ""
                if not _raw_ch:
                    return
                _u = await _s.get(_U, int(_uid))
                if not _u:
                    return
                _now = datetime.datetime.now(datetime.timezone.utc)
                _chk = getattr(_u, "channel_checked_at", None)
                if _chk is not None:
                    _chk_u = _chk.astimezone(datetime.timezone.utc) if _chk.tzinfo else _chk.replace(tzinfo=datetime.timezone.utc)
                    if (_now - _chk_u).total_seconds() < 900:
                        return
                _member = await _bot.get_chat_member(chat_id=_norm_ch(_raw_ch), user_id=int(_uid))
                _status = str(getattr(_member, "status", "") or "").lower()
                _u.is_channel_member = _status in ("member", "administrator", "creator", "restricted")
                _u.channel_checked_at = _now
                await _s.commit()
        except Exception:
            pass

    try:
        import asyncio as _asyncio
        _asyncio.create_task(_bg_check_channel_sub(message.bot, int(user_id)))
    except Exception:
        pass

    channel_username = _parse_channel_username()
    role_data = await check_role(user_id)

    # Mandatory subscription check (dashboard GrowthSettings or legacy .env)
    try:
        from bot.misc.services.growth_service import get_mandatory_channel_config
        mand_chat_id, mand_url = await get_mandatory_channel_config()
        if mand_chat_id and mand_url and user_id != EnvKeys.OWNER_ID:
            chat_member = await message.bot.get_chat_member(chat_id=mand_chat_id, user_id=user_id)
            if not await check_sub_channel(chat_member):
                from bot.i18n.main import current_locale
                markup = check_sub(mand_url)
                sub_prompt = (
                    "👑 <b>مرحباً بك في متجر FrogKing!</b>\n\n"
                    "<blockquote>🎁 <b>اشترك في قناتنا الرسمية واحصل على:</b>\n"
                    "🔥 عروض الفلاش سيل والخصومات الحصرية أولاً بأول\n"
                    "🎟️ كوبونات خصم مجانية وهدايا للمشتركين\n"
                    "✅ إثباتات تسليم فورية وتنبيهات توفر المنتجات</blockquote>\n\n"
                    "📌 <b>لفتح المتجر وتصفح المنتجات (خطوتين فقط):</b>\n"
                    "1️⃣ اضغط <b>«👑 قناة العروض والإثباتات الرسمية»</b> واشترك بالقناة.\n"
                    "2️⃣ ارجع هنا واضغط <b>«✅ اشتركت — افتح المتجر الآن»</b> 👇"
                    if current_locale.get() == "ar"
                    else "👑 <b>Welcome to FrogKing Store!</b>\n\n"
                    "<blockquote>🎁 <b>Join our Official Channel to unlock:</b>\n"
                    "🔥 Exclusive Flash Sales &amp; instant price drops\n"
                    "🎟️ Free giveaway coupons &amp; subscriber perks\n"
                    "✅ Live delivery proofs &amp; restock alerts</blockquote>\n\n"
                    "📌 <b>Unlock the store in 2 quick steps:</b>\n"
                    "1️⃣ Tap <b>«👑 Official Deals &amp; Proofs Channel»</b> and press <b>Join</b>.\n"
                    "2️⃣ Come back here and tap <b>«✅ I Subscribed — Unlock Store»</b> 👇"
                )
                await message.answer(sub_prompt, reply_markup=markup, parse_mode="HTML")
                try:
                    await message.delete()
                except Exception:
                    pass
                return
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        # Ignore channel errors (private channel, bot not yet admin, etc.)
        logger.warning(f"Channel subscription check failed for user {user_id}: {e}")

    if deep_link_item_id:
        from bot.database.methods import get_item_info_by_id
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from aiogram.enums import ButtonStyle
        import html as _html
        item = await get_item_info_by_id(deep_link_item_id)
        if item and item.get("is_enabled", True):
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=localize("btn.view_product", default="🛒 View & Buy Product"),
                            callback_data=f"item_{deep_link_item_id}",
                            style=ButtonStyle.SUCCESS,
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text=localize("btn.to_menu", default="🏠 Home"),
                            callback_data="back_to_menu",
                        )
                    ],
                ]
            )
            await message.answer(
                f"🛍️ <b>{_html.escape(str(item.get('name', '')))}</b>\n"
                f"💵 <b>{item.get('price')} {EnvKeys.PAY_CURRENCY}</b>\n\n"
                f"👇 Tap below to continue to checkout:",
                reply_markup=kb,
                parse_mode="HTML",
            )
            await state.clear()
            return

    await render_main_menu(message, role_data, channel_username, user_id, include_image=True)
    # Don't call state.clear() before delete_main_menu_hero_safe is executed inside render_main_menu... wait, the hero is stored! So if we clear state here it's fine for FSM but we don't rely on it anymore.
    await state.clear()


@router.callback_query(F.data == "back_to_menu")
async def back_to_menu_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    """
    Return user to the main menu.
    """
    user_id = call.from_user.id
    user = await check_user_cached(user_id)
    if not user:
        from bot.database.methods.profile import normalize_profile
        username, first_name, last_name = normalize_profile(call.from_user)

        await create_user(
            telegram_id=user_id,
            registration_date=datetime.datetime.now(datetime.timezone.utc),
            referral_id=None,
            role=1,
            telegram_username=username,
            first_name=first_name,
            last_name=last_name
        )
        user = await check_user_cached(user_id)

    role_id = user.get('role_id')

    channel_username = _parse_channel_username()

    await send_fresh_main_menu(call, role_id, channel_username, user_id)
    await state.clear()


@router.callback_query(F.data == "rules")
async def rules_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)
    """
    Show rules text if provided in ENV.
    """
    rules_data = EnvKeys.RULES
    if rules_data:
        await safe_edit_or_send(call, rules_data, reply_markup=back("profile"))
    else:
        await answer_callback_safe(call, localize("rules.not_set"))
    await state.clear()


@router.callback_query(F.data == "profile")
async def profile_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)
    """
    Send structured My Profile card (Name, Telegram ID, Balance, Orders, Spent, Member since, VIP Rank).
    """
    import html
    from bot.database import Database
    from bot.database.methods.orders import count_user_orders
    from bot.misc.services.growth_service import get_growth_settings, format_profile_loyalty_block
    from bot.i18n.main import current_locale

    user_id = call.from_user.id
    tg_user = call.from_user
    user_info = await check_user_cached(user_id) or {}
    locale = current_locale.get() or "en"
    is_ar = locale == "ar"

    balance = user_info.get("balance") or 0
    total_spent = user_info.get("total_spent") or 0
    items_count = await select_user_items(user_id)
    try:
        async with Database().session() as s:
            orders_count = await count_user_orders(s, user_id)
    except Exception:
        orders_count = items_count

    display_orders = max(int(orders_count or 0), int(items_count or 0))
    display_name = tg_user.first_name or user_info.get("first_name") or tg_user.username or "Customer"

    reg_dt = user_info.get("registration_date")
    member_since = "—"
    if isinstance(reg_dt, datetime.datetime):
        member_since = reg_dt.strftime("%d %b %Y")
    elif isinstance(reg_dt, str) and reg_dt:
        try:
            parsed = datetime.datetime.fromisoformat(reg_dt.replace("Z", "+00:00"))
            member_since = parsed.strftime("%d %b %Y")
        except Exception:
            member_since = reg_dt[:10]

    markup = profile_keyboard(helper=EnvKeys.HELPER_ID)
    loyalty_block = ""
    try:
        growth_cfg = await get_growth_settings()
        loyalty_block = format_profile_loyalty_block(
            total_spent,
            user_info.get("total_cashback_earned", 0),
            growth_cfg,
            currency=EnvKeys.PAY_CURRENCY,
            locale=locale,
        )
    except Exception:
        loyalty_block = ""

    bal_str = _fmt_money_display(balance, EnvKeys.PAY_CURRENCY)
    spent_str = _fmt_money_display(total_spent, EnvKeys.PAY_CURRENCY)

    if is_ar:
        text = (
            f"🛡️ <b>ملفي الشخصي</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"📋 <b>الاسم:</b> {html.escape(str(display_name))}\n"
            f"💳 <b>معرّف تيليغرام:</b> <code>{user_id}</code>\n\n"
            f"💰 <b>الرصيد:</b> {bal_str}\n"
            f"📦 <b>الطلبات:</b> {display_orders}\n"
            f"💵 <b>إجمالي المشتريات:</b> {spent_str}\n"
            f"📅 <b>عضو منذ:</b> {member_since}"
        )
    else:
        text = (
            f"🛡️ <b>My Profile</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"📋 <b>Name:</b> {html.escape(str(display_name))}\n"
            f"💳 <b>Telegram ID:</b> <code>{user_id}</code>\n\n"
            f"💰 <b>Balance:</b> {bal_str}\n"
            f"📦 <b>Orders:</b> {display_orders}\n"
            f"💵 <b>Spent:</b> {spent_str}\n"
            f"📅 <b>Member since:</b> {member_since}"
        )
    if loyalty_block:
        text += f"\n\n{loyalty_block}"
    await safe_edit_or_send(call, text, reply_markup=markup, parse_mode='HTML')
    await state.clear()


@router.callback_query(F.data == "sub_channel_done")
async def check_sub_to_channel(call: CallbackQuery, state: FSMContext):
    """
    Re-check channel subscription after user clicks "Check".
    IMPORTANT: Do NOT call answer_callback_safe() before checking — otherwise show_alert popup won't appear!
    """
    user_id = call.from_user.id
    from bot.misc.services.growth_service import get_mandatory_channel_config
    from bot.i18n.main import current_locale

    is_ar = current_locale.get() == "ar"
    mand_chat_id, mand_url = await get_mandatory_channel_config()

    if mand_chat_id:
        try:
            chat_member = await call.bot.get_chat_member(chat_id=mand_chat_id, user_id=user_id)
            if await check_sub_channel(chat_member):
                try:
                    from bot.database import Database as _SubDb
                    from bot.database.models.main import User as _SubUser
                    async with _SubDb().session() as _ss:
                        _su = await _ss.get(_SubUser, int(user_id))
                        if _su is not None:
                            _su.is_channel_member = True
                            _su.channel_checked_at = datetime.datetime.now(datetime.timezone.utc)
                            await _ss.commit()
                except Exception:
                    pass
                await answer_callback_safe(
                    call,
                    "✅ تم التحقق بنجاح! أهلاً بك في FrogKing 👑" if is_ar else "✅ Subscription verified! Welcome to FrogKing 👑",
                )
                user = await check_user_cached(user_id)
                role_id = (user or {}).get('role_id', 1)
                await send_fresh_main_menu(call, role_id, _parse_channel_username(), user_id, include_image=True)
                await state.clear()
                return
        except Exception as exc:
            logger.warning(f"Channel re-check failed for user {user_id}: {exc}")

    not_sub_msg = (
        "❌ لم تشترك في القناة بعد!\n\n1️⃣ اضغط على «👑 قناة العروض والإثباتات الرسمية» واشترك أولاً.\n2️⃣ ثم ارجع واضغط «✅ اشتركت — افتح المتجر الآن»."
        if is_ar
        else "❌ You haven't subscribed yet!\n\n1️⃣ Tap «👑 Official Deals & Proofs Channel» and press Join.\n2️⃣ Come back and tap «✅ I Subscribed — Unlock Store»."
    )
    await answer_callback_safe(call, not_sub_msg, show_alert=True)


# --- Operation History ---

@router.callback_query(F.data == "operation_history")
async def operation_history_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    user_id = call.from_user.id
    await _show_operations_page(call, state, user_id, 0)


@router.callback_query(F.data.startswith("ops-page_"))
async def navigate_operations(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    page = int(call.data.split("_")[1])
    await _show_operations_page(call, state, call.from_user.id, page)


async def _show_operations_page(call: CallbackQuery, state: FSMContext, user_id: int, page: int):
    await answer_callback_safe(call)
    from functools import partial
    from bot.misc import LazyPaginator

    paginator = LazyPaginator(partial(query_user_operations_history, user_id), per_page=10)
    items = await paginator.get_page(page)
    total_pages = await paginator.get_total_pages()

    if not items:
        await call.message.edit_text(
            localize("history.title") + "\n\n" + localize("history.empty"),
            reply_markup=back("wallet"),
        )
        return

    lines = [localize("history.title"), ""]
    for op in items:
        op_type = op['type']
        amount = op['amount']
        date = op['date']
        date_str = str(date)[:19] if date else ""

        if op_type == 'topup':
            lines.append(localize("history.topup", amount=amount, currency=EnvKeys.PAY_CURRENCY))
        elif op_type == 'purchase':
            lines.append(localize("history.purchase", amount=amount, currency=EnvKeys.PAY_CURRENCY))
        elif op_type == 'referral':
            lines.append(localize("history.referral", amount=amount, currency=EnvKeys.PAY_CURRENCY))
        lines.append(localize("history.date", date=date_str))
        lines.append("")

    from aiogram.utils.keyboard import InlineKeyboardBuilder
    from aiogram.types import InlineKeyboardButton
    from aiogram.enums import ButtonStyle
    kb = InlineKeyboardBuilder()
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton(text="◀️", callback_data=f"ops-page_{page - 1}"))
    if total_pages > 1:
        nav_buttons.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton(text="▶️", callback_data=f"ops-page_{page + 1}"))
    if nav_buttons:
        kb.row(*nav_buttons)
    kb.row(InlineKeyboardButton(text=localize("btn.back"), callback_data="wallet"))

    await safe_edit_or_send(call, "\n".join(lines), reply_markup=kb.as_markup())

from aiogram.filters import Command


def _extract_custom_emojis_from_message(msg: Message | None) -> list[tuple[str, str]]:
    if not msg:
        return []
    raw_text = msg.text or msg.caption or ""
    entities = list(msg.entities or []) + list(msg.caption_entities or [])
    utf16 = raw_text.encode("utf-16-le")
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for ent in entities:
        if getattr(ent, "type", None) == "custom_emoji" and getattr(ent, "custom_emoji_id", None):
            eid = str(ent.custom_emoji_id)
            if eid in seen:
                continue
            seen.add(eid)
            start = int(ent.offset) * 2
            end = start + int(ent.length) * 2
            try:
                glyph = utf16[start:end].decode("utf-16-le")
            except Exception:
                glyph = "✨"
            found.append((glyph, eid))
    return found


@router.message(Command("emoji"))
async def owner_emoji_id_extractor(message: Message):
    """Secret owner command: send `/emoji <animated emojis>` or reply `/emoji` to extract 19-digit custom_emoji_ids."""
    if not message.from_user or message.from_user.id != EnvKeys.OWNER_ID:
        return
    found = _extract_custom_emojis_from_message(message)
    if not found and message.reply_to_message:
        found = _extract_custom_emojis_from_message(message.reply_to_message)
    if not found:
        await message.answer(
            "✨ <b>Custom Emoji ID Extractor (Owner Only)</b>\n\n"
            "Send <code>/emoji</code> followed by any Telegram Premium or brand animated emojis "
            "(or reply <code>/emoji</code> to a message containing them), and I will give you their exact copyable IDs for your buttons, categories, and products!",
            parse_mode="HTML",
        )
        return
    lines = ["✨ <b>Extracted Custom Emoji IDs</b>", "Tap any ID to copy it into your Dashboard:\n"]
    for idx, (glyph, eid) in enumerate(found, 1):
        lines.append(f'{idx}. {glyph} → <code>{eid}</code>')
    await message.answer("\n".join(lines), parse_mode="HTML")


async def _build_wallet_view(user_id: int, *, include_id: bool = True):
    from decimal import Decimal
    from bot.i18n.main import current_locale
    from bot.keyboards.inline import wallet_keyboard
    from bot.misc.services.growth_service import get_growth_settings, format_wallet_topup_promo_card

    user_info = await check_user_cached(user_id)
    balance = user_info.get('balance') if user_info else 0
    operations = await select_user_operations(user_id)
    overall_balance = sum((op for op in operations if op and op > 0), Decimal("0.00")) if operations else Decimal("0.00")
    referral = await get_referral_percent()

    g_cfg = await get_growth_settings()
    locale = current_locale.get() or EnvKeys.BOT_LOCALE or "en"
    promo_card = format_wallet_topup_promo_card(g_cfg, locale=locale, currency=EnvKeys.PAY_CURRENCY or "USD")
    bonus_badge = ""
    if g_cfg and getattr(g_cfg, "topup_bonus_enabled", False):
        pct = Decimal(str(getattr(g_cfg, "topup_bonus_percent", 0) or 0))
        if pct > 0:
            pct_s = f"{pct.normalize():f}"
            bonus_badge = f"+{pct_s}% 🎁"

    markup = wallet_keyboard(referral, bonus_badge=bonus_badge)
    wallet_title = localize('btn.wallet', default='💳 Wallet')
    lines = [f"<b>{wallet_title}</b>", ""]
    if include_id:
        lines.append(f"ID: <code>{user_id}</code>")
    lines.append(localize('profile.balance', amount=balance, currency=EnvKeys.PAY_CURRENCY))
    lines.append(localize('profile.total_topup', amount=overall_balance, currency=EnvKeys.PAY_CURRENCY))
    if promo_card:
        lines.append(promo_card)
    return "\n".join(lines), markup


@router.message(Command("wallet"))
async def wallet_command_handler(message: Message, state: FSMContext):
    """Command /wallet"""
    text, markup = await _build_wallet_view(message.from_user.id, include_id=False)
    await message.answer(text, reply_markup=markup, parse_mode='HTML')
    await state.clear()


from bot.keyboards.inline import wallet_keyboard

@router.callback_query(F.data == "wallet")
async def wallet_callback_handler(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)
    text, markup = await _build_wallet_view(call.from_user.id, include_id=True)
    await safe_edit_or_send(call, text, reply_markup=markup, parse_mode='HTML')
    await state.clear()


@router.callback_query(F.data == "coupons_menu")
async def coupons_menu_callback(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)
    from bot.keyboards.inline import simple_buttons
    from bot.misc.services.coupon_service import (
        get_visible_coupons_for_user,
        render_user_coupons_text,
    )
    from bot.i18n.main import current_locale

    locale = current_locale.get() or EnvKeys.BOT_LOCALE or "en"
    coupons = await get_visible_coupons_for_user(call.from_user.id)
    text = render_user_coupons_text(coupons, locale)

    buttons = [
        (localize("coupons.btn_use_in_shop", default="🛒 Go to Shop"), "shop"),
        (localize("coupons.btn_redeem_balance", default="🔥 Redeem Balance Code"), "redeem_promo:coupons_menu"),
        (localize("btn.to_menu", default="🏠 Home"), "back_to_menu"),
    ]
    markup = simple_buttons(buttons, per_row=1)
    await safe_edit_or_send(call, text, reply_markup=markup, parse_mode="HTML")
    await state.clear()


@router.callback_query(F.data == "language")
async def language_callback(call: CallbackQuery, state: FSMContext):
    await answer_callback_safe(call)
    await delete_main_menu_hero_safe(call.bot, call.message.chat.id, call.from_user.id)
    from bot.keyboards.inline import simple_buttons
    from bot.i18n.registry import LOCALE_METADATA, get_enabled_locales

    buttons = []
    for code in get_enabled_locales():
        name = LOCALE_METADATA[code]["name"]
        buttons.append((name, f"set_lang_{code}"))

    buttons.append((localize("btn.to_menu", default="🏠 Home"), "back_to_menu"))

    markup = simple_buttons(buttons, per_row=2)

    text = localize("language.choose", default="🌐 Choose your language")
    await safe_edit_or_send(call, text, reply_markup=markup, parse_mode='HTML')


@router.callback_query(F.data.startswith("set_lang_"))
async def set_lang_callback(call: CallbackQuery, state: FSMContext):
    from bot.i18n.main import current_locale, is_supported
    from bot.i18n.registry import canonicalize_locale, LOCALE_METADATA
    from bot.database.methods import update_user_language

    raw_lang = call.data.split("_", 2)[2]
    lang = canonicalize_locale(raw_lang)

    if not lang or not is_supported(lang):
        await answer_callback_safe(call, localize("language.unsupported", default="Language not supported!"), show_alert=True)
        return

    # Update DB
    success = await update_user_language(call.from_user.id, lang)
    if not success:
        await answer_callback_safe(call, localize("errors.general", default="An error occurred!"), show_alert=True)
        return

    # Legacy FSM update
    await state.update_data(lang=lang)

    # Immediately update context
    current_locale.set(lang)

    lang_name = LOCALE_METADATA.get(lang, {}).get("name", lang.upper())

    await answer_callback_safe(call, f"Language updated: {lang_name}")

    user_id = call.from_user.id
    user = await check_user_cached(user_id)
    role_id = user.get('role_id') if user else 1
    channel_username = _parse_channel_username()

    await send_fresh_main_menu(call, role_id, channel_username, user_id)
    await state.set_state(None)
