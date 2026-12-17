"""Shared Coupon Service for Phase 6D-1 (Private, Public Listed, and Broadcast Coupons)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import html
import secrets
import string
from typing import Optional

from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from bot.database.main import Database
from bot.database.models.main import Categories, Goods, PromoCodes, PromoCodeUsages, User
from bot.i18n.main import localize
from bot.misc.env import EnvKeys


def generate_coupon_code(prefix: str = "VIP", length: int = 6) -> str:
    """Generate an uppercase, easy-to-read random coupon code."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    clean_prefix = "".join(ch for ch in (prefix or "").upper() if ch.isalnum())[:8]
    suffix = "".join(secrets.choice(alphabet) for _ in range(max(4, length)))
    return f"{clean_prefix}-{suffix}" if clean_prefix else suffix


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_coupon_benefit(
    discount_type: str,
    discount_value,
    currency: Optional[str] = None,
    locale: Optional[str] = None,
) -> str:
    """Human-readable localized discount or balance value (coupon codes themselves stay English)."""
    cur = currency or EnvKeys.PAY_CURRENCY
    val = Decimal(str(discount_value)).quantize(Decimal("0.01"))
    if discount_type == "percent":
        val_str = f"{val.normalize():f}"
        return localize("coupons.percent_off", val=val_str, default=f"{val_str}% OFF", _locale=locale)
    if discount_type == "balance":
        return f"+{val} {cur}"
    return f"-{val} {cur}"


async def get_visible_coupons_for_user(user_id: int) -> dict[str, list[dict]]:
    """Return active, usable coupons visible to a user: {'private': [...], 'public': [...]}."""
    now = datetime.now(timezone.utc)

    async with Database().session() as session:
        used_ids = set(
            (
                await session.execute(
                    select(PromoCodeUsages.promo_id).where(PromoCodeUsages.user_id == user_id)
                )
            ).scalars().all()
        )

        rows = (
            await session.execute(
                select(PromoCodes)
                .where(
                    PromoCodes.is_active.is_(True),
                    (
                        (PromoCodes.target_user_id == user_id)
                        | (
                            PromoCodes.target_user_id.is_(None)
                            & PromoCodes.is_public_listed.is_(True)
                        )
                    ),
                )
                .order_by(PromoCodes.created_at.desc())
            )
        ).scalars().all()

        item_ids = {p.item_id for p in rows if p.item_id is not None}
        cat_ids = {p.category_id for p in rows if p.category_id is not None}

        item_names: dict[int, str] = {}
        if item_ids:
            for iid, name in (
                await session.execute(select(Goods.id, Goods.name).where(Goods.id.in_(item_ids)))
            ).all():
                item_names[iid] = name

        cat_names: dict[int, str] = {}
        if cat_ids:
            for cid, name in (
                await session.execute(
                    select(Categories.id, Categories.name).where(Categories.id.in_(cat_ids))
                )
            ).all():
                cat_names[cid] = name

    private_list: list[dict] = []
    public_list: list[dict] = []

    for promo in rows:
        if promo.id in used_ids:
            continue
        exp = _ensure_utc(promo.expires_at)
        if exp is not None and exp < now:
            continue
        if promo.max_uses > 0 and promo.current_uses >= promo.max_uses:
            continue

        entry = {
            "id": promo.id,
            "code": promo.code,
            "discount_type": promo.discount_type,
            "discount_value": Decimal(str(promo.discount_value)).quantize(Decimal("0.01")),
            "benefit": format_coupon_benefit(promo.discount_type, promo.discount_value),
            "expires_at": exp,
            "item_id": promo.item_id,
            "item_name": item_names.get(promo.item_id) if promo.item_id else None,
            "category_id": promo.category_id,
            "category_name": cat_names.get(promo.category_id) if promo.category_id else None,
            "description": promo.description,
            "is_private": promo.target_user_id is not None,
        }
        if promo.target_user_id == user_id:
            private_list.append(entry)
        elif promo.target_user_id is None and promo.is_public_listed:
            public_list.append(entry)

    return {"private": private_list, "public": public_list}


def _format_coupon_card(entry: dict, locale: str) -> str:
    """Format a single coupon entry for HTML display in Telegram."""
    lines = [f"🎟️ <code>{html.escape(entry['code'])}</code> — <b>{html.escape(entry['benefit'])}</b>"]
    if entry.get("description"):
        lines.append(f"   📝 {html.escape(entry['description'])}")
    if entry.get("item_name"):
        lines.append(
            "   " + localize(
                "coupons.scope_item",
                default="📦 Product: {name}",
                name=html.escape(entry["item_name"]),
                _locale=locale,
            )
        )
    elif entry.get("category_name"):
        lines.append(
            "   " + localize(
                "coupons.scope_category",
                default="📁 Category: {name}",
                name=html.escape(entry["category_name"]),
                _locale=locale,
            )
        )
    elif entry.get("discount_type") != "balance":
        lines.append(
            "   " + localize("coupons.scope_all", default="🌐 All products", _locale=locale)
        )

    exp = entry.get("expires_at")
    if exp is not None:
        exp_str = exp.strftime("%Y-%m-%d %H:%M UTC")
        lines.append(
            "   " + localize(
                "coupons.expires",
                default="⏳ Expires: {date}",
                date=exp_str,
                _locale=locale,
            )
        )
    return "\n".join(lines)


