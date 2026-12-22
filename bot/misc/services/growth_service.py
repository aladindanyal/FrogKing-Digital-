"""Group 2 Growth Engine: Cashback Club VIP Tiers, Subscription Expiry, Live Sales Proof Feed & Mandatory Channel Join."""

from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from bot.database import Database
from bot.database.models.main import Goods, GrowthSettings, Operations, Order, User
from bot.misc import EnvKeys
from bot.misc.services.bot_runtime import bot_runtime

logger = logging.getLogger(__name__)

_growth_cache: dict[str, Any] = {"ts": 0.0, "settings": None}


def invalidate_growth_settings_cache() -> None:
    _growth_cache["ts"] = 0.0
    _growth_cache["settings"] = None


async def get_growth_settings(*, force_refresh: bool = False) -> GrowthSettings:
    """Return singleton GrowthSettings (id=1), auto-initializing margin-safe defaults if absent."""
    now = time.monotonic()
    if not force_refresh and _growth_cache["settings"] is not None and (now - _growth_cache["ts"]) < 30.0:
        return _growth_cache["settings"]

    async with Database().session() as s:
        row = await s.get(GrowthSettings, 1)
        if row is None:
            row = GrowthSettings(id=1)
            s.add(row)
            await s.commit()
            await s.refresh(row)
        s.expunge(row)

    _growth_cache["ts"] = now
    _growth_cache["settings"] = row
    return row


def _fmt_pct(val: Decimal | float) -> str:
    d = Decimal(str(val or 0))
    return f"{d.normalize():f}" if d != 0 else "0"


def _progress_bar(pct: int, width: int = 10) -> str:
    filled = max(0, min(width, round((pct / 100) * width)))
    return "▓" * filled + "░" * (width - filled)


def compute_tier_info(total_spent: Decimal | float | int, settings: GrowthSettings) -> dict[str, Any]:
    """Compute a customer's current VIP Cashback Rank, progress bar, and next milestone."""
    spent = Decimal(str(total_spent or 0))

    tiers = [
        {
            "key": "member",
            "icon": "🟢",
            "label": "Member",
            "label_ar": "عضو",
            "threshold": Decimal("0.00"),
            "percent": Decimal(str(settings.tier_member_percent or 0)),
        },
        {
            "key": "pro",
            "icon": "⚡",
            "label": "Pro",
            "label_ar": "Pro",
            "threshold": Decimal(str(settings.tier_pro_threshold or 50)),
            "percent": Decimal(str(settings.tier_pro_percent or 0)),
        },
        {
            "key": "elite",
            "icon": "🔥",
            "label": "Elite",
            "label_ar": "Elite",
            "threshold": Decimal(str(settings.tier_elite_threshold or 150)),
            "percent": Decimal(str(settings.tier_elite_percent or 0)),
        },
        {
            "key": "king",
            "icon": "👑",
            "label": "King VIP",
            "label_ar": "King VIP",
            "threshold": Decimal(str(settings.tier_king_threshold or 400)),
            "percent": Decimal(str(settings.tier_king_percent or 0)),
        },
    ]

    cur_idx = 0
    for idx, t in enumerate(tiers):
        if spent >= t["threshold"]:
            cur_idx = idx

    cur = tiers[cur_idx]
    nxt = tiers[cur_idx + 1] if cur_idx + 1 < len(tiers) else None

    if nxt:
        span = max(Decimal("0.01"), nxt["threshold"] - cur["threshold"])
        prog = int(min(100, max(0, ((spent - cur["threshold"]) / span) * 100)))
        remaining = max(Decimal("0.00"), (nxt["threshold"] - spent).quantize(Decimal("0.01")))
    else:
        prog = 100
        remaining = Decimal("0.00")

    return {
        "key": cur["key"],
        "icon": cur["icon"],
        "label": cur["label"],
        "label_ar": cur["label_ar"],
        "percent": cur["percent"],
        "percent_str": _fmt_pct(cur["percent"]),
        "total_spent": spent.quantize(Decimal("0.01")),
        "next_key": nxt["key"] if nxt else None,
        "next_icon": nxt["icon"] if nxt else None,
        "next_label": nxt["label"] if nxt else None,
        "next_percent_str": _fmt_pct(nxt["percent"]) if nxt else None,
        "next_threshold": nxt["threshold"] if nxt else None,
        "remaining": remaining,
        "progress_pct": prog,
        "progress_bar": _progress_bar(prog),
    }


