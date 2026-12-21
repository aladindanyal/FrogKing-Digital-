"""Web Admin: 🌐 Digital Suppliers Hub (Multi-Supplier API Dropshipping, 1-Click Product Import & Profit Ledger)."""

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
    Categories,
    DigitalSupplier,
    DigitalSupplierOrder,
    DigitalSupplierProduct,
    Goods,
    Permission,
    User,
)
from bot.misc.services.digital_supplier_service import (
    compute_retail_price,
    encrypt_supplier_api_key,
    fetch_supplier_catalog_cached,
    import_supplier_products,
    normalize_base_url,
    notify_supplier_waiting_customers,
    remove_or_disable_supplier_goods,
    sync_supplier_and_products,
)


def _generate_csrf(request: Request) -> str:
    existing = request.session.get("suppliers_csrf")
    issued_at = request.session.get("suppliers_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["suppliers_csrf"] = token
    request.session["suppliers_csrf_at"] = time.time()
    return token


def _verify_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("suppliers_csrf")
    issued_at = request.session.get("suppliers_csrf_at", 0)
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


def _parse_dec(raw: Optional[str], default: Decimal) -> Decimal:
    try:
        return Decimal(str(raw or "").strip())
    except (InvalidOperation, ValueError):
        return default


class SuppliersCenterView(BaseView):
    """Visible sidebar entry for Digital Suppliers Hub (GET only)."""

    name = "Digital Suppliers"
    icon = "fa-solid fa-boxes-packing"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/suppliers-center", methods=["GET"])
    async def suppliers_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        async with Database().session() as s:
            suppliers = list((await s.execute(select(DigitalSupplier).order_by(DigitalSupplier.id.asc()))).scalars().all())
            mappings = list((await s.execute(select(DigitalSupplierProduct).order_by(DigitalSupplierProduct.id.desc()))).scalars().all())
            goods = list((await s.execute(select(Goods).order_by(Goods.name.asc()))).scalars().all())
            orders = list((await s.execute(select(DigitalSupplierOrder).order_by(DigitalSupplierOrder.id.desc()).limit(40))).scalars().all())

            profit_sum = (
                await s.execute(
                    select(func.coalesce(func.sum(DigitalSupplierOrder.net_profit), 0)).where(
                        DigitalSupplierOrder.status == "completed"
                    )
                )
            ).scalar() or Decimal("0.00")
            completed_cnt = int(
                (
                    await s.execute(
                        select(func.count(DigitalSupplierOrder.id)).where(
                            DigitalSupplierOrder.status == "completed"
                        )
                    )
                ).scalar()
                or 0
            )
            waiting_rows = (
                await s.execute(
                    select(DigitalSupplierOrder.supplier_id, DigitalSupplierOrder.user_id).where(
                        DigitalSupplierOrder.status == "refunded",
                        DigitalSupplierOrder.notified_waiting.is_(False),
                    )
                )
            ).all()

        waiting_by_supplier: dict[int, int] = {}
        seen_pairs: set[tuple[int, int]] = set()
        for sid, uid in waiting_rows:
            if sid is not None and (sid, uid) not in seen_pairs:
                seen_pairs.add((sid, uid))
                waiting_by_supplier[sid] = waiting_by_supplier.get(sid, 0) + 1

        goods_map = {g.id: g for g in goods}
        sup_map = {p.id: p for p in suppliers}

        mapped_rows = []
        for m in mappings:
            g = goods_map.get(m.goods_id)
            sp = sup_map.get(m.supplier_id)
            wholesale = Decimal(str(m.remote_unit_price or 0)).quantize(Decimal("0.01"))
            retail = Decimal(str(g.price or 0)).quantize(Decimal("0.01")) if g else Decimal("0.00")
            unit_profit = (retail - wholesale).quantize(Decimal("0.01"))
            mapped_rows.append(
                {
                    "mapping": m,
                    "goods": g,
                    "supplier": sp,
                    "wholesale": wholesale,
                    "retail": retail,
                    "unit_profit": unit_profit,
                }
            )

        return await self.templates.TemplateResponse(
            request,
            "admin/suppliers_center.html",
            {
                "csrf_token": _generate_csrf(request),
                "suppliers": suppliers,
                "mapped_rows": mapped_rows,
                "orders": orders,
                "goods_map": goods_map,
                "sup_map": sup_map,
                "waiting_by_supplier": waiting_by_supplier,
                "kpis": {
                    "suppliers": len(suppliers),
                    "mapped": len(mappings),
                    "completed_orders": completed_cnt,
                    "net_profit": Decimal(str(profit_sum)).quantize(Decimal("0.01")),
                },
                "error": request.session.pop("sup_error", None),
                "success": request.session.pop("sup_success", None),
            },
        )


class SuppliersActionView(BaseView):
    """Hidden BaseView for Digital Suppliers POST & Import endpoints."""

    name = "Digital Supplier Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/suppliers-center/save-supplier", methods=["POST"])
    async def save_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        raw_id = str(form.get("supplier_id") or "").strip()
        name = str(form.get("name") or "").strip()[:120]
        adapter_type = str(form.get("adapter_type") or "warzone_v1").strip()
        if adapter_type not in ("warzone_v1", "generic_rest_v1", "telegram_buyer_v2"):
            adapter_type = "warzone_v1"
        base_url = normalize_base_url(str(form.get("base_url") or ""))
        plain_key = str(form.get("api_key") or "").strip()
        default_hdr = "x-buyer-key" if adapter_type == "telegram_buyer_v2" else "X-API-Key"
        auth_header = str(form.get("auth_header") or default_hdr).strip()[:64] or default_hdr
        markup_pct = max(Decimal("0"), _parse_dec(form.get("default_markup_percent"), Decimal("25.00")))
        fixed_markup = max(Decimal("0"), _parse_dec(form.get("default_fixed_markup"), Decimal("0.00")))
        auto_sync = str(form.get("auto_sync_enabled") or "") in ("1", "true", "on")

        if not name:
            request.session["sup_error"] = "Supplier name is required."
            return RedirectResponse("/admin/suppliers-center", status_code=303)

        from bot.misc.validators import validate_outbound_auth_header, validate_safe_outbound_url

        try:
            validate_safe_outbound_url(base_url, require_dns_resolution=False)
            auth_header = validate_outbound_auth_header(auth_header)
        except ValueError as exc:
            request.session["sup_error"] = f"Invalid supplier configuration: {exc}"
            return RedirectResponse("/admin/suppliers-center", status_code=303)

        async with Database().session() as s:
            if raw_id.isdigit():
                sup = await s.get(DigitalSupplier, int(raw_id))
                if not sup:
                    request.session["sup_error"] = "Supplier not found."
                    return RedirectResponse("/admin/suppliers-center", status_code=303)
                sup.name = name
                sup.adapter_type = adapter_type
                sup.base_url = base_url
                sup.auth_header = auth_header
                sup.default_markup_percent = markup_pct
                sup.default_fixed_markup = fixed_markup
                sup.auto_sync_enabled = auto_sync
                if plain_key:
                    sup.api_key_encrypted = encrypt_supplier_api_key(plain_key)
                await s.commit()
                saved_id = sup.id
            else:
                if not plain_key:
                    request.session["sup_error"] = "API Key is required when connecting a new supplier."
                    return RedirectResponse("/admin/suppliers-center", status_code=303)
                sup = DigitalSupplier(
                    name=name,
                    adapter_type=adapter_type,
                    base_url=base_url,
                    api_key_encrypted=encrypt_supplier_api_key(plain_key),
                    auth_header=auth_header,
                    is_enabled=True,
                    default_markup_percent=markup_pct,
                    default_fixed_markup=fixed_markup,
                    auto_sync_enabled=auto_sync,
                )
                s.add(sup)
                await s.commit()
                saved_id = sup.id

        ok, msg, _ = await sync_supplier_and_products(saved_id)
        await log_audit("digital_supplier_saved", user_id=user_id, resource_id=saved_id, details=f"name={name}, sync_ok={ok}")
        if ok:
            request.session["sup_success"] = f"Supplier '{name}' saved & connected! {msg}"
        else:
            request.session["sup_error"] = f"Supplier '{name}' saved, but connection check failed: {msg}"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/sync", methods=["POST"])
    async def sync_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if not raw_id.isdigit():
            return RedirectResponse("/admin/suppliers-center", status_code=303)
        ok, msg, _ = await sync_supplier_and_products(int(raw_id))
        if ok:
            request.session["sup_success"] = msg
        else:
            request.session["sup_error"] = f"Sync failed: {msg}"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/update-markup", methods=["POST"])
    async def update_supplier_markup_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        new_pct = max(Decimal("0"), _parse_dec(form.get("default_markup_percent"), Decimal("25.00")))
        apply_all = str(form.get("apply_to_all") or "") in ("1", "true", "on")

        if raw_id.isdigit():
            sid = int(raw_id)
            updated_prods = 0
            async with Database().session() as s:
                sup = await s.get(DigitalSupplier, sid)
                if sup:
                    sup.default_markup_percent = new_pct
                    if apply_all:
                        mappings = list(
                            (
                                await s.execute(
                                    select(DigitalSupplierProduct).where(DigitalSupplierProduct.supplier_id == sid)
                                )
                            )
                            .scalars()
                            .all()
                        )
                        from bot.misc.pricing import compute_retail_tiers
                        from bot.database.methods.read import invalidate_item_cache
                        recalc_names: list[str] = []
                        for m in mappings:
                            m.markup_mode = "percent"
                            m.markup_value = new_pct
                            m.auto_price_sync = True
                            if m.remote_unit_price is not None and m.remote_unit_price > 0:
                                g = await s.get(Goods, m.goods_id)
                                if g:
                                    g.price = compute_retail_price(
                                        Decimal(str(m.remote_unit_price)),
                                        "percent",
                                        new_pct,
                                    )
                                    if m.remote_price_tiers:
                                        g.price_tiers = compute_retail_tiers(
                                            m.remote_price_tiers,
                                            "percent",
                                            new_pct,
                                            base_wholesale_price=Decimal(str(m.remote_unit_price)),
                                        )
                                    recalc_names.append(g.name)
                            updated_prods += 1
                    await s.commit()
                    if apply_all:
                        for g_name in recalc_names:
                            try:
                                await invalidate_item_cache(g_name)
                            except Exception:
                                pass
                    extra = f" & recalculated {updated_prods} product(s)!" if apply_all else "!"
                    request.session["sup_success"] = f"Default profit margin for '{sup.name}' updated to +{new_pct}%{extra}"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/toggle-supplier", methods=["POST"])
    async def toggle_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if raw_id.isdigit():
            sid = int(raw_id)
            async with Database().session() as s:
                sup = await s.get(DigitalSupplier, sid)
                if sup:
                    sup.is_enabled = not bool(sup.is_enabled)
                    # Automatically hide/show all products mapped to this supplier!
                    mapped_gids = list(
                        (
                            await s.execute(
                                select(DigitalSupplierProduct.goods_id).where(DigitalSupplierProduct.supplier_id == sid)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if mapped_gids:
                        g_rows = list((await s.execute(select(Goods).where(Goods.id.in_(mapped_gids)))).scalars().all())
                        for g in g_rows:
                            g.is_enabled = sup.is_enabled
                    await s.commit()
                    action_word = "enabled (products visible)" if sup.is_enabled else "paused (products hidden from bot)"
                    request.session["sup_success"] = f"Supplier '{sup.name}' {action_word}."
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/delete-supplier", methods=["POST"])
    async def delete_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if raw_id.isdigit():
            sid = int(raw_id)
            async with Database().session() as s:
                sup = await s.get(DigitalSupplier, sid)
                if sup:
                    name = sup.name
                    mappings = list(
                        (
                            await s.execute(
                                select(DigitalSupplierProduct).where(DigitalSupplierProduct.supplier_id == sid)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    removed_cnt = 0
                    for m in mappings:
                        gid = m.goods_id
                        await s.delete(m)
                        await s.flush()
                        await remove_or_disable_supplier_goods(s, gid)
                        removed_cnt += 1
                    await s.delete(sup)
                    await s.commit()
                    request.session["sup_success"] = f"Supplier '{name}' disconnected & {removed_cnt} imported product(s) removed from store!"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/update-mapping", methods=["POST"])
    async def update_mapping_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_mid = str(form.get("mapping_id") or "")
        mode = str(form.get("markup_mode") or "percent").strip()
        if mode not in ("percent", "fixed", "manual"):
            mode = "percent"
        mval = max(Decimal("0"), _parse_dec(form.get("markup_value"), Decimal("25.00")))
        auto_price = str(form.get("auto_price_sync") or "") in ("1", "true", "on")

        if raw_mid.isdigit():
            async with Database().session() as s:
                m = await s.get(DigitalSupplierProduct, int(raw_mid))
                if m:
                    m.markup_mode = mode
                    m.markup_value = mval
                    m.auto_price_sync = auto_price
                    updated_g_name = None
                    if auto_price and m.remote_unit_price is not None and m.remote_unit_price > 0:
                        from bot.misc.pricing import compute_retail_tiers
                        g = await s.get(Goods, m.goods_id)
                        if g:
                            g.price = compute_retail_price(
                                Decimal(str(m.remote_unit_price)),
                                mode,
                                mval,
                                current_price=Decimal(str(g.price or 0)),
                            )
                            if mode != "manual" and m.remote_price_tiers:
                                g.price_tiers = compute_retail_tiers(
                                    m.remote_price_tiers,
                                    mode,
                                    mval,
                                    base_wholesale_price=Decimal(str(m.remote_unit_price)),
                                )
                            updated_g_name = g.name
                    await s.commit()
                    if updated_g_name:
                        from bot.database.methods.read import invalidate_item_cache
                        try:
                            await invalidate_item_cache(updated_g_name)
                        except Exception:
                            pass
                    request.session["sup_success"] = "Product markup & retail price updated!"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/delete-mapping", methods=["POST"])
    async def delete_mapping_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_mid = str(form.get("mapping_id") or "")
        if raw_mid.isdigit():
            async with Database().session() as s:
                m = await s.get(DigitalSupplierProduct, int(raw_mid))
                if m:
                    gid = m.goods_id
                    await s.delete(m)
                    await s.flush()
                    res = await remove_or_disable_supplier_goods(s, gid)
                    await s.commit()
                    msg = (
                        "Product removed from store & unlinked from supplier!"
                        if res == "deleted"
                        else "Product hidden from store (kept in archive for past order history) & unlinked!"
                    )
                    request.session["sup_success"] = msg
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/notify-waiting", methods=["POST"])
    async def notify_waiting_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if raw_id.isdigit():
            sent, failed = await notify_supplier_waiting_customers(int(raw_id))
            request.session["sup_success"] = f"Notified {sent} waiting customer(s)!" + (f" ({failed} failed)" if failed else "")
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/import/{supplier_id:int}", methods=["GET"])
    async def import_browser_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        supplier_id = int(request.path_params["supplier_id"])
        force = request.query_params.get("refresh") == "1"

        async with Database().session() as s:
            supplier = await s.get(DigitalSupplier, supplier_id)
            if not supplier:
                request.session["sup_error"] = "Supplier not found."
                return RedirectResponse("/admin/suppliers-center", status_code=303)
            categories = list((await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.name.asc()))).scalars().all())
            existing_sids = set(
                (
                    await s.execute(
                        select(DigitalSupplierProduct.remote_service_id).where(
                            DigitalSupplierProduct.supplier_id == supplier_id
                        )
                    )
                )
                .scalars()
                .all()
            )

        ok, err, catalog = await fetch_supplier_catalog_cached(supplier_id, force_refresh=force)
        if not ok:
            request.session["sup_error"] = f"Could not load catalog from '{supplier.name}': {err}"
            return RedirectResponse("/admin/suppliers-center", status_code=303)

        return await self.templates.TemplateResponse(
            request,
            "admin/supplier_import.html",
            {
                "csrf_token": _generate_csrf(request),
                "supplier": supplier,
                "categories": categories,
                "catalog": catalog,
                "existing_sids": existing_sids,
            },
        )

    @expose("/suppliers-center/import/{supplier_id:int}", methods=["POST"])
    async def import_browser_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        supplier_id = int(request.path_params["supplier_id"])
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        raw_cat = str(form.get("category_id") or "").strip()
        category_id = int(raw_cat) if raw_cat.isdigit() else None

        service_ids = [str(v) for v in form.getlist("service_ids") if str(v).strip()]
        if not service_ids:
            request.session["sup_error"] = "Select at least one product to import."
            return RedirectResponse(f"/admin/suppliers-center/import/{supplier_id}", status_code=303)

        markup_mode = str(form.get("markup_mode") or "percent").strip()
        markup_value = max(Decimal("0"), _parse_dec(form.get("markup_value"), Decimal("25.00")))
        auto_price = str(form.get("auto_price_sync") or "") in ("1", "true", "on")

        imported, skipped, err = await import_supplier_products(
            supplier_id=supplier_id,
            category_id=category_id,
            service_ids=service_ids,
            markup_mode=markup_mode,
            markup_value=markup_value,
            auto_price_sync=auto_price,
        )
        if err:
            request.session["sup_error"] = f"Import error: {err}"
        else:
            await log_audit("digital_supplier_import", user_id=user_id, resource_id=supplier_id, details=f"imported={imported}, skipped={skipped}")
            request.session["sup_success"] = f"Imported {imported} product(s) with live stock & auto-pricing!" + (f" ({skipped} already imported)" if skipped else "")
        return RedirectResponse("/admin/suppliers-center", status_code=303)
