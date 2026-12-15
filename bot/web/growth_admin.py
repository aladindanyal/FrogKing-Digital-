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
from bot.database.models.main import GrowthSettings, Order, Permission, User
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
                "bot_username": bot_runtime.bot_username or "",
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