def format_rank_badge(
    total_spent: Decimal | float,
    settings: GrowthSettings,
    locale: Optional[str] = None,
    *,
    rank_icon_override: Optional[str] = None,
    cashback_icon_override: Optional[str] = None,
) -> str:
    """Compact personal VIP Rank label shown right below the Main Menu title."""
    if not getattr(settings, "loyalty_enabled", True):
        return ""
    info = compute_tier_info(total_spent, settings)
    is_ar = locale == "ar"
    r_icon = info["icon"] if rank_icon_override is None else rank_icon_override
    c_icon = "💸" if cashback_icon_override is None else cashback_icon_override
    r_prefix = f"{r_icon} " if r_icon else ""
    c_prefix = f"{c_icon} " if c_icon else ""
    if info["percent"] > 0:
        if is_ar:
            return f"{r_prefix}<b>رتبتك: {info['label']}</b>  ·  {c_prefix}كاش باك <b>{info['percent_str']}%</b>"
        return f"{r_prefix}<b>Rank: {info['label']}</b>  ·  {c_prefix}<b>{info['percent_str']}%</b> Cashback"
    if is_ar:
        return f"{r_prefix}<b>رتبتك: {info['label']}</b>"
    return f"{r_prefix}<b>Rank: {info['label']}</b>"


def format_profile_loyalty_block(
    total_spent: Decimal | float,
    total_cashback: Decimal | float,
    settings: GrowthSettings,
    currency: str = "USD",
    locale: Optional[str] = None,
) -> str:
    """Detailed VIP Rank & Progress Bar block shown inside My Account."""
    if not getattr(settings, "loyalty_enabled", True):
        return ""
    info = compute_tier_info(total_spent, settings)
    cb_total = Decimal(str(total_cashback or 0)).quantize(Decimal("0.01"))
    is_ar = locale == "ar"

    lines = [
        f"{info['icon']} <b>{'رتبتك الحالية' if is_ar else 'Your Rank'}:</b> {info['label']} ({info['percent_str']}% {'كاش باك' if is_ar else 'Cashback'})",
    ]
    if info["next_label"]:
        if is_ar:
            lines.append(
                f"<code>{info['progress_bar']}</code> {info['progress_pct']}% → "
                f"{info['next_icon']} <b>{info['next_label']}</b> ({info['next_percent_str']}%) · باقي <b>{info['remaining']} {currency}</b>"
            )
        else:
            lines.append(
                f"<code>{info['progress_bar']}</code> {info['progress_pct']}% → "
                f"{info['next_icon']} <b>{info['next_label']}</b> ({info['next_percent_str']}%) · <b>{info['remaining']} {currency}</b> left"
            )
    else:
        lines.append("🏆 <i>Max VIP Rank Unlocked!</i>" if not is_ar else "🏆 <i>أعلى رتبة VIP مفعّلة!</i>")

    if is_ar:
        lines.append(f"💸 <b>إجمالي الكاش باك المكتسب:</b> {cb_total} {currency}")
    else:
        lines.append(f"💸 <b>Total Cashback Earned:</b> {cb_total} {currency}")

    return "\n".join(lines)


def mask_buyer_name(first_name: Optional[str] = None, username: Optional[str] = None) -> str:
    """Mask customer identity safely for the public Live Sales Feed channel."""
    raw = (first_name or username or "Customer").strip().lstrip("@")
    if len(raw) <= 2:
        return raw[0] + "***" if raw else "C***r"
    return f"{raw[0]}***{raw[-1]}"


