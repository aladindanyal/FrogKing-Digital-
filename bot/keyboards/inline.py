from typing import Callable, Iterable, Tuple
from urllib.parse import quote
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, CopyTextButton
from bot.i18n import localize
from bot.database.models import Permission
from bot.misc import LazyPaginator # noqa: F401
from bot.misc.utils import get_quick_quantities
from aiogram.enums import ButtonStyle

_BUTTON_STYLE_MAP = {
    "primary": ButtonStyle.PRIMARY,
    "success": ButtonStyle.SUCCESS,
    "danger": ButtonStyle.DANGER,
    "default": None,
}


def resolve_button_style(style_name: str | None, fallback_action: str | None = None) -> ButtonStyle | None:
    raw = str(style_name or "").strip().lower()
    if raw in _BUTTON_STYLE_MAP:
        return _BUTTON_STYLE_MAP[raw]
    if fallback_action == "shop":
        return ButtonStyle.SUCCESS
    if fallback_action == "popular_deals":
        return ButtonStyle.PRIMARY
    return None


def main_menu(
    role: int,
    buttons_config: list,
    locale: str,
    helper: str | None = None,
    *,
    miniapp_url: str | None = None,
    allow_custom_emojis: bool = True,
) -> InlineKeyboardMarkup:
    """
    Main menu premium layout with optional Telegram Mini App button & Custom Animated Emojis.
    """
    kb = InlineKeyboardBuilder()

    # Optional Telegram Mini App Storefront button (requires HTTPS URL)
    clean_miniapp = (miniapp_url or "").strip()
    if clean_miniapp.lower().startswith("https://"):
        app_label = "📱 فتح تطبيق المتجر" if locale == "ar" else "📱 Open Store App"
        kb.row(
            InlineKeyboardButton(
                text=app_label,
                web_app=WebAppInfo(url=clean_miniapp),
                style=ButtonStyle.PRIMARY,
            )
        )

    action_map = {
        "shop": "shop",
        "wallet": "wallet",
        "profile": "profile",
        "orders": "orders:list:0",
        "recover_order": "recover_order",
        "referrals": "referral_system",
        "support": "support_center",
        "language": "language",
        "terms": "rules",
        "promo": "redeem_promo:back_to_menu",
        "coupons": "coupons_menu",
        "admin": "console"
    }

    fallback_en = {
        "shop": "🛒 Shop",
        "wallet": "💳 Add Funds",
        "profile": "👑 My Account",
        "orders": "📦 Order History",
        "recover_order": "🔄 Recover Order",
        "referrals": "💸 Refer & Earn",
        "support": "🆘 Support",
        "language": "🌐 Language",
        "terms": "📜 Terms",
        "promo": "🔥 Promo Code",
        "coupons": "🎟️ Coupons",
        "admin": "🎛 Admin Panel"
    }

    fallback_ar = {
        "shop": "🛒 المتجر",
        "wallet": "💳 إضافة رصيد",
        "profile": "👑 حسابي",
        "orders": "📦 طلباتي",
        "recover_order": "🔄 استرجاع طلب",
        "referrals": "💸 شارك واربح",
        "support": "🆘 الدعم",
        "language": "🌐 اللغة",
        "terms": "📜 الشروط",
        "promo": "🔥 كود الخصم",
        "coupons": "🎟️ الكوبونات",
        "admin": "🎛 لوحة الإدارة"
    }

    sorted_buttons = sorted(buttons_config, key=lambda b: (b.row_order, b.column_order, b.id))

    rows = {}
    for btn in sorted_buttons:
        if not btn.is_enabled:
            continue

        if btn.owner_only and not Permission.has_any_admin_perm(role):
            continue

        if btn.action_key == "admin" and not Permission.has_any_admin_perm(role):
            continue

        from bot.i18n.dynamic import get_localized_field
        label = get_localized_field(btn, "label", locale)
        if not label:
            if locale == "ar":
                label = fallback_ar.get(btn.action_key) or fallback_en.get(btn.action_key)
            else:
                label = fallback_en.get(btn.action_key)

        if not label:
            label = "Unknown"

        cb_data = action_map.get(btn.action_key, btn.action_key)

        style = resolve_button_style(getattr(btn, "button_style", None), fallback_action=btn.action_key)

        raw_emoji_id = str(getattr(btn, "icon_custom_emoji_id", "") or "").strip()
        emoji_kwargs = {}
        display_label = label
        if allow_custom_emojis and raw_emoji_id.isdigit():
            emoji_kwargs["icon_custom_emoji_id"] = raw_emoji_id
            # Strip leading static Unicode emoji so button doesn't show double emojis next to the 3D icon
            import re as _re_em
            cleaned = _re_em.sub(r"^[\U00010000-\U0010FFFF\u2600-\u27BF\uFE0F\u200D]+\s*", "", label).strip()
            if cleaned:
                display_label = cleaned

        button = InlineKeyboardButton(text=display_label, callback_data=cb_data, style=style, **emoji_kwargs)

        rows.setdefault(btn.row_order, []).append(button)

    for row_order in sorted(rows.keys()):
        kb.row(*rows[row_order])

    return kb.as_markup()


