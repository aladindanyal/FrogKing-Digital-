"""Unified Global Bot UI Theme & Consistent Menu/Navigation/Product Action Icons.

Ensures:
1. Any button matching a Main Menu action (`Support`, `Add Funds`, `Shop`, `Profile`,
   `Language`, `Coupons`, `Referrals`, `Popular Deals`, `Recover Order`, `Terms`)
   automatically uses the EXACT Custom Emoji configured in `MainMenuButtonSettings`
   across every submenu in the entire bot.
2. Back, Home, and Pagination (`◀️`, `1/2`, `▶️`) buttons automatically use the
   colors (`primary` / `default` / `success` / `danger`) and optional icons configured
   in `StoreSettings`.
3. Product detail action buttons (Quick Quantity, Custom Quantity, Continue, Refresh)
   automatically display harmonious blue Telegram-identity custom icons.
"""

from __future__ import annotations

import re
import time
from typing import Any, Optional

from aiogram.enums import ButtonStyle
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

_THEME_TTL = 30.0
_theme_loaded_at: float = 0.0
_theme_cache: Optional[dict[str, Any]] = None

# Leading static Unicode emoji stripper (only used when attaching a custom emoji icon
# so buttons never display double icons side-by-side).
_LEAD_EMOJI_RE = re.compile(
    r"^[\U00010000-\U0010FFFF\u2600-\u27BF\u2300-\u23FF\u2B00-\u2BFF\uFE0F\u200D]+\s*"
)

# Blue Telegram-identity custom emojis (visually verified from IconsEmoji_JABA / App_icon_emoji)
BLUE_UI_ICONS: dict[str, str] = {
    "qty_dot": "5332571076192910271",      # IconsEmoji_JABA #190 — crisp sky-blue dot 🔵
    "qty_all": "5332814802702056788",      # IconsEmoji_JABA #154 — crystal cyan diamond 💎
    "custom_qty": "5366231924597604153",   # IconsEmoji_JABA #160 — bright cyan 3D gear ⚙️
    "continue": "5377676285864595613",     # IconsEmoji_JABA #150 — 3D blue verified check ✅
    "refresh": "5233732076141828188",      # IconsEmoji_JABA #4   — 3D electric lightning ⚡
    "restock": "5332679880599418983",      # IconsEmoji_JABA #155 — 3D blue info/alert ℹ️
    "orders": "5332586662629227075",       # IconsEmoji_JABA #165 — 3D folder/orders
    "blue_fire": "5438624667818539113",    # Glowing animated blue/cyan flame (Popular Deals / Flash Sale)
}

SALE_FIRE_HTML = '<tg-emoji emoji-id="5438624667818539113">🔥</tg-emoji>'

# Callback-data -> MainMenuButtonSettings.action_key mapping for cross-bot consistency
_CALLBACK_TO_MENU_KEY: dict[str, str] = {
    "support_center": "support",
    "support": "support",
    "wallet": "wallet",
    "replenish_balance": "wallet",
    "shop": "shop",
    "coupons_menu": "coupons",
    "referrals": "referrals",
    "referral_system": "referrals",
    "popular_deals": "popular_deals",
    "profile": "profile",
    "language": "language",
    "change_language": "language",
    "recover_order": "recover_order",
    "rules": "terms",
    "promo_code": "promo",
    "console": "admin",
}

_BACK_WORDS = ("back", "رجوع", "العودة", "назад", "返回", "quay lại", "geri", "volver")
_HOME_WORDS = ("home", "الرئيسية", "首页", "trang chủ", "ana menü", "inicio", "главн")


def invalidate_ui_theme_cache() -> None:
    global _theme_loaded_at, _theme_cache
    _theme_loaded_at = 0.0
    _theme_cache = None


def parse_button_style(raw: Optional[str], default: Optional[ButtonStyle] = ButtonStyle.PRIMARY) -> Optional[ButtonStyle]:
    val = str(raw or "").strip().lower()
    if val == "primary":
        return ButtonStyle.PRIMARY
    if val == "success":
        return ButtonStyle.SUCCESS
    if val == "danger":
        return ButtonStyle.DANGER
    if val == "default":
        return None
    return default


def _clean_leading_emoji(text: str) -> str:
    if not text:
        return text
    cleaned = _LEAD_EMOJI_RE.sub("", text).strip()
    return cleaned if cleaned else text


