"""Protected SQLAdmin views for Phase 6D-1 Comprehensive Coupons Center (Private, Public Listed, Broadcast)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import secrets
import time
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.methods.create import create_promo_code
from bot.database.models.main import Categories, Goods, Permission, PromoCodes, User
from bot.i18n.registry import LOCALE_METADATA, get_enabled_locales
from bot.misc.env import EnvKeys
from bot.misc.services.broadcast_service import create_draft, estimate_audience
from bot.misc.services.coupon_service import (
    build_coupon_notification_payload,
    format_coupon_benefit,
    generate_coupon_code,
    send_private_coupon_to_user,
)


def _generate_csrf_token(request: Request) -> str:
    existing = request.session.get("coupons_center_csrf")
    issued_at = request.session.get("coupons_center_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["coupons_center_csrf"] = token
    request.session["coupons_center_csrf_at"] = time.time()
    return token


def _verify_csrf_token(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("coupons_center_csrf")
    issued_at = request.session.get("coupons_center_csrf_at", 0)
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


def _is_auto_coupon(promo: PromoCodes) -> bool:
    code = str(getattr(promo, "code", "") or "").strip().upper()
    desc = str(getattr(promo, "description", "") or "").strip().lower()
    if code.startswith(("BACK-", "THX-")):
        return True
    if "follow-up reward" in desc or "checkout recovery" in desc:
        return True
    return False


class CouponsCenterView(BaseView):
    """Visible sidebar entry for the Coupons Center (GET only so SQLAdmin menu always targets GET)."""

    name = "Coupons Center"
    icon = "fa-solid fa-ticket"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/coupons-center", methods=["GET"])
    async def coupons_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        can_promo = _has_perm(perms, Permission.PROMO_MANAGE)
        can_broadcast = _has_perm(perms, Permission.BROADCAST)
        if not user_id or not can_promo:
            return PlainTextResponse("Forbidden: PROMO_MANAGE permission required", status_code=403)

        async with Database().session() as session:
            promos = (
                await session.execute(select(PromoCodes).order_by(PromoCodes.id.desc()).limit(100))
            ).scalars().all()
            goods_rows = (await session.execute(select(Goods).order_by(Goods.name.asc()))).scalars().all()
            cat_rows = (await session.execute(select(Categories).order_by(Categories.name.asc()))).scalars().all()

        goods_map = {g.id: g.name for g in goods_rows}
        cat_map = {c.id: c.name for c in cat_rows}
        now = datetime.now(timezone.utc)

        coupons_view = []
        auto_total_count = 0
        auto_active_count = 0
        expired_count = 0
        for p in promos:
            exp = p.expires_at
            if exp is not None and exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            is_expired = bool(exp is not None and exp < now)
            is_exhausted = bool(p.max_uses and p.max_uses > 0 and p.current_uses >= p.max_uses)
            is_auto = _is_auto_coupon(p)
            if is_expired:
                effective_status = "expired"
                expired_count += 1
            elif is_exhausted:
                effective_status = "exhausted"
                expired_count += 1
            elif p.is_active:
                effective_status = "active"
            else:
                effective_status = "disabled"

            if is_auto:
                auto_total_count += 1
                if effective_status == "active":
                    auto_active_count += 1

            coupons_view.append(
                {
                    "id": p.id,
                    "code": p.code,
                    "discount_type": p.discount_type,
                    "benefit": format_coupon_benefit(p.discount_type, p.discount_value),
                    "target_user_id": p.target_user_id,
                    "is_public_listed": bool(p.is_public_listed),
                    "description": p.description or "",
                    "item_name": goods_map.get(p.item_id) if p.item_id else None,
                    "category_name": cat_map.get(p.category_id) if p.category_id else None,
                    "current_uses": p.current_uses,
                    "max_uses": p.max_uses,
                    "expires_at": exp.strftime("%d %b %Y · %H:%M") if exp else "Never",
                    "is_expired": is_expired,
                    "is_exhausted": is_exhausted,
                    "is_auto": is_auto,
                    "is_active": bool(p.is_active),
                    "effective_status": effective_status,
                }
            )

        eligible_all_users = await estimate_audience(None)
        locales = [(loc, LOCALE_METADATA[loc]["name"]) for loc in get_enabled_locales()]
        csrf_token = _generate_csrf_token(request)

        return await self.templates.TemplateResponse(
            request,
            "admin/coupons_center.html",
            {
                "csrf_token": csrf_token,
                "coupons": coupons_view,
                "auto_total_count": auto_total_count,
                "auto_active_count": auto_active_count,
                "expired_count": expired_count,
                "products": goods_rows,
                "categories": cat_rows,
                "currency": EnvKeys.PAY_CURRENCY,
                "eligible_all_users": eligible_all_users,
                "locales": locales,
                "can_broadcast": can_broadcast,
                "error": request.session.pop("coupons_error", None),
                "success": request.session.pop("coupons_success", None),
            },
        )


class CouponsActionView(BaseView):
    """Hidden BaseView for Coupons Center POST actions."""

    name = "Coupons Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/coupons-center/new-coupon", methods=["POST"])
    async def create_coupon_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.PROMO_MANAGE):
            return PlainTextResponse("Forbidden: PROMO_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        audience_mode = str(form.get("audience_mode", "private")).strip()
        if audience_mode not in ("private", "public_listed", "general_secret"):
            request.session["coupons_error"] = "Invalid coupon audience mode."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        discount_type = str(form.get("discount_type", "percent")).strip()
        if discount_type not in ("percent", "fixed", "balance"):
            request.session["coupons_error"] = "Invalid discount type."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        try:
            discount_value = Decimal(str(form.get("discount_value", "")).strip()).quantize(Decimal("0.01"))
            if discount_value <= 0:
                raise ValueError("must be positive")
            if discount_type == "percent" and discount_value > Decimal("100"):
                raise ValueError("percent cannot exceed 100")
        except (InvalidOperation, ValueError):
            request.session["coupons_error"] = "Invalid discount value (must be > 0, and <= 100 for percent)."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        raw_code = str(form.get("code", "")).strip().upper()
        if not raw_code:
            prefix = "VIP" if audience_mode == "private" else "SALE"
            raw_code = generate_coupon_code(prefix=prefix, length=6)
        elif len(raw_code) > 50 or not all(c.isalnum() or c in ("-", "_") for c in raw_code):
            request.session["coupons_error"] = "Code may only contain letters, digits, '-' or '_' (max 50 chars)."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        target_user_id: Optional[int] = None
        is_public_listed = audience_mode == "public_listed"
        if audience_mode == "private":
            try:
                target_user_id = int(str(form.get("target_user_id", "")).strip())
            except ValueError:
                request.session["coupons_error"] = "Private coupon requires a valid numeric Telegram User ID."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
            async with Database().session() as session:
                target_user = await session.get(User, target_user_id)
                if not target_user:
                    request.session["coupons_error"] = f"User {target_user_id} was not found in the bot database."
                    return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        max_uses_raw = str(form.get("max_uses", "")).strip()
        if not max_uses_raw:
            max_uses = 1 if audience_mode == "private" else 0
        else:
            try:
                max_uses = int(max_uses_raw)
                if max_uses < 0:
                    raise ValueError
            except ValueError:
                request.session["coupons_error"] = "Max uses must be 0 (unlimited) or a positive integer."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        expires_at = None
        expires_hours_raw = str(form.get("expires_hours", "")).strip()
        if expires_hours_raw:
            try:
                hours = int(expires_hours_raw)
                if hours <= 0:
                    raise ValueError
                expires_at = datetime.now(timezone.utc) + timedelta(hours=hours)
            except ValueError:
                request.session["coupons_error"] = "Expiry hours must be a positive integer."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        item_id = None
        category_id = None
        if discount_type != "balance":
            item_raw = str(form.get("item_id", "")).strip()
            cat_raw = str(form.get("category_id", "")).strip()
            if item_raw:
                item_id = int(item_raw)
            elif cat_raw:
                category_id = int(cat_raw)

        description = str(form.get("description", "") or "").strip()[:255] or None

        promo_id = await create_promo_code(
            code=raw_code,
            discount_type=discount_type,
            discount_value=discount_value,
            max_uses=max_uses,
            expires_at=expires_at,
            category_id=category_id,
            item_id=item_id,
            target_user_id=target_user_id,
            is_public_listed=is_public_listed,
            description=description,
        )
        if promo_id is None:
            request.session["coupons_error"] = f"Coupon code '{raw_code}' already exists."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        await log_audit(
            "coupon_created",
            user_id=user_id,
            resource_type="PromoCode",
            resource_id=str(promo_id),
            details=(
                f"code={raw_code}, type={discount_type}, value={discount_value}, "
                f"audience={audience_mode}, target_user_id={target_user_id}, public={is_public_listed}"
            ),
            ip_address=request.client.host if request.client else None,
        )

        send_now = form.get("send_now") in ("1", "on", "true", "yes")
        if audience_mode == "private" and send_now:
            from bot.misc.services.broadcast_dispatcher import broadcast_dispatcher

            ok, send_msg = await send_private_coupon_to_user(broadcast_dispatcher.bot, promo_id)
            if ok:
                request.session["coupons_success"] = f"Created private coupon {raw_code}. {send_msg}"
            else:
                request.session["coupons_success"] = f"Created private coupon {raw_code}."
                request.session["coupons_error"] = f"Delivery note: {send_msg}"
        else:
            request.session["coupons_success"] = f"Coupon {raw_code} created successfully."

        return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

    @expose("/coupons-center/send-private", methods=["POST"])
    async def send_private_coupon_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.PROMO_MANAGE):
            return PlainTextResponse("Forbidden: PROMO_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            promo_id = int(form.get("promo_id", ""))
        except (TypeError, ValueError):
            request.session["coupons_error"] = "Invalid coupon ID."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        from bot.misc.services.broadcast_dispatcher import broadcast_dispatcher

        ok, msg = await send_private_coupon_to_user(broadcast_dispatcher.bot, promo_id)
        if ok:
            await log_audit(
                "private_coupon_sent",
                user_id=user_id,
                resource_type="PromoCode",
                resource_id=str(promo_id),
                details=msg,
                ip_address=request.client.host if request.client else None,
            )
            request.session["coupons_success"] = msg
        else:
            request.session["coupons_error"] = msg

        return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

    @expose("/coupons-center/broadcast", methods=["POST"])
    async def broadcast_coupon_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not (_has_perm(perms, Permission.PROMO_MANAGE) and _has_perm(perms, Permission.BROADCAST)):
            return PlainTextResponse("Forbidden: PROMO_MANAGE and BROADCAST permissions required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            promo_id = int(form.get("promo_id", ""))
        except (TypeError, ValueError):
            request.session["coupons_error"] = "Invalid coupon ID."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        target_locale = str(form.get("target_locale", "")).strip() or None

        async with Database().session() as session:
            promo = await session.get(PromoCodes, promo_id)
            if not promo:
                request.session["coupons_error"] = "Coupon not found."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
            if promo.target_user_id is not None:
                request.session["coupons_error"] = "Private user-bound coupons cannot be broadcast to all users."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
            if not promo.is_active:
                request.session["coupons_error"] = "Activate the coupon before broadcasting it."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

            item_name = None
            if promo.item_id:
                item = await session.get(Goods, promo.item_id)
                item_name = item.name if item else None
            cat_name = None
            if promo.category_id:
                cat = await session.get(Categories, promo.category_id)
                cat_name = cat.name if cat else None

            msg_locale = target_locale or EnvKeys.BOT_LOCALE or "en"
            broadcast_text, _ = build_coupon_notification_payload(
                promo,
                msg_locale,
                is_broadcast=True,
                item_name=item_name,
                category_name=cat_name,
            )

        campaign = await create_draft(user_id, target_locale, broadcast_text, None)
        return RedirectResponse(
            f"{request.url_for('admin:preview_campaign')}?id={campaign.id}",
            status_code=303,
        )

    @expose("/coupons-center/toggle-active", methods=["POST"])
    async def toggle_coupon_active_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.PROMO_MANAGE):
            return PlainTextResponse("Forbidden: PROMO_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            promo_id = int(form.get("promo_id", ""))
        except (TypeError, ValueError):
            request.session["coupons_error"] = "Invalid coupon ID."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        async with Database().session() as session:
            promo = await session.get(PromoCodes, promo_id)
            if not promo:
                request.session["coupons_error"] = "Coupon not found."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
            promo.is_active = not bool(promo.is_active)
            new_state = promo.is_active
            code = promo.code
            await session.commit()

        await log_audit(
            "coupon_active_toggled",
            user_id=user_id,
            resource_type="PromoCode",
            resource_id=str(promo_id),
            details=f"code={code}, is_active={new_state}",
            ip_address=request.client.host if request.client else None,
        )
        request.session["coupons_success"] = f"Coupon {code} is now {'active' if new_state else 'inactive'}."
        return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

    @expose("/coupons-center/toggle-public", methods=["POST"])
    async def toggle_coupon_public_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.PROMO_MANAGE):
            return PlainTextResponse("Forbidden: PROMO_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            promo_id = int(form.get("promo_id", ""))
        except (TypeError, ValueError):
            request.session["coupons_error"] = "Invalid coupon ID."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        async with Database().session() as session:
            promo = await session.get(PromoCodes, promo_id)
            if not promo:
                request.session["coupons_error"] = "Coupon not found."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
            if promo.target_user_id is not None:
                request.session["coupons_error"] = "Private coupons cannot be listed publicly in the main menu."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
            promo.is_public_listed = not bool(promo.is_public_listed)
            new_state = promo.is_public_listed
            code = promo.code
            await session.commit()

        await log_audit(
            "coupon_public_toggled",
            user_id=user_id,
            resource_type="PromoCode",
            resource_id=str(promo_id),
            details=f"code={code}, is_public_listed={new_state}",
            ip_address=request.client.host if request.client else None,
        )
        request.session["coupons_success"] = (
            f"Coupon {code} is now {'shown in Main Menu 🎟️ Coupons' if new_state else 'hidden from public list'}."
        )
        return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

    @expose("/coupons-center/delete", methods=["POST"])
    async def delete_coupon_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.PROMO_MANAGE):
            return PlainTextResponse("Forbidden: PROMO_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            promo_id = int(form.get("promo_id", ""))
        except (TypeError, ValueError):
            request.session["coupons_error"] = "Invalid coupon ID."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        async with Database().session() as session:
            promo = await session.get(PromoCodes, promo_id)
            if not promo:
                request.session["coupons_error"] = "Coupon not found."
                return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
            code = promo.code
            await session.delete(promo)
            await session.commit()

        await log_audit(
            "coupon_deleted",
            user_id=user_id,
            resource_type="PromoCode",
            resource_id=str(promo_id),
            details=f"code={code}",
            ip_address=request.client.host if request.client else None,
        )
        request.session["coupons_success"] = f"Deleted coupon {code}."
        return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

    @expose("/coupons-center/bulk-action", methods=["POST"])
    async def bulk_coupons_action_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.PROMO_MANAGE):
            return PlainTextResponse("Forbidden: PROMO_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        action = str(form.get("bulk_action", "")).strip().lower()
        if action not in ("disable_auto", "delete_auto", "delete_expired"):
            request.session["coupons_error"] = "Invalid bulk action."
            return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)

        now = datetime.now(timezone.utc)
        affected = 0
        async with Database().session() as session:
            all_promos = list((await session.execute(select(PromoCodes))).scalars().all())
            for p in all_promos:
                exp = p.expires_at
                if exp is not None and exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                is_exp = bool(exp is not None and exp < now)
                is_used = bool(p.max_uses and p.max_uses > 0 and p.current_uses >= p.max_uses)
                is_auto = _is_auto_coupon(p)

                if action == "disable_auto":
                    if is_auto and p.is_active:
                        p.is_active = False
                        affected += 1
                elif action == "delete_auto":
                    if is_auto:
                        await session.delete(p)
                        affected += 1
                elif action == "delete_expired":
                    if is_exp or is_used:
                        await session.delete(p)
                        affected += 1
            await session.commit()

        await log_audit(
            f"coupons_bulk_{action}",
            user_id=user_id,
            resource_type="PromoCode",
            details=f"action={action}, affected={affected}",
            ip_address=request.client.host if request.client else None,
        )
        labels = {
            "disable_auto": f"Disabled {affected} automated follow-up/recovery coupons.",
            "delete_auto": f"Deleted {affected} automated follow-up/recovery coupons.",
            "delete_expired": f"Cleaned up {affected} expired or fully-used coupons.",
        }
        request.session["coupons_success"] = labels[action]
        return RedirectResponse(request.url_for("admin:coupons_center_get"), status_code=303)
