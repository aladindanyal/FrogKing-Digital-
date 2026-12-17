"""Protected SQLAdmin views for Phase 6D-2 (Post-Purchase Follow-up) & 6D-3 (Abandoned Checkout Recovery)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import secrets
import time
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    AbandonedPurchaseIntent,
    Goods,
    OrderFollowupLog,
    Permission,
    User,
)
from bot.misc.env import EnvKeys
from bot.misc.services.followup_worker import (
    followup_worker,
    get_or_create_automation_settings,
)


def _generate_csrf_token(request: Request) -> str:
    existing = request.session.get("followup_center_csrf")
    issued_at = request.session.get("followup_center_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["followup_center_csrf"] = token
    request.session["followup_center_csrf_at"] = time.time()
    return token


def _verify_csrf_token(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("followup_center_csrf")
    issued_at = request.session.get("followup_center_csrf_at", 0)
    return bool(
        expected
        and submitted
        and time.time() - issued_at <= 3600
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


class FollowupCenterView(BaseView):
    """Visible sidebar entry for Follow-up & Abandoned Checkout Recovery (GET only)."""

    name = "Follow-up & Recovery"
    icon = "fa-solid fa-wand-magic-sparkles"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/followup-center", methods=["GET"])
    async def followup_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not (_has_perm(perms, Permission.SETTINGS_MANAGE) or _has_perm(perms, Permission.PROMO_MANAGE)):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        async with Database().session() as session:
            settings = await get_or_create_automation_settings(session)
            await session.commit()

            followups_sent_total = (
                await session.execute(
                    select(func.count(OrderFollowupLog.id)).where(OrderFollowupLog.status == "sent")
                )
            ).scalar() or 0
            open_intents_total = (
                await session.execute(
                    select(func.count(AbandonedPurchaseIntent.id)).where(AbandonedPurchaseIntent.status == "open")
                )
            ).scalar() or 0
            reminded_intents_total = (
                await session.execute(
                    select(func.count(AbandonedPurchaseIntent.id)).where(AbandonedPurchaseIntent.status == "reminded")
                )
            ).scalar() or 0
            converted_intents_total = (
                await session.execute(
                    select(func.count(AbandonedPurchaseIntent.id)).where(AbandonedPurchaseIntent.status == "converted")
                )
            ).scalar() or 0

            recent_followups = (
                await session.execute(
                    select(OrderFollowupLog).order_by(OrderFollowupLog.id.desc()).limit(20)
                )
            ).scalars().all()

            recent_intents = (
                await session.execute(
                    select(AbandonedPurchaseIntent).order_by(AbandonedPurchaseIntent.id.desc()).limit(25)
                )
            ).scalars().all()

            item_ids = {i.item_id for i in recent_intents}
            item_map = {}
            if item_ids:
                for iid, name in (
                    await session.execute(select(Goods.id, Goods.name).where(Goods.id.in_(item_ids)))
                ).all():
                    item_map[iid] = name

        csrf_token = _generate_csrf_token(request)
        return await self.templates.TemplateResponse(
            request,
            "admin/followup_center.html",
            {
                "csrf_token": csrf_token,
                "settings": settings,
                "currency": EnvKeys.PAY_CURRENCY,
                "stats": {
                    "followups_sent": followups_sent_total,
                    "open_intents": open_intents_total,
                    "reminded_intents": reminded_intents_total,
                    "converted_intents": converted_intents_total,
                },
                "recent_followups": recent_followups,
                "recent_intents": recent_intents,
                "item_map": item_map,
                "error": request.session.pop("followup_error", None),
                "success": request.session.pop("followup_success", None),
            },
        )


class FollowupActionView(BaseView):
    """Hidden BaseView for Follow-up & Recovery POST actions."""

    name = "Follow-up Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/followup-center/save-followup", methods=["POST"])
    async def save_followup_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        followup_enabled = form.get("followup_enabled") in ("1", "on", "true", "yes")
        followup_attach_coupon = form.get("followup_attach_coupon") in ("1", "on", "true", "yes")
        coupon_type = str(form.get("followup_coupon_type", "percent")).strip()
        if coupon_type not in ("percent", "fixed"):
            request.session["followup_error"] = "Invalid follow-up coupon type."
            return RedirectResponse(request.url_for("admin:followup_center_get"), status_code=303)

        try:
            delay_hours = int(str(form.get("followup_delay_hours", "24")).strip())
            expiry_hours = int(str(form.get("followup_coupon_expiry_hours", "72")).strip())
            coupon_value = Decimal(str(form.get("followup_coupon_value", "10")).strip()).quantize(Decimal("0.01"))
            if delay_hours < 0 or expiry_hours < 1 or coupon_value <= 0:
                raise ValueError
            if coupon_type == "percent" and coupon_value > Decimal("100"):
                raise ValueError
        except (ValueError, InvalidOperation):
            request.session["followup_error"] = "Invalid delay, expiry, or coupon value for Post-Purchase Follow-up."
            return RedirectResponse(request.url_for("admin:followup_center_get"), status_code=303)

        async with Database().session() as session:
            settings = await get_or_create_automation_settings(session)
            settings.followup_enabled = followup_enabled
            settings.followup_delay_hours = delay_hours
            settings.followup_attach_coupon = followup_attach_coupon
            settings.followup_coupon_type = coupon_type
            settings.followup_coupon_value = coupon_value
            settings.followup_coupon_expiry_hours = expiry_hours
            await session.commit()

        await log_audit(
            "followup_settings_updated",
            user_id=user_id,
            resource_type="AutomationSettings",
            resource_id="1",
            details=f"enabled={followup_enabled}, delay_h={delay_hours}, attach_coupon={followup_attach_coupon}",
            ip_address=request.client.host if request.client else None,
        )
        request.session["followup_success"] = "Post-Purchase Follow-up settings saved."
        return RedirectResponse(request.url_for("admin:followup_center_get"), status_code=303)

    @expose("/followup-center/save-abandoned", methods=["POST"])
    async def save_abandoned_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        abandoned_enabled = form.get("abandoned_enabled") in ("1", "on", "true", "yes")
        abandoned_attach_coupon = form.get("abandoned_attach_coupon") in ("1", "on", "true", "yes")
        offer_mode = str(form.get("abandoned_offer_mode", "promo_code")).strip()
        if offer_mode not in ("promo_code", "direct_price"):
            offer_mode = "promo_code"
        coupon_type = str(form.get("abandoned_coupon_type", "percent")).strip()
        if coupon_type not in ("percent", "fixed"):
            request.session["followup_error"] = "Invalid abandoned recovery coupon type."
            return RedirectResponse(request.url_for("admin:followup_center_get"), status_code=303)

        try:
            delay_minutes = int(str(form.get("abandoned_delay_minutes", "60")).strip())
            cooldown_hours = int(str(form.get("abandoned_cooldown_hours", "24")).strip())
            expiry_hours = int(str(form.get("abandoned_coupon_expiry_hours", "24")).strip())
            coupon_value = Decimal(str(form.get("abandoned_coupon_value", "10")).strip()).quantize(Decimal("0.01"))
            if delay_minutes < 0 or cooldown_hours < 0 or expiry_hours < 1 or coupon_value <= 0:
                raise ValueError
            if coupon_type == "percent" and coupon_value > Decimal("100"):
                raise ValueError
        except (ValueError, InvalidOperation):
            request.session["followup_error"] = "Invalid delay, cooldown, expiry, or coupon value for Abandoned Recovery."
            return RedirectResponse(request.url_for("admin:followup_center_get"), status_code=303)

        async with Database().session() as session:
            settings = await get_or_create_automation_settings(session)
            settings.abandoned_enabled = abandoned_enabled
            settings.abandoned_delay_minutes = delay_minutes
            settings.abandoned_cooldown_hours = cooldown_hours
            settings.abandoned_attach_coupon = abandoned_attach_coupon
            settings.abandoned_offer_mode = offer_mode
            settings.abandoned_coupon_type = coupon_type
            settings.abandoned_coupon_value = coupon_value
            settings.abandoned_coupon_expiry_hours = expiry_hours
            await session.commit()

        await log_audit(
            "abandoned_recovery_settings_updated",
            user_id=user_id,
            resource_type="AutomationSettings",
            resource_id="1",
            details=(
                f"enabled={abandoned_enabled}, delay_m={delay_minutes}, "
                f"cooldown_h={cooldown_hours}, attach_coupon={abandoned_attach_coupon}, mode={offer_mode}"
            ),
            ip_address=request.client.host if request.client else None,
        )
        request.session["followup_success"] = "Abandoned Checkout Recovery settings saved."
        return RedirectResponse(request.url_for("admin:followup_center_get"), status_code=303)

    @expose("/followup-center/run-now", methods=["POST"])
    async def run_now_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        summary = await followup_worker.run_once()
        request.session["followup_success"] = (
            f"Automation check completed: {summary['followups_sent']} post-purchase follow-up(s) sent, "
            f"{summary['abandoned_sent']} abandoned recovery reminder(s) sent."
        )
        return RedirectResponse(request.url_for("admin:followup_center_get"), status_code=303)
