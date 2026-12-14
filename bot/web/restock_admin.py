"""Protected SQLAdmin view for Phase 6C.1 Restock Controls, Bulk Stock Import, and All-Users Restock Announcements."""

from __future__ import annotations

from decimal import Decimal
import secrets
import time
from typing import Optional

from sqlalchemy import case, func, select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    Goods,
    ItemValues,
    Permission,
    ProductRestockSubscription,
    StoreSettings,
    User,
)
from bot.i18n.registry import LOCALE_METADATA, get_enabled_locales
from bot.misc.env import EnvKeys
from bot.misc.services.broadcast_service import (
    create_restock_announcement_draft,
    estimate_audience,
)
from bot.misc.services.inventory_service import (
    InventoryError,
    InventoryService,
    ProductNotFoundError as InventoryProductNotFoundError,
    StockModeConflictError,
    UnlimitedBatchError,
)
from bot.misc.services.restock_settings_service import (
    ProductNotFoundError as SettingsProductNotFoundError,
    RestockSettingsService,
    StoreSettingsNotFoundError,
    VALID_GLOBAL_MODES,
    resolve_effective_mode,
)


def _generate_csrf_token(request: Request) -> str:
    existing = request.session.get("restock_controls_csrf")
    issued_at = request.session.get("restock_controls_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["restock_controls_csrf"] = token
    request.session["restock_controls_csrf_at"] = time.time()
    return token


def _verify_csrf_token(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("restock_controls_csrf")
    issued_at = request.session.get("restock_controls_csrf_at", 0)
    return bool(
        expected
        and submitted
        and time.time() - issued_at <= 3600
        and secrets.compare_digest(expected, submitted)
    )


async def _get_admin_permissions(request: Request) -> tuple[Optional[int], int]:
    """Return (telegram_user_id, permission_bitmask) for the authenticated dashboard user."""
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


class RestockControlView(BaseView):
    """Web admin console for Phase 6C.1 restock settings, bulk stock import, and all-users announcements."""

    name = "Restock & Bulk Stock"
    icon = "fa-solid fa-boxes-stacked"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/restock-controls", methods=["GET"])
    async def restock_controls_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        can_catalog = _has_perm(perms, Permission.CATALOG_MANAGE)
        can_settings = _has_perm(perms, Permission.SETTINGS_MANAGE)
        can_broadcast = _has_perm(perms, Permission.BROADCAST)

        if not user_id or not (can_catalog or can_settings or can_broadcast):
            return PlainTextResponse(
                "Forbidden: Insufficient permissions for Restock & Bulk Stock Controls",
                status_code=403,
            )

        global_mode = "manual"
        store_settings_missing = False
        products_view = []

        async with Database().session() as session:
            settings = await session.get(StoreSettings, 1)
            if settings is None:
                store_settings_missing = True
            else:
                global_mode = settings.restock_notification_mode

            goods_rows = (
                await session.execute(select(Goods).order_by(Goods.name.asc()))
            ).scalars().all()

            stock_rows = (
                await session.execute(
                    select(
                        ItemValues.item_id,
                        func.count(ItemValues.id),
                        func.max(case((ItemValues.is_infinity.is_(True), 1), else_=0)),
                    ).group_by(ItemValues.item_id)
                )
            ).all()
            stock_map = {
                row[0]: {"count": int(row[1]), "is_infinity": bool(row[2])}
                for row in stock_rows
            }

            sub_rows = (
                await session.execute(
                    select(
                        ProductRestockSubscription.item_id,
                        func.count(ProductRestockSubscription.id),
                    )
                    .where(ProductRestockSubscription.status == "active")
                    .group_by(ProductRestockSubscription.item_id)
                )
            ).all()
            sub_map = {row[0]: int(row[1]) for row in sub_rows}

            pending_rows = (
                await session.execute(
                    select(
                        ProductRestockSubscription.item_id,
                        func.count(ProductRestockSubscription.id),
                    )
                    .where(
                        ProductRestockSubscription.status == "active",
                        ProductRestockSubscription.notification_pending.is_(True),
                    )
                    .group_by(ProductRestockSubscription.item_id)
                )
            ).all()
            pending_map = {row[0]: int(row[1]) for row in pending_rows}

            for g in goods_rows:
                st = stock_map.get(g.id, {"count": 0, "is_infinity": False})
                stock_label = "Unlimited" if st["is_infinity"] else str(st["count"])
                has_stock = st["is_infinity"] or st["count"] > 0
                eff_mode = resolve_effective_mode(global_mode, g.restock_notification_mode)
                products_view.append(
                    {
                        "id": g.id,
                        "name": g.name,
                        "price": str(Decimal(str(g.price)).quantize(Decimal("0.01"))),
                        "is_enabled": bool(g.is_enabled),
                        "stock_count": -1 if st["is_infinity"] else st["count"],
                        "stock_label": stock_label,
                        "has_stock": has_stock,
                        "is_infinity": st["is_infinity"],
                        "product_mode": g.restock_notification_mode or "inherit",
                        "effective_mode": eff_mode,
                        "active_subs": sub_map.get(g.id, 0),
                        "pending_subs": pending_map.get(g.id, 0),
                    }
                )

        eligible_all_users = await estimate_audience(None)
        locales = [(loc, LOCALE_METADATA[loc]["name"]) for loc in get_enabled_locales()]
        csrf_token = _generate_csrf_token(request)

        return await self.templates.TemplateResponse(
            request,
            "admin/restock_controls.html",
            {
                "csrf_token": csrf_token,
                "global_mode": global_mode,
                "store_settings_missing": store_settings_missing,
                "products": products_view,
                "eligible_all_users": eligible_all_users,
                "locales": locales,
                "currency": EnvKeys.PAY_CURRENCY,
                "can_catalog": can_catalog,
                "can_settings": can_settings,
                "can_broadcast": can_broadcast,
                "error": request.session.pop("restock_error", None),
                "success": request.session.pop("restock_success", None),
                "bulk_result": request.session.pop("restock_bulk_result", None),
            },
        )


class RestockActionView(BaseView):
    """Hidden SQLAdmin BaseView for Phase 6C.1 POST actions so the sidebar link always targets GET /restock-controls."""

    name = "Restock Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/restock-controls/global-mode", methods=["POST"])
    async def update_global_mode_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        new_mode = str(form.get("global_mode", "")).strip()
        if new_mode not in VALID_GLOBAL_MODES:
            request.session["restock_error"] = f"Invalid global mode: {new_mode!r}"
            return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

        try:
            final_mode = await RestockSettingsService().update_global_mode(new_mode)
            await log_audit(
                "restock_global_mode_updated",
                user_id=user_id,
                resource_type="StoreSettings",
                resource_id="1",
                details=f"mode={final_mode}",
                ip_address=request.client.host if request.client else None,
            )
            request.session["restock_success"] = f"Global restock notification mode updated to '{final_mode}'."
        except StoreSettingsNotFoundError as exc:
            request.session["restock_error"] = str(exc)
        except Exception as exc:
            request.session["restock_error"] = f"Failed to update global mode: {exc}"

        return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

    @expose("/restock-controls/product-mode", methods=["POST"])
    async def update_product_mode_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.CATALOG_MANAGE):
            return PlainTextResponse("Forbidden: CATALOG_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            product_id = int(form.get("product_id", ""))
        except (TypeError, ValueError):
            request.session["restock_error"] = "Invalid product selection."
            return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

        new_mode = str(form.get("product_mode", "inherit")).strip()
        try:
            persisted = await RestockSettingsService().update_product_mode(product_id, new_mode)
            await log_audit(
                "restock_product_mode_updated",
                user_id=user_id,
                resource_type="Goods",
                resource_id=str(product_id),
                details=f"mode={persisted or 'inherit'}",
                ip_address=request.client.host if request.client else None,
            )
            request.session["restock_success"] = (
                f"Product #{product_id} restock mode updated to '{persisted or 'inherit'}'."
            )
        except (SettingsProductNotFoundError, ValueError) as exc:
            request.session["restock_error"] = str(exc)
        except Exception as exc:
            request.session["restock_error"] = f"Failed to update product mode: {exc}"

        return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

    @expose("/restock-controls/bulk-stock", methods=["POST"])
    async def bulk_stock_import_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.CATALOG_MANAGE):
            return PlainTextResponse("Forbidden: CATALOG_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            product_id = int(form.get("product_id", ""))
        except (TypeError, ValueError):
            request.session["restock_error"] = "Invalid product selected for bulk import."
            return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

        is_infinity = str(form.get("stock_mode", "finite")).strip().lower() == "unlimited"
        raw_text = str(form.get("stock_values", "") or "")
        lines = raw_text.splitlines()

        stock_file = form.get("stock_file")
        if stock_file and getattr(stock_file, "filename", None):
            content = await stock_file.read()
            await stock_file.close()
            if len(content) > 2 * 1024 * 1024:
                request.session["restock_error"] = "Uploaded stock file exceeds 2MB limit."
                return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)
            try:
                file_text = content.decode("utf-8")
            except UnicodeDecodeError:
                request.session["restock_error"] = "Uploaded stock file must be valid UTF-8 text."
                return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)
            lines.extend(file_text.splitlines())

        if not any(line.strip() for line in lines):
            request.session["restock_error"] = "Please enter at least one stock value or upload a non-empty text file."
            return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

        try:
            result = await InventoryService().import_stock_bulk(
                product_id=product_id,
                values=lines,
                is_infinity=is_infinity,
            )
            await log_audit(
                "bulk_stock_imported",
                user_id=user_id,
                resource_type="Goods",
                resource_id=str(product_id),
                details=(
                    f"inserted={result.inserted}, batch_dup={result.skipped_batch_dup}, "
                    f"live_dup={result.skipped_live_dup}, sold_dup={result.skipped_sold_dup}, "
                    f"invalid={result.skipped_invalid}, pre={result.pre_stock_count}, "
                    f"post={result.post_stock_count}, authorized={result.authorized_count}, "
                    f"is_infinity={is_infinity}"
                ),
                ip_address=request.client.host if request.client else None,
            )
            request.session["restock_bulk_result"] = {
                "product_id": result.product_id,
                "inserted": result.inserted,
                "skipped_batch_dup": result.skipped_batch_dup,
                "skipped_live_dup": result.skipped_live_dup,
                "skipped_sold_dup": result.skipped_sold_dup,
                "skipped_invalid": result.skipped_invalid,
                "pre_stock_count": result.pre_stock_count,
                "post_stock_count": result.post_stock_count,
                "authorized_count": result.authorized_count,
                "dispatcher_woken": result.dispatcher_woken,
            }
            request.session["restock_success"] = (
                f"Bulk stock import completed for product #{product_id}: {result.inserted} item(s) added."
            )
        except (
            InventoryProductNotFoundError,
            StockModeConflictError,
            UnlimitedBatchError,
            InventoryError,
        ) as exc:
            request.session["restock_error"] = str(exc)

        return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

    @expose("/restock-controls/authorize-subscribers", methods=["POST"])
    async def authorize_subscribers_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.CATALOG_MANAGE):
            return PlainTextResponse("Forbidden: CATALOG_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            product_id = int(form.get("product_id", ""))
        except (TypeError, ValueError):
            request.session["restock_error"] = "Invalid product selected."
            return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

        success, reason, count = await RestockSettingsService().manual_authorize_product_restock(product_id)
        if success:
            await log_audit(
                "restock_subscribers_authorized",
                user_id=user_id,
                resource_type="Goods",
                resource_id=str(product_id),
                details=f"authorized_count={count}",
                ip_address=request.client.host if request.client else None,
            )
            request.session["restock_success"] = (
                f"Authorized restock notifications for {count} waiting subscriber(s) on product #{product_id}."
            )
        else:
            reason_labels = {
                "store_settings_not_found": "StoreSettings row (id=1) was not found.",
                "product_not_found": "Selected product was not found.",
                "product_disabled": "Product is disabled. Enable it before sending notifications.",
                "mode_off": "Effective restock mode for this product is 'off'. Switch to 'manual' or 'automatic' first.",
                "out_of_stock": "Product has no stock. Add stock before authorizing notifications.",
            }
            request.session["restock_error"] = reason_labels.get(reason, f"Authorization failed: {reason}")

        return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

    @expose("/restock-controls/announce-all", methods=["POST"])
    async def announce_all_users_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.BROADCAST):
            return PlainTextResponse("Forbidden: BROADCAST permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            product_id = int(form.get("product_id", ""))
        except (TypeError, ValueError):
            request.session["restock_error"] = "Invalid product selected for announcement."
            return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

        target_locale = str(form.get("target_locale", "")).strip() or None
        custom_note = str(form.get("custom_note", "") or "")

        ok, err_msg, campaign = await create_restock_announcement_draft(
            admin_id=user_id,
            product_id=product_id,
            custom_note=custom_note,
            target_locale=target_locale,
        )
        if not ok or campaign is None:
            request.session["restock_error"] = err_msg
            return RedirectResponse(request.url_for("admin:restock_controls_get"), status_code=303)

        return RedirectResponse(
            f"{request.url_for('admin:preview_campaign')}?id={campaign.id}",
            status_code=303,
        )
