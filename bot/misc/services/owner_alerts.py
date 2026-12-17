"""Instant Owner Telegram DM Notifications (New Orders, Wallet Top-Ups & Low/Out-of-Stock Alerts).

All alerts respect the toggle switches configured in GrowthSettings (editable anytime in Web Admin),
never raise into caller checkout transactions, and automatically enrich customer identity from DB.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import html
import logging
import os
from typing import Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.database import Database
from bot.database.models.main import User
from bot.misc import EnvKeys
from bot.misc.services.bot_runtime import bot_runtime
from bot.misc.services.growth_service import get_growth_settings

logger = logging.getLogger(__name__)


def _fmt_money(amount: Decimal | float | int | str) -> str:
    try:
        return f"{Decimal(str(amount or 0)).quantize(Decimal('0.01'))}"
    except Exception:
        return str(amount)


async def _resolve_customer_label(
    user_id: int,
    first_name: Optional[str] = None,
    username: Optional[str] = None,
) -> str:
    """Format buyer display cleanly as 'Name (@username · 123456)' with automatic DB fallback."""
    fname = (first_name or "").strip()
    uname = (username or "").strip().lstrip("@")

    if not fname or not uname:
        try:
            async with Database().session() as s:
                u = await s.get(User, int(user_id))
                if u:
                    if not fname:
                        parts = [p for p in (u.first_name, u.last_name) if p]
                        fname = " ".join(parts).strip()
                    if not uname and u.telegram_username:
                        uname = str(u.telegram_username).strip().lstrip("@")
        except Exception:
            pass

    safe_name = html.escape(fname or "Customer")
    if uname:
        return f"<b>{safe_name}</b> (@{html.escape(uname)} · <code>{int(user_id)}</code>)"
    return f"<b>{safe_name}</b> (<code>{int(user_id)}</code>)"


def _dashboard_link_kb(path: str, label: str) -> Optional[InlineKeyboardMarkup]:
    base = (os.getenv("PUBLIC_BASE_URL") or EnvKeys.WEBHOOK_URL or "").strip().rstrip("/")
    if not base.startswith("https://"):
        return None
    # Strip any trailing /webhook segment if WEBHOOK_URL was used
    if base.endswith("/webhook"):
        base = base[:-8].rstrip("/")
    url = f"{base}{path}"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, url=url)]])


async def notify_owner_new_order(
    *,
    buyer_id: int,
    product_name: str,
    quantity: int,
    total_amount: Decimal | float | str,
    currency: str = "USD",
    order_ref: Optional[str] = None,
    payment_label: str = "💳 Wallet",
    fulfillment_mode: str = "instant",
    buyer_first_name: Optional[str] = None,
    buyer_username: Optional[str] = None,
    supplier_name: Optional[str] = None,
    net_profit: Optional[Decimal | float | str] = None,
    extra_note: Optional[str] = None,
    bot: Optional[Bot] = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Send an instant DM to EnvKeys.OWNER_ID whenever a customer completes an order."""
    try:
        owner_id = EnvKeys.OWNER_ID
        active_bot = bot or getattr(bot_runtime, "bot", None)
        if not owner_id or not active_bot:
            return False, "Bot or OWNER_ID unavailable"

        if not force:
            settings = await get_growth_settings()
            if not bool(getattr(settings, "notify_owner_orders", True)):
                return False, "Order alerts disabled"

        mode = (fulfillment_mode or "instant").lower()
        if mode == "manual":
            headline = "🛠️ <b>NEW MANUAL ORDER — ACTION REQUIRED</b>"
            status_line = "⏳ <b>Status:</b> Pending Manual Fulfillment"
            kb = _dashboard_link_kb("/admin/fulfillment", "⚡ Open Fulfillment Console")
        elif mode == "smm":
            headline = "🚀 <b>NEW SMM ORDER</b>"
            status_line = "📡 <b>Status:</b> Submitted to SMM Provider"
            kb = _dashboard_link_kb("/admin/smm-center", "📊 Open SMM Center")
        elif supplier_name:
            headline = "📦 <b>NEW DROPSHIP SALE!</b>"
            status_line = f"✅ <b>Status:</b> Auto-Delivered ({html.escape(supplier_name)})"
            kb = _dashboard_link_kb("/admin/suppliers-center", "🌐 Open Suppliers Hub")
        elif mode == "cart":
            headline = "🛒 <b>NEW CART SALE!</b>"
            status_line = "✅ <b>Status:</b> Auto-Delivered (Multi-Item Cart)"
            kb = _dashboard_link_kb("/admin/order/list", "📋 View Orders")
        else:
            headline = "🛍️ <b>NEW SALE COMPLETED!</b>"
            status_line = "✅ <b>Status:</b> Auto-Delivered Instantly"
            kb = _dashboard_link_kb("/admin/order/list", "📋 View Orders")

        customer_str = await _resolve_customer_label(buyer_id, buyer_first_name, buyer_username)
        amt_str = _fmt_money(total_amount)
        cur = html.escape((currency or EnvKeys.PAY_CURRENCY or "USD").upper())

        lines = [
            headline,
            "━━━━━━━━━━━━━━━━━━",
        ]
        if order_ref:
            lines.append(f"🧾 <b>Order:</b> <code>{html.escape(str(order_ref))}</code>")
        lines.append(f"👤 <b>Customer:</b> {customer_str}")
        lines.append(f"📦 <b>Product:</b> {html.escape(str(product_name))} × <b>{int(quantity)}</b>")
        lines.append(f"💵 <b>Paid:</b> <b>{amt_str} {cur}</b> · {html.escape(str(payment_label))}")
        if net_profit is not None:
            lines.append(f"📈 <b>Net Profit:</b> <b>+{_fmt_money(net_profit)} {cur}</b>")
        lines.append(status_line)
        if extra_note:
            lines.append(f"\n{extra_note}")
        if mode == "manual":
            lines.append("\n👉 <i>Open Fulfillment Console in your Dashboard to process this order.</i>")

        await active_bot.send_message(
            chat_id=owner_id,
            text="\n".join(lines),
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return True, "Sent"
    except Exception as exc:
        logger.warning("notify_owner_new_order failed: %s", exc)
        return False, str(exc)


async def notify_owner_wallet_topup(
    *,
    user_id: int,
    amount: Decimal | float | str,
    currency: str = "USD",
    payment_label: str = "Payment",
    bonus_amount: Decimal | float | str = Decimal("0.00"),
    reference: Optional[str] = None,
    note: Optional[str] = None,
    user_first_name: Optional[str] = None,
    user_username: Optional[str] = None,
    bot: Optional[Bot] = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Send an instant DM to EnvKeys.OWNER_ID whenever a customer tops up their wallet."""
    try:
        owner_id = EnvKeys.OWNER_ID
        active_bot = bot or getattr(bot_runtime, "bot", None)
        if not owner_id or not active_bot:
            return False, "Bot or OWNER_ID unavailable"

        if not force:
            settings = await get_growth_settings()
            if not bool(getattr(settings, "notify_owner_topups", True)):
                return False, "Top-up alerts disabled"

        customer_str = await _resolve_customer_label(user_id, user_first_name, user_username)
        amt_dec = Decimal(str(amount or 0)).quantize(Decimal("0.01"))
        bonus_dec = Decimal(str(bonus_amount or 0)).quantize(Decimal("0.01"))
        cur = html.escape((currency or EnvKeys.PAY_CURRENCY or "USD").upper())

        lines = [
            "💰 <b>NEW WALLET TOP-UP!</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"👤 <b>Customer:</b> {customer_str}",
            f"💵 <b>Deposited:</b> <b>+{amt_dec} {cur}</b>",
        ]
        if bonus_dec > Decimal("0.00"):
            total_credited = (amt_dec + bonus_dec).quantize(Decimal("0.01"))
            lines.append(f"🎁 <b>Top-Up Bonus:</b> +{bonus_dec} {cur} (Total credited: <b>{total_credited} {cur}</b>)")
        lines.append(f"🏦 <b>Method:</b> {html.escape(str(payment_label))}")
        if reference:
            lines.append(f"🧾 <b>Ref:</b> <code>{html.escape(str(reference))}</code>")
        if note:
            lines.append(f"ℹ️ <i>{html.escape(str(note))}</i>")

        kb = _dashboard_link_kb("/admin/payment-center", "💳 Open Payment Center")
        await active_bot.send_message(
            chat_id=owner_id,
            text="\n".join(lines),
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return True, "Sent"
    except Exception as exc:
        logger.warning("notify_owner_wallet_topup failed: %s", exc)
        return False, str(exc)


async def notify_owner_low_stock(
    *,
    product_id: Optional[int],
    product_name: str,
    remaining_stock: int,
    source_label: str = "Local Stock",
    bot: Optional[Bot] = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Send an instant DM to EnvKeys.OWNER_ID when a product runs low or sells out (remaining <= threshold)."""
    try:
        owner_id = EnvKeys.OWNER_ID
        active_bot = bot or getattr(bot_runtime, "bot", None)
        if not owner_id or not active_bot:
            return False, "Bot or OWNER_ID unavailable"

        settings = await get_growth_settings()
        if not force:
            if not bool(getattr(settings, "notify_owner_low_stock", True)):
                return False, "Low-stock alerts disabled"
            threshold = max(0, int(getattr(settings, "owner_low_stock_threshold", 3) or 0))
            if int(remaining_stock) > threshold:
                return False, "Above threshold"

        rem = max(0, int(remaining_stock))
        if rem == 0:
            headline = "🚨 <b>PRODUCT OUT OF STOCK!</b>"
            badge = "⛔ <b>0 left</b> — customers cannot buy until restocked!"
        else:
            headline = "⚠️ <b>LOW STOCK ALERT</b>"
            badge = f"📦 Only <b>{rem}</b> unit(s) remaining!"

        lines = [
            headline,
            "━━━━━━━━━━━━━━━━━━",
            f"🏷️ <b>Product:</b> {html.escape(str(product_name))}",
            f"📊 <b>Remaining:</b> {badge}",
            f"🗂️ <b>Source:</b> {html.escape(str(source_label))}",
            "\n💡 <i>Restock in your Admin Dashboard to avoid losing sales.</i>",
        ]
        kb = _dashboard_link_kb("/admin/restock-center", "📦 Open Restock Center")
        await active_bot.send_message(
            chat_id=owner_id,
            text="\n".join(lines),
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return True, "Sent"
    except Exception as exc:
        logger.warning("notify_owner_low_stock failed: %s", exc)
        return False, str(exc)


async def send_owner_test_alert(bot: Optional[Bot] = None) -> tuple[bool, str]:
    """Send a clean test notification to EnvKeys.OWNER_ID from the Dashboard."""
    try:
        owner_id = EnvKeys.OWNER_ID
        active_bot = bot or getattr(bot_runtime, "bot", None)
        if not owner_id or not active_bot:
            return False, "Bot is disconnected or OWNER_ID is missing."

        settings = await get_growth_settings(force_refresh=True)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        orders_state = "🟢 ON" if settings.notify_owner_orders else "⚪ OFF"
        topups_state = "🟢 ON" if settings.notify_owner_topups else "⚪ OFF"
        stock_state = f"🟢 ON (≤ {settings.owner_low_stock_threshold})" if settings.notify_owner_low_stock else "⚪ OFF"

        text = (
            "👑 <b>FrogKing Owner Alerts — Connected!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🛍️ <b>New Orders:</b> {orders_state}\n"
            f"💰 <b>Wallet Top-Ups:</b> {topups_state}\n"
            f"⚠️ <b>Low / Out-of-Stock:</b> {stock_state}\n\n"
            f"🕒 <i>Tested at {now_str}</i>"
        )
        await active_bot.send_message(chat_id=owner_id, text=text, parse_mode="HTML")
        return True, f"Test alert delivered to Owner ID {owner_id}!"
    except Exception as exc:
        logger.warning("send_owner_test_alert failed: %s", exc)
        return False, str(exc)