def _normalize_channel_target(raw_channel: str) -> int | str:
    ch = (raw_channel or "").strip()
    if ch.startswith("https://t.me/") or ch.startswith("http://t.me/"):
        slug = ch.rstrip("/").split("/")[-1]
        if slug and not slug.startswith("+"):
            return f"@{slug}"
    if ch.startswith("-100") and ch[1:].isdigit():
        return int(ch)
    if ch.lstrip("-").isdigit():
        return int(ch)
    if ch and not ch.startswith("@"):
        return f"@{ch}"
    return ch


def _derive_channel_url(raw_channel: Optional[str], explicit_url: Optional[str]) -> Optional[str]:
    if explicit_url and explicit_url.strip().startswith(("http://", "https://")):
        return explicit_url.strip()
    ch = (raw_channel or "").strip()
    if ch.startswith(("http://", "https://")):
        return ch
    if ch.startswith("@"):
        return f"https://t.me/{ch[1:]}"
    if ch and not ch.lstrip("-").isdigit():
        return f"https://t.me/{ch}"
    return None


async def get_mandatory_channel_config() -> tuple[int | str | None, Optional[str]]:
    """Return (chat_id_or_at, join_url) if mandatory channel subscription is active, else (None, None)."""
    settings = await get_growth_settings()
    if settings.mandatory_channel_sub and settings.sales_feed_channel:
        target = _normalize_channel_target(settings.sales_feed_channel)
        url = _derive_channel_url(settings.sales_feed_channel, settings.sales_feed_channel_url)
        if target and url:
            return target, url

    # Legacy .env fallback
    if EnvKeys.CHANNEL_URL or EnvKeys.CHANNEL_ID:
        url = _derive_channel_url(EnvKeys.CHANNEL_URL, EnvKeys.CHANNEL_URL)
        target: int | str | None = None
        if EnvKeys.CHANNEL_ID:
            target = _normalize_channel_target(str(EnvKeys.CHANNEL_ID))
        elif EnvKeys.CHANNEL_URL:
            target = _normalize_channel_target(EnvKeys.CHANNEL_URL)
        if target and url:
            return target, url

    return None, None