async def get_ui_theme(*, force_refresh: bool = False) -> dict[str, Any]:
    global _theme_loaded_at, _theme_cache
    now = time.monotonic()
    if not force_refresh and _theme_cache is not None and (now - _theme_loaded_at) < _THEME_TTL:
        return _theme_cache

    from bot.database import Database
    from bot.database.models.main import MainMenuButtonSettings, StoreSettings

    menu_icons: dict[str, str] = {}
    nav_style_raw = "primary"
    page_style_raw = "primary"
    nav_back_eid = ""
    nav_home_eid = ""
    card_style = "quote"

    try:
        async with Database().session() as s:
            btns = (await s.execute(select(MainMenuButtonSettings))).scalars().all()
            for b in btns:
                eid = str(getattr(b, "icon_custom_emoji_id", "") or "").strip()
                if eid.isdigit() and b.action_key:
                    menu_icons[str(b.action_key).strip().lower()] = eid

            st = (await s.execute(select(StoreSettings).limit(1))).scalars().first()
            if st is not None:
                nav_style_raw = str(getattr(st, "nav_button_style", "primary") or "primary").strip().lower()
                page_style_raw = str(getattr(st, "pagination_button_style", "primary") or "primary").strip().lower()
                nav_back_eid = str(getattr(st, "nav_back_emoji_id", "") or "").strip()
                nav_home_eid = str(getattr(st, "nav_home_emoji_id", "") or "").strip()
                card_style = str(getattr(st, "welcome_card_style", "quote") or "quote").strip().lower()
    except Exception:
        pass

    theme = {
        "menu_icons": menu_icons,
        "nav_style": parse_button_style(nav_style_raw, ButtonStyle.PRIMARY),
        "pagination_style": parse_button_style(page_style_raw, ButtonStyle.PRIMARY),
        "nav_back_eid": nav_back_eid if nav_back_eid.isdigit() else "",
        "nav_home_eid": nav_home_eid if nav_home_eid.isdigit() else "",
        "card_style": card_style if card_style in ("quote", "blue_frame") else "quote",
    }
    _theme_cache = theme
    _theme_loaded_at = now
    return theme


def _is_pagination_button(cb: str, txt: str) -> bool:
    if txt in ("◀️", "▶️", "⬅", "➡") or re.fullmatch(r"\d+\s*/\s*\d+", txt):
        return True
    if cb in ("noop", "dummy_button") and "/" in txt:
        return True
    return False


def _is_back_button(cb: str, txt: str) -> bool:
    tl = txt.lower()
    if "🏠" in txt or any(w in tl for w in _HOME_WORDS):
        return False
    if txt.startswith(("⬅", "🔙")) or any(w in tl for w in _BACK_WORDS):
        return True
    if cb in ("back", "menu"):
        return True
    return False


def _is_home_button(cb: str, txt: str) -> bool:
    if _is_back_button(cb, txt):
        return False
    tl = txt.lower()
    if cb == "back_to_menu" or "🏠" in txt or any(w in tl for w in _HOME_WORDS):
        return True
    return False