def wallet_keyboard(referral_percent: int, *, bonus_badge: str = "") -> InlineKeyboardMarkup:
    """
    Wallet keyboard (balance, top up, history).
    """
    kb = InlineKeyboardBuilder()
    topup_label = localize("btn.replenish")
    if bonus_badge:
        topup_label = f"{topup_label} ({bonus_badge})"
    kb.row(InlineKeyboardButton(text=topup_label, callback_data="replenish_balance", style=ButtonStyle.SUCCESS))
    kb.row(InlineKeyboardButton(text=localize("wallet.history", default="📋 Wallet History"), callback_data="operation_history"))
    if referral_percent != 0:
        kb.row(InlineKeyboardButton(text=localize("btn.referral"), callback_data="referral_system"))
    kb.row(InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu"))
    return kb.as_markup()


def profile_keyboard(helper: str | None = None) -> InlineKeyboardMarkup:
    """
    My Account keyboard.
    """
    kb = InlineKeyboardBuilder()
    kb.button(text=localize("orders.my_orders", default="📦 My Orders"), callback_data="orders:list:0")
    kb.button(text=localize("btn.coupons", default="🎟️ Coupons"), callback_data="coupons_menu")
    kb.button(text=localize("btn.terms", default="📜 Terms"), callback_data="rules")
    kb.button(text=localize("btn.support", default="🆘 Support"), callback_data="support_center")
    kb.button(text=localize("btn.to_menu"), callback_data="back_to_menu")
    kb.adjust(1)
    return kb.as_markup()


def admin_console_keyboard(maintenance_mode: bool = False, role: int = 127) -> InlineKeyboardMarkup:
    """
    Admin panel — shows only buttons the user has permissions for.
    """
    kb = InlineKeyboardBuilder()
    if role & Permission.CATALOG_MANAGE:
        kb.button(text=localize("admin.menu.shop"), callback_data="shop_management")
        kb.button(text=localize("admin.menu.goods"), callback_data="goods_management")
        kb.button(text=localize("admin.menu.categories"), callback_data="categories_management")
    if role & Permission.PROMO_MANAGE:
        kb.button(text=localize("admin.menu.promo"), callback_data="promo_mgmt")
    if role & Permission.USERS_MANAGE:
        kb.button(text=localize("admin.menu.users"), callback_data="user_management")
    if role & Permission.ADMINS_MANAGE:
        kb.button(text=localize("admin.menu.roles"), callback_data="role_mgmt")
    if role & Permission.BROADCAST:
        kb.button(text=localize("admin.menu.broadcast"), callback_data="send_message")
    if role & Permission.SETTINGS_MANAGE:
        maintenance_key = "admin.menu.maintenance_on" if maintenance_mode else "admin.menu.maintenance_off"
        kb.button(text=localize(maintenance_key), callback_data="toggle_maintenance")
    kb.button(text=localize("btn.to_menu"), callback_data="back_to_menu")
    kb.adjust(1)
    return kb.as_markup()


def simple_buttons(buttons: Iterable[tuple], per_row: int = 1) -> InlineKeyboardMarkup:
    """
    Universal button assembly from (text, callback_data) or (text, callback_data, style)
    """
    kb = InlineKeyboardBuilder()
    for item in buttons:
        if len(item) == 3:
            kb.button(text=item[0], callback_data=item[1], style=item[2])
        else:
            kb.button(text=item[0], callback_data=item[1])
    kb.adjust(per_row)
    return kb.as_markup()


def back(cb: str = "menu", text: str | None = None) -> InlineKeyboardMarkup:
    if not text and cb == "back_to_menu":
        text = localize("btn.to_menu")
        return simple_buttons([(text, cb)])

    return simple_buttons([
        (text or localize("btn.back"), cb),
        (localize("btn.to_menu"), "back_to_menu")
    ], per_row=1)


def close() -> InlineKeyboardMarkup:
    """
    One button 'Close'.
    """
    return simple_buttons([(localize("btn.close"), "close")])


async def lazy_paginated_keyboard(
        paginator: 'LazyPaginator',
        item_text: Callable[[object], str],
        item_callback: Callable[[object], str],
        page: int = 0,
        back_cb: str | None = None,
        home_cb: str | None = None,
        nav_cb_prefix: str = "",
        back_text: str | None = None,
        row_width: int = 1,
        refresh_cb: str | None = None,
        item_style: Callable[[object], ButtonStyle | None] = None,
        item_emoji_id: Callable[[object], str | None] = None,
) -> InlineKeyboardMarkup:
    """
    Lazy pagination keyboard with data loading on demand
    """
    kb = InlineKeyboardBuilder()

    # Get items for current page
    items = await paginator.get_page(page)

    for item in items:
        style = item_style(item) if item_style else None
        emoji_kwargs = {}
        if item_emoji_id:
            raw_eid = str(item_emoji_id(item) or "").strip()
            if raw_eid.isdigit():
                emoji_kwargs["icon_custom_emoji_id"] = raw_eid
        kb.button(text=item_text(item), callback_data=item_callback(item), style=style, **emoji_kwargs)
    kb.adjust(row_width)

    # Navigation
    total_pages = await paginator.get_total_pages()
    if total_pages > 1:
        nav_buttons = []
        if page > 0:
            nav_buttons.append(InlineKeyboardButton(text="◀️", callback_data=f"{nav_cb_prefix}{page - 1}"))
        nav_buttons.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_buttons.append(InlineKeyboardButton(text="▶️", callback_data=f"{nav_cb_prefix}{page + 1}"))
        kb.row(*nav_buttons)

    if refresh_cb:
        kb.row(InlineKeyboardButton(text=localize("btn.refresh_stock"), callback_data=refresh_cb))

    if back_cb and home_cb:
        kb.row(
            InlineKeyboardButton(text=back_text or localize("btn.back"), callback_data=back_cb),
            InlineKeyboardButton(text=localize("btn.to_menu"), callback_data=home_cb)
        )
    elif back_cb:
        kb.row(InlineKeyboardButton(text=back_text or localize("btn.back"), callback_data=back_cb))
    elif home_cb:
        kb.row(InlineKeyboardButton(text=localize("btn.to_menu"), callback_data=home_cb))

    return kb.as_markup()


def item_info(
        item_name: str, back_data: str, avg_rating: float = None,
        review_count: int = 0, has_purchased: bool = False,
        applied_promo: str = None, reviews_enabled: bool = True,
        quantity: int = 1, stock: int = -1, item_id: int = None,
        has_active_restock_sub: bool = False,
        fixed_quantity: int | None = None,
) -> InlineKeyboardMarkup:
    """
    Product card for quantity selection.
    """
    kb = InlineKeyboardBuilder()

    if stock == 0:
        # Out of stock layout
        kb.row(InlineKeyboardButton(text="🔄 Check Availability", callback_data=f"refresh:item:{item_id}"))
        if has_active_restock_sub:
            kb.row(InlineKeyboardButton(text=localize("btn.cancel_restock", default="🔕 Cancel Restock Alert"), callback_data=f"restock:cancel:{item_id}"))
        else:
            kb.row(InlineKeyboardButton(text=localize("btn.notify_restock", default="🔔 Notify Me When Available"), callback_data=f"restock:subscribe:{item_id}"))
    else:
        if fixed_quantity is None:
            # Quick Quantity buttons
            is_infinity = stock == -1
            quick_qtys = get_quick_quantities(stock if not is_infinity else -1, is_infinity)

            row = []
            for label, val in quick_qtys:
                row.append(InlineKeyboardButton(text=label, callback_data=f"qty:quick:{item_id}:{val}"))
                if len(row) == 4:
                    kb.row(*row)
                    row = []
            if row:
                kb.row(*row)

            # Custom Amount
            kb.row(InlineKeyboardButton(text=localize("btn.custom_quantity"), callback_data=f"qty:keypad:{item_id}"))
        kb.row(InlineKeyboardButton(text=localize("btn.continue"), callback_data=f"checkout:{item_id}", style=ButtonStyle.SUCCESS))
        kb.row(InlineKeyboardButton(text=localize("btn.refresh_stock"), callback_data=f"refresh:item:{item_id}"))

    kb.row(InlineKeyboardButton(text=localize("btn.back"), callback_data=back_data),
           InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu"))

    return kb.as_markup()

def numeric_keypad(item_id: int) -> InlineKeyboardMarkup:
    """
    Callback-only numeric keypad for custom quantity.
    """
    kb = InlineKeyboardBuilder()

    kb.row(
        InlineKeyboardButton(text="1", callback_data=f"qty:digit:{item_id}:1"),
        InlineKeyboardButton(text="2", callback_data=f"qty:digit:{item_id}:2"),
        InlineKeyboardButton(text="3", callback_data=f"qty:digit:{item_id}:3")
    )
    kb.row(
        InlineKeyboardButton(text="4", callback_data=f"qty:digit:{item_id}:4"),
        InlineKeyboardButton(text="5", callback_data=f"qty:digit:{item_id}:5"),
        InlineKeyboardButton(text="6", callback_data=f"qty:digit:{item_id}:6")
    )
    kb.row(
        InlineKeyboardButton(text="7", callback_data=f"qty:digit:{item_id}:7"),
        InlineKeyboardButton(text="8", callback_data=f"qty:digit:{item_id}:8"),
        InlineKeyboardButton(text="9", callback_data=f"qty:digit:{item_id}:9")
    )
    kb.row(
        InlineKeyboardButton(text="⌫", callback_data=f"qty:backspace:{item_id}"),
        InlineKeyboardButton(text="0", callback_data=f"qty:digit:{item_id}:0"),
        InlineKeyboardButton(text=localize("btn.clear"), callback_data=f"qty:clear:{item_id}")
    )
    kb.row(InlineKeyboardButton(text=localize("btn.keypad_continue"), callback_data=f"qty:keypad_continue:{item_id}", style=ButtonStyle.SUCCESS))
    kb.row(
        InlineKeyboardButton(text=localize("btn.back"), callback_data=f"qty:keypad_back:{item_id}"),
        InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu")
    )

    return kb.as_markup()

def checkout_confirmation_keyboard(
    item_id: int,
    can_purchase: bool,
    applied_promo: str = None,
    direct_pay_providers: list[dict] | None = None,
    show_direct_pay: bool = False,
    bonus_badge: str = "",
    applied_promo_silent: bool = False,
) -> InlineKeyboardMarkup:
    """
    Keyboard for the two-step checkout confirmation screen.
    - When wallet balance is sufficient, shows 1-tap Wallet Confirm + compact toggle to expand Direct Pay / Add Funds.
    - When paying directly (or balance insufficient), shows CryptoBot hero row + 2-column payment grid + Add Funds.
    """
    kb = InlineKeyboardBuilder()
    providers = list(direct_pay_providers or [])

    if can_purchase:
        kb.row(
            InlineKeyboardButton(
                text=localize("btn.confirm_purchase"),
                callback_data=f"confirm_purchase:{item_id}",
                style=ButtonStyle.SUCCESS,
            )
        )

    expand_direct = show_direct_pay or (not can_purchase)
    if not expand_direct:
        kb.row(
            InlineKeyboardButton(
                text="💳 Pay Directly / Add Funds",
                callback_data=f"checkout_direct:{item_id}",
                style=ButtonStyle.PRIMARY,
            )
        )
    else:
        # Full-width hero row(s) for primary Binance-friendly methods (Binance Pay / USDT BEP20)
        grid_providers = []
        for prov in providers:
            if prov["provider_key"] in ("binance_pay", "usdt_bep20"):
                kb.row(
                    InlineKeyboardButton(
                        text=prov["display_name"],
                        callback_data=f"direct_pay:{prov['provider_key']}:{item_id}",
                        style=ButtonStyle.PRIMARY,
                    )
                )
            else:
                grid_providers.append(prov)

        # Clean 2-column grid for all other payment methods
        row_buf: list[InlineKeyboardButton] = []
        for prov in grid_providers:
            row_buf.append(
                InlineKeyboardButton(
                    text=prov["display_name"],
                    callback_data=f"direct_pay:{prov['provider_key']}:{item_id}",
                    style=ButtonStyle.PRIMARY if not can_purchase else None,
                )
            )
            if len(row_buf) == 2:
                kb.row(*row_buf)
                row_buf = []
        if row_buf:
            kb.row(*row_buf)

        # Always show Add Funds in Direct Pay view (including $2 or sub-$3 products!)
        topup_label = localize("btn.replenish")
        if bonus_badge:
            topup_label = f"{topup_label} ({bonus_badge})"
        kb.row(
            InlineKeyboardButton(
                text=topup_label,
                callback_data=f"replenish_balance:checkout:{item_id}",
                style=ButtonStyle.SUCCESS if not can_purchase else None,
            )
        )

    if applied_promo and applied_promo_silent:
        kb.row(
            InlineKeyboardButton(text=localize("btn.change_quantity"), callback_data=f"checkout_change_qty:{item_id}")
        )
    else:
        promo_btn = (
            InlineKeyboardButton(text=localize("btn.remove_promo"), callback_data=f"remove_promo:{item_id}")
            if applied_promo
            else InlineKeyboardButton(text=localize("btn.apply_promo"), callback_data=f"apply_promo:{item_id}")
        )
        kb.row(
            InlineKeyboardButton(text=localize("btn.change_quantity"), callback_data=f"checkout_change_qty:{item_id}"),
            promo_btn,
        )

    kb.row(
        InlineKeyboardButton(text=localize("btn.back"), callback_data=f"checkout_change_qty:{item_id}"),
        InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu"),
    )

    return kb.as_markup()


def payment_menu(pay_url: str) -> InlineKeyboardMarkup:
    """
    Buttons under the invoice (CryptoPay, etc.).
    """
    kb = InlineKeyboardBuilder()
    kb.button(text=localize("btn.pay"), url=pay_url, style=ButtonStyle.SUCCESS)
    kb.button(text=localize("btn.check_payment"), callback_data="check")
    kb.button(text=localize("btn.back"), callback_data="profile")
    kb.adjust(1)
    return kb.as_markup()


def get_payment_choice(extra_providers: list[dict] | None = None) -> InlineKeyboardMarkup:
    """
    Select a payment method.
    """
    buttons: list[tuple[str, str]] = []
    extra_keys = {prov["provider_key"] for prov in (extra_providers or [])}
    for prov in (extra_providers or []):
        buttons.append((prov["display_name"], f"topup_pay:{prov['provider_key']}"))
    buttons.append((localize("btn.pay.crypto"), "pay_cryptopay"))
    if "telegram_stars" not in extra_keys:
        buttons.append((localize("btn.pay.stars"), "pay_stars"))
    buttons.extend(
        [
            (localize("btn.pay.tg"), "pay_fiat"),
            (localize("btn.back"), "replenish_balance"),
        ]
    )
    return simple_buttons(buttons, per_row=1)


def question_buttons(question: str, back_data: str) -> InlineKeyboardMarkup:
    """
    Universal yes/no + Back.
    """
    kb = InlineKeyboardBuilder()
    kb.button(text=localize("btn.yes"), callback_data=f"{question}_yes")
    kb.button(text=localize("btn.no"), callback_data=f"{question}_no")
    kb.button(text=localize("btn.back"), callback_data=back_data)
    kb.adjust(2)
    return kb.as_markup()


def check_sub(channel_username: str) -> InlineKeyboardMarkup:
    """
    Styled channel subscription gate keyboard (Blue Join button + Emerald Unlock button).
    """
    from aiogram.enums import ButtonStyle

    url = channel_username if str(channel_username).startswith(("http://", "https://")) else f"https://t.me/{str(channel_username).lstrip('@')}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=localize("btn.channel"),
                    url=url,
                    style=ButtonStyle.PRIMARY,
                )
            ],
            [
                InlineKeyboardButton(
                    text=localize("btn.check_subscription"),
                    callback_data="sub_channel_done",
                    style=ButtonStyle.SUCCESS,
                )
            ],
        ]
    )