async def publish_live_sales_feed(
    bot: Bot,
    *,
    product_name: str,
    quantity: int,
    total_amount: Decimal | float | str,
    currency: str = "USD",
    payment_label: str = "Verified",
    buyer_first_name: Optional[str] = None,
    buyer_username: Optional[str] = None,
    buyer_rank_label: Optional[str] = None,
    cashback_earned: Decimal | float | None = None,
    item_id: Optional[int] = None,
    order_ref: Optional[str] = None,
    force_test: bool = False,
) -> tuple[bool, str]:
    """Post the Branded Receipt Card PNG (with product brand logo) + masked buyer proof & CTA to the Live Sales Feed channel."""
    try:
        settings = await get_growth_settings(force_refresh=force_test)
        if not force_test and not settings.sales_feed_enabled:
            return False, "Sales feed disabled"
        if not settings.sales_feed_channel:
            return False, "No channel configured"

        target = _normalize_channel_target(settings.sales_feed_channel)
        masked_user = mask_buyer_name(buyer_first_name, buyer_username)
        try:
            amt = f"{Decimal(str(total_amount)).quantize(Decimal('0.01'))}"
        except Exception:
            amt = str(total_amount)

        loyalty_on = bool(getattr(settings, "loyalty_enabled", True))
        rank_suffix = f"  ·  <b>{html.escape(buyer_rank_label)}</b>" if (loyalty_on and buyer_rank_label) else ""
        cb_line = ""
        if loyalty_on:
            try:
                cb_dec = Decimal(str(cashback_earned or 0)).quantize(Decimal("0.01"))
                if cb_dec >= Decimal("0.01"):
                    cb_line = f"\n💸 <b>Earned +{cb_dec} {html.escape(currency)} Instant Cashback!</b>"
            except Exception:
                pass

        if loyalty_on:
            promo_block = (
                "⚡ <b>Instant Auto-Delivery + Cashback on every order!</b>\n"
                "👇 <i>Tap below to shop &amp; level up your VIP Rank:</i>"
            )
        else:
            promo_block = (
                "⚡ <b>Instant Auto-Delivery · Verified Digital Store</b>\n"
                "👇 <i>Tap below to browse deals &amp; order now:</i>"
            )

        header = "🧪 <b>Test Verified Purchase</b>" if force_test else "✅ <b>New Verified Purchase</b>"
        caption = (
            f"{header}\n\n"
            f"👤 <b>Buyer:</b> <code>{html.escape(masked_user)}</code>{rank_suffix}\n"
            f"💳 <b>Method:</b> {html.escape(payment_label)}{cb_line}\n\n"
            f"{promo_block}"
        )
        fallback_text = (
            f"{header}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🛍️ <b>Product:</b> {html.escape(str(product_name))}\n"
            f"📦 <b>Qty:</b> ×{int(quantity or 1)}   ·   💵 <b>{amt} {html.escape(currency)}</b>\n"
            f"💳 <b>Method:</b> {html.escape(payment_label)}\n"
            f"👤 <b>Buyer:</b> <code>{html.escape(masked_user)}</code>{rank_suffix}{cb_line}\n\n"
            f"{promo_block}"
        )

        reply_markup = None
        uname = bot_runtime.bot_username
        if not uname or uname == "bot":
            try:
                me = await bot.get_me()
                if me and me.username:
                    uname = me.username
                    bot_runtime.bot_username = uname
            except Exception:
                pass
        if uname and uname != "bot":
            reply_markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🛒 Open Store Bot", url=f"https://t.me/{uname}")]
                ]
            )

        # Render & send our luxury 1080x720 Branded Receipt Card PNG (with product brand logo!) straight to the Channel
        try:
            from aiogram.types import BufferedInputFile
            from bot.misc.services.receipt_card import build_branded_receipt_png_bytes

            png_bytes = await build_branded_receipt_png_bytes(
                bot,
                order_ref=str(order_ref or "VERIFIED"),
                product_name=str(product_name),
                quantity=int(quantity or 1),
                total_amount=amt,
                currency=str(currency or "USD"),
                payment_label=payment_label,
                item_id=item_id,
            )
            photo = BufferedInputFile(png_bytes, filename=f"order_{order_ref or 'proof'}.png")
            await bot.send_photo(
                chat_id=target,
                photo=photo,
                caption=caption,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
            return True, f"Posted visual receipt proof to {target}"
        except Exception as photo_exc:
            logger.warning("Sales feed photo send failed (falling back to text): %s", photo_exc)

        await bot.send_message(chat_id=target, text=fallback_text, reply_markup=reply_markup, parse_mode="HTML")
        return True, f"Posted live proof to {target}"
    except Exception as exc:
        logger.warning("Failed to publish live sales feed proof: %s", exc)
        return False, str(exc)


async def process_completed_order_growth(
    bot: Bot,
    *,
    user_id: int,
    order_id: Optional[int],
    paid_amount: Decimal | float | str,
    item_id: Optional[int] = None,
    product_name: str = "Digital Product",
    quantity: int = 1,
    currency: str = "USD",
    payment_label: str = "Wallet · Instant",
    buyer_first_name: Optional[str] = None,
    buyer_username: Optional[str] = None,
) -> dict[str, Any]:
    """
    Atomically handle post-purchase Growth Engine rewards for a completed order:
    1) Set subscription expiry date if product has subscription_days > 0
    2) Credit Instant Cashback to wallet & upgrade VIP rank (idempotent via order.cashback_processed)
    3) Notify user of Cashback & Level-Up Bonus
    4) Publish masked purchase proof to Live Sales Feed channel
    """
    result = {
        "cashback": Decimal("0.00"),
        "level_up_bonus": Decimal("0.00"),
        "upgraded_to": None,
        "expires_at": None,
    }
    try:
        settings = await get_growth_settings()
        amt = Decimal(str(paid_amount or 0)).quantize(Decimal("0.01"))
        now = datetime.now(timezone.utc)
        user_locale = None

        buyer_rank_label: Optional[str] = None
        async with Database().session() as s:
            order: Optional[Order] = None
            if order_id:
                order = (
                    await s.execute(select(Order).where(Order.id == int(order_id)).with_for_update())
                ).scalar_one_or_none()
                if order and order.cashback_processed:
                    return result

            user = (
                await s.execute(select(User).where(User.telegram_id == int(user_id)).with_for_update())
            ).scalar_one_or_none()
            if not user:
                return result

            user_locale = user.language_code
            buyer_first_name = buyer_first_name or user.first_name
            buyer_username = buyer_username or user.telegram_username

            # 1. Subscription expiry stamping
            if item_id:
                goods_row = await s.get(Goods, int(item_id))
                sub_days = int(getattr(goods_row, "subscription_days", 0) or 0) if goods_row else 0
                if sub_days > 0 and order is not None:
                    order.expires_at = now + timedelta(days=sub_days)
                    result["expires_at"] = order.expires_at

            # 2. Cashback Club & VIP Tier Upgrade
            if settings.loyalty_enabled and amt > 0:
                old_spent = Decimal(str(user.total_spent or 0))
                old_info = compute_tier_info(old_spent, settings)

                new_spent = (old_spent + amt).quantize(Decimal("0.01"))
                new_info = compute_tier_info(new_spent, settings)

                cashback = (amt * new_info["percent"] / Decimal("100")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                level_bonus = Decimal("0.00")
                upgraded = new_info["key"] != old_info["key"]

                if upgraded and new_info["key"] == "king":
                    level_bonus = Decimal(str(settings.tier_king_bonus or 0)).quantize(Decimal("0.01"))

                user.total_spent = new_spent
                user.vip_tier = new_info["key"]
                buyer_rank_label = f"{new_info['icon']} {new_info['label']}"

                total_credit = cashback + level_bonus
                if total_credit >= Decimal("0.01"):
                    user.balance = (Decimal(str(user.balance or 0)) + total_credit).quantize(Decimal("0.01"))
                    user.total_cashback_earned = (
                        Decimal(str(user.total_cashback_earned or 0)) + total_credit
                    ).quantize(Decimal("0.01"))
                    s.add(Operations(user_id=user.telegram_id, operation_value=total_credit, operation_time=now))

                if order is not None:
                    order.cashback_awarded = cashback
                    order.cashback_processed = True

                result["cashback"] = cashback
                result["level_up_bonus"] = level_bonus
                if upgraded:
                    result["upgraded_to"] = new_info
            elif order is not None:
                order.cashback_processed = True

            await s.commit()

        # 3. Notify user about Cashback / Rank Upgrade (non-blocking)
        is_ar = user_locale == "ar"
        if result["upgraded_to"]:
            up = result["upgraded_to"]
            bonus_line = ""
            if result["level_up_bonus"] > 0:
                bonus_line = (
                    f"\n🎁 <b>هدية الترقية:</b> +{result['level_up_bonus']} {currency} أُضيفت لمحفظتك!"
                    if is_ar
                    else f"\n🎁 <b>Level-Up Bonus:</b> +{result['level_up_bonus']} {currency} added to your wallet!"
                )
            cb_line = ""
            if result["cashback"] > 0:
                cb_line = (
                    f"\n💸 <b>كاش باك الطلب:</b> +{result['cashback']} {currency}"
                    if is_ar
                    else f"\n💸 <b>Order Cashback:</b> +{result['cashback']} {currency}"
                )
            msg = (
                f"🎉 <b>مبروك الترقية إلى رتبة {up['icon']} {up['label']}!</b>\n"
                f"نسبة الكاش باك الفوري الخاصة بك أصبحت الآن <b>{up['percent_str']}%</b> على كل طلب!{cb_line}{bonus_line}"
                if is_ar
                else f"🎉 <b>Congratulations! You unlocked {up['icon']} {up['label']} Rank!</b>\n"
                f"You now earn <b>{up['percent_str']}% Instant Cashback</b> on every purchase!{cb_line}{bonus_line}"
            )
            try:
                await bot.send_message(chat_id=user_id, text=msg, parse_mode="HTML")
            except Exception as exc:
                logger.warning("Failed to send rank-up notice to %s: %s", user_id, exc)
        elif result["cashback"] >= Decimal("0.01"):
            msg = (
                f"💸 <b>+{result['cashback']} {currency} كاش باك فوري!</b>\n"
                f"تمت إضافته تلقائياً إلى رصيد محفظتك لطلبك القادم ✨"
                if is_ar
                else f"💸 <b>+{result['cashback']} {currency} Instant Cashback!</b>\n"
                f"Credited straight to your wallet for your next order ✨"
            )
            try:
                await bot.send_message(chat_id=user_id, text=msg, parse_mode="HTML")
            except Exception as exc:
                logger.warning("Failed to send cashback notice to %s: %s", user_id, exc)

        # 4. Live Sales Feed Channel (non-blocking — sends Branded Receipt PNG with product logo!)
        pub_ref = getattr(order, "public_id", None) if order is not None else None
        await publish_live_sales_feed(
            bot,
            product_name=product_name,
            quantity=quantity,
            total_amount=amt,
            currency=currency,
            payment_label=payment_label,
            buyer_first_name=buyer_first_name,
            buyer_username=buyer_username,
            buyer_rank_label=buyer_rank_label,
            cashback_earned=result["cashback"],
            item_id=item_id,
            order_ref=pub_ref,
        )
    except Exception as exc:
        logger.warning("process_completed_order_growth failed for order %s: %s", order_id, exc)

    return result


# ---------------------------------------------------------------------------
# Independent Wallet Top-Up Cashback Bonus (100% separate from VIP Ranks)
# ---------------------------------------------------------------------------


def compute_topup_bonus(topup_amount: Decimal | float | str, settings: GrowthSettings) -> Decimal:
    """Compute free wallet bonus for a wallet top-up (independent of VIP rank / Cashback Club)."""
    if not settings or not bool(getattr(settings, "topup_bonus_enabled", False)):
        return Decimal("0.00")
    pct = Decimal(str(getattr(settings, "topup_bonus_percent", 0) or 0))
    min_amt = Decimal(str(getattr(settings, "topup_bonus_min_amount", 0) or 0))
    amt = Decimal(str(topup_amount or 0)).quantize(Decimal("0.01"))
    if pct <= 0 or amt <= 0 or amt < min_amt:
        return Decimal("0.00")
    bonus = (amt * pct / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return bonus if bonus >= Decimal("0.01") else Decimal("0.00")


def format_binance_bep20_min(settings: Optional[GrowthSettings]) -> tuple[Decimal, str]:
    """Return (Decimal, compact_str) for Binance BEP20 minimum withdrawal shown in checkout & invoices."""
    raw = getattr(settings, "binance_bep20_min_withdraw", None) if settings else None
    try:
        dec = Decimal(str(raw if raw is not None else "5.00")).quantize(Decimal("0.01"))
        if dec <= Decimal("0.00"):
            dec = Decimal("5.00")
    except Exception:
        dec = Decimal("5.00")
    compact = str(int(dec)) if dec == dec.to_integral_value() else f"{dec.normalize():f}"
    return dec, compact


def format_topup_bonus_badge(settings: Optional[GrowthSettings]) -> str:
    """Compact button badge like '+4% 🎁' when independent Wallet Top-Up Bonus is active."""
    if not settings or not bool(getattr(settings, "topup_bonus_enabled", False)):
        return ""
    pct = Decimal(str(getattr(settings, "topup_bonus_percent", 0) or 0))
    if pct <= 0:
        return ""
    return f"+{_fmt_pct(pct)}% 🎁"


def format_topup_bonus_banner(
    settings: Optional[GrowthSettings],
    *,
    locale: str = "en",
    currency: str = "USD",
    order_total: Optional[Decimal | float | str] = None,
) -> str:
    """Return an eye-catching HTML promo banner shown to customers ONLY when Wallet Top-Up Bonus is enabled.

    When `order_total` is >= the minimum bonus threshold (e.g. a $15 order with $10 min),
    shows a personalized "Smart Bonus" calculation showing the exact free credit they keep for their next order!
    """
    if not settings or not bool(getattr(settings, "topup_bonus_enabled", False)):
        return ""
    pct = Decimal(str(getattr(settings, "topup_bonus_percent", 0) or 0))
    if pct <= 0:
        return ""
    custom_msg = str(getattr(settings, "topup_bonus_message", None) or "").strip()
    if custom_msg:
        return f"🎁 <b>{html.escape(custom_msg)}</b>"

    pct_str = _fmt_pct(pct)
    min_amt = Decimal(str(getattr(settings, "topup_bonus_min_amount", 0) or 0))
    min_str = _fmt_pct(min_amt)
    cur_sym = "$" if currency.upper() in ("USD", "USDT") else f"{currency} "

    if order_total is not None:
        try:
            ord_dec = Decimal(str(order_total)).quantize(Decimal("0.01"))
        except Exception:
            ord_dec = Decimal("0.00")
        if ord_dec > Decimal("0.00") and ord_dec >= min_amt:
            earned = compute_topup_bonus(ord_dec, settings)
            if earned > Decimal("0.00"):
                ord_str = f"{cur_sym}{ord_dec:,.2f}"
                earned_str = f"{cur_sym}{earned:,.2f}"
                if locale == "ar":
                    return (
                        f"🎁 <b>هدية شحن المحفظة (+{pct_str}%):</b> اشحن <b>{ord_str}</b> واحصل على "
                        f"<b>+{earned_str} مجاناً</b> فوراً لطلبك القادم!"
                    )
                return (
                    f"🎁 <b>Top-Up Bonus (+{pct_str}%):</b> Add <b>{ord_str}</b> to your wallet &amp; get "
                    f"<b>+{earned_str} FREE</b> instantly for your next order!"
                )

    if locale == "ar":
        if min_amt > 0:
            return (
                f"🎁 <b>هدية شحن المحفظة:</b> اشحن <b>{cur_sym}{min_str}+</b> "
                f"واحصل على <b>+{pct_str}% رصيد مجاني</b> فوراً!"
            )
        return (
            f"🎁 <b>هدية شحن المحفظة:</b> اشحن أي مبلغ واحصل على <b>+{pct_str}% رصيد مجاني</b> فوراً!"
        )
    if min_amt > 0:
        return (
            f"🎁 <b>Top-Up Bonus:</b> Add <b>{cur_sym}{min_str}+</b> to your wallet "
            f"&amp; get <b>+{pct_str}% FREE</b> instantly!"
        )
    return (
        f"🎁 <b>Top-Up Bonus:</b> Add funds to your wallet "
        f"&amp; get <b>+{pct_str}% FREE</b> instantly!"
    )


def format_wallet_topup_promo_card(
    settings: Optional[GrowthSettings],
    *,
    locale: str = "en",
    currency: str = "USD",
) -> str:
    """Rich, motivating Top-Up Bonus promo section shown on the Wallet screen ONLY when enabled."""
    if not settings or not bool(getattr(settings, "topup_bonus_enabled", False)):
        return ""
    pct = Decimal(str(getattr(settings, "topup_bonus_percent", 0) or 0))
    if pct <= 0:
        return ""

    pct_str = _fmt_pct(pct)
    min_amt = Decimal(str(getattr(settings, "topup_bonus_min_amount", 0) or 0))
    min_str = _fmt_pct(min_amt)
    cur_sym = "$" if currency.upper() in ("USD", "USDT") else f"{currency} "
    custom_msg = str(getattr(settings, "topup_bonus_message", None) or "").strip()

    # Dynamic motivating examples based on admin's exact % and min threshold
    ex1 = max(Decimal("10"), min_amt).quantize(Decimal("1"))
    ex2 = max(Decimal("50"), ex1 * Decimal("5")).quantize(Decimal("1"))
    ex1_total = (ex1 + (ex1 * pct / Decimal("100"))).quantize(Decimal("0.01"))
    ex2_total = (ex2 + (ex2 * pct / Decimal("100"))).quantize(Decimal("0.01"))

    if locale == "ar":
        lines = ["", "━━━━━━━━━━━━━━━━━━━━"]
        if custom_msg:
            lines.append(f"🎁 <b>{html.escape(custom_msg)}</b>")
        else:
            lines.append(f"🎁 <b>عرض كاش باك شحن المحفظة مفعّل الآن! (+{pct_str}%)</b>")
        if min_amt > 0:
            lines.append(f"• اشحن محفظتك بـ <b>{cur_sym}{min_str}+</b> واحصل فوراً على <b>+{pct_str}% رصيد إضافي مجاني</b>.")
        else:
            lines.append(f"• اشحن محفظتك بأي مبلغ واحصل فوراً على <b>+{pct_str}% رصيد إضافي مجاني</b>.")
        lines.append("• اشترِ أي منتج لاحقاً بـ <b>ضغطة زر واحدة</b> بدون انتظار أو رسوم تحويل كل مرة.")
        lines.append(
            f"• <b>مثال:</b> اشحن {cur_sym}{ex1} ← يصلك <b>{cur_sym}{ex1_total}</b>  |  "
            f"اشحن {cur_sym}{ex2} ← يصلك <b>{cur_sym}{ex2_total}</b> ✨"
        )
        return "\n".join(lines)

    lines = ["", "━━━━━━━━━━━━━━━━━━━━"]
    if custom_msg:
        lines.append(f"🎁 <b>{html.escape(custom_msg)}</b>")
    else:
        lines.append(f"🎁 <b>Wallet Top-Up Bonus Active! (+{pct_str}% FREE)</b>")
    if min_amt > 0:
        lines.append(f"• Top up <b>{cur_sym}{min_str}+</b> &amp; earn <b>+{pct_str}% FREE Bonus Credit</b> instantly.")
    else:
        lines.append(f"• Top up any amount &amp; earn <b>+{pct_str}% FREE Bonus Credit</b> instantly.")
    lines.append("• Checkout any product in <b>1 tap</b> — zero waiting &amp; no repeated network fees.")
    lines.append(
        f"• <b>Example:</b> Top up {cur_sym}{ex1} → get <b>{cur_sym}{ex1_total}</b>  |  "
        f"Top up {cur_sym}{ex2} → get <b>{cur_sym}{ex2_total}</b> ✨"
    )
    return "\n".join(lines)


async def credit_wallet_topup_bonus(
    user_id: int,
    topup_amount: Decimal,
    *,
    reference: str = "",
    intent_id: Optional[int] = None,
) -> Decimal:
    """Atomically credit the independent Wallet Top-Up Bonus ONLY ONCE per PaymentIntent."""
    settings = await get_growth_settings()
    bonus = compute_topup_bonus(topup_amount, settings)
    if bonus <= Decimal("0.00"):
        return Decimal("0.00")

    from bot.database.models.main import PaymentIntent

    now = datetime.now(timezone.utc)
    async with Database().session() as s:
        intent_row: Optional[PaymentIntent] = None
        if intent_id is not None:
            intent_row = (
                await s.execute(
                    select(PaymentIntent).where(PaymentIntent.id == int(intent_id)).with_for_update()
                )
            ).scalar_one_or_none()
        elif reference:
            intent_row = (
                await s.execute(
                    select(PaymentIntent).where(PaymentIntent.public_id == reference).with_for_update()
                )
            ).scalar_one_or_none()

        if intent_row is not None:
            if intent_row.topup_bonus_credited:
                await s.rollback()
                return Decimal("0.00")
            intent_row.topup_bonus_credited = True

        user = (
            await s.execute(select(User).where(User.telegram_id == user_id).with_for_update())
        ).scalar_one_or_none()
        if not user:
            await s.rollback()
            return Decimal("0.00")

        user.balance = (Decimal(str(user.balance or 0)) + bonus).quantize(Decimal("0.01"))
        user.total_cashback_earned = (Decimal(str(user.total_cashback_earned or 0)) + bonus).quantize(Decimal("0.01"))
        s.add(
            Operations(
                user_id=user_id,
                operation_value=bonus,
                operation_time=now,
            )
        )
        await s.commit()

    from bot.database.methods.audit import log_audit
    await log_audit(
        "wallet_topup_bonus_credited",
        user_id=user_id,
        resource_type="WalletTopUpBonus",
        resource_id=reference[:64] if reference else None,
        details=f"topup={topup_amount}, bonus={bonus}, pct={settings.topup_bonus_percent}%",
    )
    return bonus
