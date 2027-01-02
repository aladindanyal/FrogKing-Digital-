"""Admin Management Console & APIs for AvoKing Jordan Web Store (/admin/avoking).

Gives the store owner full control from the existing Dashboard without cluttering Telegram views:
- Store Intelligence & Analytics (JOD revenue, est. profit, visitors, campaigns, abandoned checkouts, WhatsApp segments)
- 500+-product-ready Catalog & Independent JOD Pricing Manager (Cost vs Telegram Price base, global markup, per-product protected overrides, bulk actions)
- Web Orders Console (newest-first, 1-click Complete / Paid / Cancel / WhatsApp customer)
- Settings, Payment Methods, On-Site Abandoned Recovery & Ad Pixels
- Live Admin Preview (/admin/avoking/preview)
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import aiohttp
from sqlalchemy import func, select
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    Categories,
    DigitalSupplier,
    DigitalSupplierProduct,
    DiscountCampaign,
    Goods,
    PromoCodes,
    WebCategoryConfig,
    WebChatMessage,
    WebChatSession,
    WebNotification,
    WebOrder,
    WebProductConfig,
    WebReview,
    WebTrafficCampaign,
    WebVisitor,
)
from bot.misc.services.avoking_ai import test_avoking_ai_connection
from bot.misc.services.avoking_cliq import (
    ensure_cliq_webhook_secret,
    match_incoming_payment_to_order,
    process_incoming_payment_webhook,
)
from bot.misc.services.avoking_growth import (
    award_loyalty_and_renewal_on_order_complete,
    build_admin_growth_overview,
    create_web_notification,
    refund_order_cashback_on_cancel,
    resolve_all_segment_visitor_ids,
    send_visitor_web_push,
)
from bot.misc.services.avoking_chat import (
    append_chat_message,
    build_admin_inbox_list,
    build_admin_thread_detail,
    delete_chat_media_files,
    get_or_create_chat_session,
    notify_visitor_admin_reply_push,
    refresh_session_ai_summary,
    save_uploaded_chat_media,
    serialize_chat_message,
    set_admin_typing,
)
from bot.misc.services.avoking_localizer import (
    extract_warranty_label,
    smart_split_product_name,
    translate_to_natural_arabic,
)
from bot.misc.services.avoking_push import broadcast_web_push, ensure_vapid_keys, send_web_push
from bot.misc.services.avoking_service import (
    DEFAULT_PAYMENT_METHODS,
    build_public_storefront_catalog,
    build_whatsapp_delivery_url,
    compute_product_jod_pricing,
    compute_web_intelligence,
    ensure_visitor_member_code,
    expire_stale_pending_web_orders,
    format_jordan_local_phone,
    fulfill_web_order_from_stock_or_supplier,
    get_or_create_web_settings,
    infer_brand_icon_key,
    is_valid_jordan_mobile,
    link_and_merge_visitor_by_phone,
    load_active_email_field_gids,
    load_stock_map,
    mark_web_order_invite_delivered,
    normalize_jordan_phone,
    resolve_product_email_requirement,
    resolve_stock_info,
    serialize_settings,
    strip_html_tags,
)
from bot.misc.services.payment_verifiers import decrypt_provider_secret, encrypt_provider_secret
from bot.misc.services.sale_service import get_active_sales_context, invalidate_sales_cache
from bot.web.avoking_store import invalidate_avoking_domain_cache, render_avoking_storefront
from bot.web.intelligence_admin import parse_date_window

logger = logging.getLogger(__name__)


def _check_admin_auth(request: Request) -> bool:
    try:
        return bool(request.session.get("authenticated"))
    except Exception:
        return False


def _check_csrf(request: Request) -> bool:
    try:
        expected = str(request.session.get("admin_api_csrf") or "")
        got = str(request.headers.get("x-csrf-token") or request.headers.get("x-admin-csrf") or "")
        if not expected:
            return True
        return bool(got) and got == expected
    except Exception:
        return False


def _dec(val: Any, default: str = "0.00") -> Decimal:
    try:
        if val is None or str(val).strip() == "":
            return Decimal(default)
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return Decimal(default)


class AvoKingStoreView(BaseView):
    name = "AvoKing Store"
    icon = "fa-solid fa-store"

    @expose("/avoking", methods=["GET"])
    async def avoking_console(self, request: Request):
        if not _check_admin_auth(request):
            return RedirectResponse(request.url_for("admin:login"), status_code=302)
        async with Database().session() as session:
            settings = await get_or_create_web_settings(session)
            s_dict = serialize_settings(settings)
            await session.commit()
        return await self.templates.TemplateResponse(
            request,
            "avoking_admin.html",
            {
                "title": "AvoKing Web Store",
                "subtitle": "Jordan Liquid Glass Web App · Pricing, Catalog, Orders & Intelligence",
                "web_settings": s_dict,
            },
        )


async def admin_avoking_preview(request: Request) -> Response:
    if not _check_admin_auth(request):
        return RedirectResponse("/admin/login", status_code=302)
    return await render_avoking_storefront(request, preview_mode=True)


async def admin_api_avoking_intelligence(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    preset, start_dt, end_dt, label = parse_date_window(request)
    segment = (request.query_params.get("segment") or "all_buyers").strip().lower()
    async with Database().session() as session:
        data = await compute_web_intelligence(session, start_dt=start_dt, end_dt=end_dt, segment=segment)
        await session.commit()
    return JSONResponse({"ok": True, "preset": preset, "window_label": label, "segment": segment, **data})


async def admin_api_avoking_create_campaign(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    name = str(body.get("name") or "").strip()[:120]
    raw_code = str(body.get("code") or name).strip().lower()
    code = re.sub(r"[^a-z0-9_-]+", "_", raw_code).strip("_")[:48]
    if not name or not code:
        return JSONResponse({"error": "Campaign name & slug are required"}, status_code=400)

    channel = str(body.get("channel") or "instagram").strip().lower()[:40]
    notes = str(body.get("notes") or "").strip()[:255] or None

    async with Database().session() as session:
        exists = (await session.execute(select(WebTrafficCampaign.id).where(WebTrafficCampaign.code == code))).scalar_one_or_none()
        if exists:
            return JSONResponse({"error": f"Campaign slug '{code}' already exists"}, status_code=409)
        camp = WebTrafficCampaign(code=code, name=name, channel=channel, notes=notes, is_active=True)
        session.add(camp)
        settings = await get_or_create_web_settings(session)
        await session.commit()
        url = f"https://{settings.domain}/?ref={code}"

    return JSONResponse({"ok": True, "id": camp.id, "code": code, "url": url})


async def admin_api_avoking_delete_campaign(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    cid = int(request.path_params["cid"])
    async with Database().session() as session:
        camp = (await session.execute(select(WebTrafficCampaign).where(WebTrafficCampaign.id == cid))).scalar_one_or_none()
        if camp:
            await session.delete(camp)
            await session.commit()
    return JSONResponse({"ok": True})


async def admin_api_avoking_catalog(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    q = (request.query_params.get("q") or "").strip().lower()
    cat_filter = (request.query_params.get("category_id") or "").strip()
    sup_filter = (request.query_params.get("supplier_id") or "").strip().lower()
    vis_filter = (request.query_params.get("visibility") or "all").strip().lower()
    mode_filter = (request.query_params.get("pricing_mode") or "all").strip().lower()
    stock_filter = (request.query_params.get("stock") or "all").strip().lower()
    sort_by = (request.query_params.get("sort") or "default").strip().lower()

    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
        local_counts, local_inf, dsp_map = await load_stock_map(session)
        sup_rows = (await session.execute(select(DigitalSupplier).order_by(DigitalSupplier.name.asc()))).scalars().all()
        sup_name_map = {int(s.id): s.name for s in sup_rows}

        cats = (await session.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc()))).scalars().all()
        cat_cfgs = {int(c.category_id): c for c in (await session.execute(select(WebCategoryConfig))).scalars().all()}
        prod_cfgs = {int(p.goods_id): p for p in (await session.execute(select(WebProductConfig))).scalars().all()}
        email_field_gids = await load_active_email_field_gids(session)
        goods_list = (await session.execute(select(Goods).order_by(Goods.id.asc()))).scalars().all()

        cat_by_id = {int(c.id): c for c in cats}

        cats_payload = []
        for c in cats:
            if c.parent_id is not None:
                continue
            ccfg = cat_cfgs.get(int(c.id))
            cats_payload.append({
                "id": int(c.id),
                "name": c.name,
                "name_ar": c.name_ar or "",
                "custom_name": ccfg.custom_name if ccfg else "",
                "is_visible": bool(ccfg.is_visible) if ccfg else True,
                "brand_icon_key": (ccfg.brand_icon_key if ccfg and ccfg.brand_icon_key else infer_brand_icon_key(c.name)),
                "sort_order": ccfg.sort_order if (ccfg and ccfg.sort_order is not None) else int(c.display_order or 10),
            })

        products_payload = []
        total_visible = 0
        total_fixed = 0
        for g in goods_list:
            if not g.is_enabled:
                continue
            wcfg = prod_cfgs.get(int(g.id))
            is_vis = bool(wcfg.is_visible) if wcfg is not None else bool(settings.default_show_products)
            if is_vis:
                total_visible += 1
            dsp = dsp_map.get(int(g.id))
            sup_id = int(dsp.supplier_id) if (dsp is not None and dsp.supplier_id is not None) else None
            sup_name = sup_name_map.get(sup_id, "Local Stock") if sup_id is not None else "Local Stock"
            in_stock, stock_cnt, stock_src = resolve_stock_info(g, local_counts, local_inf, dsp, wcfg)
            pricing = compute_product_jod_pricing(g, dsp, wcfg, settings, active_sales, cat_parents)
            if pricing["pricing_mode"] == "fixed_jod":
                total_fixed += 1

            cat_obj = cat_by_id.get(int(g.category_id)) if g.category_id else None
            root_id = g.category_id
            while root_id in cat_parents and cat_parents[root_id] is not None:
                root_id = cat_parents[root_id]
            root_cat = cat_by_id.get(int(root_id)) if root_id else None

            if q and q not in f"{g.name} {g.name_ar or ''} {wcfg.custom_title if wcfg and wcfg.custom_title else ''} {cat_obj.name if cat_obj else ''} {sup_name}".lower():
                continue
            if cat_filter.isdigit() and int(cat_filter) != (int(root_id) if root_id else -1):
                continue
            if sup_filter == "local" and sup_id is not None:
                continue
            if sup_filter.isdigit() and sup_id != int(sup_filter):
                continue
            if vis_filter == "visible" and not is_vis:
                continue
            if vis_filter == "hidden" and is_vis:
                continue
            if mode_filter != "all" and pricing["pricing_mode"] != mode_filter:
                continue
            if stock_filter == "in" and not in_stock:
                continue
            if stock_filter == "out" and in_stock:
                continue

            smart_t, smart_s = smart_split_product_name(g.name)
            raw_desc = strip_html_tags(g.description_ar or g.description_en or g.description or "")
            has_custom_sub = bool(wcfg is not None and wcfg.custom_subtitle is not None)
            eff_sub = wcfg.custom_subtitle if has_custom_sub else smart_s
            custom_w = (wcfg.custom_warranty or "").strip() if wcfg is not None else ""
            eff_warranty = custom_w if custom_w else extract_warranty_label(g.name, eff_sub, raw_desc)
            fx_num = float(settings.exchange_rate or Decimal("0.72"))
            cost_jod = round(float(pricing["cost_usd"]) * fx_num, 2) if pricing["cost_usd"] is not None else None
            tg_jod = round(float(pricing["telegram_usd"]) * fx_num, 2)
            email_req = resolve_product_email_requirement(g, dsp, wcfg, email_field_gids)

            products_payload.append({
                "goods_id": int(g.id),
                "name": g.name,
                "name_ar": g.name_ar or "",
                "custom_title": wcfg.custom_title if wcfg and wcfg.custom_title else "",
                "custom_subtitle": wcfg.custom_subtitle if has_custom_sub else None,
                "effective_subtitle": eff_sub,
                "custom_warranty": custom_w,
                "effective_warranty": eff_warranty,
                "custom_description": wcfg.custom_description if wcfg and wcfg.custom_description else "",
                "requires_customer_email": bool(getattr(wcfg, "requires_customer_email", False)) if wcfg is not None else False,
                "customer_input_mode": (getattr(wcfg, "customer_input_mode", None) or "auto") if wcfg is not None else "auto",
                "effective_input_mode": email_req["input_mode"],
                "supplier_email_enforced": bool(email_req["supplier_enforced"]),
                "effective_requires_email": bool(email_req["requires_email"]),
                "customer_input_label": (getattr(wcfg, "customer_input_label", None) or "") if wcfg is not None else "",
                "activation_steps": (getattr(wcfg, "activation_steps", None) or "") if wcfg is not None else "",
                "raw_description": raw_desc,
                "smart_title": smart_t,
                "smart_subtitle": smart_s,
                "cost_jod": cost_jod,
                "telegram_jod": tg_jod,
                "category_id": int(root_id) if root_id else None,
                "category_name": (root_cat.name_ar or root_cat.name) if root_cat else "Uncategorized",
                "supplier_id": sup_id,
                "supplier_name": sup_name,
                "is_visible": is_vis,
                "is_featured": bool(wcfg.is_featured) if wcfg else bool(g.is_popular_deal),
                "in_stock": in_stock,
                "stock_count": stock_cnt,
                "stock_source": stock_src,
                "brand_icon_key": (wcfg.brand_icon_key if wcfg and wcfg.brand_icon_key else infer_brand_icon_key(g.name)),
                **pricing,
            })

        if sort_by == "jod_asc":
            products_payload.sort(key=lambda x: x["final_jod"])
        elif sort_by == "jod_desc":
            products_payload.sort(key=lambda x: x["final_jod"], reverse=True)
        elif sort_by == "profit_desc":
            products_payload.sort(key=lambda x: x["est_profit_jod"], reverse=True)
        elif sort_by == "stock_desc":
            products_payload.sort(key=lambda x: (0 if x["in_stock"] else 1, -x["stock_count"]))
        else:
            products_payload.sort(key=lambda x: (0 if x["is_visible"] else 1, 0 if x["in_stock"] else 1, x["goods_id"]))

        await session.commit()

    return JSONResponse({
        "ok": True,
        "settings": serialize_settings(settings),
        "summary": {
            "total_enabled_goods": sum(1 for g in goods_list if g.is_enabled),
            "total_visible_web": total_visible,
            "total_fixed_jod": total_fixed,
            "filtered_count": len(products_payload),
        },
        "suppliers": [{"id": int(s.id), "name": s.name} for s in sup_rows],
        "categories": cats_payload,
        "products": products_payload,
    })


async def admin_api_avoking_update_category(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    cid = int(request.path_params["cid"])
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    async with Database().session() as session:
        cfg = (await session.execute(select(WebCategoryConfig).where(WebCategoryConfig.category_id == cid))).scalar_one_or_none()
        if cfg is None:
            cfg = WebCategoryConfig(category_id=cid)
            session.add(cfg)
        if "is_visible" in body:
            cfg.is_visible = bool(body["is_visible"])
        if "custom_name" in body:
            cfg.custom_name = str(body["custom_name"] or "").strip()[:120] or None
        if "brand_icon_key" in body:
            cfg.brand_icon_key = str(body["brand_icon_key"] or "").strip()[:40] or None
        if "sort_order" in body and str(body["sort_order"]).strip() != "":
            try:
                cfg.sort_order = int(body["sort_order"])
            except ValueError:
                pass
        await session.commit()
    return JSONResponse({"ok": True})


async def admin_api_avoking_update_product(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    gid = int(request.path_params["gid"])
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    async with Database().session() as session:
        cfg = (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id == gid))).scalar_one_or_none()
        if cfg is None:
            cfg = WebProductConfig(goods_id=gid)
            session.add(cfg)
        if "is_visible" in body:
            cfg.is_visible = bool(body["is_visible"])
        if "is_featured" in body:
            cfg.is_featured = bool(body["is_featured"])
        if "custom_title" in body:
            cfg.custom_title = str(body["custom_title"] or "").strip()[:140] or None
        if "custom_subtitle" in body:
            # Preserve intentional empty string "" so Admin can clear Line 2 without reverting to supplier text!
            raw_sub = body["custom_subtitle"]
            cfg.custom_subtitle = None if raw_sub is None else str(raw_sub).strip()[:200]
        if "custom_warranty" in body:
            cfg.custom_warranty = str(body["custom_warranty"] or "").strip()[:120] or None
        if "custom_description" in body:
            cfg.custom_description = str(body["custom_description"] or "").strip()[:4000] or None
        if "requires_customer_email" in body:
            cfg.requires_customer_email = bool(body["requires_customer_email"])
        if "customer_input_mode" in body:
            im = str(body["customer_input_mode"] or "auto").strip().lower()
            if im in ("auto", "none", "email", "email_password", "custom"):
                cfg.customer_input_mode = im
                cfg.requires_customer_email = im in ("email", "email_password", "custom")
        if "customer_input_label" in body:
            cfg.customer_input_label = str(body["customer_input_label"] or "").strip()[:160] or None
        if "activation_steps" in body:
            cfg.activation_steps = str(body["activation_steps"] or "").strip()[:2000] or None
        if "brand_icon_key" in body:
            cfg.brand_icon_key = str(body["brand_icon_key"] or "").strip()[:40] or None
        if "pricing_mode" in body:
            mode = str(body["pricing_mode"] or "auto").strip().lower()
            if mode in ("auto", "markup_pct", "fixed_jod"):
                cfg.pricing_mode = mode
        if "custom_markup_percent" in body:
            raw = body["custom_markup_percent"]
            cfg.custom_markup_percent = None if (raw is None or str(raw).strip() == "") else _dec(raw)
        if "manual_price_jod" in body:
            raw = body["manual_price_jod"]
            cfg.manual_price_jod = None if (raw is None or str(raw).strip() == "") else max(Decimal("0.05"), _dec(raw))
        await session.commit()

        # Recompute updated JOD price immediately for instant UI feedback
        settings = await get_or_create_web_settings(session)
        active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
        goods = (await session.execute(select(Goods).where(Goods.id == gid))).scalar_one_or_none()
        _, _, dsp_map = await load_stock_map(session)
        pricing = compute_product_jod_pricing(goods, dsp_map.get(gid), cfg, settings, active_sales, cat_parents) if goods else {}

    return JSONResponse({"ok": True, "pricing": pricing})


async def admin_api_avoking_bulk_products(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    ids = [int(x) for x in (body.get("goods_ids") or []) if str(x).isdigit()]
    action = str(body.get("action") or "").strip().lower()
    if not ids or not action:
        return JSONResponse({"error": "Select products and action"}, status_code=400)

    updated = 0
    skipped_fixed = 0
    async with Database().session() as session:
        existing = {
            int(c.goods_id): c
            for c in (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id.in_(ids)))).scalars().all()
        }
        for gid in ids:
            cfg = existing.get(gid)
            if cfg is None:
                cfg = WebProductConfig(goods_id=gid)
                session.add(cfg)
            if action == "show":
                cfg.is_visible = True
                updated += 1
            elif action == "hide":
                cfg.is_visible = False
                updated += 1
            elif action == "set_markup":
                # Protect fixed manual JOD prices unless overwrite_fixed is explicitly True
                if cfg.pricing_mode == "fixed_jod" and not body.get("overwrite_fixed"):
                    skipped_fixed += 1
                    continue
                cfg.pricing_mode = "markup_pct"
                cfg.custom_markup_percent = _dec(body.get("value"), "0.00")
                updated += 1
            elif action == "reset_auto":
                if cfg.pricing_mode == "fixed_jod" and not body.get("overwrite_fixed"):
                    skipped_fixed += 1
                    continue
                cfg.pricing_mode = "auto"
                cfg.custom_markup_percent = None
                if body.get("overwrite_fixed"):
                    cfg.manual_price_jod = None
                updated += 1
        await session.commit()

    return JSONResponse({"ok": True, "updated": updated, "skipped_fixed": skipped_fixed})


async def admin_api_avoking_orders(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    status_filter = (request.query_params.get("status") or "all").strip().lower()
    promo_filter = (request.query_params.get("promo_filter") or "all").strip().lower()
    sup_filter = (request.query_params.get("supplier_id") or "").strip().lower()
    q = (request.query_params.get("q") or "").strip().lower()

    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        expired_cnt = await expire_stale_pending_web_orders(session, settings)
        if expired_cnt > 0:
            await session.commit()
        stmt = select(WebOrder).order_by(WebOrder.created_at.desc()).limit(200)
        if status_filter == "needs_followup":
            stmt = stmt.where(
                WebOrder.status == "paid",
                WebOrder.fulfillment_status.in_(("awaiting_invite", "invite_sent", "unfulfilled", "failed")),
            )
        elif status_filter != "all":
            stmt = stmt.where(WebOrder.status == status_filter)
        rows = (await session.execute(stmt)).scalars().all()
        needs_followup_count = int(
            (
                await session.execute(
                    select(func.count(WebOrder.id)).where(
                        WebOrder.status == "paid",
                        WebOrder.fulfillment_status.in_(("awaiting_invite", "invite_sent", "unfulfilled", "failed")),
                    )
                )
            ).scalar()
            or 0
        )
        vis_ids = {int(o.visitor_id) for o in rows if o.visitor_id is not None}
        vis_map = (
            {
                int(v.id): v
                for v in (await session.execute(select(WebVisitor).where(WebVisitor.id.in_(vis_ids)))).scalars().all()
            }
            if vis_ids
            else {}
        )
        sup_rows = (await session.execute(select(DigitalSupplier).order_by(DigitalSupplier.name.asc()))).scalars().all()
        sup_name_map = {int(s.id): s.name for s in sup_rows}
        dsp_rows = (await session.execute(select(DigitalSupplierProduct))).scalars().all()
        goods_dsp_map = {int(d.goods_id): d for d in dsp_rows if d.goods_id is not None}

    out = []
    for o in rows:
        dsp_obj = goods_dsp_map.get(int(o.goods_id)) if o.goods_id is not None else None
        sup_id = int(o.supplier_id) if o.supplier_id is not None else (int(dsp_obj.supplier_id) if dsp_obj and dsp_obj.supplier_id is not None else None)
        sup_name = sup_name_map.get(sup_id, "Local Stock") if sup_id is not None else "Local Stock"
        ptype = str(dsp_obj.remote_product_type or "account").lower() if dsp_obj else "local"

        if sup_filter == "local" and sup_id is not None:
            continue
        if sup_filter.isdigit() and sup_id != int(sup_filter):
            continue
        if promo_filter == "flash_sale" and not (o.sale_campaign_id is not None or float(o.sale_discount_jod or 0) > 0):
            continue
        if promo_filter == "coupon" and not o.promo_code:
            continue
        if promo_filter == "recovery" and float(o.recovery_discount_jod or 0) <= 0:
            continue
        vis_obj = vis_map.get(int(o.visitor_id)) if o.visitor_id is not None else None
        mcode = (vis_obj.member_code or "") if vis_obj is not None else ""
        hay = f"{o.public_id} {mcode} {o.product_name_snapshot} {sup_name} {o.customer_phone or ''} {o.customer_name or ''} {getattr(o, 'customer_email', None) or ''} {o.promo_code or ''}".lower()
        if q and q not in hay:
            continue
        deliv_wa = ""
        if o.delivered_credentials:
            deliv_wa, _ = build_whatsapp_delivery_url(
                customer_phone=o.customer_phone,
                store_name=settings.store_name,
                public_id=o.public_id,
                product_name=o.product_name_snapshot,
                quantity=int(o.quantity or 1),
                credentials_text=o.delivered_credentials,
            )
        out.append({
            "id": int(o.id),
            "public_id": o.public_id,
            "visitor_id": int(o.visitor_id) if o.visitor_id is not None else None,
            "goods_id": int(o.goods_id) if o.goods_id is not None else None,
            "product_name": o.product_name_snapshot,
            "supplier_id": sup_id,
            "supplier_name": sup_name,
            "remote_product_type": ptype,
            "quantity": int(o.quantity),
            "unit_price_jod": float(o.unit_price_jod),
            "total_jod": float(o.total_jod),
            "sale_discount_jod": float(o.sale_discount_jod or 0),
            "promo_code": o.promo_code or "",
            "promo_discount_jod": float(o.promo_discount_jod or 0),
            "recovery_discount_jod": float(o.recovery_discount_jod or 0),
            "payment_method": o.payment_method,
            "member_code": mcode,
            "customer_phone": o.customer_phone or "",
            "customer_name": o.customer_name or (vis_obj.customer_name if vis_obj else "") or "",
            "customer_email": getattr(o, "customer_email", None) or "",
            "customer_note": o.customer_note or "",
            "acquisition_source": o.acquisition_source or "organic",
            "status": o.status,
            "fulfillment_status": getattr(o, "fulfillment_status", None) or "unfulfilled",
            "invite_sent_at": o.invite_sent_at.strftime("%Y-%m-%d %H:%M") if getattr(o, "invite_sent_at", None) else "",
            "supplier_remote_order_id": getattr(o, "supplier_remote_order_id", None) or "",
            "delivered_credentials": getattr(o, "delivered_credentials", None) or "",
            "delivery_whatsapp_url": deliv_wa,
            "admin_notes": o.admin_notes or "",
            "created_at": o.created_at.strftime("%Y-%m-%d %H:%M") if o.created_at else "",
        })
    return JSONResponse({
        "ok": True,
        "needs_followup_count": needs_followup_count,
        "suppliers": [{"id": int(s.id), "name": s.name} for s in sup_rows],
        "orders": out,
    })


async def admin_api_avoking_order_status(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    oid = int(request.path_params["oid"])
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    new_status = str(body.get("status") or "").strip().lower()
    if new_status not in ("pending_whatsapp", "paid", "completed", "cancelled"):
        return JSONResponse({"error": "Invalid status"}, status_code=400)
    refund_mode = str(body.get("refund_mode") or "").strip().lower()  # "" | "none" | "external" | "wallet"

    refunded_wallet_jod = 0.0
    async with Database().session() as session:
        order = (await session.execute(select(WebOrder).where(WebOrder.id == oid))).scalar_one_or_none()
        if not order:
            return JSONResponse({"error": "Order not found"}, status_code=404)

        was_done = order.status in ("paid", "completed")
        is_done = new_status in ("paid", "completed")
        order.status = new_status
        if "admin_notes" in body:
            order.admin_notes = str(body["admin_notes"] or "").strip()[:500] or None
        if is_done and not order.completed_at:
            order.completed_at = datetime.now(timezone.utc)

        vis = (
            (await session.execute(select(WebVisitor).where(WebVisitor.id == order.visitor_id))).scalar_one_or_none()
            if order.visitor_id
            else None
        )

        # Keep WebVisitor lifetime totals accurate + trigger Cashback/Referral/Renewal or Refund Choice on cancel
        if vis and was_done != is_done:
            delta_cnt = 1 if is_done else -1
            delta_jod = Decimal(str(order.total_jod or 0)) if is_done else -Decimal(str(order.total_jod or 0))
            vis.total_orders = max(0, int(vis.total_orders or 0) + delta_cnt)
            vis.total_spent_jod = max(Decimal("0.00"), Decimal(str(vis.total_spent_jod or 0)) + delta_jod)

        settings = await get_or_create_web_settings(session)
        if new_status == "completed":
            lres = await award_loyalty_and_renewal_on_order_complete(session, order, settings)
            if lres.get("referrer_visitor_id"):
                ref_vis = await session.get(WebVisitor, int(lres["referrer_visitor_id"]))
                if ref_vis is not None:
                    await send_visitor_web_push(
                        session,
                        ref_vis,
                        title=f"🎁 مبروك! صديقك اشترى من {settings.store_name}",
                        body=f"تمت إضافة +{float(lres['referrer_reward_jod']):.2f} {settings.currency_symbol or 'د.أ'} إلى رصيد الكاش باك الخاص بك!",
                        url="/?open=orders",
                        settings=settings,
                    )
        elif new_status == "cancelled":
            await refund_order_cashback_on_cancel(session, order)
            if was_done and refund_mode == "wallet" and vis is not None:
                paid_amt = Decimal(str(order.total_jod or 0)).quantize(Decimal("0.01"))
                if paid_amt > Decimal("0.00"):
                    vis.cashback_balance_jod = (Decimal(str(vis.cashback_balance_jod or 0)) + paid_amt).quantize(Decimal("0.01"))
                    refunded_wallet_jod = float(paid_amt)
                    prev_note = (order.admin_notes or "").strip()
                    order.admin_notes = (f"{prev_note} | " if prev_note else "") + f"Cancelled & refunded +{paid_amt:.2f} JOD to Cashback Wallet"
                    await send_visitor_web_push(
                        session,
                        vis,
                        title=f"🪙 تم إضافة {paid_amt:.2f} {settings.currency_symbol or 'د.أ'} إلى محفظتك!",
                        body=f"تم إلغاء الطلب #{order.public_id} وإضافة المبلغ كاملاً إلى رصيدك في {settings.store_name} لاستخدامه فوراً بأي طلب جديد.",
                        url="/?open=orders",
                        settings=settings,
                    )
            elif was_done and refund_mode == "external":
                prev_note = (order.admin_notes or "").strip()
                order.admin_notes = (f"{prev_note} | " if prev_note else "") + "Cancelled & refunded externally (CliQ / Bank / Cash)"
            elif was_done and refund_mode == "none":
                prev_note = (order.admin_notes or "").strip()
                order.admin_notes = (f"{prev_note} | " if prev_note else "") + "Cancelled by admin (no refund)"

        await session.commit()
    await log_audit("avoking_order_status", details=f"order={oid} status={new_status} refund={refund_mode or 'none'}")
    return JSONResponse({"ok": True, "status": new_status, "refunded_wallet_jod": refunded_wallet_jod})


async def admin_api_avoking_delete_order(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    oid = int(request.path_params["oid"])

    async with Database().session() as session:
        order = (await session.execute(select(WebOrder).where(WebOrder.id == oid))).scalar_one_or_none()
        if not order:
            return JSONResponse({"error": "Order not found"}, status_code=404)

        pub_id = order.public_id
        # Roll back visitor lifetime stats cleanly if deleting a paid/completed order
        if order.visitor_id and order.status in ("paid", "completed"):
            vis = (await session.execute(select(WebVisitor).where(WebVisitor.id == order.visitor_id))).scalar_one_or_none()
            if vis:
                vis.total_orders = max(0, int(vis.total_orders or 0) - 1)
                vis.total_spent_jod = max(Decimal("0.00"), Decimal(str(vis.total_spent_jod or 0)) - Decimal(str(order.total_jod or 0)))

        await session.delete(order)
        await session.commit()

    await log_audit("avoking_order_deleted", details=f"order={oid} public_id={pub_id}")
    return JSONResponse({"ok": True, "deleted_id": oid})


async def admin_api_avoking_orders_bulk(request: Request) -> Response:
    """Apply a single bulk status update or deletion across multiple selected AvoKing WebOrders."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    ids = [int(x) for x in (body.get("order_ids") or []) if str(x).isdigit()]
    action = str(body.get("action") or "").strip().lower()
    if not ids or action not in ("completed", "paid", "cancelled", "pending_whatsapp", "delete"):
        return JSONResponse({"error": "Select orders and a valid action"}, status_code=400)

    now = datetime.now(timezone.utc)
    updated = 0
    async with Database().session() as session:
        orders = (
            await session.execute(select(WebOrder).where(WebOrder.id.in_(ids[:200])))
        ).scalars().all()
        vis_ids = {int(o.visitor_id) for o in orders if o.visitor_id is not None}
        visitors_map = (
            {
                int(v.id): v
                for v in (await session.execute(select(WebVisitor).where(WebVisitor.id.in_(vis_ids)))).scalars().all()
            }
            if vis_ids
            else {}
        )

        for order in orders:
            was_done = order.status in ("paid", "completed")
            vis = visitors_map.get(int(order.visitor_id)) if order.visitor_id is not None else None
            if action == "delete":
                if vis is not None and was_done:
                    vis.total_orders = max(0, int(vis.total_orders or 0) - 1)
                    vis.total_spent_jod = max(
                        Decimal("0.00"),
                        Decimal(str(vis.total_spent_jod or 0)) - Decimal(str(order.total_jod or 0)),
                    )
                await session.delete(order)
                updated += 1
            else:
                if order.status == action:
                    continue
                is_done = action in ("paid", "completed")
                order.status = action
                if is_done and not order.completed_at:
                    order.completed_at = now
                if vis is not None and was_done != is_done:
                    delta_cnt = 1 if is_done else -1
                    delta_jod = Decimal(str(order.total_jod or 0)) if is_done else -Decimal(str(order.total_jod or 0))
                    vis.total_orders = max(0, int(vis.total_orders or 0) + delta_cnt)
                    vis.total_spent_jod = max(Decimal("0.00"), Decimal(str(vis.total_spent_jod or 0)) + delta_jod)
                if action == "completed":
                    await award_loyalty_and_renewal_on_order_complete(session, order)
                elif action == "cancelled":
                    await refund_order_cashback_on_cancel(session, order)
                updated += 1

        await session.commit()

    await log_audit("avoking_orders_bulk", details=f"action={action} count={updated}")
    return JSONResponse({"ok": True, "action": action, "updated": updated})


