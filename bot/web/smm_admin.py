"""Protected SQLAdmin views for Phase 8 SMM Providers, Product Mappings, and SMM Order Tracking."""

from __future__ import annotations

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
from bot.database.models.main import (
    Categories,
    Goods,
    Permission,
    SmmOrder,
    SmmProductMapping,
    SmmProvider,
    User,
)
from bot.misc.services.digital_supplier_service import remove_or_disable_supplier_goods
from bot.misc.services.smm_service import (
    check_and_save_provider_balance,
    ensure_smm_unlimited_stock,
    fetch_provider_services_cached,
    import_smm_services,
    notify_failed_smm_customers,
    sync_smm_order_status,
)


def _generate_csrf_token(request: Request) -> str:
    existing = request.session.get("smm_center_csrf")
    issued_at = request.session.get("smm_center_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["smm_center_csrf"] = token
    request.session["smm_center_csrf_at"] = time.time()
    return token


def _verify_csrf_token(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("smm_center_csrf")
    issued_at = request.session.get("smm_center_csrf_at", 0)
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


class SmmCenterView(BaseView):
    """Visible sidebar entry for SMM Center (GET only)."""

    name = "SMM Center"
    icon = "fa-solid fa-rocket"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/smm-center", methods=["GET"])
    async def smm_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        async with Database().session() as session:
            providers = (
                await session.execute(select(SmmProvider).order_by(SmmProvider.id.asc()))
            ).scalars().all()
            goods = (
                await session.execute(select(Goods).order_by(Goods.name.asc()))
            ).scalars().all()
            mappings = (
                await session.execute(select(SmmProductMapping).order_by(SmmProductMapping.id.desc()))
            ).scalars().all()
            orders = (
                await session.execute(select(SmmOrder).order_by(SmmOrder.id.desc()).limit(30))
            ).scalars().all()
            unnotified_failed = (
                await session.execute(
                    select(SmmOrder.provider_id, SmmOrder.user_id).where(
                        SmmOrder.status == "failed",
                        SmmOrder.notified_terminal.is_(False),
                    )
                )
            ).all()

        waiting_by_provider: dict[int, int] = {}
        seen_pairs: set[tuple[int, int]] = set()
        for pid, uid in unnotified_failed:
            if pid is not None and (pid, uid) not in seen_pairs:
                seen_pairs.add((pid, uid))
                waiting_by_provider[pid] = waiting_by_provider.get(pid, 0) + 1

        goods_map = {g.id: g for g in goods}
        prov_map = {p.id: p for p in providers}
        csrf_token = _generate_csrf_token(request)

        return await self.templates.TemplateResponse(
            request,
            "admin/smm_center.html",
            {
                "csrf_token": csrf_token,
                "providers": providers,
                "goods": goods,
                "goods_map": goods_map,
                "prov_map": prov_map,
                "mappings": mappings,
                "orders": orders,
                "waiting_by_provider": waiting_by_provider,
                "error": request.session.pop("smm_error", None),
                "success": request.session.pop("smm_success", None),
            },
        )


class SmmActionView(BaseView):
    """Hidden BaseView for SMM Center POST actions."""

    name = "SMM Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/smm-center/save-provider", methods=["POST"])
    async def save_smm_provider_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        name = str(form.get("name", "") or "").strip()
        api_url = str(form.get("api_url", "") or "").strip()
        api_key = str(form.get("api_key", "") or "").strip()
        is_enabled = form.get("is_enabled") in ("1", "on", "true", "yes")

        if not name:
            request.session["smm_error"] = "Provider name is required."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        from bot.misc.services.payment_verifiers import encrypt_provider_secret
        from bot.misc.validators import validate_safe_outbound_url

        try:
            validate_safe_outbound_url(api_url, require_dns_resolution=False)
        except ValueError as exc:
            request.session["smm_error"] = f"Invalid SMM API URL: {exc}"
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        async with Database().session() as session:
            existing = (
                await session.execute(select(SmmProvider).where(SmmProvider.name == name))
            ).scalar_one_or_none()
            if existing:
                existing.api_url = api_url
                if api_key:
                    existing.api_key = encrypt_provider_secret(api_key)
                existing.is_enabled = is_enabled
                mapped_ids = list(
                    (
                        await session.execute(
                            select(SmmProductMapping.item_id).where(SmmProductMapping.provider_id == existing.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                if mapped_ids:
                    g_rows = list((await session.execute(select(Goods).where(Goods.id.in_(mapped_ids)))).scalars().all())
                    for g in g_rows:
                        g.is_enabled = is_enabled
            else:
                if not api_key:
                    request.session["smm_error"] = "API Key is required when adding a new SMM provider."
                    return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)
                session.add(
                    SmmProvider(
                        name=name,
                        api_url=api_url,
                        api_key=encrypt_provider_secret(api_key),
                        is_enabled=is_enabled,
                    )
                )
            await session.commit()

        await log_audit(
            "smm_provider_saved",
            user_id=user_id,
            resource_type="SmmProvider",
            resource_id=name,
            details=f"url={api_url}, enabled={is_enabled}",
            ip_address=request.client.host if request.client else None,
        )
        request.session["smm_success"] = f"Saved SMM provider '{name}'."
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

    @expose("/smm-center/check-balance", methods=["POST"])
    async def check_smm_balance_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            provider_id = int(str(form.get("provider_id", "")).strip())
        except ValueError:
            request.session["smm_error"] = "Invalid provider ID."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        ok, result = await check_and_save_provider_balance(provider_id)
        if ok:
            request.session["smm_success"] = f"Provider balance updated: {result}"
        else:
            request.session["smm_error"] = f"Balance check failed: {result}"
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

    @expose("/smm-center/save-mapping", methods=["POST"])
    async def save_smm_mapping_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            item_id = int(str(form.get("item_id", "")).strip())
            provider_id = int(str(form.get("provider_id", "")).strip())
            service_id = str(form.get("service_id", "")).strip()
            min_qty = int(str(form.get("min_quantity", "10")).strip())
            max_qty = int(str(form.get("max_quantity", "100000")).strip())
            rate_raw = str(form.get("rate_per_1000", "") or "").strip()
            rate_dec = Decimal(rate_raw) if rate_raw else None
            if not service_id or min_qty < 1 or max_qty < min_qty:
                raise ValueError
        except (ValueError, InvalidOperation):
            request.session["smm_error"] = "Invalid mapping fields. Check Product, Provider, Service ID, and Min/Max Qty."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        is_enabled = form.get("is_enabled") in ("1", "on", "true", "yes")

        async with Database().session() as session:
            existing = (
                await session.execute(select(SmmProductMapping).where(SmmProductMapping.item_id == item_id))
            ).scalar_one_or_none()
            if existing:
                existing.provider_id = provider_id
                existing.service_id = service_id
                existing.min_quantity = min_qty
                existing.max_quantity = max_qty
                existing.rate_per_1000 = rate_dec
                existing.is_enabled = is_enabled
            else:
                session.add(
                    SmmProductMapping(
                        item_id=item_id,
                        provider_id=provider_id,
                        service_id=service_id,
                        min_quantity=min_qty,
                        max_quantity=max_qty,
                        rate_per_1000=rate_dec,
                        is_enabled=is_enabled,
                    )
                )
            await ensure_smm_unlimited_stock(session, item_id)
            await session.commit()

        await log_audit(
            "smm_mapping_saved",
            user_id=user_id,
            resource_type="SmmProductMapping",
            resource_id=str(item_id),
            details=f"provider_id={provider_id}, service_id={service_id}, qty={min_qty}-{max_qty}, enabled={is_enabled}",
            ip_address=request.client.host if request.client else None,
        )
        request.session["smm_success"] = f"Saved SMM mapping for Product #{item_id} → Service #{service_id}."
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

    @expose("/smm-center/delete-mapping", methods=["POST"])
    async def delete_smm_mapping_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            mapping_id = int(str(form.get("mapping_id", "")).strip())
        except ValueError:
            request.session["smm_error"] = "Invalid mapping ID."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        async with Database().session() as session:
            mapping = await session.get(SmmProductMapping, mapping_id)
            if mapping:
                gid = mapping.item_id
                await session.delete(mapping)
                await session.flush()
                res = await remove_or_disable_supplier_goods(session, gid)
                await session.commit()
                request.session["smm_success"] = (
                    "SMM product removed from store & unlinked!"
                    if res == "deleted"
                    else "SMM product hidden from store (kept in archive for past orders) & unlinked!"
                )
            else:
                request.session["smm_error"] = "Mapping not found."
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

    @expose("/smm-center/toggle-provider", methods=["POST"])
    async def toggle_smm_provider_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)
        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("provider_id", "")).strip()
        if raw_id.isdigit():
            pid = int(raw_id)
            async with Database().session() as session:
                prov = await session.get(SmmProvider, pid)
                if prov:
                    prov.is_enabled = not bool(prov.is_enabled)
                    mapped_ids = list(
                        (
                            await session.execute(
                                select(SmmProductMapping.item_id).where(SmmProductMapping.provider_id == pid)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if mapped_ids:
                        g_rows = list((await session.execute(select(Goods).where(Goods.id.in_(mapped_ids)))).scalars().all())
                        for g in g_rows:
                            g.is_enabled = prov.is_enabled
                    await session.commit()
                    word = "enabled (services visible)" if prov.is_enabled else "paused (services hidden from bot)"
                    request.session["smm_success"] = f"SMM provider '{prov.name}' {word}."
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

    @expose("/smm-center/delete-provider", methods=["POST"])
    async def delete_smm_provider_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)
        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("provider_id", "")).strip()
        if raw_id.isdigit():
            pid = int(raw_id)
            async with Database().session() as session:
                prov = await session.get(SmmProvider, pid)
                if prov:
                    pname = prov.name
                    mappings = list(
                        (
                            await session.execute(
                                select(SmmProductMapping).where(SmmProductMapping.provider_id == pid)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    removed_cnt = 0
                    for m in mappings:
                        gid = m.item_id
                        await session.delete(m)
                        await session.flush()
                        await remove_or_disable_supplier_goods(session, gid)
                        removed_cnt += 1
                    await session.delete(prov)
                    await session.commit()
                    request.session["smm_success"] = f"SMM provider '{pname}' disconnected & {removed_cnt} service(s) removed from store!"
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

    @expose("/smm-center/sync-order", methods=["POST"])
    async def sync_smm_order_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            order_id = int(str(form.get("order_id", "")).strip())
        except ValueError:
            request.session["smm_error"] = "Invalid order ID."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        ok, msg, _ = await sync_smm_order_status(order_id)
        if ok:
            request.session["smm_success"] = msg
        else:
            request.session["smm_error"] = msg
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

    @expose("/smm-center/services", methods=["GET"])
    async def browse_smm_services_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        try:
            provider_id = int(str(request.query_params.get("provider_id", "")).strip())
        except ValueError:
            request.session["smm_error"] = "Invalid provider ID."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        q = str(request.query_params.get("q", "") or "").strip()
        cat_filter = str(request.query_params.get("cat", "") or "").strip()
        force_refresh = request.query_params.get("refresh") == "1"

        async with Database().session() as session:
            provider = await session.get(SmmProvider, provider_id)
            if not provider:
                request.session["smm_error"] = "SMM provider not found."
                return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)
            shop_categories = (
                await session.execute(select(Categories).order_by(Categories.name.asc()))
            ).scalars().all()
            mapped_service_ids = set(
                (
                    await session.execute(
                        select(SmmProductMapping.service_id).where(SmmProductMapping.provider_id == provider_id)
                    )
                ).scalars().all()
            )

        ok, all_services, fetch_err = await fetch_provider_services_cached(
            provider_id, force_refresh=force_refresh
        )
        provider_categories = sorted({s["category"] for s in all_services}) if ok else []

        filtered = all_services
        if cat_filter:
            filtered = [s for s in filtered if s["category"] == cat_filter]
        if q:
            ql = q.lower()
            filtered = [
                s
                for s in filtered
                if ql in s["service"].lower()
                or ql in s["name"].lower()
                or ql in s["category"].lower()
            ]

        total_matched = len(filtered)
        display_services = filtered[:200]
        csrf_token = _generate_csrf_token(request)

        return await self.templates.TemplateResponse(
            request,
            "admin/smm_import.html",
            {
                "csrf_token": csrf_token,
                "provider": provider,
                "shop_categories": shop_categories,
                "provider_categories": provider_categories,
                "services": display_services,
                "total_catalog": len(all_services),
                "total_matched": total_matched,
                "mapped_service_ids": mapped_service_ids,
                "q": q,
                "cat_filter": cat_filter,
                "fetch_error": fetch_err if not ok else None,
                "error": request.session.pop("smm_error", None),
                "success": request.session.pop("smm_success", None),
            },
        )

    @expose("/smm-center/import-services", methods=["POST"])
    async def import_smm_services_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            provider_id = int(str(form.get("provider_id", "")).strip())
            category_id = int(str(form.get("category_id", "")).strip())
            markup_percent = Decimal(str(form.get("markup_percent", "30")).strip())
        except (ValueError, InvalidOperation):
            request.session["smm_error"] = "Invalid provider, category, or markup percentage."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        service_ids = [str(v) for v in form.getlist("service_ids") if str(v).strip()]
        imported, skipped, errors = await import_smm_services(
            provider_id=provider_id,
            category_id=category_id,
            service_ids=service_ids,
            markup_percent=markup_percent,
            admin_user_id=user_id,
        )

        if errors and imported == 0:
            request.session["smm_error"] = " | ".join(errors[:3])
        else:
            msg = f"Imported {imported} SMM service(s) into your shop with +{markup_percent}% markup."
            if skipped:
                msg += f" ({skipped} already imported / skipped)."
            request.session["smm_success"] = msg

        return RedirectResponse(
            f"{request.url_for('admin:browse_smm_services_get')}?provider_id={provider_id}",
            status_code=303,
        )

    @expose("/smm-center/notify-restocked", methods=["POST"])
    async def notify_smm_restocked_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            provider_id = int(str(form.get("provider_id", "")).strip())
        except ValueError:
            request.session["smm_error"] = "Invalid provider ID."
            return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)

        sent, failed = await notify_failed_smm_customers(provider_id, admin_user_id=user_id)
        if sent == 0 and failed == 0:
            request.session["smm_success"] = "No waiting customers to notify for this provider."
        else:
            request.session["smm_success"] = (
                f"Notified {sent} waiting customer(s) that the SMM service is back online!"
                + (f" ({failed} unreachable)" if failed else "")
            )
        return RedirectResponse(request.url_for("admin:smm_center_get"), status_code=303)