def rating_keyboard(item_name: str) -> InlineKeyboardMarkup:
    """Rating selection keyboard (1-5 stars)."""
    kb = InlineKeyboardBuilder()
    for i in range(1, 6):
        kb.button(text="⭐" * i, callback_data=f"rating:{i}")
    kb.button(text=localize("btn.to_menu"), callback_data="back_to_menu")
    kb.adjust(5, 1)
    return kb.as_markup()


def referral_system_keyboard(
    has_referrals: bool = False,
    has_earnings: bool = False,
    has_convertible: bool = False,
    *,
    referral_link: str | None = None,
    dashboard_url: str | None = None,
    locale: str = "en",
) -> InlineKeyboardMarkup:
    """
    Upgraded Refer & Earn keyboard with Open Dashboard, 1-tap Copy Link, Share with a Friend, and stats views.
    """
    kb = InlineKeyboardBuilder()
    is_ar = locale == "ar"

    clean_dash = (dashboard_url or "").strip()
    if clean_dash.lower().startswith("https://"):
        kb.row(
            InlineKeyboardButton(
                text="🔐 فتح لوحة الإحالات" if is_ar else "🔐 Open Dashboard",
                web_app=WebAppInfo(url=clean_dash),
                style=ButtonStyle.PRIMARY,
            )
        )

    clean_link = (referral_link or "").strip()
    if clean_link:
        kb.row(
            InlineKeyboardButton(
                text="⚡ نسخ رابط الإحالة" if is_ar else "⚡ Copy Refer Link",
                copy_text=CopyTextButton(text=clean_link),
                style=ButtonStyle.SUCCESS,
            )
        )
        share_msg = (
            "🎁 جرّب متجر FrogKing للمنتجات الرقمية الفورية عبر رابطي:"
            if is_ar
            else "🎁 Check out this instant digital store using my invite link:"
        )
        share_url = f"https://t.me/share/url?url={quote(clean_link, safe='')}&text={quote(share_msg)}"
        kb.row(
            InlineKeyboardButton(
                text="↗️ شارك مع صديق" if is_ar else "↗️ Share with a Friend",
                url=share_url,
                style=ButtonStyle.SUCCESS,
            )
        )

    if has_referrals:
        kb.row(InlineKeyboardButton(text=localize("btn.view_referrals"), callback_data="view_referrals"))

    if has_earnings:
        kb.row(InlineKeyboardButton(text=localize("btn.view_earnings"), callback_data="view_all_earnings"))

    if has_convertible:
        kb.row(
            InlineKeyboardButton(
                text=localize("btn.convert_referral"),
                callback_data="convert_referral_earnings",
                style=ButtonStyle.PRIMARY,
            )
        )

    kb.row(
        InlineKeyboardButton(text=localize("btn.back"), callback_data="wallet"),
        InlineKeyboardButton(text=localize("btn.to_menu"), callback_data="back_to_menu"),
    )
    return kb.as_markup()

def rating_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for i in range(1, 6):
        kb.button(text=f"{i} ⭐", callback_data=f"review:rate:{i}")
    kb.button(text=localize("btn.cancel", default="❌ Cancel"), callback_data="review:cancel")
    kb.adjust(5, 1)
    return kb.as_markup()

def review_text_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=localize("btn.skip", default="⏭ Skip Comment"), callback_data="review:skip")
    kb.button(text=localize("btn.cancel", default="❌ Cancel"), callback_data="review:cancel")
    kb.adjust(1)
    return kb.as_markup()

def review_preview_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=localize("btn.submit", default="✅ Submit Review"), callback_data="review:submit", style=ButtonStyle.SUCCESS)
    kb.button(text=localize("btn.edit_text", default="📝 Edit Comment"), callback_data="review:edit")
    kb.button(text=localize("btn.change_rating", default="⭐ Change Rating"), callback_data="review:change_rating")
    kb.button(text=localize("btn.cancel", default="❌ Cancel"), callback_data="review:cancel")
    kb.adjust(1)
    return kb.as_markup()
