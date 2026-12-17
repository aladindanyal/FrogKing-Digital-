"""Group 2 Web Admin: Growth & Loyalty Control Center (Cashback Club, Subscription Renewals & Live Sales Proof Channel)."""

from __future__ import annotations

import secrets
import time
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import GrowthSettings, Order, Permission, ReferralEarnings, User
from bot.misc import EnvKeys
from bot.misc.services.bot_runtime import bot_runtime
from bot.misc.services.growth_service import (
    get_growth_settings,
    invalidate_growth_settings_cache,
    publish_live_sales_feed,
)


def _generate_csrf(request: Request) -> str:
    existing = request.session.get("growth_csrf")
    issued_at = request.session.get("growth_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["growth_csrf"] = token
    request.session["growth_csrf_at"] = time.time()
    return token


def _verify_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("growth_csrf")
    issued_at = request.session.get("growth_csrf_at", 0)
    return bool(
        expected
        and submitted
        and (time.time() - issued_at) <= 3600
        and secrets.compare_digest(expected, submitted)
    )


async def _get_admin_permissions(request: Request) -> tuple[Optional[int], int]:
    user_id = request.session.get("authenticated_user_id")
    if not user_id:
        return None, 0
    async with Database().session() as session:
        user = await session.get(User, int(user_id), options=[selectinload(User.role)])
        if not user or not user.role:
            return int(user_id), 0
        return int(user_id), int(user.role.permissions or 0)


def _has_perm(perms: int, required: int) -> bool:
    return (perms & required) == required


def _parse_decimal(raw: Optional[str], default: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    try:
        val = Decimal(str(raw or "").strip())
    except Exception:
        return default
    return max(lo, min(hi, val)).quantize(Decimal("0.01"))


class GrowthCenterView(BaseView):
    """Visible sidebar entry for Growth & Loyalty Center (GET only)."""

    name = "Growth & Loyalty"
    icon = "fa-solid fa-crown"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/growth-center", methods=["GET"])
    async def growth_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        settings = await get_growth_settings(force_refresh=True)

        async with Database().session() as s:
            tier_rows = (
                await s.execute(select(User.vip_tier, func.count(User.telegram_id)).group_by(User.vip_tier))
            ).all()
            tier_counts = {str(k or "member"): int(v or 0) for k, v in tier_rows}
            total_cashback = (await s.execute(select(func.coalesce(func.sum(User.total_cashback_earned), 0)))).scalar() or Decimal("0.00")
            active_subs = (
                await s.execute(
                    select(func.count(Order.id)).where(
                        Order.status == "completed",
                        Order.expires_at.isnot(None),
                    )
                )
            ).scalar() or 0

            # Unified Customers Overview: VIP Rank + Balance + Spent + Cashback + Referrals + Referral Earnings
            ref_counts_rows = (
                await s.execute(
                    select(User.referral_id, func.count(User.telegram_id))
                    .where(User.referral_id.isnot(None))
                    .group_by(User.referral_id)
                )
            ).all()
            ref_count_map = {int(rid): int(cnt or 0) for rid, cnt in ref_counts_rows if rid is not None}

            ref_earn_rows = (
                await s.execute(
                    select(
                        ReferralEarnings.referrer_id,
                        func.coalesce(func.sum(ReferralEarnings.amount), 0),
                    )
                    .where(ReferralEarnings.status != "reversed")
                    .group_by(ReferralEarnings.referrer_id)
                )
            ).all()
            ref_earn_map = {
                int(rid): Decimal(str(amt or 0)).quantize(Decimal("0.01"))
                for rid, amt in ref_earn_rows
                if rid is not None
            }

            all_users = list(
                (
                    await s.execute(
                        select(User)
                        .order_by(User.total_spent.desc(), User.balance.desc(), User.registration_date.desc())
                        .limit(150)
                    )
                )
                .scalars()
                .all()
            )
            customer_overview = []
            for u in all_users:
                uid = int(u.telegram_id)
                full_name = " ".join(p for p in [u.first_name, u.last_name] if p) or f"User {uid}"
                customer_overview.append(
                    {
                        "telegram_id": uid,
                        "name": full_name,
                        "username": u.telegram_username,
                        "vip_tier": str(u.vip_tier or "member").lower(),
                        "balance": Decimal(str(u.balance or 0)).quantize(Decimal("0.01")),
                        "total_spent": Decimal(str(u.total_spent or 0)).quantize(Decimal("0.01")),
                        "cashback": Decimal(str(u.total_cashback_earned or 0)).quantize(Decimal("0.01")),
                        "referrals_count": ref_count_map.get(uid, 0),
                        "referral_earnings": ref_earn_map.get(uid, Decimal("0.00")),
                    }
                )

        return await self.templates.TemplateResponse(
            request,
            "admin/growth_center.html",
            {
                "csrf_token": _generate_csrf(request),
                "cfg": settings,
                "currency": EnvKeys.PAY_CURRENCY or "USD",
                "tier_counts": {
                    "member": tier_counts.get("member", 0),
                    "pro": tier_counts.get("pro", 0),
                    "elite": tier_counts.get("elite", 0),
                    "king": tier_counts.get("king", 0),
                },
                "total_cashback": Decimal(str(total_cashback)).quantize(Decimal("0.01")),
                "active_subs": int(active_subs),
                "customers": customer_overview,
                "bot_username": bot_runtime.bot_username or "",
                "owner_id": EnvKeys.OWNER_ID,
                "error": request.session.pop("growth_error", None),
                "success": request.session.pop("growth_success", None),
            },
        )


class GrowthActionView(BaseView):
    """Hidden BaseView for Growth & Loyalty POST actions."""

    name = "Growth Actions"
    icon = "fa-solid fa-crown"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/growth-center/save-loyalty", methods=["POST"])
    async def save_loyalty_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        async with Database().session() as s:
            row = await s.get(GrowthSettings, 1)
            if row is None:
                row = GrowthSettings(id=1)
                s.add(row)

            row.loyalty_enabled = form.get("loyalty_enabled") == "1"
            row.tier_member_percent = _parse_decimal(form.get("tier_member_percent"), Decimal("0.50"), Decimal("0"), Decimal("50"))
            row.tier_pro_threshold = _parse_decimal(form.get("tier_pro_threshold"), Decimal("50.00"), Decimal("1"), Decimal("100000"))
            row.tier_pro_percent = _parse_decimal(form.get("tier_pro_percent"), Decimal("1.50"), Decimal("0"), Decimal("50"))
            row.tier_elite_threshold = _parse_decimal(form.get("tier_elite_threshold"), Decimal("150.00"), Decimal("1"), Decimal("100000"))
            row.tier_elite_percent = _parse_decimal(form.get("tier_elite_percent"), Decimal("2.50"), Decimal("0"), Decimal("50"))
            row.tier_king_threshold = _parse_decimal(form.get("tier_king_threshold"), Decimal("400.00"), Decimal("1"), Decimal("100000"))
            row.tier_king_percent = _parse_decimal(form.get("tier_king_percent"), Decimal("4.00"), Decimal("0"), Decimal("50"))
            row.tier_king_bonus = _parse_decimal(form.get("tier_king_bonus"), Decimal("2.00"), Decimal("0"), Decimal("1000"))
            await s.commit()

        invalidate_growth_settings_cache()
        await log_audit("growth_loyalty_updated", user_id=user_id, resource_type="GrowthSettings", details="Cashback Club tiers updated")
        request.session["growth_success"] = "Cashback Club & VIP Tier rates saved!"
        return RedirectResponse(url="/admin/growth-center", status_code=303)

    @expose("/growth-center/save-topup-bonus", methods=["POST"])
    async def save_topup_bonus_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        enabled = form.get("topup_bonus_enabled") == "1"
        pct = _parse_decimal(form.get("topup_bonus_percent"), Decimal("5.00"), Decimal("0"), Decimal("50"))
        min_amt = _parse_decimal(form.get("topup_bonus_min_amount"), Decimal("10.00"), Decimal("0"), Decimal("100000"))
        custom_msg = str(form.get("topup_bonus_message") or "").strip()[:300] or None

        async with Database().session() as s:
            row = await s.get(GrowthSettings, 1)
            if row is None:
                row = GrowthSettings(id=1)
                s.add(row)
            row.topup_bonus_enabled = enabled
            row.topup_bonus_percent = pct
            row.topup_bonus_min_amount = min_amt
            row.topup_bonus_message = custom_msg
            await s.commit()

        invalidate_growth_settings_cache()
        await log_audit(
            "growth_topup_bonus_updated",
            user_id=user_id,
            resource_type="GrowthSettings",
            details=f"enabled={enabled}, pct={pct}%, min={min_amt}",
        )
        request.session["growth_success"] = "Wallet Top-Up Bonus settings saved!"
        return RedirectResponse(url="/admin/growth-center", status_code=303)

    @expose("/growth-center/save-owner-alerts", methods=["POST"])
    async def save_owner_alerts_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        orders_on = form.get("notify_owner_orders") == "1"
        topups_on = form.get("notify_owner_topups") == "1"
        stock_on = form.get("notify_owner_low_stock") == "1"
        try:
            threshold = max(0, min(500, int(str(form.get("owner_low_stock_threshold") or "3").strip())))
        except Exception:
            threshold = 3

        async with Database().session() as s:
            row = await s.get(GrowthSettings, 1)
            if row is None:
                row = GrowthSettings(id=1)
                s.add(row)
            row.notify_owner_orders = orders_on
            row.notify_owner_topups = topups_on
            row.notify_owner_low_stock = stock_on
            row.owner_low_stock_threshold = threshold
            await s.commit()

        invalidate_growth_settings_cache()
        await log_audit(
            "growth_owner_alerts_updated",
            user_id=user_id,
            resource_type="GrowthSettings",
            details=f"orders={orders_on}, topups={topups_on}, low_stock={stock_on}, threshold={threshold}",
        )
        request.session["growth_success"] = "Instant Owner Telegram Alert settings saved!"
        return RedirectResponse(url="/admin/growth-center", status_code=303)

    @expose("/growth-center/test-owner-alert", methods=["POST"])
    async def test_owner_alert_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        if not bot_runtime.bot:
            request.session["growth_error"] = "Bot is currently disconnected. Connect the bot first."
            return RedirectResponse(url="/admin/growth-center", status_code=303)

        from bot.misc.services.owner_alerts import send_owner_test_alert

        ok, msg = await send_owner_test_alert(bot_runtime.bot)
        if ok:
            request.session["growth_success"] = f"✅ {msg}"
        else:
            request.session["growth_error"] = f"Failed to send test alert: {msg}"
        return RedirectResponse(url="/admin/growth-center", status_code=303)

    @expose("/growth-center/save-renewals", methods=["POST"])
    async def save_renewals_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            days = max(1, min(30, int(str(form.get("renewal_days_before") or "3").strip())))
        except Exception:
            days = 3

        async with Database().session() as s:
            row = await s.get(GrowthSettings, 1)
            if row is None:
                row = GrowthSettings(id=1)
                s.add(row)
            row.renewal_reminders_enabled = form.get("renewal_reminders_enabled") == "1"
            row.renewal_days_before = days
            await s.commit()

        invalidate_growth_settings_cache()
        await log_audit("growth_renewals_updated", user_id=user_id, resource_type="GrowthSettings", details=f"days_before={days}")
        request.session["growth_success"] = "Subscription renewal reminder settings saved!"
        return RedirectResponse(url="/admin/growth-center", status_code=303)

    @expose("/growth-center/save-sales-feed", methods=["POST"])
    async def save_sales_feed_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        ch = str(form.get("sales_feed_channel") or "").strip()[:128] or None
        url = str(form.get("sales_feed_channel_url") or "").strip()[:255] or None

        async with Database().session() as s:
            row = await s.get(GrowthSettings, 1)
            if row is None:
                row = GrowthSettings(id=1)
                s.add(row)
            row.sales_feed_enabled = form.get("sales_feed_enabled") == "1"
            row.mandatory_channel_sub = form.get("mandatory_channel_sub") == "1"
            row.sales_feed_channel = ch
            row.sales_feed_channel_url = url
            await s.commit()

        invalidate_growth_settings_cache()
        await log_audit("growth_sales_feed_updated", user_id=user_id, resource_type="GrowthSettings", details=f"channel={ch}")
        request.session["growth_success"] = "Live Sales Feed Channel & Mandatory Join settings saved!"
        return RedirectResponse(url="/admin/growth-center", status_code=303)

    @expose("/growth-center/test-sales-feed", methods=["POST"])
    async def test_sales_feed_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        if not bot_runtime.bot:
            request.session["growth_error"] = "Bot is currently disconnected. Connect the bot first."
            return RedirectResponse(url="/admin/growth-center", status_code=303)

        ok, msg = await publish_live_sales_feed(
            bot_runtime.bot,
            product_name="FrogKing VIP Subscription (1 Month)",
            quantity=1,
            total_amount="9.99",
            currency=EnvKeys.PAY_CURRENCY or "USD",
            payment_label="USDT BEP20 · Instant",
            buyer_first_name="Aladin",
            buyer_rank_label="⚡ Pro",
            cashback_earned=Decimal("0.15"),
            force_test=True,
        )
        if ok:
            request.session["growth_success"] = f"✅ {msg} — check your channel now!"
        else:
            request.session["growth_error"] = f"Could not post test proof: {msg} (Make sure @{bot_runtime.bot_username or 'your bot'} is added as an Admin in the channel!)"
        return RedirectResponse(url="/admin/growth-center", status_code=303)

    @expose("/growth-center/post-channel", methods=["POST"])
    async def post_channel_message_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.BROADCAST):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        if not bot_runtime.bot:
            request.session["growth_error"] = "Bot is currently disconnected. Connect the bot first."
            return RedirectResponse(url="/admin/growth-center", status_code=303)

        settings = await get_growth_settings(force_refresh=True)
        if not settings.sales_feed_channel:
            request.session["growth_error"] = "Please configure your Channel @username or ID first."
            return RedirectResponse(url="/admin/growth-center", status_code=303)

        msg_text = str(form.get("channel_message") or "").strip()
        include_btn = form.get("include_store_btn") == "1"
        photo_file = form.get("channel_photo")
        has_photo = bool(photo_file and getattr(photo_file, "filename", ""))

        if not msg_text and not has_photo:
            request.session["growth_error"] = "Please enter a message or attach an image to post."
            return RedirectResponse(url="/admin/growth-center", status_code=303)

        from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
        from bot.misc.services.growth_service import _normalize_channel_target

        target = _normalize_channel_target(settings.sales_feed_channel)
        reply_markup = None
        if include_btn:
            uname = bot_runtime.bot_username
            if not uname or uname == "bot":
                try:
                    me = await bot_runtime.bot.get_me()
                    if me and me.username:
                        uname = me.username
                        bot_runtime.bot_username = uname
                except Exception:
                    pass
            if uname and uname != "bot":
                reply_markup = InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="🛒 Open Store Bot", url=f"https://t.me/{uname}")]]
                )

        try:
            if has_photo:
                import io
                from PIL import Image

                Image.MAX_IMAGE_PIXELS = 16_000_000
                max_bytes = 5 * 1024 * 1024
                raw_bytes = await photo_file.read(max_bytes + 1)
                if not raw_bytes or len(raw_bytes) > max_bytes:
                    request.session["growth_error"] = "Image must be non-empty and under 5 MB."
                    return RedirectResponse(url="/admin/growth-center", status_code=303)
                try:
                    img = Image.open(io.BytesIO(raw_bytes))
                    img.verify()
                    if img.format not in ("JPEG", "PNG", "WEBP", "GIF"):
                        raise ValueError("Unsupported image format")
                except Exception:
                    request.session["growth_error"] = "Invalid image file. Only JPEG, PNG, WEBP, or GIF images are allowed."
                    return RedirectResponse(url="/admin/growth-center", status_code=303)
                photo = BufferedInputFile(raw_bytes, filename="post.jpg")
                await bot_runtime.bot.send_photo(
                    chat_id=target,
                    photo=photo,
                    caption=msg_text[:1024] if msg_text else None,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            else:
                await bot_runtime.bot.send_message(
                    chat_id=target,
                    text=msg_text[:4096],
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            await log_audit("channel_post_sent", user_id=user_id, resource_type="Channel", details=f"target={target}")
            request.session["growth_success"] = f"✅ Message published to {target}!"
        except Exception as exc:
            request.session["growth_error"] = f"Failed to post to {target}: {exc}"

        return RedirectResponse(url="/admin/growth-center", status_code=303)