async def admin_api_avoking_fulfill_order(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    oid = int(request.path_params["oid"])
    try:
        body = await request.json()
    except Exception:
        body = {}

    customer_email = str(body.get("customer_email") or "").strip() or None
    raw_accounts = body.get("customer_accounts")
    if isinstance(raw_accounts, str):
        customer_accounts = [ln.strip() for ln in raw_accounts.splitlines() if ln.strip()]
    elif isinstance(raw_accounts, list):
        customer_accounts = [str(a).strip() for a in raw_accounts if str(a).strip()]
    else:
        customer_accounts = None

    async with Database().session() as session:
        res = await fulfill_web_order_from_stock_or_supplier(
            session,
            order_id=oid,
            customer_email=customer_email,
            customer_accounts=customer_accounts,
        )
        await session.commit()

    if res.get("ok"):
        await log_audit("avoking_order_fulfilled", details=f"order={oid} status={res.get('fulfillment_status')}")
    return JSONResponse(res, status_code=200 if (res.get("ok") or res.get("needs_input") or res.get("awaiting_invite")) else 400)


async def admin_api_avoking_deliver_invite(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    oid = int(request.path_params["oid"])
    try:
        body = await request.json()
    except Exception:
        body = {}
    custom_msg = str(body.get("message") or "").strip()[:1000] or None
    immediate_complete = bool(body.get("immediate_complete", False))
    async with Database().session() as session:
        res = await mark_web_order_invite_delivered(
            session, order_id=oid, custom_message=custom_msg, immediate_complete=immediate_complete
        )
        await session.commit()
    if res.get("ok"):
        await log_audit("avoking_order_invite_delivered", details=f"order={oid}")
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def admin_api_avoking_push_broadcast(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    title = str(body.get("title") or "").strip()[:120]
    msg = str(body.get("body") or "").strip()[:280]
    url = str(body.get("url") or "/").strip()[:255] or "/"
    segment = str(body.get("segment") or "all").strip().lower()
    save_in_app = bool(body.get("save_in_app", True))
    raw_exp = body.get("expire_hours", 72)
    try:
        expire_hours = max(0, min(720, int(raw_exp))) if raw_exp is not None and str(raw_exp).strip() != "" else 72
    except ValueError:
        expire_hours = 72
    badge_text = str(body.get("badge_text") or "").strip()[:64] or ("🚀 توفر جديد" if "prod=" in url or "cat=" in url else "🔔 إشعار وعرض خاص")
    style = "restock" if ("prod=" in url or "cat=" in url) else "promo"
    if not title or not msg:
        return JSONResponse({"error": "Notification title and message are required"}, status_code=400)

    in_app_reach = 0
    notif_id = None
    async with Database().session() as session:
        res = await broadcast_web_push(session, title=title, body=msg, url=url, segment=segment)
        if save_in_app:
            if segment == "all":
                nf = await create_web_notification(
                    session,
                    title=title,
                    body=msg,
                    badge_text=badge_text,
                    click_url=url,
                    style=style,
                    target_scope="all",
                    target_segment="all",
                    expire_hours=expire_hours,
                )
                in_app_reach = int((await session.execute(select(func.count(WebVisitor.id)))).scalar_one() or 0)
            else:
                vids = await resolve_all_segment_visitor_ids(session, segment)
                nf = await create_web_notification(
                    session,
                    title=title,
                    body=msg,
                    badge_text=badge_text,
                    click_url=url,
                    style=style,
                    target_scope="visitors",
                    target_segment=segment,
                    target_visitor_ids=vids,
                    expire_hours=expire_hours,
                )
                in_app_reach = len(vids)
            notif_id = int(nf.id)
        await session.commit()

    await log_audit("avoking_push_broadcast", details=f"seg={segment} targeted={res['targeted']} sent={res['sent']} in_app={notif_id}")
    return JSONResponse({**res, "notification_id": notif_id, "in_app_reach": in_app_reach})


async def admin_api_avoking_ai_test(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}

    async with Database().session() as session:
        s = await get_or_create_web_settings(session)
        catalog = await build_public_storefront_catalog(session)
        provider = str(body.get("ai_provider") or s.ai_provider or "builtin").strip().lower()
        model = str(body.get("ai_model") if "ai_model" in body else (s.ai_model or "")).strip()
        raw_key = str(body.get("ai_api_key") or "").strip()
        if not raw_key and s.ai_api_key_encrypted:
            raw_key = decrypt_provider_secret(s.ai_api_key_encrypted)
        custom_prompt = str(body.get("ai_system_prompt") if "ai_system_prompt" in body else (s.ai_system_prompt or "")).strip()

    res = await test_avoking_ai_connection(
        provider=provider,
        api_key=raw_key,
        model=model,
        catalog=catalog,
        custom_prompt=custom_prompt,
    )
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def admin_api_avoking_get_settings(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    async with Database().session() as session:
        s = await get_or_create_web_settings(session)
        data = serialize_settings(s)
        await session.commit()
    return JSONResponse({"ok": True, "settings": data})


async def admin_api_avoking_save_settings(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    async with Database().session() as session:
        s = await get_or_create_web_settings(session)
        if "store_name" in body and str(body["store_name"]).strip():
            s.store_name = str(body["store_name"]).strip()[:80]
        if "tagline" in body:
            s.tagline = str(body["tagline"] or "").strip()[:160]
        if "domain" in body and str(body["domain"]).strip():
            s.domain = str(body["domain"]).strip().lower().replace("https://", "").replace("http://", "").split("/")[0][:120]
        if "is_live" in body:
            s.is_live = bool(body["is_live"])
        if "whatsapp_number" in body:
            norm = normalize_jordan_phone(body["whatsapp_number"])
            if norm:
                s.whatsapp_number = norm
        if "exchange_rate" in body:
            fx = _dec(body["exchange_rate"], "0.7200")
            if fx > 0:
                s.exchange_rate = fx.quantize(Decimal("0.0001"))
        if "pricing_base" in body and body["pricing_base"] in ("cost", "telegram_price"):
            s.pricing_base = body["pricing_base"]
        if "default_markup_percent" in body:
            s.default_markup_percent = _dec(body["default_markup_percent"], "0.00")
        if "default_fixed_markup_jod" in body:
            s.default_fixed_markup_jod = _dec(body["default_fixed_markup_jod"], "0.00")
        if "rounding_step" in body:
            step = _dec(body["rounding_step"], "0.05")
            if step >= 0:
                s.rounding_step = step
        if "default_theme" in body and body["default_theme"] in ("avo", "apple"):
            s.default_theme = body["default_theme"]
        if "default_product_layout" in body and body["default_product_layout"] in ("grid", "list"):
            s.default_product_layout = body["default_product_layout"]
        if "icon_motion_enabled" in body:
            s.icon_motion_enabled = bool(body["icon_motion_enabled"])
        if "hero_badge_text" in body:
            s.hero_badge_text = str(body["hero_badge_text"] or "").strip()[:120]
        if "hero_title" in body:
            s.hero_title = str(body["hero_title"] or "").strip()[:200]
        if "hero_subtitle" in body:
            s.hero_subtitle = str(body["hero_subtitle"] or "").strip()[:255]
        if "show_out_of_stock" in body:
            s.show_out_of_stock = bool(body["show_out_of_stock"])
        if "default_show_products" in body:
            s.default_show_products = bool(body["default_show_products"])
        if "pending_order_expire_minutes" in body:
            s.pending_order_expire_minutes = max(0, min(10080, int(body["pending_order_expire_minutes"] or 0)))
        if "invite_auto_complete_minutes" in body:
            s.invite_auto_complete_minutes = max(10, min(1440, int(body["invite_auto_complete_minutes"] or 60)))

        # Launch / Promo Popup Banner Settings
        popup_changed = False
        if "promo_popup_enabled" in body:
            s.promo_popup_enabled = bool(body["promo_popup_enabled"])
        if "promo_popup_badge" in body:
            nv = str(body["promo_popup_badge"] or "").strip()[:80] or None
            if nv != s.promo_popup_badge:
                popup_changed = True
            s.promo_popup_badge = nv
        if "promo_popup_title" in body:
            nv = str(body["promo_popup_title"] or "").strip()[:180] or None
            if nv != s.promo_popup_title:
                popup_changed = True
            s.promo_popup_title = nv
        if "promo_popup_body" in body:
            nv = str(body["promo_popup_body"] or "").strip()[:1200] or None
            if nv != s.promo_popup_body:
                popup_changed = True
            s.promo_popup_body = nv
        if "promo_popup_image_url" in body:
            nv = str(body["promo_popup_image_url"] or "").strip()[:500] or None
            if nv != s.promo_popup_image_url:
                popup_changed = True
            s.promo_popup_image_url = nv
        if "promo_popup_cta_text" in body:
            s.promo_popup_cta_text = str(body["promo_popup_cta_text"] or "").strip()[:80] or None
        if "promo_popup_cta_url" in body:
            s.promo_popup_cta_url = str(body["promo_popup_cta_url"] or "").strip()[:300] or None
        if "promo_popup_frequency" in body and body["promo_popup_frequency"] in ("once_campaign", "once_day", "every_visit"):
            s.promo_popup_frequency = body["promo_popup_frequency"]
        if popup_changed or body.get("bump_popup_version"):
            s.promo_popup_version = int(getattr(s, "promo_popup_version", 1) or 1) + 1
        if "payment_methods" in body and isinstance(body["payment_methods"], list):
            clean_pm = []
            for m in body["payment_methods"][:6]:
                if isinstance(m, dict) and m.get("key") and m.get("label"):
                    clean_pm.append({
                        "key": str(m["key"])[:32],
                        "label": str(m["label"])[:48],
                        "icon": str(m.get("icon") or "💳")[:8],
                        "alias_hint": str(m.get("alias_hint") or "")[:80],
                        "enabled": bool(m.get("enabled", True)),
                    })
            if clean_pm:
                s.payment_methods = clean_pm

        # Recovery settings
        if "recovery_enabled" in body:
            s.recovery_enabled = bool(body["recovery_enabled"])
        if "recovery_delay_minutes" in body:
            s.recovery_delay_minutes = max(1, min(1440, int(body["recovery_delay_minutes"] or 3)))
        if "recovery_offer_mode" in body and body["recovery_offer_mode"] in ("direct_price", "promo_code"):
            s.recovery_offer_mode = body["recovery_offer_mode"]
        if "recovery_discount_type" in body and body["recovery_discount_type"] in ("percent", "fixed"):
            s.recovery_discount_type = body["recovery_discount_type"]
        if "recovery_discount_value" in body:
            s.recovery_discount_value = max(Decimal("0.05"), _dec(body["recovery_discount_value"], "10.00"))
        if "recovery_cooldown_hours" in body:
            s.recovery_cooldown_hours = max(0, min(720, int(body["recovery_cooldown_hours"] or 12)))
        if "recovery_expiry_minutes" in body:
            s.recovery_expiry_minutes = max(5, min(1440, int(body["recovery_expiry_minutes"] or 30)))

        # Pixels
        if "meta_pixel_id" in body:
            s.meta_pixel_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(body["meta_pixel_id"] or ""))[:64] or None
        if "tiktok_pixel_id" in body:
            s.tiktok_pixel_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(body["tiktok_pixel_id"] or ""))[:64] or None
        if "snap_pixel_id" in body:
            s.snap_pixel_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(body["snap_pixel_id"] or ""))[:64] or None

        # Live AI Concierge Engine (Built-in / Google Gemini / OpenAI ChatGPT)
        if "ai_provider" in body and body["ai_provider"] in ("builtin", "gemini", "openai"):
            s.ai_provider = body["ai_provider"]
        if "ai_model" in body:
            s.ai_model = str(body["ai_model"] or "").strip()[:64] or None
        if body.get("clear_ai_api_key"):
            s.ai_api_key_encrypted = None
        elif "ai_api_key" in body and str(body["ai_api_key"] or "").strip():
            s.ai_api_key_encrypted = encrypt_provider_secret(str(body["ai_api_key"]).strip())
        if "ai_system_prompt" in body:
            s.ai_system_prompt = str(body["ai_system_prompt"] or "").strip()[:2000] or None

        # Optional: apply global pricing rule to existing Custom-% rows (always protecting Fixed JOD unless forced)
        apply_scope = str(body.get("apply_pricing_scope") or "").strip().lower()
        reset_cnt = 0
        if apply_scope in ("reset_custom_keep_fixed", "all_overwrite"):
            all_cfgs = (await session.execute(select(WebProductConfig))).scalars().all()
            for cfg in all_cfgs:
                if cfg.pricing_mode == "fixed_jod" and apply_scope != "all_overwrite":
                    continue
                if cfg.pricing_mode != "auto" or apply_scope == "all_overwrite":
                    cfg.pricing_mode = "auto"
                    cfg.custom_markup_percent = None
                    if apply_scope == "all_overwrite":
                        cfg.manual_price_jod = None
                    reset_cnt += 1

        await session.commit()
        saved = serialize_settings(s)

    invalidate_avoking_domain_cache()
    await log_audit("avoking_settings_updated", details=f"fx={saved['exchange_rate']} base={saved['pricing_base']} reset={reset_cnt}")
    return JSONResponse({"ok": True, "settings": saved, "reset_to_auto_count": reset_cnt})


async def admin_api_avoking_reorder_categories(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
        order_ids = [int(x) for x in (body.get("category_ids") or []) if str(x).isdigit()]
    except Exception:
        return JSONResponse({"error": "Invalid category_ids"}, status_code=400)
    if not order_ids:
        return JSONResponse({"error": "Empty order"}, status_code=400)

    async with Database().session() as session:
        existing = {
            int(c.category_id): c
            for c in (await session.execute(select(WebCategoryConfig).where(WebCategoryConfig.category_id.in_(order_ids)))).scalars().all()
        }
        for idx, cid in enumerate(order_ids):
            cfg = existing.get(cid)
            if cfg is None:
                cfg = WebCategoryConfig(category_id=cid, is_visible=True)
                session.add(cfg)
            cfg.sort_order = (idx + 1) * 10
        await session.commit()
    return JSONResponse({"ok": True, "count": len(order_ids)})


async def admin_api_avoking_localize_all(request: Request) -> Response:
    """1-Click Smart Arabic Localization Engine for AvoKing products (preserves English brand names!)."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    overwrite = bool(body.get("overwrite", False))
    translate_descriptions = bool(body.get("translate_descriptions", True))
    target_ids = [int(x) for x in (body.get("goods_ids") or []) if str(x).isdigit()]

    async with Database().session() as session:
        q = select(Goods).where(Goods.is_enabled.is_(True)).order_by(Goods.id.asc())
        if target_ids:
            q = q.where(Goods.id.in_(target_ids))
        goods_rows = (await session.execute(q)).scalars().all()
        cfgs = {
            int(c.goods_id): c
            for c in (await session.execute(select(WebProductConfig))).scalars().all()
        }

        to_translate: list[tuple[int, str]] = []
        updated_titles = 0
        for g in goods_rows:
            cfg = cfgs.get(int(g.id))
            if cfg is None:
                cfg = WebProductConfig(goods_id=g.id, is_visible=True)
                session.add(cfg)
                cfgs[int(g.id)] = cfg

            stitle, ssub = smart_split_product_name(g.name)
            if overwrite or not cfg.custom_title:
                cfg.custom_title = stitle[:140]
                updated_titles += 1
            if overwrite or not cfg.custom_subtitle:
                cfg.custom_subtitle = ssub[:200]
            if translate_descriptions and (overwrite or not cfg.custom_description):
                raw_desc = strip_html_tags(g.description_ar or g.description_en or g.description or "")
                if raw_desc:
                    to_translate.append((int(g.id), raw_desc))

        translated_descs = 0
        if to_translate:
            sem = asyncio.Semaphore(8)
            async with aiohttp.ClientSession() as http:
                results = await asyncio.gather(
                    *(translate_to_natural_arabic(txt, http, sem) for _, txt in to_translate),
                    return_exceptions=True,
                )
            for (gid, _), res in zip(to_translate, results):
                if isinstance(res, str) and res.strip():
                    cfgs[gid].custom_description = res.strip()[:4000]
                    translated_descs += 1

        await session.commit()

    await log_audit("avoking_localize_all", details=f"titles={updated_titles} descs={translated_descs}")
    return JSONResponse({"ok": True, "updated_titles": updated_titles, "translated_descriptions": translated_descs})


async def admin_api_avoking_customers(request: Request) -> Response:
    """List all AvoKing web users/visitors with ID-XXXX, phone, orders, total spend, push & chat link."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    flt = (request.query_params.get("filter") or "all").strip().lower()
    sort_by = (request.query_params.get("sort") or "recent").strip().lower()
    q = (request.query_params.get("q") or "").strip().lower()

    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        expired_c = await expire_stale_pending_web_orders(session, settings)
        if expired_c > 0:
            await session.commit()
        domain = (settings.domain or "avoking.shop").strip().replace("https://", "").replace("http://", "").split("/")[0]
        visitors = (
            await session.execute(select(WebVisitor).order_by(WebVisitor.last_seen_at.desc()).limit(500))
        ).scalars().all()
        vis_ids = [int(v.id) for v in visitors]

        # Aggregate ALL orders (pending + paid/completed) per visitor_id
        order_stats: dict[int, dict[str, Any]] = {}
        if vis_ids:
            o_rows = (
                await session.execute(
                    select(
                        WebOrder.visitor_id,
                        WebOrder.status,
                        func.count(WebOrder.id),
                        func.coalesce(func.sum(WebOrder.total_jod), 0),
                    )
                    .where(WebOrder.visitor_id.in_(vis_ids))
                    .group_by(WebOrder.visitor_id, WebOrder.status)
                )
            ).all()
            for vid, st, cnt, tot in o_rows:
                if vid is None:
                    continue
                slot = order_stats.setdefault(int(vid), {"total": 0, "done": 0, "pending": 0, "spent": 0.0})
                slot["total"] += int(cnt or 0)
                if st in ("paid", "completed"):
                    slot["done"] += int(cnt or 0)
                    slot["spent"] += float(tot or 0)
                elif st == "pending_whatsapp":
                    slot["pending"] += int(cnt or 0)

        chat_map: dict[int, int] = {}
        if vis_ids:
            c_rows = (
                await session.execute(
                    select(WebChatSession.visitor_id, WebChatSession.id)
                    .where(WebChatSession.visitor_id.in_(vis_ids))
                )
            ).all()
            chat_map = {int(vid): int(sid) for vid, sid in c_rows}

        kpis = {"total": 0, "with_phone": 0, "buyers": 0, "vip": 0, "push": 0, "with_wallet": 0, "total_spent_jod": 0.0, "total_wallet_jod": 0.0}
        items: list[dict[str, Any]] = []
        changed_codes = False

        for v in visitors:
            if not v.member_code:
                await ensure_visitor_member_code(session, v)
                changed_codes = True
            st = order_stats.get(int(v.id), {"total": 0, "done": int(v.total_orders or 0), "pending": 0, "spent": float(v.total_spent_jod or 0)})
            done_cnt = max(st["done"], int(v.total_orders or 0))
            spent_jod = round(max(st["spent"], float(v.total_spent_jod or 0)), 2)
            wallet_jod = round(max(0.0, float(getattr(v, "cashback_balance_jod", 0) or 0)), 2)
            has_phone = bool(v.phone)
            has_push = bool(isinstance(v.push_subscription, dict) and v.push_subscription.get("endpoint"))

            kpis["total"] += 1
            if has_phone:
                kpis["with_phone"] += 1
            if done_cnt >= 1:
                kpis["buyers"] += 1
            if done_cnt >= 2:
                kpis["vip"] += 1
            if has_push:
                kpis["push"] += 1
            if wallet_jod > 0:
                kpis["with_wallet"] += 1
                kpis["total_wallet_jod"] += wallet_jod
            kpis["total_spent_jod"] += spent_jod

            if flt == "phone" and not has_phone:
                continue
            if flt == "buyers" and done_cnt < 1:
                continue
            if flt == "vip" and done_cnt < 2:
                continue
            if flt == "push" and not has_push:
                continue
            if flt == "no_push" and has_push:
                continue
            if flt == "wallet" and wallet_jod <= 0:
                continue
            if flt == "anon" and has_phone:
                continue

            local_phone = format_jordan_local_phone(v.phone) if v.phone else ""
            mcode = v.member_code or ""
            cname = v.customer_name or ""
            hay = f"{mcode} {cname} {v.phone or ''} {local_phone} {v.acquisition_source or ''} {v.device_type or ''}".lower()
            if q and q not in hay:
                continue

            items.append({
                "id": int(v.id),
                "member_code": mcode,
                "visitor_uid": v.visitor_uid,
                "customer_name": cname,
                "phone": v.phone or "",
                "phone_local": local_phone,
                "device": v.device_type or "mobile",
                "source": v.acquisition_source or "organic",
                "page_views": int(v.page_views or 0),
                "product_views": int(v.product_views or 0),
                "checkout_opens": int(v.checkout_opens or 0),
                "orders_total": st["total"],
                "orders_completed": done_cnt,
                "orders_pending": st["pending"],
                "total_spent_jod": spent_jod,
                "cashback_balance_jod": wallet_jod,
                "has_push": has_push,
                "chat_session_id": chat_map.get(int(v.id)),
                "restore_url": f"https://{domain}/?id={mcode}",
                "first_seen_at": v.first_seen_at.isoformat() if v.first_seen_at else "",
                "last_seen_at": v.last_seen_at.isoformat() if v.last_seen_at else "",
            })

        if changed_codes:
            await session.commit()

    kpis["total_spent_jod"] = round(kpis["total_spent_jod"], 2)
    kpis["total_wallet_jod"] = round(kpis["total_wallet_jod"], 2)
    if sort_by == "spent":
        items.sort(key=lambda x: (x["total_spent_jod"], x["orders_completed"]), reverse=True)
    elif sort_by == "wallet":
        items.sort(key=lambda x: (x["cashback_balance_jod"], x["total_spent_jod"]), reverse=True)
    elif sort_by == "orders":
        items.sort(key=lambda x: (x["orders_completed"], x["orders_total"], x["total_spent_jod"]), reverse=True)
    elif sort_by == "newest":
        items.sort(key=lambda x: x["first_seen_at"], reverse=True)
    else:
        items.sort(key=lambda x: x["last_seen_at"], reverse=True)

    return JSONResponse({"ok": True, "kpis": kpis, "customers": items})


async def admin_api_avoking_update_customer(request: Request) -> Response:
    """Admin edit customer name/phone (auto-merges duplicate browser sessions when linking a phone!)."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        vid = int(request.path_params["vid"])
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid request"}, status_code=400)

    new_name = str(body.get("customer_name") or "").strip()[:120]
    raw_phone = str(body.get("phone") or "").strip()
    has_wallet_update = "cashback_balance_jod" in body and body.get("cashback_balance_jod") not in (None, "")
    new_wallet_dec = None
    if has_wallet_update:
        try:
            new_wallet_dec = Decimal(str(body.get("cashback_balance_jod"))).quantize(Decimal("0.01"))
            if new_wallet_dec < Decimal("0.00"):
                return JSONResponse({"error": "Wallet balance cannot be negative"}, status_code=400)
        except Exception:
            return JSONResponse({"error": "Invalid wallet balance amount"}, status_code=400)

    async with Database().session() as session:
        v = (await session.execute(select(WebVisitor).where(WebVisitor.id == vid))).scalar_one_or_none()
        if v is None:
            return JSONResponse({"error": "Customer not found"}, status_code=404)

        merged = False
        if raw_phone:
            norm = normalize_jordan_phone(raw_phone)
            if not is_valid_jordan_mobile(norm):
                return JSONResponse({"error": "Enter a valid Jordan mobile (e.g. 078xxxxxxx)"}, status_code=400)
            v, merged = await link_and_merge_visitor_by_phone(session, v, norm, customer_name=new_name or None)
        else:
            v.phone = None

        if new_name:
            v.customer_name = new_name
            cs = (await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == v.id))).scalar_one_or_none()
            if cs is not None:
                cs.customer_label = new_name
        if new_wallet_dec is not None:
            v.cashback_balance_jod = new_wallet_dec
        await session.commit()
        res_mcode = v.member_code or ""
        res_phone = format_jordan_local_phone(v.phone) if v.phone else ""
        res_name = v.customer_name or ""
        res_wallet = float(v.cashback_balance_jod or 0)

    await log_audit("avoking_customer_updated", details=f"member={res_mcode} merged={merged} wallet={res_wallet:.2f}")
    return JSONResponse({
        "ok": True,
        "merged": merged,
        "member_code": res_mcode,
        "customer_name": res_name,
        "phone_local": res_phone,
        "cashback_balance_jod": round(res_wallet, 2),
    })


async def _collect_visitor_chat_media_files(session, visitor_ids: list[int]) -> list[str]:
    if not visitor_ids:
        return []
    sids = (
        await session.execute(select(WebChatSession.id).where(WebChatSession.visitor_id.in_(visitor_ids)))
    ).scalars().all()
    if not sids:
        return []
    rows = (
        await session.execute(
            select(WebChatMessage.media_filename).where(
                WebChatMessage.session_id.in_(list(sids)),
                WebChatMessage.media_filename.isnot(None),
            )
        )
    ).scalars().all()
    return [fn for fn in rows if fn]


async def admin_api_avoking_delete_customer(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        vid = int(request.path_params["vid"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "Invalid customer id"}, status_code=400)

    media_files: list[str] = []
    async with Database().session() as session:
        v = (await session.execute(select(WebVisitor).where(WebVisitor.id == vid))).scalar_one_or_none()
        if v is None:
            return JSONResponse({"error": "Customer not found"}, status_code=404)
        mcode = v.member_code or str(vid)
        media_files = await _collect_visitor_chat_media_files(session, [int(v.id)])
        await session.delete(v)
        await session.commit()
    if media_files:
        delete_chat_media_files(media_files)
    await log_audit("avoking_customer_deleted", details=f"member={mcode}")
    return JSONResponse({"ok": True})


async def admin_api_avoking_customers_bulk(request: Request) -> Response:
    """Run a single bulk action (push, close_chats, delete) across up to 200 selected AvoKing users."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    ids = [int(x) for x in (body.get("customer_ids") or []) if str(x).isdigit()][:200]
    action = str(body.get("action") or "").strip().lower()
    if not ids or action not in ("delete", "close_chats", "push"):
        return JSONResponse({"error": "Select users and a valid action"}, status_code=400)

    if action == "delete":
        media_files: list[str] = []
        deleted = 0
        async with Database().session() as session:
            visitors = (await session.execute(select(WebVisitor).where(WebVisitor.id.in_(ids)))).scalars().all()
            found_ids = [int(v.id) for v in visitors]
            media_files = await _collect_visitor_chat_media_files(session, found_ids)
            for v in visitors:
                await session.delete(v)
                deleted += 1
            await session.commit()
        if media_files:
            delete_chat_media_files(media_files)
        await log_audit("avoking_customers_bulk_delete", details=f"count={deleted}")
        return JSONResponse({"ok": True, "action": "delete", "affected": deleted})

    if action == "close_chats":
        now = datetime.now(timezone.utc)
        closed = 0
        async with Database().session() as session:
            sessions = (
                await session.execute(
                    select(WebChatSession).where(
                        WebChatSession.visitor_id.in_(ids),
                        WebChatSession.is_closed.is_(False),
                    )
                )
            ).scalars().all()
            for cs in sessions:
                cs.is_closed = True
                cs.closed_at = now
                cs.needs_attention = False
                cs.unread_admin_count = 0
                closed += 1
            await session.commit()
        await log_audit("avoking_customers_bulk_close_chats", details=f"count={closed}")
        return JSONResponse({"ok": True, "action": "close_chats", "affected": closed})

    # action == "push": send free targeted Web Push ONLY to selected visitors with active Push subscription
    title = str(body.get("title") or "").strip()[:120]
    msg_body = str(body.get("body") or "").strip()[:300]
    target_url = str(body.get("url") or "/").strip()[:200] or "/"
    save_in_app = bool(body.get("save_in_app", True))
    raw_exp = body.get("expire_hours", 72)
    try:
        expire_hours = max(0, min(720, int(raw_exp))) if raw_exp is not None and str(raw_exp).strip() != "" else 72
    except ValueError:
        expire_hours = 72
    if not title or not msg_body:
        return JSONResponse({"error": "Title and message body are required"}, status_code=400)

    sent = 0
    failed = 0
    eligible = 0
    notif_id = None
    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        pub_b64, priv_key = await ensure_vapid_keys(session)
        domain = (settings.domain or "avoking.shop").strip()
        visitors = (await session.execute(select(WebVisitor).where(WebVisitor.id.in_(ids)))).scalars().all()
        sub_visitors = [v for v in visitors if isinstance(v.push_subscription, dict) and v.push_subscription.get("endpoint")]
        eligible = len(sub_visitors)
        if sub_visitors:
            async with aiohttp.ClientSession() as http:
                for v in sub_visitors:
                    try:
                        ok_p, status_code, _ = await send_web_push(
                            http,
                            v.push_subscription,
                            title=title,
                            body=msg_body,
                            url=target_url,
                            pub_b64=pub_b64,
                            priv_key=priv_key,
                            subject=f"mailto:support@{domain}",
                        )
                        if ok_p:
                            sent += 1
                        else:
                            failed += 1
                            if status_code in (404, 410):
                                v.push_subscription = None
                    except Exception:
                        failed += 1
        if save_in_app and ids:
            nf = await create_web_notification(
                session,
                title=title,
                body=msg_body,
                badge_text="🔔 إشعار خاص لك",
                click_url=target_url,
                style="promo",
                target_scope="visitors",
                target_segment="selected",
                target_visitor_ids=ids,
                expire_hours=expire_hours,
            )
            notif_id = int(nf.id)
        await session.commit()

    await log_audit("avoking_customers_bulk_push", details=f"eligible={eligible} sent={sent} failed={failed} in_app={notif_id}")
    return JSONResponse({"ok": True, "action": "push", "eligible": eligible, "sent": sent, "failed": failed, "in_app_count": len(ids) if save_in_app else 0, "notification_id": notif_id})


async def admin_api_avoking_growth_get(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    async with Database().session() as session:
        data = await build_admin_growth_overview(session)
    return JSONResponse(data)


async def admin_api_avoking_growth_settings(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    async with Database().session() as session:
        s = await get_or_create_web_settings(session)
        if "reviews_enabled" in body:
            s.reviews_enabled = bool(body["reviews_enabled"])
        if "trust_ticker_enabled" in body:
            s.trust_ticker_enabled = bool(body["trust_ticker_enabled"])
        if "trust_ticker_texts" in body:
            raw_tt = str(body["trust_ticker_texts"] or "").strip()
            lines_tt = [ln.strip()[:90] for ln in raw_tt.splitlines() if ln.strip()][:12]
            s.trust_ticker_texts = "\n".join(lines_tt) if lines_tt else None
        if "live_purchase_popups_enabled" in body:
            s.live_purchase_popups_enabled = bool(body["live_purchase_popups_enabled"])
        if "cashback_enabled" in body:
            s.cashback_enabled = bool(body["cashback_enabled"])
        if "cashback_percent" in body:
            s.cashback_percent = max(Decimal("0"), min(Decimal("50"), _dec(body["cashback_percent"], "5.00")))
        if "referral_enabled" in body:
            s.referral_enabled = bool(body["referral_enabled"])
        if "referral_referrer_reward_jod" in body:
            s.referral_referrer_reward_jod = max(Decimal("0"), min(Decimal("50"), _dec(body["referral_referrer_reward_jod"], "0.50")))
        if "referral_friend_discount_percent" in body:
            s.referral_friend_discount_percent = max(Decimal("0"), min(Decimal("50"), _dec(body["referral_friend_discount_percent"], "5.00")))
        if "referral_min_friend_spend_jod" in body:
            s.referral_min_friend_spend_jod = max(Decimal("0"), min(Decimal("500"), _dec(body["referral_min_friend_spend_jod"], "5.00")))
        if "renewal_reminders_enabled" in body:
            s.renewal_reminders_enabled = bool(body["renewal_reminders_enabled"])
        if "renewal_remind_days_before" in body:
            s.renewal_remind_days_before = max(1, min(30, int(body["renewal_remind_days_before"] or 3)))
        if "post_followup_enabled" in body:
            s.post_followup_enabled = bool(body["post_followup_enabled"])
        if "post_followup_delay_hours" in body:
            s.post_followup_delay_hours = max(1, min(336, int(body["post_followup_delay_hours"] or 24)))
        if "post_followup_mode" in body:
            pm = str(body["post_followup_mode"] or "none").strip().lower()
            if pm in ("none", "coupon", "wallet_credit"):
                s.post_followup_mode = pm
        if "post_followup_reward_type" in body:
            rt = str(body["post_followup_reward_type"] or "percent").strip().lower()
            if rt in ("percent", "fixed"):
                s.post_followup_reward_type = rt
        if "post_followup_reward_value" in body:
            s.post_followup_reward_value = max(Decimal("0"), min(Decimal("95"), _dec(body["post_followup_reward_value"], "10.00")))
        if "post_followup_coupon_days" in body:
            s.post_followup_coupon_days = max(1, min(90, int(body["post_followup_coupon_days"] or 7)))
        if "post_followup_message" in body:
            s.post_followup_message = str(body["post_followup_message"] or "").strip()[:1200] or None
        await session.commit()
        saved = serialize_settings(s)
    await log_audit("avoking_growth_settings_updated", details=f"cb={saved['cashback_percent']}% ref={saved['referral_referrer_reward_jod']}")
    return JSONResponse({"ok": True, "settings": saved})


async def admin_api_avoking_review_create(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)
    cname = str(body.get("customer_name") or "").strip()[:80]
    pname = str(body.get("product_name") or "").strip()[:160]
    comment = str(body.get("comment") or "").strip()[:480]
    city = str(body.get("customer_city") or "عمّان").strip()[:48]
    rating = max(1, min(5, int(body.get("rating") or 5)))
    if not cname or not pname:
        return JSONResponse({"error": "Customer name and product name are required"}, status_code=400)
    async with Database().session() as session:
        rev = WebReview(
            customer_name=cname,
            customer_city=city,
            product_name=pname,
            rating=rating,
            comment=comment or None,
            is_verified_buyer=True,
            is_approved=True,
        )
        session.add(rev)
        await session.commit()
        rid = int(rev.id)
    return JSONResponse({"ok": True, "id": rid})


async def admin_api_avoking_review_moderate(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    rid = int(request.path_params["rid"])
    try:
        body = await request.json()
    except Exception:
        body = {}
    async with Database().session() as session:
        rev = await session.get(WebReview, rid)
        if not rev:
            return JSONResponse({"error": "Review not found"}, status_code=404)
        rev.is_approved = bool(body.get("is_approved", not rev.is_approved))
        await session.commit()
        st = bool(rev.is_approved)
    return JSONResponse({"ok": True, "is_approved": st})


async def admin_api_avoking_review_delete(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    rid = int(request.path_params["rid"])
    async with Database().session() as session:
        rev = await session.get(WebReview, rid)
        if not rev:
            return JSONResponse({"error": "Review not found"}, status_code=404)
        await session.delete(rev)
        await session.commit()
    return JSONResponse({"ok": True})


async def admin_api_avoking_coupon_create(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)
    code = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("code") or "").strip().upper())[:48]
    dtype = str(body.get("discount_type") or "percent").strip().lower()
    if dtype not in ("percent", "fixed"):
        dtype = "percent"
    dval = _dec(body.get("discount_value"), "10")
    max_uses = max(0, int(body.get("max_uses") or 0))
    exp_days = int(body.get("expire_days") or 0)
    desc_txt = str(body.get("description") or "").strip()[:240] or None
    if not code or dval <= 0:
        return JSONResponse({"error": "Valid coupon code and discount value required"}, status_code=400)
    if dtype == "percent" and dval > 95:
        dval = Decimal("95")

    exp_dt = (datetime.now(timezone.utc) + timedelta(days=exp_days)) if exp_days > 0 else None
    async with Database().session() as session:
        exists = (await session.execute(select(PromoCodes.id).where(func.upper(PromoCodes.code) == code))).scalar_one_or_none()
        if exists:
            return JSONResponse({"error": f"Coupon '{code}' already exists"}, status_code=400)
        p = PromoCodes(
            code=code,
            discount_type=dtype,
            discount_value=dval,
            max_uses=max_uses,
            current_uses=0,
            expires_at=exp_dt,
            description=desc_txt,
            is_active=True,
        )
        session.add(p)
        await session.commit()
    await log_audit("avoking_coupon_created", details=f"code={code} {dtype}={dval}")
    return JSONResponse({"ok": True, "code": code})


async def admin_api_avoking_coupon_toggle(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    pid = int(request.path_params["pid"])
    async with Database().session() as session:
        p = await session.get(PromoCodes, pid)
        if not p:
            return JSONResponse({"error": "Coupon not found"}, status_code=404)
        p.is_active = not bool(p.is_active)
        await session.commit()
        st = bool(p.is_active)
    return JSONResponse({"ok": True, "is_active": st})


async def admin_api_avoking_coupon_delete(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    pid = int(request.path_params["pid"])
    async with Database().session() as session:
        p = await session.get(PromoCodes, pid)
        if not p:
            return JSONResponse({"error": "Coupon not found"}, status_code=404)
        await session.delete(p)
        await session.commit()
    return JSONResponse({"ok": True})


async def admin_api_avoking_flash_sale_create(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    name = str(body.get("name") or "").strip()[:140]
    pct = _dec(body.get("discount_percent"), "10")
    if not name or pct <= 0 or pct > 95:
        return JSONResponse({"error": "Valid campaign name and discount % (1-95) required"}, status_code=400)

    scope_type = str(body.get("scope_type") or "all").strip().lower()
    if scope_type not in ("all", "categories", "products"):
        scope_type = "all"
    cat_ids = [int(x) for x in (body.get("category_ids") or []) if str(x).isdigit()]
    prod_ids = [int(x) for x in (body.get("product_ids") or []) if str(x).isdigit()]
    if scope_type == "categories" and not cat_ids:
        return JSONResponse({"error": "Select at least one category"}, status_code=400)
    if scope_type == "products" and not prod_ids:
        return JSONResponse({"error": "Select at least one product"}, status_code=400)

    min_p_raw = str(body.get("min_price") if body.get("min_price") is not None else "").strip()
    max_p_raw = str(body.get("max_price") if body.get("max_price") is not None else "").strip()
    min_price = _dec(min_p_raw, "0") if min_p_raw else None
    max_price = _dec(max_p_raw, "0") if max_p_raw else None
    if min_price is not None and min_price < 0:
        min_price = Decimal("0.00")
    if min_price is not None and max_price is not None and min_price > max_price:
        return JSONResponse({"error": "Min Price cannot be greater than Max Price"}, status_code=400)

    ends_at = None
    ends_raw = str(body.get("ends_at") or "").strip()
    if ends_raw:
        try:
            ends_at = datetime.fromisoformat(ends_raw.replace("Z", "+00:00"))
            if ends_at.tzinfo is None:
                ends_at = ends_at.replace(tzinfo=timezone.utc)
        except Exception:
            ends_at = None
    if ends_at is None:
        hrs = int(body.get("duration_hours") or 0)
        if hrs > 0:
            ends_at = datetime.now(timezone.utc) + timedelta(hours=hrs)

    stack = bool(body.get("allow_promo_stacking", False))
    send_push = bool(body.get("send_push", False))
    push_res = None
    async with Database().session() as session:
        sc = DiscountCampaign(
            name=name,
            discount_percent=pct,
            scope_type=scope_type,
            category_ids=cat_ids if scope_type == "categories" else None,
            product_ids=prod_ids if scope_type == "products" else None,
            min_price=min_price,
            max_price=max_price,
            target_channel="avoking",  # Strictly locked to AvoKing Web Store!
            allow_promo_stacking=stack,
            is_active=True,
            ends_at=ends_at,
        )
        session.add(sc)
        await session.flush()
        if send_push:
            p_title, p_body, p_url = await _build_flash_sale_push_copy(session, sc)
            push_res = await broadcast_web_push(session, title=p_title, body=p_body, url=p_url, segment="all")
            await create_web_notification(
                session,
                title=p_title,
                body=p_body,
                badge_text="🔥 فلاش سيل مفعّل الآن",
                click_url=p_url,
                style="flash_sale",
                target_scope="all",
                target_segment="all",
                expires_at=sc.ends_at,
                expire_hours=None if sc.ends_at else 72,
            )
        await session.commit()
    invalidate_sales_cache()
    await log_audit("avoking_flash_sale_created", details=f"name={name} pct={pct} scope={scope_type} ch=avoking push={bool(send_push)}")
    return JSONResponse({"ok": True, "push": push_res})


async def _build_flash_sale_push_copy(session, sc: DiscountCampaign) -> tuple[str, str, str]:
    pct_str = f"{int(sc.discount_percent)}" if sc.discount_percent == int(sc.discount_percent) else f"{float(sc.discount_percent):.1f}"
    scope_txt = "على كافة اشتراكات المتجر"
    click_url = "/?open=offers"
    if sc.scope_type == "categories" and sc.category_ids:
        c_rows = (await session.execute(select(Categories).where(Categories.id.in_(sc.category_ids)))).scalars().all()
        names = [c.name_ar or c.name for c in c_rows[:3]]
        if names:
            scope_txt = "على أقسام: " + "، ".join(names)
        if len(sc.category_ids) == 1:
            click_url = f"/?cat={sc.category_ids[0]}"
    elif sc.scope_type == "products" and sc.product_ids:
        g_rows = (await session.execute(select(Goods).where(Goods.id.in_(sc.product_ids)))).scalars().all()
        names = [g.name_ar or g.name for g in g_rows[:3]]
        if names:
            scope_txt = "على: " + "، ".join(names)
        if len(sc.product_ids) == 1:
            click_url = f"/?prod={sc.product_ids[0]}"

    end_note = ""
    if sc.ends_at:
        end_utc = sc.ends_at if sc.ends_at.tzinfo else sc.ends_at.replace(tzinfo=timezone.utc)
        rem_h = max(1, int((end_utc - datetime.now(timezone.utc)).total_seconds() // 3600))
        end_note = f" · ينتهي خلال {rem_h} ساعة ⏳" if rem_h <= 72 else f" · ينتهي {end_utc.strftime('%m/%d')} ⏳"

    raw_name = (sc.name or "").strip()
    clean_name = re.sub(rf"-?\s*{re.escape(pct_str)}\s*%", "", raw_name).strip(" -—🔥")
    if not clean_name or clean_name.lower() == "sale":
        title = f"🔥 فلاش سيل AvoKing — خصم فوري -{pct_str}%!"
    else:
        title = f"🔥 {clean_name} — خصم -{pct_str}%!"
    body = f"فلاش سيل حصري {scope_txt}{end_note} — الأسعار مخفّضة تلقائياً الآن عبر كليك CliQ!"
    return title[:120], body[:280], click_url


async def admin_api_avoking_flash_sale_notify(request: Request) -> Response:
    """1-click Push Notification broadcast built automatically from an active Flash Sale's exact details."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    sid = int(request.path_params["sid"])
    async with Database().session() as session:
        sc = await session.get(DiscountCampaign, sid)
        if sc is None:
            return JSONResponse({"ok": False, "error": "Flash sale not found"}, status_code=404)
        p_title, p_body, p_url = await _build_flash_sale_push_copy(session, sc)
        push_res = await broadcast_web_push(session, title=p_title, body=p_body, url=p_url, segment="all")
        await create_web_notification(
            session,
            title=p_title,
            body=p_body,
            badge_text="🔥 فلاش سيل مفعّل الآن",
            click_url=p_url,
            style="flash_sale",
            target_scope="all",
            target_segment="all",
            expires_at=sc.ends_at,
            expire_hours=None if sc.ends_at else 72,
        )
        await session.commit()
    await log_audit("avoking_flash_sale_push", details=f"sale={sid} sent={push_res.get('sent',0)}")
    return JSONResponse({"ok": True, "title": p_title, "body": p_body, **push_res})


async def admin_api_avoking_promo_banner_upload(request: Request) -> Response:
    """Upload a poster/banner image for the Launch Promo Popup Banner (PNG/JPG/WebP up to 4 MB)."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    from pathlib import Path as _Path
    import secrets as _secrets

    form = await request.form()
    fobj = form.get("file") or form.get("image")
    if fobj is None or not hasattr(fobj, "read"):
        return JSONResponse({"ok": False, "error": "No image uploaded"}, status_code=400)
    raw = await fobj.read()
    if not raw or len(raw) > 4 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "Image must be under 4 MB"}, status_code=400)
    ctype = str(getattr(fobj, "content_type", "") or "").lower()
    ext_map = {"image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
    ext = ext_map.get(ctype)
    if not ext:
        orig = str(getattr(fobj, "filename", "") or "").lower()
        for k in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
            if orig.endswith(k):
                ext = ".jpg" if k == ".jpeg" else k
                break
    if not ext:
        return JSONResponse({"ok": False, "error": "Unsupported image type (use PNG, JPG, or WebP)"}, status_code=400)

    out_dir = _Path(__file__).resolve().parents[2] / "data" / "avoking_promo_media"
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"promo_{_secrets.token_hex(8)}{ext}"
    (out_dir / fname).write_bytes(raw)
    return JSONResponse({"ok": True, "url": f"/api/avoking/promo-media/{fname}"})


async def admin_api_avoking_cliq_settings(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    import secrets as _secrets

    async with Database().session() as session:
        s = await get_or_create_web_settings(session)
        if "cliq_instant_enabled" in body:
            s.cliq_instant_enabled = bool(body["cliq_instant_enabled"])
        if "cliq_auto_fulfill" in body:
            s.cliq_auto_fulfill = bool(body["cliq_auto_fulfill"])
        if "cliq_unique_fils_enabled" in body:
            s.cliq_unique_fils_enabled = bool(body["cliq_unique_fils_enabled"])
        if body.get("regenerate_secret"):
            s.cliq_webhook_secret = _secrets.token_urlsafe(24)
        else:
            await ensure_cliq_webhook_secret(session, s)
        domain_clean = (s.domain or "avoking.shop").strip().replace("https://", "").replace("http://", "").split("/")[0]
        sec = s.cliq_webhook_secret or ""
        await session.commit()

    await log_audit("avoking_cliq_settings_updated", details=f"enabled={s.cliq_instant_enabled} auto_fulfill={s.cliq_auto_fulfill}")
    return JSONResponse({
        "ok": True,
        "cliq_instant_enabled": bool(s.cliq_instant_enabled),
        "cliq_auto_fulfill": bool(s.cliq_auto_fulfill),
        "cliq_unique_fils_enabled": bool(s.cliq_unique_fils_enabled),
        "webhook_secret": sec,
        "webhook_url": f"https://{domain_clean}/api/avoking/webhooks/cliq-sms?secret={sec}",
    })


async def admin_api_avoking_cliq_test_sms(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)
    raw_text = str(body.get("text") or "").strip()
    sender = str(body.get("sender") or "").strip()
    if not raw_text:
        return JSONResponse({"ok": False, "error": "Paste a sample SMS message first"}, status_code=400)
    async with Database().session() as session:
        res = await process_incoming_payment_webhook(
            session,
            raw_text=raw_text,
            sender=sender,
            source_hint="test",
            dry_run=True,
        )
    return JSONResponse(res)


async def admin_api_avoking_cliq_match_payment(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    pid = int(request.path_params["pid"])
    try:
        body = await request.json()
        oid = int(body.get("order_id"))
    except Exception:
        return JSONResponse({"ok": False, "error": "Select a valid pending order"}, status_code=400)
    async with Database().session() as session:
        res = await match_incoming_payment_to_order(session, payment_id=pid, order_id=oid)
        await session.commit()
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def admin_api_avoking_flash_sale_toggle(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    sid = int(request.path_params["sid"])
    async with Database().session() as session:
        sc = await session.get(DiscountCampaign, sid)
        if not sc:
            return JSONResponse({"error": "Campaign not found"}, status_code=404)
        sc.is_active = not bool(sc.is_active)
        await session.commit()
        st = bool(sc.is_active)
    invalidate_sales_cache()
    return JSONResponse({"ok": True, "is_active": st})


async def admin_api_avoking_flash_sale_delete(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    sid = int(request.path_params["sid"])
    async with Database().session() as session:
        sc = await session.get(DiscountCampaign, sid)
        if not sc:
            return JSONResponse({"error": "Campaign not found"}, status_code=404)
        await session.delete(sc)
        await session.commit()
    invalidate_sales_cache()
    return JSONResponse({"ok": True})


async def admin_api_avoking_renewal_remind_now(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    oid = int(request.path_params["oid"])
    async with Database().session() as session:
        order = await session.get(WebOrder, oid)
        if not order or not order.visitor_id:
            return JSONResponse({"error": "Order or visitor not found"}, status_code=404)
        vis = await session.get(WebVisitor, int(order.visitor_id))
        settings = await get_or_create_web_settings(session)
        ok = await send_visitor_web_push(
            session,
            vis,
            title=f"⏳ تذكير تجديد اشتراكك في {settings.store_name}",
            body=f"اشتراكك في {order.product_name_snapshot} قارب على الانتهاء — جدّده الآن بضغطة واحدة عبر {settings.store_name}!",
            url="/?open=orders",
            settings=settings,
        )
        if ok:
            order.renewal_notified_at = datetime.now(timezone.utc)
            await session.commit()
    if not ok:
        return JSONResponse({"ok": False, "error": "Customer does not have active Web Push enabled (use WhatsApp button)"}, status_code=400)
    return JSONResponse({"ok": True})


async def admin_api_avoking_inbox_list(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    flt = str(request.query_params.get("filter") or "all").strip().lower()
    q = str(request.query_params.get("q") or "").strip()
    async with Database().session() as session:
        data = await build_admin_inbox_list(session, filter_mode=flt, search=q)
    return JSONResponse(data)


async def admin_api_avoking_inbox_messages(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    try:
        sid = int(request.path_params["sid"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "Invalid session id"}, status_code=400)
    try:
        after_id = max(0, int(request.query_params.get("after_id") or 0))
    except ValueError:
        after_id = 0

    async with Database().session() as session:
        detail = await build_admin_thread_detail(session, sid, after_id=after_id, mark_read=True)
        if detail is None:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)
        await session.commit()
    return JSONResponse(detail)


async def admin_api_avoking_inbox_reply(request: Request) -> Response:
    """Admin WhatsApp-style reply: text, image/file attachment, AND/OR voice note recording!"""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        sid = int(request.path_params["sid"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "Invalid session id"}, status_code=400)

    ctype = (request.headers.get("content-type") or "").lower()
    text_body = ""
    media_info: dict[str, Any] | None = None
    duration_sec: int | None = None

    if "multipart/form-data" in ctype:
        form = await request.form()
        text_body = str(form.get("text") or form.get("body") or "").strip()
        forced_kind = str(form.get("media_kind") or "").strip().lower() or None
        raw_dur = form.get("duration_sec")
        if raw_dur is not None and str(raw_dur).strip():
            try:
                duration_sec = max(1, min(600, int(round(float(str(raw_dur))))))
            except ValueError:
                duration_sec = None
        file_obj = form.get("file") or form.get("audio") or form.get("attachment")
        if file_obj is not None and hasattr(file_obj, "read"):
            raw = await file_obj.read()
            if raw:
                ok_m, res_m = save_uploaded_chat_media(
                    data=raw,
                    content_type=str(getattr(file_obj, "content_type", "") or ""),
                    original_name=str(getattr(file_obj, "filename", "") or "attachment"),
                    allow_audio=True,
                    allow_files=True,
                    forced_kind=forced_kind,
                )
                if not ok_m:
                    return JSONResponse({"ok": False, "error": str(res_m)}, status_code=400)
                media_info = res_m if isinstance(res_m, dict) else None
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        text_body = str(body.get("text") or body.get("body") or "").strip()

    if not text_body and not media_info:
        return JSONResponse({"ok": False, "error": "Empty message"}, status_code=400)

    push_sent = False
    async with Database().session() as session:
        row = (
            await session.execute(
                select(WebChatSession, WebVisitor)
                .join(WebVisitor, WebVisitor.id == WebChatSession.visitor_id)
                .where(WebChatSession.id == sid)
            )
        ).first()
        if not row:
            return JSONResponse({"ok": False, "error": "Conversation not found"}, status_code=404)
        cs, vis = row

        msg = await append_chat_message(
            session,
            cs,
            sender_role="admin",
            body=text_body[:3000] if text_body else None,
            media_type=media_info["media_type"] if media_info else None,
            media_filename=media_info["media_filename"] if media_info else None,
            media_mime=media_info["media_mime"] if media_info else None,
            media_original_name=media_info["media_original_name"] if media_info else None,
            media_duration_sec=duration_sec if (media_info and media_info["media_type"] == "audio") else None,
        )
        set_admin_typing(sid, False)
        msg_dict = serialize_chat_message(msg)
        preview = cs.last_message_preview or text_body or "رسالة جديدة"
        push_sent = await notify_visitor_admin_reply_push(session, vis, preview)
        await session.commit()

    return JSONResponse({"ok": True, "message": msg_dict, "mode": "human", "push_sent": push_sent})


async def admin_api_avoking_inbox_typing(request: Request) -> Response:
    """Broadcast lightweight live Admin typing indicator to customer storefront."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        sid = int(request.path_params["sid"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "Invalid session id"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        body = {}
    set_admin_typing(sid, bool(body.get("typing", True)))
    return JSONResponse({"ok": True})


async def admin_api_avoking_inbox_summarize(request: Request) -> Response:
    """Generate/refresh the AI customer story & issue summary for Admin support handoff."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        sid = int(request.path_params["sid"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "Invalid session id"}, status_code=400)

    async with Database().session() as session:
        summary = await refresh_session_ai_summary(session, sid)
        if summary is None:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)
        await session.commit()
    return JSONResponse({"ok": True, "ai_summary": summary})


async def admin_api_avoking_inbox_mode(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        sid = int(request.path_params["sid"])
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid request"}, status_code=400)

    async with Database().session() as session:
        row = (
            await session.execute(
                select(WebChatSession, WebVisitor)
                .join(WebVisitor, WebVisitor.id == WebChatSession.visitor_id)
                .where(WebChatSession.id == sid)
            )
        ).first()
        if not row:
            return JSONResponse({"error": "Not found"}, status_code=404)
        cs, vis = row
        if body.get("mode") in ("ai", "human"):
            cs.mode = str(body["mode"])
        if "needs_attention" in body:
            cs.needs_attention = bool(body["needs_attention"])
        if "is_closed" in body:
            closed_flag = bool(body["is_closed"])
            cs.is_closed = closed_flag
            if closed_flag:
                cs.closed_at = datetime.now(timezone.utc)
                cs.needs_attention = False
                cs.unread_admin_count = 0
            else:
                cs.closed_at = None
        if body.get("customer_label") is not None:
            lbl = str(body.get("customer_label") or "").strip()[:120]
            if lbl:
                cs.customer_label = lbl
                vis.customer_name = lbl
        await session.commit()
        return JSONResponse({
            "ok": True,
            "mode": cs.mode,
            "is_closed": bool(cs.is_closed),
            "needs_attention": bool(cs.needs_attention),
            "customer_label": cs.customer_label or "",
        })


async def admin_api_avoking_inbox_delete(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        sid = int(request.path_params["sid"])
    except (KeyError, ValueError):
        return JSONResponse({"error": "Invalid session id"}, status_code=400)

    async with Database().session() as session:
        cs = (await session.execute(select(WebChatSession).where(WebChatSession.id == sid))).scalar_one_or_none()
        if not cs:
            return JSONResponse({"error": "Not found"}, status_code=404)
        fnames = [
            fn
            for fn in (
                await session.execute(
                    select(WebChatMessage.media_filename).where(
                        WebChatMessage.session_id == sid,
                        WebChatMessage.media_filename.isnot(None),
                    )
                )
            ).scalars().all()
            if fn
        ]
        await session.delete(cs)
        await session.commit()
    delete_chat_media_files(fnames)
    return JSONResponse({"ok": True})


async def admin_api_avoking_inbox_start(request: Request) -> Response:
    """Admin-initiated internal live chat: open or create a WebChatSession for ANY visitor or order!"""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}

    raw_vid = body.get("visitor_id")
    raw_oid = body.get("order_id")
    ctx_source = str(body.get("context") or "orders").strip().lower()
    vid = int(raw_vid) if str(raw_vid or "").isdigit() else None
    oid = int(raw_oid) if str(raw_oid or "").isdigit() else None

    async with Database().session() as session:
        vis: WebVisitor | None = None
        ref_order: WebOrder | None = None
        if oid is not None:
            ref_order = await session.get(WebOrder, oid)
        if vid is not None:
            vis = await session.get(WebVisitor, vid)
        if vis is None and ref_order is not None:
            if ref_order.visitor_id is not None:
                vis = await session.get(WebVisitor, int(ref_order.visitor_id))
            elif ref_order.customer_phone:
                vis = (
                    await session.execute(
                        select(WebVisitor)
                        .where(WebVisitor.phone == ref_order.customer_phone)
                        .order_by(WebVisitor.last_seen_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
        if vis is None:
            return JSONResponse(
                {"ok": False, "error": "لا يوجد ملف زائر مرتبط بهذا الطلب لبدء محادثة داخلية"},
                status_code=404,
            )

        # Only attach order details when initiated from Web Orders or Customer Segments (from Customers: clean warm welcome!)
        if ref_order is None and ctx_source != "customers":
            ref_order = (
                await session.execute(
                    select(WebOrder)
                    .where(WebOrder.visitor_id == vis.id, WebOrder.status == "pending_whatsapp")
                    .order_by(WebOrder.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if ref_order is None:
                ref_order = (
                    await session.execute(
                        select(WebOrder)
                        .where(WebOrder.visitor_id == vis.id, WebOrder.status != "cancelled")
                        .order_by(WebOrder.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()

        cs = await get_or_create_chat_session(session, vis)
        cs.mode = "human"
        cs.is_closed = False
        if not cs.last_message_at:
            cs.last_message_at = datetime.now(timezone.utc)
        await session.commit()

        raw_name = (vis.customer_name or (ref_order.customer_name if ref_order else "") or "").strip()
        is_generic = (not raw_name) or raw_name.lower().startswith(("id-", "زائر", "visitor", "guest"))
        hi_name = f" يا {raw_name.split()[0]}" if not is_generic else ""
        if ctx_source == "customers" or ref_order is None:
            suggested_greeting = f"أهلاً{hi_name} 🥑👑 نورت متجر AvoKing! كيف بقدر أساعدك اليوم؟"
        elif ref_order.status == "pending_whatsapp":
            suggested_greeting = f"مرحباً{hi_name} 👋 بخصوص طلبك #{ref_order.public_id} ({ref_order.product_name_snapshot}) — نحن جاهزين لمساعدتك وتفعيل اشتراكك فوراً ✨"
        else:
            suggested_greeting = f"أهلاً{hi_name} 🥑✨ بخصوص طلبك #{ref_order.public_id} ({ref_order.product_name_snapshot}) — كيف بقدر أساعدك اليوم؟"

        has_push = bool(isinstance(vis.push_subscription, dict) and vis.push_subscription.get("endpoint"))
        return JSONResponse({
            "ok": True,
            "session_id": int(cs.id),
            "visitor_id": int(vis.id),
            "member_code": vis.member_code or "",
            "customer_label": cs.customer_label or vis.customer_name or vis.member_code or f"ID-{vis.id}",
            "has_push": has_push,
            "suggested_greeting": suggested_greeting,
        })


async def admin_api_avoking_inbox_broadcast(request: Request) -> Response:
    """Broadcast 1 internal Assistant chat message to multiple selected customers/orders (+ optional Push & Offers card!)."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    raw_text = str(body.get("text") or "").strip()[:2500]
    if not raw_text:
        return JSONResponse({"ok": False, "error": "يرجى كتابة نص الرسالة أولاً"}, status_code=400)

    raw_vids = [int(x) for x in (body.get("visitor_ids") or []) if str(x).isdigit()]
    raw_oids = [int(x) for x in (body.get("order_ids") or []) if str(x).isdigit()]
    send_push = bool(body.get("send_push", True))
    also_offers = bool(body.get("also_in_app_offer", False))
    try:
        expire_hours = max(0, min(720, int(body.get("expire_hours") or 72)))
    except ValueError:
        expire_hours = 72

    sent_chats = 0
    push_sent = 0
    async with Database().session() as session:
        vid_set: set[int] = set(raw_vids)
        order_prod_by_vid: dict[int, str] = {}
        if raw_oids:
            ords = (await session.execute(select(WebOrder).where(WebOrder.id.in_(raw_oids)))).scalars().all()
            for o in ords:
                if o.visitor_id is not None:
                    v_id = int(o.visitor_id)
                    vid_set.add(v_id)
                    order_prod_by_vid.setdefault(v_id, o.product_name_snapshot or "")
        if not vid_set:
            return JSONResponse({"ok": False, "error": "لا يوجد مستخدمون محددون لديهم ملف متجر"}, status_code=400)

        visitors = (await session.execute(select(WebVisitor).where(WebVisitor.id.in_(sorted(vid_set))))).scalars().all()
        if not visitors:
            return JSONResponse({"ok": False, "error": "لم يتم العثور على المستخدمين المحددين"}, status_code=404)

        # Look up latest product name per visitor if {product} token is used
        if "{product}" in raw_text:
            latest_ords = (
                await session.execute(
                    select(WebOrder.visitor_id, WebOrder.product_name_snapshot)
                    .where(WebOrder.visitor_id.in_([int(v.id) for v in visitors]))
                    .order_by(WebOrder.created_at.desc())
                )
            ).all()
            for l_vid, l_pname in latest_ords:
                if l_vid is not None:
                    order_prod_by_vid.setdefault(int(l_vid), l_pname or "")

        delivered_vids: list[int] = []
        for vis in visitors:
            v_id = int(vis.id)
            raw_nm = (vis.customer_name or "").strip()
            clean_nm = raw_nm.split()[0] if (raw_nm and not raw_nm.lower().startswith(("id-", "زائر", "visitor", "guest"))) else "غالي"
            prod_nm = order_prod_by_vid.get(v_id) or "اشتراكات AvoKing"
            personal_txt = raw_text.replace("{name}", clean_nm).replace("{product}", prod_nm)

            cs = await get_or_create_chat_session(session, vis)
            cs.is_closed = False
            await append_chat_message(session, cs, sender_role="admin", body=personal_txt)
            sent_chats += 1
            delivered_vids.append(v_id)
            if send_push:
                ok_p = await notify_visitor_admin_reply_push(session, vis, personal_txt[:180])
                if ok_p:
                    push_sent += 1

        if also_offers and delivered_vids:
            await create_web_notification(
                session,
                title="💬 رسالة خاصة من فريق AvoKing",
                body=raw_text.replace("{name}", "").replace("{product}", "اشتراكك")[:500],
                badge_text="💬 رسالة من الدعم",
                click_url="/?open=ai",
                style="info",
                target_scope="visitors",
                target_segment="chat_broadcast",
                target_visitor_ids=delivered_vids,
                expire_hours=expire_hours,
            )

        await session.commit()

    await log_audit("avoking_inbox_broadcast", details=f"chats={sent_chats} push={push_sent}")
    return JSONResponse({"ok": True, "sent_chats": sent_chats, "push_sent": push_sent, "total_visitors": len(delivered_vids)})


async def admin_api_avoking_spin_settings(request: Request) -> Response:
    """Save Apple Liquid Glass Viral Spin & Win («لف واربح») config & weighted prize slices."""
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    from bot.misc.services.avoking_spin import build_admin_spin_overview, normalize_spin_prizes

    async with Database().session() as session:
        s = await get_or_create_web_settings(session)
        if "enabled" in body:
            s.spin_enabled = bool(body["enabled"])
        if "title" in body:
            s.spin_title = str(body["title"] or "").strip()[:140] or None
        if "subtitle" in body:
            s.spin_subtitle = str(body["subtitle"] or "").strip()[:240] or None
        if "show_floating_btn" in body:
            s.spin_show_floating_btn = bool(body["show_floating_btn"])
        if "require_phone" in body:
            s.spin_require_phone = bool(body["require_phone"])
        if "cooldown_hours" in body:
            try:
                s.spin_cooldown_hours = max(0, min(720, int(body["cooldown_hours"])))
            except (TypeError, ValueError):
                pass
        if "max_bonus_spins_per_day" in body:
            try:
                s.spin_max_bonus_spins_per_day = max(0, min(20, int(body["max_bonus_spins_per_day"])))
            except (TypeError, ValueError):
                pass
        if "prizes" in body and isinstance(body["prizes"], list):
            s.spin_prizes = normalize_spin_prizes(body["prizes"])
        await session.commit()
        ov = await build_admin_spin_overview(session, s)

    await log_audit("avoking_spin_settings_updated", details=f"enabled={ov['enabled']} slices={len(ov['prizes'])}")
    return JSONResponse({"ok": True, "spin": ov})


async def admin_api_avoking_notification_delete(request: Request) -> Response:
    if not _check_admin_auth(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    if not _check_csrf(request):
        return JSONResponse({"error": "Invalid CSRF token"}, status_code=403)
    nid = int(request.path_params["nid"])
    async with Database().session() as session:
        nf = await session.get(WebNotification, nid)
        if not nf:
            return JSONResponse({"error": "Notification not found"}, status_code=404)
        await session.delete(nf)
        await session.commit()
    return JSONResponse({"ok": True})


avoking_admin_api_routes = [
    Route("/admin/avoking/preview", admin_avoking_preview, methods=["GET"]),
    Route("/admin/api/avoking/intelligence", admin_api_avoking_intelligence, methods=["GET"]),
    Route("/admin/api/avoking/campaigns", admin_api_avoking_create_campaign, methods=["POST"]),
    Route("/admin/api/avoking/campaigns/{cid:int}", admin_api_avoking_delete_campaign, methods=["DELETE"]),
    Route("/admin/api/avoking/catalog", admin_api_avoking_catalog, methods=["GET"]),
    Route("/admin/api/avoking/categories/reorder", admin_api_avoking_reorder_categories, methods=["POST"]),
    Route("/admin/api/avoking/category/{cid:int}", admin_api_avoking_update_category, methods=["POST"]),
    Route("/admin/api/avoking/product/{gid:int}", admin_api_avoking_update_product, methods=["POST"]),
    Route("/admin/api/avoking/products/bulk", admin_api_avoking_bulk_products, methods=["POST"]),
    Route("/admin/api/avoking/localize-all", admin_api_avoking_localize_all, methods=["POST"]),
    Route("/admin/api/avoking/orders", admin_api_avoking_orders, methods=["GET"]),
    Route("/admin/api/avoking/orders/bulk", admin_api_avoking_orders_bulk, methods=["POST"]),
    Route("/admin/api/avoking/orders/{oid:int}/status", admin_api_avoking_order_status, methods=["POST"]),
    Route("/admin/api/avoking/orders/{oid:int}/fulfill", admin_api_avoking_fulfill_order, methods=["POST"]),
    Route("/admin/api/avoking/orders/{oid:int}/deliver-invite", admin_api_avoking_deliver_invite, methods=["POST"]),
    Route("/admin/api/avoking/orders/{oid:int}", admin_api_avoking_delete_order, methods=["DELETE"]),
    Route("/admin/api/avoking/customers", admin_api_avoking_customers, methods=["GET"]),
    Route("/admin/api/avoking/customers/bulk", admin_api_avoking_customers_bulk, methods=["POST"]),
    Route("/admin/api/avoking/customers/{vid:int}", admin_api_avoking_update_customer, methods=["POST"]),
    Route("/admin/api/avoking/customers/{vid:int}", admin_api_avoking_delete_customer, methods=["DELETE"]),
    Route("/admin/api/avoking/growth", admin_api_avoking_growth_get, methods=["GET"]),
    Route("/admin/api/avoking/growth/settings", admin_api_avoking_growth_settings, methods=["POST"]),
    Route("/admin/api/avoking/spin/settings", admin_api_avoking_spin_settings, methods=["POST"]),
    Route("/admin/api/avoking/reviews", admin_api_avoking_review_create, methods=["POST"]),
    Route("/admin/api/avoking/reviews/{rid:int}", admin_api_avoking_review_moderate, methods=["POST"]),
    Route("/admin/api/avoking/reviews/{rid:int}", admin_api_avoking_review_delete, methods=["DELETE"]),
    Route("/admin/api/avoking/coupons", admin_api_avoking_coupon_create, methods=["POST"]),
    Route("/admin/api/avoking/coupons/{pid:int}/toggle", admin_api_avoking_coupon_toggle, methods=["POST"]),
    Route("/admin/api/avoking/coupons/{pid:int}", admin_api_avoking_coupon_delete, methods=["DELETE"]),
    Route("/admin/api/avoking/flash-sales", admin_api_avoking_flash_sale_create, methods=["POST"]),
    Route("/admin/api/avoking/flash-sales/{sid:int}/toggle", admin_api_avoking_flash_sale_toggle, methods=["POST"]),
    Route("/admin/api/avoking/flash-sales/{sid:int}/notify", admin_api_avoking_flash_sale_notify, methods=["POST"]),
    Route("/admin/api/avoking/flash-sales/{sid:int}", admin_api_avoking_flash_sale_delete, methods=["DELETE"]),
    Route("/admin/api/avoking/promo-banner/upload", admin_api_avoking_promo_banner_upload, methods=["POST"]),
    Route("/admin/api/avoking/cliq/settings", admin_api_avoking_cliq_settings, methods=["POST"]),
    Route("/admin/api/avoking/cliq/test-sms", admin_api_avoking_cliq_test_sms, methods=["POST"]),
    Route("/admin/api/avoking/cliq/payments/{pid:int}/match", admin_api_avoking_cliq_match_payment, methods=["POST"]),
    Route("/admin/api/avoking/renewals/{oid:int}/remind", admin_api_avoking_renewal_remind_now, methods=["POST"]),
    Route("/admin/api/avoking/push/broadcast", admin_api_avoking_push_broadcast, methods=["POST"]),
    Route("/admin/api/avoking/notifications/{nid:int}", admin_api_avoking_notification_delete, methods=["DELETE"]),
    Route("/admin/api/avoking/ai/test", admin_api_avoking_ai_test, methods=["POST"]),
    Route("/admin/api/avoking/settings", admin_api_avoking_get_settings, methods=["GET"]),
    Route("/admin/api/avoking/settings", admin_api_avoking_save_settings, methods=["POST"]),
    Route("/admin/api/avoking/inbox", admin_api_avoking_inbox_list, methods=["GET"]),
    Route("/admin/api/avoking/inbox/start", admin_api_avoking_inbox_start, methods=["POST"]),
    Route("/admin/api/avoking/inbox/broadcast", admin_api_avoking_inbox_broadcast, methods=["POST"]),
    Route("/admin/api/avoking/inbox/{sid:int}/messages", admin_api_avoking_inbox_messages, methods=["GET"]),
    Route("/admin/api/avoking/inbox/{sid:int}/reply", admin_api_avoking_inbox_reply, methods=["POST"]),
    Route("/admin/api/avoking/inbox/{sid:int}/typing", admin_api_avoking_inbox_typing, methods=["POST"]),
    Route("/admin/api/avoking/inbox/{sid:int}/summarize", admin_api_avoking_inbox_summarize, methods=["POST"]),
    Route("/admin/api/avoking/inbox/{sid:int}/mode", admin_api_avoking_inbox_mode, methods=["POST"]),
    Route("/admin/api/avoking/inbox/{sid:int}", admin_api_avoking_inbox_delete, methods=["DELETE"]),
]