def apply_global_button_theme_sync(
    reply_markup: InlineKeyboardMarkup | None,
    theme: dict[str, Any],
) -> InlineKeyboardMarkup | None:
    """Enhance an InlineKeyboardMarkup with consistent Main Menu icons, blue product icons & nav styles."""
    if not isinstance(reply_markup, InlineKeyboardMarkup):
        return reply_markup

    menu_icons: dict[str, str] = theme.get("menu_icons") or {}
    nav_style: Optional[ButtonStyle] = theme.get("nav_style")
    page_style: Optional[ButtonStyle] = theme.get("pagination_style")
    nav_back_eid: str = theme.get("nav_back_eid") or ""
    nav_home_eid: str = theme.get("nav_home_eid") or ""

    changed = False
    new_rows: list[list[InlineKeyboardButton]] = []

    for row in reply_markup.inline_keyboard:
        new_row: list[InlineKeyboardButton] = []
        for btn in row:
            cb = str(getattr(btn, "callback_data", "") or "").strip()
            txt = str(getattr(btn, "text", "") or "").strip()
            has_eid = bool(getattr(btn, "icon_custom_emoji_id", None))
            cur_style = getattr(btn, "style", None)

            new_eid: Optional[str] = None
            new_style = cur_style
            new_txt = txt
            strip_lead = False

            # 1. Exact callback -> Main Menu icon consistency (Support, Add Funds, Shop, Profile, Language, etc.)
            if not has_eid:
                m_key = _CALLBACK_TO_MENU_KEY.get(cb)
                if not m_key:
                    if cb.startswith(("topup:", "pay_wallet", "add_funds", "replenish_balance:", "checkout_direct:")):
                        m_key = "wallet"
                    elif cb.startswith(("support:", "support_order:", "ticket:")):
                        m_key = "support"
                    elif cb.startswith(("apply_promo:", "remove_promo:")):
                        m_key = "coupons"
                    elif cb.startswith(("orders:list", "orders:view:", "orders:receipt:")):
                        new_eid = BLUE_UI_ICONS["orders"]
                        strip_lead = True
                    elif cb.startswith("orders:delivered:"):
                        new_eid = BLUE_UI_ICONS["qty_all"]
                        strip_lead = True
                    elif cb.startswith(("order_buy_again:", "buy_again:")):
                        new_eid = BLUE_UI_ICONS["refresh"]
                        strip_lead = True
                    elif cb.startswith("orders:copy:"):
                        new_eid = BLUE_UI_ICONS["qty_dot"]
                        strip_lead = True
                if m_key and m_key in menu_icons:
                    new_eid = menu_icons[m_key]
                    strip_lead = True

            # 2. Pagination buttons (◀️, 1/2, ▶️) — unified pagination color from Store Settings
            if _is_pagination_button(cb, txt):
                if cur_style is None and page_style is not None:
                    new_style = page_style

            # 3. Back buttons — checked BEFORE Home so Shop's Back button (cb='back_to_menu') always gets Back icon!
            elif _is_back_button(cb, txt):
                if cur_style is None and nav_style is not None:
                    new_style = nav_style
                if not has_eid and not new_eid and nav_back_eid:
                    new_eid = nav_back_eid
                    strip_lead = True

            # 4. Home button (`back_to_menu` / 🏠 Home) — unified nav color + optional custom Home icon
            elif _is_home_button(cb, txt):
                if cur_style is None and nav_style is not None:
                    new_style = nav_style
                if not has_eid and not new_eid and nav_home_eid:
                    new_eid = nav_home_eid
                    strip_lead = True

            # 5. Product detail action buttons — harmonious blue Telegram-identity icons
            elif cb.startswith("qty:quick:"):
                if not has_eid and not new_eid:
                    is_all = "all" in txt.lower() or "الكل" in txt
                    new_eid = BLUE_UI_ICONS["qty_all"] if is_all else BLUE_UI_ICONS["qty_dot"]
                    strip_lead = True
            elif cb.startswith(("qty:keypad:", "checkout_change_qty:")):
                if not has_eid and not new_eid:
                    new_eid = BLUE_UI_ICONS["custom_qty"]
                    strip_lead = True
            elif cb.startswith(("checkout:", "confirm_purchase:", "qty:keypad_continue:")):
                if not has_eid and not new_eid:
                    new_eid = BLUE_UI_ICONS["continue"]
                    strip_lead = True
                if cur_style is None:
                    new_style = ButtonStyle.PRIMARY
            elif cb.startswith("refresh:item:"):
                if not has_eid and not new_eid:
                    new_eid = BLUE_UI_ICONS["refresh"]
                    strip_lead = True
            elif cb.startswith("restock:"):
                if not has_eid and not new_eid:
                    new_eid = BLUE_UI_ICONS["restock"]
                    strip_lead = True

            if strip_lead and new_eid:
                new_txt = _clean_leading_emoji(txt)

            if new_eid or new_style != cur_style or new_txt != txt:
                changed = True
                data = btn.model_dump(exclude_none=True)
                data["text"] = new_txt
                if new_eid:
                    data["icon_custom_emoji_id"] = new_eid
                if new_style is not None:
                    data["style"] = new_style
                new_row.append(InlineKeyboardButton(**data))
            else:
                new_row.append(btn)
        new_rows.append(new_row)

    return InlineKeyboardMarkup(inline_keyboard=new_rows) if changed else reply_markup


_BLOCKQUOTE_RE = re.compile(r"<blockquote>(.*?)</blockquote>", re.DOTALL | re.IGNORECASE)


def apply_card_style_to_html(text: str, card_style: str) -> str:
    """When admin chooses 'blue_frame', replace Telegram's red-tinted <blockquote> with a clean Blue FrogKing frame."""
    if not text or card_style != "blue_frame" or "<blockquote>" not in text.lower():
        return text
    return _BLOCKQUOTE_RE.sub(r"🔹 ─────────────────\n\1\n🔹 ─────────────────", text)


async def apply_global_text_theme(text: str) -> str:
    if not text or "<blockquote>" not in text.lower():
        return text
    try:
        theme = await get_ui_theme()
        return apply_card_style_to_html(text, theme.get("card_style", "quote"))
    except Exception:
        return text


async def apply_global_button_theme(reply_markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    if not isinstance(reply_markup, InlineKeyboardMarkup):
        return reply_markup
    try:
        theme = await get_ui_theme()
        return apply_global_button_theme_sync(reply_markup, theme)
    except Exception:
        return reply_markup