def render_user_coupons_text(coupons: dict[str, list[dict]], locale: str) -> str:
    """Render the full HTML message for the user's Main Menu 'Coupons' screen."""
    title = localize("coupons.title", default="🎟️ <b>Available Coupons</b>", _locale=locale)
    private_items = coupons.get("private", [])
    public_items = coupons.get("public", [])

    if not private_items and not public_items:
        empty = localize(
            "coupons.empty",
            default="You currently have no active coupons. Check back later for special offers!",
            _locale=locale,
        )
        return f"{title}\n\n{empty}"

    sections = [title]
    if private_items:
        sec_hdr = localize(
            "coupons.private_section",
            default="🔒 <b>Your Private Coupons:</b>",
            _locale=locale,
        )
        cards = "\n\n".join(_format_coupon_card(c, locale) for c in private_items)
        sections.append(f"{sec_hdr}\n{cards}")

    if public_items:
        sec_hdr = localize(
            "coupons.public_section",
            default="🌍 <b>Store Coupons:</b>",
            _locale=locale,
        )
        cards = "\n\n".join(_format_coupon_card(c, locale) for c in public_items)
        sections.append(f"{sec_hdr}\n{cards}")

    tip = localize(
        "coupons.tap_to_copy",
        default="💡 Tap any code to copy it and apply it at checkout.",
        _locale=locale,
    )
    sections.append(tip)
    return "\n\n".join(sections)


def build_coupon_notification_payload(
    promo: PromoCodes,
    target_locale: str,
    *,
    is_broadcast: bool = False,
    item_name: Optional[str] = None,
    category_name: Optional[str] = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build localized HTML message + inline keyboard for direct private coupon or broadcast."""
    header_key = "coupons.broadcast_header" if is_broadcast else "coupons.direct_header"
    default_hdr = (
        "🎁 <b>New Store Coupon Available!</b>"
        if is_broadcast
        else "🎁 <b>You received a Private Coupon!</b>"
    )
    header = localize(header_key, default=default_hdr, _locale=target_locale)

    entry = {
        "code": promo.code,
        "discount_type": promo.discount_type,
        "benefit": format_coupon_benefit(promo.discount_type, promo.discount_value, locale=target_locale),
        "description": promo.description,
        "item_name": item_name,
        "category_name": category_name,
        "expires_at": _ensure_utc(promo.expires_at),
    }
    card = _format_coupon_card(entry, target_locale)
    tip = localize(
        "coupons.tap_to_copy",
        default="💡 Tap the code to copy it and apply it at checkout.",
        _locale=target_locale,
    )
    text = f"{header}\n\n{card}\n\n{tip}"

    kb = InlineKeyboardBuilder()
    if promo.discount_type == "balance":
        kb.button(
            text=localize("coupons.btn_redeem_balance", default="🔥 Redeem Code", _locale=target_locale),
            callback_data="redeem_promo:back_to_menu",
        )
    elif promo.item_id:
        kb.button(
            text=localize("btn.view_product", default="🛒 View Product", _locale=target_locale),
            callback_data=f"direct_item:{promo.item_id}",
        )
    else:
        kb.button(
            text=localize("coupons.btn_use_in_shop", default="🛒 Go to Shop", _locale=target_locale),
            callback_data="shop",
        )
    kb.adjust(1)
    return text, kb.as_markup()


async def send_private_coupon_to_user(bot, promo_id: int) -> tuple[bool, str]:
    """Send a private coupon directly to its target_user_id via Telegram bot."""
    if bot is None:
        return False, "Bot instance is not running."

    async with Database().session() as session:
        promo = await session.get(PromoCodes, promo_id)
        if not promo:
            return False, "Coupon not found."
        if promo.target_user_id is None:
            return False, "This coupon is not bound to a specific user."
        if not promo.is_active:
            return False, "Cannot send an inactive coupon."

        user = await session.get(User, promo.target_user_id)
        if not user:
            return False, f"Target user {promo.target_user_id} was not found in the database."
        if user.is_blocked:
            return False, f"Target user {promo.target_user_id} has blocked the bot."

        item_name = None
        if promo.item_id:
            item = await session.get(Goods, promo.item_id)
            item_name = item.name if item else None
        category_name = None
        if promo.category_id:
            cat = await session.get(Categories, promo.category_id)
            category_name = cat.name if cat else None

        target_locale = user.language_code or EnvKeys.BOT_LOCALE or "en"
        text, keyboard = build_coupon_notification_payload(
            promo,
            target_locale,
            is_broadcast=False,
            item_name=item_name,
            category_name=category_name,
        )
        target_chat_id = user.telegram_id

    try:
        await bot.send_message(
            chat_id=target_chat_id,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
        return True, f"Coupon {promo.code} sent to user {target_chat_id}."
    except Exception as exc:
        return False, f"Failed to deliver coupon to {target_chat_id}: {exc}"
