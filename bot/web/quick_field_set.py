import json
import secrets
import time
from typing import Any, Optional
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import RedirectResponse, JSONResponse, PlainTextResponse
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import Goods, Permission, ProductCustomerField, User
from bot.misc.customer_field_templates import get_field_templates


def _generate_qfs_csrf(request: Request) -> str:
    existing = request.session.get("qfs_csrf")
    issued_at = request.session.get("qfs_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["qfs_csrf"] = token
    request.session["qfs_csrf_at"] = time.time()
    return token


def _verify_qfs_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("qfs_csrf")
    issued_at = request.session.get("qfs_csrf_at", 0)
    return bool(
        expected
        and submitted
        and (time.time() - issued_at) <= 3600
        and secrets.compare_digest(expected, submitted)
    )


async def _get_catalog_admin(request: Request) -> tuple[Optional[int], bool]:
    user_id = request.session.get("authenticated_user_id")
    if not user_id:
        return None, False
    async with Database().session() as session:
        user = await session.get(User, int(user_id), options=[selectinload(User.role)])
        if not user or not user.role:
            return int(user_id), False
        perms = int(user.role.permissions or 0)
        return int(user_id), (perms & Permission.CATALOG_MANAGE) == Permission.CATALOG_MANAGE

class QuickFieldSetView(BaseView):
    name = "Quick Field Set"
    icon = "fa-solid fa-bolt"
    def is_accessible(self, request: Request) -> bool:
        return request.session.get("authenticated", False)

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/quick-field-set", methods=["GET"])
    async def quick_field_set_get(self, request: Request):
        user_id, allowed = await _get_catalog_admin(request)
        if not user_id or not allowed:
            return PlainTextResponse("Forbidden: CATALOG_MANAGE permission required", status_code=403)

        async with Database().session() as session:
            result = await session.execute(
                select(Goods).where(Goods.fulfillment_mode == "manual").order_by(Goods.name)
            )
            products = result.scalars().all()
            
        templates = get_field_templates()
        
        error = request.session.pop("quick_field_set_error", None)
        success_messages = request.session.pop("quick_field_set_success", None)
        
        return await self.templates.TemplateResponse(
            request, 
            "admin/quick_field_set.html", 
            {
                "csrf_token": _generate_qfs_csrf(request),
                "products": products, 
                "templates_json": json.dumps(templates),
                "error": error,
                "success_messages": success_messages
            }
        )

    @expose("/quick-field-set", methods=["POST"])
    async def quick_field_set_post(self, request: Request):
        user_id, allowed = await _get_catalog_admin(request)
        if not user_id or not allowed:
            return PlainTextResponse("Forbidden: CATALOG_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_qfs_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        product_id = form.get("product_id")
        template_name = form.get("template")
        scope = form.get("scope")
        duplicate_handling = form.get("duplicate_handling")
        
        try:
            start_sort = int(form.get("sort_order", 0))
            if start_sort < 0:
                request.session["quick_field_set_error"] = "Sort order must be >= 0."
                return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)
        except ValueError:
            request.session["quick_field_set_error"] = "Invalid sort order."
            return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)
            
        templates = get_field_templates()
        if template_name not in templates:
            request.session["quick_field_set_error"] = "Invalid template selected."
            return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)
            
        if scope not in ("per_unit", "per_order"):
            request.session["quick_field_set_error"] = "Invalid scope."
            return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)

        if duplicate_handling not in ("strict", "missing_only"):
            request.session["quick_field_set_error"] = "Invalid duplicate handling mode."
            return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)

        try:
            product_id_int = int(product_id)
        except (ValueError, TypeError):
            request.session["quick_field_set_error"] = "Invalid product ID."
            return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)

        async with Database().session() as session:
            goods = await session.get(Goods, product_id_int)
            if not goods or goods.fulfillment_mode != "manual":
                request.session["quick_field_set_error"] = "Selected product is not a valid manual fulfillment product."
                return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)
            
            existing_result = await session.execute(
                select(ProductCustomerField.field_key).where(ProductCustomerField.goods_id == product_id_int)
            )
            existing_keys = {row[0] for row in existing_result.all()}
            
            new_fields = []
            skipped_keys = []
            created_keys = []
            
            for index, field_def in enumerate(templates[template_name]):
                key = field_def["field_key"]
                if key in existing_keys:
                    if duplicate_handling == "strict":
                        request.session["quick_field_set_error"] = f"Conflict: Field key '{key}' already exists for this product. No fields were created."
                        return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)
                    else:
                        skipped_keys.append(key)
                        continue
                        
                new_field = ProductCustomerField(
                    goods_id=goods.id,
                    field_key=key,
                    field_type=field_def["field_type"],
                    label_i18n=field_def["label_i18n"],
                    placeholder_i18n=field_def.get("placeholder_i18n"),
                    help_text_i18n=field_def.get("help_text_i18n"),
                    required=field_def["required"],
                    is_sensitive=field_def["is_sensitive"],
                    scope=scope,
                    sort_order=start_sort + index,
                    is_active=field_def["is_active"],
                    max_length=field_def.get("max_length")
                )
                
                # Enforce secret fields are always sensitive
                if new_field.field_type == "secret":
                    new_field.is_sensitive = True
                    
                new_fields.append(new_field)
                created_keys.append(key)
                
            if not new_fields and not skipped_keys:
                request.session["quick_field_set_error"] = "Template empty or no action taken."
                return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)
                
            if not new_fields:
                request.session["quick_field_set_success"] = ["Skipped existing: " + ", ".join(skipped_keys)]
                return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)
            
            # Atomic commit
            session.add_all(new_fields)
            await session.commit()

        await log_audit(
            "quick_field_set_applied",
            user_id=user_id,
            resource_type="Goods",
            resource_id=str(product_id_int),
            details=f"template={template_name}, scope={scope}, created={created_keys}, skipped={skipped_keys}",
            ip_address=request.client.host if request.client else None,
        )
            
        success_msgs = []
        if created_keys:
            success_msgs.append("Created: " + ", ".join(created_keys))
        if skipped_keys:
            success_msgs.append("Skipped existing: " + ", ".join(skipped_keys))
            
        request.session["quick_field_set_success"] = success_msgs
        return RedirectResponse(request.url_for("admin:quick_field_set_get"), status_code=303)

    @expose("/quick-field-set/next-sort-order", methods=["GET"])
    async def quick_field_set_next_sort_order(self, request: Request):
        user_id, allowed = await _get_catalog_admin(request)
        if not user_id or not allowed:
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        try:
            product_id = int(request.query_params.get("product_id"))
        except (ValueError, TypeError):
            return JSONResponse({"error": "Invalid product ID"}, status_code=400)
            
        async with Database().session() as session:
            goods = await session.get(Goods, product_id)
            if not goods or goods.fulfillment_mode != "manual":
                return JSONResponse({"error": "Invalid product"}, status_code=400)
                
            result = await session.execute(
                select(func.max(ProductCustomerField.sort_order)).where(ProductCustomerField.goods_id == product_id)
            )
            max_order = result.scalar()
            
        next_order = (max_order + 1) if max_order is not None else 0
        return JSONResponse({"next_sort_order": next_order})
