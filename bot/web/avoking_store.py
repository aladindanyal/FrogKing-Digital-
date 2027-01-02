"""Public AvoKing Jordan Web Storefront routes, PWA assets, and strict Host-based isolation middleware.

When a request arrives with Host matching `avoking.shop` (or configured WebStoreSettings.domain /
AVOKING_DOMAINS env), ONLY AvoKing storefront pages, PWA manifests, AvoKing icons, and `/api/avoking/*`
endpoints are served. All FrogKing / Telegram / Admin routes return 404 on the AvoKing domain so both
brands remain 100% isolated.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from bot.database.main import Database
from bot.database.models.main import (
    DigitalSupplierProduct,
    Goods,
    WebChatMessage,
    WebChatSession,
    WebOrder,
    WebProductConfig,
    WebRestockAlert,
    WebReview,
    WebStoreSettings,
    WebVisitor,
)
from bot.misc.services.avoking_ai import answer_avoking_assistant
from bot.misc.services.avoking_cliq import (
    claim_order_payment_by_customer,
    ensure_cliq_webhook_secret,
    process_incoming_payment_webhook,
)
from bot.misc.services.avoking_growth import (
    bind_visitor_referral_if_eligible,
    build_public_trust_and_reviews,
    build_visitor_loyalty_payload,
    load_visitor_notifications,
)
from bot.misc.services.avoking_spin import (
    build_visitor_spin_status,
    execute_visitor_spin,
    hash_client_ip,
)
from bot.misc.services.avoking_chat import (
    append_chat_message,
    extract_customer_name_from_message,
    get_or_create_chat_session,
    is_admin_typing,
    load_ai_history_from_db,
    maybe_update_customer_name,
    resolve_chat_media_path,
    save_uploaded_chat_media,
    serialize_chat_message,
)
from bot.misc.services.avoking_push import ensure_vapid_keys
from bot.misc.services.avoking_service import (
    build_ai_live_web_context,
    build_public_storefront_catalog,
    compute_product_jod_pricing,
    confirm_web_order_invite_by_customer,
    create_web_order,
    ensure_visitor_member_code,
    extract_jordan_phone_from_text,
    format_jordan_local_phone,
    get_eligible_recovery_offer,
    get_or_create_web_settings,
    link_and_merge_visitor_by_phone,
    load_visitor_visible_orders,
    normalize_jordan_phone,
    normalize_member_code,
    record_checkout_intent,
    restore_visitor_by_identifier,
    serialize_settings,
    upsert_web_visitor,
    validate_web_coupon,
)
from bot.misc.services.sale_service import get_active_sales_context

logger = logging.getLogger(__name__)

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "avoking_storefront.html"
_ASSETS_DIR = Path(__file__).resolve().parents[2] / "assets"

_DOMAIN_CACHE_TTL = 30.0
_cached_domains: set[str] = {"avoking.shop", "www.avoking.shop"}
_cached_domains_at: float = 0.0

_SHELL_CACHE_TTL = 20.0
_cached_template_src: str = ""
_cached_template_mtime: float = 0.0
_cached_boot_settings: dict[str, Any] | None = None
_cached_boot_settings_at: float = 0.0


def invalidate_avoking_domain_cache() -> None:
    global _cached_domains_at, _cached_boot_settings_at
    _cached_domains_at = 0.0
    _cached_boot_settings_at = 0.0


def _read_storefront_template_cached() -> str:
    global _cached_template_src, _cached_template_mtime
    if not _TEMPLATE_PATH.exists():
        return ""
    mtime = _TEMPLATE_PATH.stat().st_mtime
    if not _cached_template_src or mtime != _cached_template_mtime:
        _cached_template_src = _TEMPLATE_PATH.read_text(encoding="utf-8")
        _cached_template_mtime = mtime
    return _cached_template_src


async def _get_cached_boot_settings() -> dict[str, Any]:
    global _cached_boot_settings, _cached_boot_settings_at
    now_mono = time.monotonic()
    if _cached_boot_settings is not None and (now_mono - _cached_boot_settings_at) < _SHELL_CACHE_TTL:
        return _cached_boot_settings
    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        pub_vapid, _ = await ensure_vapid_keys(session)
        s_dict = serialize_settings(settings)
        s_dict["vapid_public_key"] = pub_vapid
        await session.commit()
    _cached_boot_settings = s_dict
    _cached_boot_settings_at = now_mono
    return s_dict


def _parse_host(request: Request) -> str:
    raw = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
    if ":" in raw:
        raw = raw.split(":", 1)[0]
    return raw


async def get_avoking_domains() -> set[str]:
    global _cached_domains, _cached_domains_at
    now_mono = time.monotonic()
    if _cached_domains_at > 0 and (now_mono - _cached_domains_at) < _DOMAIN_CACHE_TTL:
        return _cached_domains

    domains: set[str] = {"avoking.shop", "www.avoking.shop"}
    env_raw = os.getenv("AVOKING_DOMAINS", "")
    for part in env_raw.split(","):
        clean = part.strip().lower().lstrip(".")
        if clean:
            domains.add(clean)
            if not clean.startswith("www."):
                domains.add(f"www.{clean}")

    try:
        async with Database().session() as session:
            row = (await session.execute(select(WebStoreSettings.domain).where(WebStoreSettings.id == 1))).scalar_one_or_none()
            if row:
                clean = str(row).strip().lower().replace("https://", "").replace("http://", "").split("/")[0]
                if clean:
                    domains.add(clean)
                    if not clean.startswith("www."):
                        domains.add(f"www.{clean}")
    except Exception:
        pass

    _cached_domains = domains
    _cached_domains_at = now_mono
    return domains


async def is_avoking_host(request: Request) -> bool:
    host = _parse_host(request)
    if not host:
        return False
    domains = await get_avoking_domains()
    return host in domains


def _serve_asset(filename: str, media_type: str, max_age: int = 86400) -> Response:
    target = (_ASSETS_DIR / filename).resolve()
    if not target.exists() or not target.is_file():
        return Response(status_code=404)
    return FileResponse(target, media_type=media_type, headers={"Cache-Control": f"public, max-age={max_age}"})


def _get_or_issue_visitor_uid(request: Request, body: dict[str, Any] | None = None) -> tuple[str, bool]:
    uid = ""
    if isinstance(body, dict) and body.get("visitor_uid"):
        uid = str(body.get("visitor_uid") or "").strip()
    if not uid:
        uid = str(request.cookies.get("avk_vid") or "").strip()
    if not uid or len(uid) < 8:
        return secrets.token_hex(16), True
    return uid[:64], False


def _attach_vid_cookie(response: Response, uid: str, request: Request) -> Response:
    is_https = (request.headers.get("x-forwarded-proto") == "https") or (request.url.scheme == "https")
    response.set_cookie(
        key="avk_vid",
        value=uid,
        max_age=365 * 24 * 3600,
        httponly=False,
        samesite="lax",
        secure=is_https,
        path="/",
    )
    return response


async def render_avoking_storefront(request: Request, *, preview_mode: bool = False) -> Response:
    html_src = _read_storefront_template_cached()
    if not html_src:
        return HTMLResponse("<h1>AvoKing Jordan</h1>", status_code=200)

    s_dict = await _get_cached_boot_settings()

    if not s_dict["is_live"] and not preview_mode:
        maint_html = (
            "<!DOCTYPE html><html lang='ar' dir='rtl'><head><meta charset='UTF-8'/>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'/>"
            f"<title>{s_dict['store_name']} — صيانة سريعة</title>"
            "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
            "font-family:system-ui,-apple-system,sans-serif;background:linear-gradient(160deg,#f5f7f3,#ebeee8);color:#1d1d1f;}"
            ".c{background:rgba(255,255,255,.78);backdrop-filter:blur(28px);border:1px solid #fff;border-radius:30px;"
            "padding:38px 28px;text-align:center;max-width:380px;width:90%;box-shadow:0 24px 60px -20px rgba(34,74,16,.16);}"
            "img{width:84px;height:84px;object-fit:contain;filter:drop-shadow(0 8px 12px rgba(46,92,24,.15));}"
            "a{display:inline-block;margin-top:18px;padding:11px 22px;border-radius:999px;background:linear-gradient(180deg,#38cf5f,#1a8336);"
            "color:#fff;text-decoration:none;font-weight:800;font-size:14px;}</style></head><body><div class='c'>"
            "<img src='/avoking-logo.png' alt='AvoKing'/>"
            f"<h2 style='margin:12px 0 6px'>{s_dict['store_name']}</h2>"
            "<p style='color:#6e6e73;font-size:14px;line-height:1.6'>نقوم بتحديثات سريعة على المتجر الآن، نعود خلال دقائق!</p>"
            f"<a href='https://wa.me/{s_dict['whatsapp_number']}'>💬 تواصل معنا عبر واتساب</a>"
            "</div></body></html>"
        )
        return HTMLResponse(maint_html, status_code=200)

    boot_config = {
        "store_name": s_dict["store_name"],
        "tagline": s_dict["tagline"],
        "default_theme": s_dict["default_theme"],
        "default_product_layout": s_dict["default_product_layout"],
        "icon_motion_enabled": s_dict["icon_motion_enabled"],
        "meta_pixel_id": s_dict["meta_pixel_id"],
        "tiktok_pixel_id": s_dict["tiktok_pixel_id"],
        "snap_pixel_id": s_dict["snap_pixel_id"],
        "vapid_public_key": s_dict["vapid_public_key"],
        "preview_mode": preview_mode,
    }
    html_out = html_src.replace("__AVOKING_BOOT_JSON__", json.dumps(boot_config, ensure_ascii=False))
    html_out = html_out.replace("__AVOKING_TITLE__", f"{s_dict['store_name']} — {s_dict['tagline']}")

    uid, _ = _get_or_issue_visitor_uid(request)
    resp = HTMLResponse(html_out, headers={"Cache-Control": "no-cache"})
    return _attach_vid_cookie(resp, uid, request)


async def avoking_manifest(request: Request) -> Response:
    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        name = settings.store_name or "AvoKing"
        tagline = settings.tagline or "الأردن · تسليم رقمي فوري"

    manifest = {
        "id": "/",
        "name": f"{name} — {tagline}",
        "short_name": name,
        "description": "متجر الاشتراكات الرقمية والذكاء الاصطناعي في الأردن بتسليم فوري عبر كليك CliQ وزين كاش.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f3f5f0",
        "theme_color": "#f3f5f0",
        "dir": "rtl",
        "lang": "ar",
        "icons": [
            {"src": "/avoking-icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/avoking-icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return Response(
        content=json.dumps(manifest, ensure_ascii=False),
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


async def avoking_sw(request: Request) -> Response:
    sw_js = """
const CACHE_NAME = 'avk-assets-v4';
const PRECACHE = ['/avoking-logo.png', '/avoking-favicon.png', '/avoking-icon-192.png'];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE_NAME).then((c) => c.addAll(PRECACHE).catch(() => {})).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith('/api/')) return;
  if (PRECACHE.includes(url.pathname)) {
    event.respondWith(
      caches.match(req).then((cached) => cached || fetch(req).then((res) => {
        if (res && res.ok) { const cl = res.clone(); caches.open(CACHE_NAME).then((c) => c.put(req, cl)); }
        return res;
      }))
    );
  }
});

self.addEventListener('push', (event) => {
  let data = { title: 'AvoKing 🥑👑', body: 'عرض فلاش سيل جديد بانتظارك!', url: '/' };
  try { if (event.data) data = Object.assign(data, event.data.json()); } catch (e) {}
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/avoking-icon-192.png',
      badge: '/avoking-favicon.png',
      vibrate: [180, 70, 180],
      renotify: true,
      tag: 'avk-push-' + (Date.now() % 100000),
      data: { url: data.url || '/' }
    })
  );
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const target = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((list) => {
      for (const client of list) {
        if (client.url.startsWith(self.location.origin) && 'focus' in client) {
          client.navigate(target).catch(() => {});
          return client.focus();
        }
      }
      return self.clients.openWindow(target);
    })
  );
});
""".strip()
    return Response(
        content=sw_js,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


async def _ensure_avoking_api_allowed(request: Request) -> bool:
    if await is_avoking_host(request):
        return True
    try:
        if request.session.get("authenticated"):
            return True
    except Exception:
        pass
    return False


async def api_avoking_bootstrap(request: Request) -> Response:
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    uid, _ = _get_or_issue_visitor_uid(request)
    ref_code = request.query_params.get("ref") or request.query_params.get("utm_campaign") or None
    utm_source = request.query_params.get("utm_source") or None
    utm_medium = request.query_params.get("utm_medium") or None
    utm_campaign = request.query_params.get("utm_campaign") or None
    magic_id = (request.query_params.get("id") or request.query_params.get("member") or "").strip()
    ua = (request.headers.get("user-agent") or "").lower()
    device = "mobile" if any(k in ua for k in ("iphone", "android", "mobile", "ipad")) else "desktop"

    restored_from_link = False
    async with Database().session() as session:
        visitor = await upsert_web_visitor(
            session,
            visitor_uid=uid,
            ref_code=ref_code,
            utm_source=utm_source,
            utm_medium=utm_medium,
            utm_campaign=utm_campaign,
            referrer=request.headers.get("referer"),
            device_type=device,
            event_type="pageview",
        )
        # Magic Restore Link support: https://avoking.shop/?id=ID-7429
        if magic_id and normalize_member_code(magic_id):
            ok_r, target_v, merged_r, _ = await restore_visitor_by_identifier(session, visitor, magic_id)
            if ok_r:
                visitor = target_v
                restored_from_link = True
        member_code = await ensure_visitor_member_code(session, visitor)
        if ref_code:
            await bind_visitor_referral_if_eligible(session, visitor, ref_code)
        catalog = await build_public_storefront_catalog(session)
        settings = await get_or_create_web_settings(session)
        pub_vapid, _ = await ensure_vapid_keys(session)
        catalog["settings"]["vapid_public_key"] = pub_vapid
        recovery = await get_eligible_recovery_offer(session, visitor, settings)

        # Return customer-visible orders (auto-cancelling expired pending orders & hiding cancelled ones)
        recent_orders = await load_visitor_visible_orders(session, visitor, settings)
        loyalty_data = await build_visitor_loyalty_payload(session, visitor, settings)
        trust_data = await build_public_trust_and_reviews(session, settings)
        # Include visitor's unread Live Inbox reply count & chat mode
        chat_sess = (
            await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == visitor.id))
        ).scalar_one_or_none()
        unread_chat = int(chat_sess.unread_customer_count or 0) if chat_sess else 0
        chat_mode = chat_sess.mode if chat_sess else "ai"
        in_app_notifications = await load_visitor_notifications(session, visitor)
        spin_status = await build_visitor_spin_status(session, visitor, settings)
        await session.commit()

    payload = {
        "visitor_uid": visitor.visitor_uid,
        "member_code": member_code,
        "visitor_phone": format_jordan_local_phone(visitor.phone) if visitor.phone else "",
        "visitor_name": visitor.customer_name or "",
        "has_push_subscription": bool(isinstance(visitor.push_subscription, dict) and visitor.push_subscription.get("endpoint")),
        "restored_from_link": restored_from_link,
        "unread_chat_count": unread_chat,
        "chat_mode": chat_mode,
        "recovery_offer": recovery,
        "recent_orders": recent_orders,
        "loyalty": loyalty_data,
        "trust_and_reviews": trust_data,
        "notifications": in_app_notifications,
        "spin": spin_status,
        **catalog,
    }
    resp = JSONResponse(payload)
    return _attach_vid_cookie(resp, visitor.visitor_uid, request)


async def api_avoking_track(request: Request) -> Response:
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        body = {}

    uid, _ = _get_or_issue_visitor_uid(request, body)
    ev = str(body.get("event") or "pageview").strip().lower()
    goods_id = body.get("goods_id")
    quantity = int(body.get("quantity") or 1)

    async with Database().session() as session:
        visitor = await upsert_web_visitor(
            session,
            visitor_uid=uid,
            ref_code=body.get("ref"),
            event_type=ev if ev in ("pageview", "product_view", "checkout_open") else "pageview",
        )
        if ev == "checkout_open" and goods_id:
            try:
                gid = int(goods_id)
                goods = (await session.execute(select(Goods).where(Goods.id == gid))).scalar_one_or_none()
                if goods:
                    settings = await get_or_create_web_settings(session)
                    active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
                    dsp = (await session.execute(select(DigitalSupplierProduct).where(DigitalSupplierProduct.goods_id == gid))).scalar_one_or_none()
                    wcfg = (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id == gid))).scalar_one_or_none()
                    pricing = compute_product_jod_pricing(goods, dsp, wcfg, settings, active_sales, cat_parents)
                    await record_checkout_intent(
                        session,
                        visitor=visitor,
                        goods_id=gid,
                        quantity=quantity,
                        unit_price_jod=Decimal(str(pricing["final_jod"])),
                    )
            except Exception as exc:
                logger.warning("Failed to record web checkout intent: %s", exc)
        await session.commit()

    resp = JSONResponse({"ok": True, "visitor_uid": visitor.visitor_uid})
    return _attach_vid_cookie(resp, visitor.visitor_uid, request)


async def api_avoking_coupon_validate(request: Request) -> Response:
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "طلب غير صالح"}, status_code=400)

    try:
        goods_id = int(body.get("goods_id"))
        quantity = max(1, min(50, int(body.get("quantity") or 1)))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "بيانات المنتج غير صالحة"}, status_code=400)

    code = str(body.get("code") or "").strip()

    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        goods = (await session.execute(select(Goods).where(Goods.id == goods_id, Goods.is_enabled.is_(True)))).scalar_one_or_none()
        if not goods:
            return JSONResponse({"ok": False, "error": "المنتج غير متاح"}, status_code=404)
        active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
        dsp = (await session.execute(select(DigitalSupplierProduct).where(DigitalSupplierProduct.goods_id == goods_id))).scalar_one_or_none()
        wcfg = (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id == goods_id))).scalar_one_or_none()
        pricing = compute_product_jod_pricing(goods, dsp, wcfg, settings, active_sales, cat_parents)

        res = await validate_web_coupon(
            session,
            code_raw=code,
            goods_id=goods_id,
            quantity=quantity,
            unit_price_jod=Decimal(str(pricing["final_jod"])),
            has_active_sale=pricing["sale_percent"] > 0,
            allow_promo_stacking=pricing["allow_promo_stacking"],
            settings=settings,
        )
    return JSONResponse(res)


async def api_avoking_create_order(request: Request) -> Response:
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "طلب غير صالح"}, status_code=400)

    try:
        goods_id = int(body.get("goods_id"))
        quantity = max(1, min(50, int(body.get("quantity") or 1)))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "بيانات المنتج غير صالحة"}, status_code=400)

    uid, _ = _get_or_issue_visitor_uid(request, body)
    payment_method = str(body.get("payment_method") or "cliq").strip()
    promo_code = str(body.get("promo_code") or "").strip() or None
    rec_id = body.get("recovery_intent_id")
    customer_phone = str(body.get("customer_phone") or "").strip() or None
    customer_name = str(body.get("customer_name") or "").strip() or None
    customer_email = str(body.get("customer_email") or "").strip() or None
    customer_note = str(body.get("customer_note") or "").strip() or None
    use_cashback = bool(body.get("use_cashback", False))
    ua = (request.headers.get("user-agent") or "").lower()
    ua_platform = "mobile" if any(k in ua for k in ("iphone", "android", "mobile", "ipad")) else "desktop"
    raw_plat = str(body.get("client_platform") or "").strip().lower()
    client_platform = raw_plat if raw_plat in ("mobile", "desktop") else ua_platform

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")
        res = await create_web_order(
            session,
            visitor=visitor,
            goods_id=goods_id,
            quantity=quantity,
            payment_method=payment_method,
            promo_code_raw=promo_code,
            recovery_intent_id=int(rec_id) if rec_id and str(rec_id).isdigit() else None,
            customer_phone=customer_phone,
            customer_name=customer_name,
            customer_email=customer_email,
            customer_note=customer_note,
            use_cashback=use_cashback,
            client_platform=client_platform,
        )
        if res.get("ok"):
            settings = await get_or_create_web_settings(session)
            eff_uid = str(res.get("visitor_uid") or uid)
            v_now = (await session.execute(select(WebVisitor).where(WebVisitor.visitor_uid == eff_uid))).scalar_one_or_none() or visitor
            res["loyalty"] = await build_visitor_loyalty_payload(session, v_now, settings)
        await session.commit()

    effective_uid = str(res.get("visitor_uid") or uid)
    resp = JSONResponse(res, status_code=200 if res.get("ok") else 400)
    return _attach_vid_cookie(resp, effective_uid, request)


async def api_avoking_order_status(request: Request) -> Response:
    """Visitor-scoped live polling endpoint for CliQ Instant payment verification & instant credential unlock."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    pub_id = str(request.path_params.get("pub_id") or "").strip().upper()
    uid, _ = _get_or_issue_visitor_uid(request)
    if not pub_id:
        return JSONResponse({"ok": False, "error": "Invalid order id"}, status_code=400)

    async with Database().session() as session:
        visitor = (await session.execute(select(WebVisitor).where(WebVisitor.visitor_uid == uid))).scalar_one_or_none()
        order = (await session.execute(select(WebOrder).where(WebOrder.public_id == pub_id))).scalar_one_or_none()
        if order is None:
            return JSONResponse({"ok": False, "error": "الطلب غير موجود"}, status_code=404)
        owns = bool(
            visitor is not None
            and (
                order.visitor_id == visitor.id
                or (visitor.phone and order.customer_phone == visitor.phone)
            )
        )
        if not owns:
            return JSONResponse({"ok": False, "error": "غير مصرح بعرض هذا الطلب"}, status_code=403)

        is_confirmed = order.status in ("paid", "completed")
        creds = (
            (order.delivered_credentials or "").strip()
            if (is_confirmed and order.fulfillment_status == "delivered" and order.delivered_credentials)
            else ""
        )
        return JSONResponse({
            "ok": True,
            "public_id": order.public_id,
            "status": order.status,
            "fulfillment_status": order.fulfillment_status or "unfulfilled",
            "expected_pay_jod": float(order.expected_pay_jod if order.expected_pay_jod is not None else order.total_jod),
            "total_jod": float(order.total_jod),
            "delivered_credentials": creds,
            "customer_email": getattr(order, "customer_email", None) or "",
            "cashback_earned_jod": float(order.cashback_earned_jod or 0),
            "payment_reference": order.payment_reference or "",
        })


async def api_avoking_order_claim(request: Request) -> Response:
    """Optional fallback: customer enters reference digits or sender name if they transferred rounded amount."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    pub_id = str(request.path_params.get("pub_id") or "").strip().upper()
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid, _ = _get_or_issue_visitor_uid(request, body)
    hint = str(body.get("hint") or body.get("reference") or body.get("sender_name") or "").strip()

    async with Database().session() as session:
        visitor = (await session.execute(select(WebVisitor).where(WebVisitor.visitor_uid == uid))).scalar_one_or_none()
        order = (await session.execute(select(WebOrder).where(WebOrder.public_id == pub_id))).scalar_one_or_none()
        if order is None:
            return JSONResponse({"ok": False, "error": "الطلب غير موجود"}, status_code=404)
        owns = bool(
            visitor is not None
            and (
                order.visitor_id == visitor.id
                or (visitor.phone and order.customer_phone == visitor.phone)
            )
        )
        if not owns:
            return JSONResponse({"ok": False, "error": "غير مصرح بهذا الطلب"}, status_code=403)

        res = await claim_order_payment_by_customer(session, order=order, hint=hint)
        await session.commit()
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def api_avoking_order_confirm_invite(request: Request) -> Response:
    """Customer 1-tap confirmation that they received & activated a manual invite (e.g. Canva Pro)."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    pub_id = str(request.path_params.get("pub_id") or "").strip().upper()
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid, _ = _get_or_issue_visitor_uid(request, body)

    async with Database().session() as session:
        visitor = (await session.execute(select(WebVisitor).where(WebVisitor.visitor_uid == uid))).scalar_one_or_none()
        order = (await session.execute(select(WebOrder).where(WebOrder.public_id == pub_id))).scalar_one_or_none()
        if order is None:
            return JSONResponse({"ok": False, "error": "الطلب غير موجود"}, status_code=404)
        owns = bool(
            visitor is not None
            and (
                order.visitor_id == visitor.id
                or (visitor.phone and order.customer_phone == visitor.phone)
            )
        )
        if not owns:
            return JSONResponse({"ok": False, "error": "غير مصرح بهذا الطلب"}, status_code=403)

        settings = await get_or_create_web_settings(session)
        res = await confirm_web_order_invite_by_customer(session, order=order, settings=settings, notify_push=False)
        recent_orders = await load_visitor_visible_orders(session, visitor, settings)
        loyalty_data = await build_visitor_loyalty_payload(session, visitor, settings)
        await session.commit()

    return JSONResponse({**res, "recent_orders": recent_orders, "loyalty": loyalty_data})


_PROMO_MEDIA_DIR = Path(__file__).resolve().parents[2] / "data" / "avoking_promo_media"


async def api_avoking_promo_media(request: Request) -> Response:
    """Serve uploaded Launch Promo Popup Banner images cleanly on avoking.shop."""
    if not await _ensure_avoking_api_allowed(request):
        return Response(status_code=404)
    fname = Path(str(request.path_params.get("filename") or "")).name
    if not fname or ".." in fname or "/" in fname or "\\" in fname:
        return Response(status_code=404)
    target = _PROMO_MEDIA_DIR / fname
    if not target.is_file():
        return Response(status_code=404)
    ext = target.suffix.lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "application/octet-stream")
    return FileResponse(target, media_type=mime, headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"})


def _extract_cliq_sms_from_mapping(data: dict) -> tuple[str, str, str, str]:
    """Forgivingly extract (raw_text, sender, source_hint, body_secret) from iOS Shortcuts / Android JSON or form."""
    def _coerce_str(val) -> str:
        if val is None:
            return ""
        if isinstance(val, str):
            return val.strip()
        if isinstance(val, dict):
            for k in ("Content", "content", "text", "message", "body", "sms", ""):
                s = _coerce_str(val.get(k))
                if s:
                    return s
            for k, v in val.items():
                if str(k).lower() not in ("secret", "token", "sender", "from", "source", "provider"):
                    s = _coerce_str(v)
                    if s:
                        return s
            return ""
        if isinstance(val, list):
            parts = [_coerce_str(x) for x in val]
            return " ".join(p for p in parts if p).strip()
        return str(val).strip()

    sender = _coerce_str(data.get("sender") or data.get("from") or data.get("address") or data.get("Sender"))
    source_hint = _coerce_str(data.get("source") or data.get("provider"))
    body_secret = _coerce_str(data.get("secret") or data.get("token"))

    raw_text = ""
    for key in ("text", "message", "body", "sms", "content", "Content", "Text", "Message", "sms_body", "msg", "input", "Key", ""):
        if key in data:
            cand = _coerce_str(data.get(key))
            if cand:
                raw_text = cand
                break

    if not raw_text:
        # Fallback: pick longest non-empty string value from any non-metadata key (handles custom/localized Shortcut keys)
        ignore_keys = {"secret", "token", "sender", "from", "address", "source", "provider"}
        candidates = []
        for k, v in data.items():
            if str(k).strip().lower() in ignore_keys:
                continue
            cand = _coerce_str(v)
            if cand:
                candidates.append(cand)
        if candidates:
            raw_text = max(candidates, key=len)

    return raw_text, sender, source_hint, body_secret


async def api_avoking_cliq_sms_webhook(request: Request) -> Response:
    """Secret-authenticated webhook for iPhone Shortcuts, Android SMS Forwarder & Email forwarders."""
    # Parse flexible payload: JSON, form-data, or raw plain text
    ctype = (request.headers.get("content-type") or "").lower()
    raw_text = ""
    sender = ""
    source_hint = ""
    body_secret = ""
    received_keys: list[str] = []

    if "application/json" in ctype:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if isinstance(body, dict):
            received_keys = [str(k) for k in body.keys()][:12]
            raw_text, sender, source_hint, body_secret = _extract_cliq_sms_from_mapping(body)
        elif isinstance(body, str):
            raw_text = body.strip()
        elif isinstance(body, list):
            raw_text = " ".join(str(x).strip() for x in body if x).strip()
    elif "application/x-www-form-urlencoded" in ctype or "multipart/form-data" in ctype:
        form = await request.form()
        fdict = {k: form.get(k) for k in form.keys()}
        received_keys = [str(k) for k in fdict.keys()][:12]
        raw_text, sender, source_hint, body_secret = _extract_cliq_sms_from_mapping(fdict)
    else:
        raw_bytes = await request.body()
        raw_text = raw_bytes.decode("utf-8", errors="ignore").strip()
        # Handle accidentally un-headered JSON from Apple Shortcuts
        if raw_text.startswith("{") and raw_text.endswith("}"):
            try:
                parsed_j = json.loads(raw_text)
                if isinstance(parsed_j, dict):
                    received_keys = [str(k) for k in parsed_j.keys()][:12]
                    ext_txt, sender, source_hint, body_secret = _extract_cliq_sms_from_mapping(parsed_j)
                    raw_text = ext_txt
            except Exception:
                pass

    provided_secret = (
        str(request.query_params.get("secret") or "").strip()
        or str(request.headers.get("x-cliq-secret") or "").strip()
        or body_secret
    )
    auth_hdr = str(request.headers.get("authorization") or "").strip()
    if not provided_secret and auth_hdr.lower().startswith("bearer "):
        provided_secret = auth_hdr[7:].strip()

    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        expected_secret = await ensure_cliq_webhook_secret(session, settings)
        if not provided_secret or not secrets.compare_digest(provided_secret, expected_secret):
            await session.commit()
            return JSONResponse({"ok": False, "error": "Invalid webhook secret"}, status_code=401)

        logger.info(
            "CliQ SMS webhook hit: ctype=%s keys=%s raw_len=%d sender=%s",
            ctype[:40],
            received_keys,
            len(raw_text),
            sender[:40],
        )

        if not raw_text:
            await session.commit()
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Empty SMS text — تأكد من كتابة كلمة text داخل خانة Key في الاختصار (وملاحظة: زر التشغيل اليدوي ▶ يرسل نصاً فارغاً دائماً؛ الاختبار الحقيقي يكون عند وصول SMS فعلي)",
                    "received_keys": received_keys,
                },
                status_code=400,
            )

        res = await process_incoming_payment_webhook(
            session,
            raw_text=raw_text,
            sender=sender,
            source_hint=source_hint,
            dry_run=False,
        )
        await session.commit()

    return JSONResponse(res)


async def api_avoking_restock(request: Request) -> Response:
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
        goods_id = int(body.get("goods_id"))
    except Exception:
        return JSONResponse({"ok": False, "error": "بيانات غير صالحة"}, status_code=400)

    uid, _ = _get_or_issue_visitor_uid(request, body)
    phone = normalize_jordan_phone(body.get("phone")) or None

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")
        if phone:
            visitor, _ = await link_and_merge_visitor_by_phone(session, visitor, phone)
        member_code = await ensure_visitor_member_code(session, visitor)
        alert = WebRestockAlert(goods_id=goods_id, visitor_id=visitor.id, phone=phone, notified=False)
        session.add(alert)
        effective_uid = visitor.visitor_uid
        await session.commit()

    resp = JSONResponse({
        "ok": True,
        "visitor_uid": effective_uid,
        "member_code": member_code,
        "message": "تم تسجيل طلب التنبيه بنجاح! سنبلغك فور توفر المنتج 🥑✨",
    })
    return _attach_vid_cookie(resp, effective_uid, request)


async def api_avoking_identity_link(request: Request) -> Response:
    """Zero-password identity unification: link phone (auto-merge sessions) OR restore an existing ID-XXXX."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "طلب غير صالح"}, status_code=400)

    uid, _ = _get_or_issue_visitor_uid(request, body)
    identifier = str(body.get("identifier") or body.get("phone") or body.get("member_code") or "").strip()
    customer_name = str(body.get("name") or body.get("customer_name") or "").strip() or None

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")
        ok_r, canonical, merged, msg = await restore_visitor_by_identifier(
            session, visitor, identifier, customer_name=customer_name
        )
        if not ok_r:
            await session.commit()
            return JSONResponse({"ok": False, "error": msg}, status_code=400)

        mcode = await ensure_visitor_member_code(session, canonical)
        settings = await get_or_create_web_settings(session)
        recent_orders = await load_visitor_visible_orders(session, canonical, settings)
        loyalty_data = await build_visitor_loyalty_payload(session, canonical, settings)
        chat_sess = (
            await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == canonical.id))
        ).scalar_one_or_none()
        unread_chat = int(chat_sess.unread_customer_count or 0) if chat_sess else 0
        chat_mode = chat_sess.mode if chat_sess else "ai"
        canonical_uid = canonical.visitor_uid
        canonical_phone = format_jordan_local_phone(canonical.phone) if canonical.phone else ""
        canonical_name = canonical.customer_name or ""
        await session.commit()

    resp = JSONResponse({
        "ok": True,
        "message": msg,
        "merged": merged,
        "visitor_uid": canonical_uid,
        "member_code": mcode,
        "visitor_phone": canonical_phone,
        "visitor_name": canonical_name,
        "unread_chat_count": unread_chat,
        "chat_mode": chat_mode,
        "recent_orders": recent_orders,
        "loyalty": loyalty_data,
    })
    return _attach_vid_cookie(resp, canonical_uid, request)


async def api_avoking_submit_review(request: Request) -> Response:
    """Allow verified buyers with a confirmed/completed order to submit a 1-5 star review."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "طلب غير صالح"}, status_code=400)

    uid, _ = _get_or_issue_visitor_uid(request, body)
    pub_id = str(body.get("order_public_id") or "").strip().upper()
    try:
        rating = max(1, min(5, int(body.get("rating") or 5)))
    except (TypeError, ValueError):
        rating = 5
    comment = str(body.get("comment") or "").strip()[:480]
    city = str(body.get("city") or "الأردن").strip()[:48] or "الأردن"
    cust_name = str(body.get("customer_name") or "").strip()[:80]

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")
        order = (
            await session.execute(
                select(WebOrder).where(
                    WebOrder.public_id == pub_id,
                    WebOrder.status.in_(("paid", "completed")),
                )
            )
        ).scalar_one_or_none()
        if order is None:
            return JSONResponse({"ok": False, "error": "يمكن التقييم فقط للطلبات المؤكدة والمفعّلة"}, status_code=400)
        # Verify order belongs to this visitor or phone
        owns = (order.visitor_id == visitor.id) or (visitor.phone and order.customer_phone == visitor.phone)
        if not owns:
            return JSONResponse({"ok": False, "error": "هذا الطلب غير مرتبط بحسابك الحالي"}, status_code=403)

        existing = (
            await session.execute(select(WebReview).where(WebReview.order_id == order.id))
        ).scalar_one_or_none()
        if existing is not None:
            return JSONResponse({"ok": False, "error": "تم استلام تقييمك لهذا الطلب مسبقاً، شكراً لك! ⭐"}, status_code=400)

        final_name = cust_name or visitor.customer_name or order.customer_name or "عميل AvoKing"
        if final_name.lower().startswith(("زائر", "guest", "visitor", "id-")):
            final_name = "عميل AvoKing"
        rev = WebReview(
            order_id=order.id,
            visitor_id=visitor.id,
            goods_id=order.goods_id,
            customer_name=final_name[:80],
            customer_city=city,
            product_name=order.product_name_snapshot[:160],
            rating=rating,
            comment=comment or None,
            is_verified_buyer=True,
            is_approved=False,  # Pending quick 1-click admin moderation
        )
        session.add(rev)
        await session.commit()

    return JSONResponse({
        "ok": True,
        "message": "⭐ شكراً لتقييمك الرائع! سيظهر في صفحة التقييمات فور مراجعته خلال لحظات 🥑👑",
    })


async def api_avoking_push_subscribe(request: Request) -> Response:
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)

    uid, _ = _get_or_issue_visitor_uid(request, body)
    sub = body.get("subscription")
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        return JSONResponse({"ok": False, "error": "Invalid subscription"}, status_code=400)

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")
        visitor.push_subscription = sub
        # Also mirror push token onto canonical phone profile if visitor shares a phone!
        if visitor.phone:
            same_phone = (
                await session.execute(
                    select(WebVisitor).where(WebVisitor.phone == visitor.phone, WebVisitor.id != visitor.id)
                )
            ).scalars().all()
            for sp in same_phone:
                if not sp.push_subscription:
                    sp.push_subscription = sub
        await session.commit()
        logger.info("AvoKing Web Push subscribed: vid=%s endpoint=%s", visitor.id, str(sub.get("endpoint"))[:60])

    resp = JSONResponse({"ok": True, "has_push_subscription": True})
    return _attach_vid_cookie(resp, uid, request)


async def _handle_customer_chat_turn(
    request: Request,
    *,
    query: str,
    upload_bytes: bytes | None = None,
    upload_mime: str = "",
    upload_name: str = "",
    visitor_uid_override: str = "",
    client_history: list[dict[str, Any]] | None = None,
) -> Response:
    uid, _ = _get_or_issue_visitor_uid(request, {"visitor_uid": visitor_uid_override} if visitor_uid_override else None)
    media_info: dict[str, Any] | None = None

    if upload_bytes is not None:
        ok_m, res_m = save_uploaded_chat_media(
            data=upload_bytes,
            content_type=upload_mime,
            original_name=upload_name,
            allow_audio=False,
            allow_files=False,
        )
        if not ok_m:
            return JSONResponse({"ok": False, "error": str(res_m)}, status_code=400)
        media_info = res_m if isinstance(res_m, dict) else None

    if not query and not media_info:
        return JSONResponse({"ok": False, "error": "يرجى كتابة رسالة أو إرفاق صورة"}, status_code=400)

    effective_uid = uid
    effective_member_code = ""
    merged_in_chat = False

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")

        # Auto-detect Jordanian phone shared naturally in chat -> seamlessly merge into canonical ID-XXXX profile!
        if query:
            det_phone = extract_jordan_phone_from_text(query)
            if det_phone:
                visitor, merged_in_chat = await link_and_merge_visitor_by_phone(session, visitor, det_phone)
        effective_member_code = await ensure_visitor_member_code(session, visitor)
        effective_uid = visitor.visitor_uid

        chat_sess = await get_or_create_chat_session(session, visitor)
        cleared_cursor = int(getattr(chat_sess, "customer_cleared_before_id", 0) or 0)
        prior_hist = await load_ai_history_from_db(session, chat_sess.id, limit=16, after_id=cleared_cursor)
        if not prior_hist and client_history and cleared_cursor == 0:
            prior_hist = client_history

        # Auto-detect customer's real name immediately (e.g. "علاء" or "اسمي أحمد") and replace generic label
        prev_assistant_txt = ""
        for turn in reversed(prior_hist):
            if turn.get("role") == "assistant":
                prev_assistant_txt = str(turn.get("text") or "")
                break
        if query:
            det_local = extract_customer_name_from_message(query, prev_assistant_txt)
            if det_local:
                maybe_update_customer_name(chat_sess, visitor, det_local)

        # Save customer message first so it ALWAYS appears in Admin Live Inbox immediately!
        user_msg = await append_chat_message(
            session,
            chat_sess,
            sender_role="customer",
            body=query[:1500] if query else None,
            media_type=media_info["media_type"] if media_info else None,
            media_filename=media_info["media_filename"] if media_info else None,
            media_mime=media_info["media_mime"] if media_info else None,
            media_original_name=media_info["media_original_name"] if media_info else None,
            mark_attention=True if media_info else None,
        )
        chat_sess.unread_customer_count = 0
        session_mode = chat_sess.mode
        settings_row = await get_or_create_web_settings(session)
        catalog = None
        live_context = None
        if session_mode == "ai":
            catalog = await build_public_storefront_catalog(session)
            live_context = await build_ai_live_web_context(
                session,
                visitor=visitor,
                chat_session_label=chat_sess.customer_label,
                query=query,
                prior_history=prior_hist,
                settings=settings_row,
                catalog=catalog,
            )
        await session.commit()
        user_msg_dict = serialize_chat_message(user_msg)
        session_id = int(chat_sess.id)

    ai_msg_dict = None
    ai_reply_compat: dict[str, Any] = {"reply": "", "products": [], "handoff_whatsapp": False}

    # If Admin has taken over (`human` mode), AI stays politely silent so Admin chats directly like WhatsApp!
    if session_mode == "ai":
        is_image_upload = bool(upload_bytes and media_info and media_info.get("media_type") == "image")
        result = await answer_avoking_assistant(
            query,
            catalog,
            settings_row,
            history=prior_hist,
            live_context=live_context,
            image_bytes=upload_bytes if is_image_upload else None,
            image_mime=str(media_info.get("media_mime") or "image/jpeg") if is_image_upload else "",
        )
        ai_reply_compat = result
        async with Database().session() as session:
            row_cs = (
                await session.execute(
                    select(WebChatSession, WebVisitor)
                    .join(WebVisitor, WebVisitor.id == WebChatSession.visitor_id)
                    .where(WebChatSession.id == session_id)
                )
            ).first()
            if row_cs is not None:
                cs, vis = row_cs
                if result.get("detected_name"):
                    maybe_update_customer_name(cs, vis, result.get("detected_name"))
                if cs.mode == "ai":
                    ai_msg = await append_chat_message(
                        session,
                        cs,
                        sender_role="ai",
                        body=result.get("reply") or "",
                        products=result.get("products") or [],
                        handoff_whatsapp=bool(result.get("handoff_whatsapp", False)),
                        mark_attention=bool(is_image_upload or result.get("handoff_whatsapp", False)),
                    )
                    ai_msg_dict = serialize_chat_message(ai_msg)
                await session.commit()

    payload = {
        "ok": True,
        "session_id": session_id,
        "mode": session_mode,
        "visitor_uid": effective_uid,
        "member_code": effective_member_code,
        "merged_identity": merged_in_chat,
        "user_message": user_msg_dict,
        "ai_message": ai_msg_dict,
        **ai_reply_compat,
    }
    resp = JSONResponse(payload)
    return _attach_vid_cookie(resp, effective_uid, request)


async def api_avoking_assistant(request: Request) -> Response:
    """Backward-compatible JSON endpoint for AI assistant (now persisted in Live Inbox!)."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    q = str(body.get("query") or "").strip()
    history = body.get("history") if isinstance(body.get("history"), list) else []
    vid = str(body.get("visitor_uid") or "").strip()
    return await _handle_customer_chat_turn(request, query=q, visitor_uid_override=vid, client_history=history)


async def api_avoking_chat_send(request: Request) -> Response:
    """Send customer text and/or image into AvoKing Live Chat (multipart/form-data or JSON)."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    ctype = (request.headers.get("content-type") or "").lower()
    query = ""
    vid = ""
    upload_bytes: bytes | None = None
    upload_mime = ""
    upload_name = ""

    if "multipart/form-data" in ctype:
        form = await request.form()
        query = str(form.get("text") or form.get("query") or "").strip()
        vid = str(form.get("visitor_uid") or "").strip()
        file_obj = form.get("file") or form.get("image")
        if file_obj is not None and hasattr(file_obj, "read"):
            raw = await file_obj.read()
            if raw:
                upload_bytes = raw
                upload_mime = str(getattr(file_obj, "content_type", "") or "")
                upload_name = str(getattr(file_obj, "filename", "") or "photo.jpg")
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        query = str(body.get("text") or body.get("query") or "").strip()
        vid = str(body.get("visitor_uid") or "").strip()

    return await _handle_customer_chat_turn(
        request,
        query=query,
        upload_bytes=upload_bytes,
        upload_mime=upload_mime,
        upload_name=upload_name,
        visitor_uid_override=vid,
    )


async def api_avoking_chat_messages(request: Request) -> Response:
    """Fetch persistent customer chat thread & live Admin replies (supports delta polling via after_id)."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    uid, _ = _get_or_issue_visitor_uid(request)
    try:
        after_id = max(0, int(request.query_params.get("after_id") or 0))
    except ValueError:
        after_id = 0
    mark_read = request.query_params.get("mark_read") in ("1", "true", "yes")

    async with Database().session() as session:
        visitor = (await session.execute(select(WebVisitor).where(WebVisitor.visitor_uid == uid))).scalar_one_or_none()
        if visitor is None:
            return JSONResponse({"ok": True, "session_id": None, "mode": "ai", "admin_typing": False, "unread_customer_count": 0, "messages": []})
        cs = (await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == visitor.id))).scalar_one_or_none()
        if cs is None:
            return JSONResponse({"ok": True, "session_id": None, "mode": "ai", "admin_typing": False, "unread_customer_count": 0, "messages": []})

        cleared_before_id = int(getattr(cs, "customer_cleared_before_id", 0) or 0)
        effective_after = max(after_id, cleared_before_id)
        mq = select(WebChatMessage).where(WebChatMessage.session_id == cs.id).order_by(WebChatMessage.id.asc())
        if effective_after > 0:
            mq = mq.where(WebChatMessage.id > effective_after)
        msgs = (await session.execute(mq.limit(150))).scalars().all()

        unread_cnt = int(cs.unread_customer_count or 0)
        if mark_read and unread_cnt > 0:
            cs.unread_customer_count = 0
            unread_cnt = 0
            await session.commit()

    resp = JSONResponse(
        {
            "ok": True,
            "session_id": int(cs.id),
            "mode": cs.mode,
            "cleared_before_id": cleared_before_id,
            "admin_typing": is_admin_typing(int(cs.id)),
            "unread_customer_count": unread_cnt,
            "messages": [serialize_chat_message(m) for m in msgs],
        }
    )
    return _attach_vid_cookie(resp, uid, request)


async def api_avoking_chat_reset(request: Request) -> Response:
    """Persistently start a clean customer chat view & reset AI context while keeping full Admin Inbox history."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    uid, _ = _get_or_issue_visitor_uid(request)
    last_id = 0
    async with Database().session() as session:
        visitor = (await session.execute(select(WebVisitor).where(WebVisitor.visitor_uid == uid))).scalar_one_or_none()
        if visitor:
            cs = (await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == visitor.id))).scalar_one_or_none()
            if cs:
                cs.mode = "ai"
                cs.unread_customer_count = 0
                last_row = (
                    await session.execute(
                        select(WebChatMessage.id).where(WebChatMessage.session_id == cs.id).order_by(WebChatMessage.id.desc()).limit(1)
                    )
                ).scalar_one_or_none()
                last_id = max(int(last_row or 0), int(getattr(cs, "customer_cleared_before_id", 0) or 0))
                cs.customer_cleared_before_id = last_id
                await session.commit()
    return JSONResponse({"ok": True, "mode": "ai", "last_id": last_id, "cleared_before_id": last_id})


async def api_avoking_chat_media(request: Request) -> Response:
    """Serve uploaded chat images, admin voice notes (with HTTP Range for iOS Safari!), and attachments."""
    if not await _ensure_avoking_api_allowed(request):
        return Response(status_code=404)
    filename = str(request.path_params.get("filename") or "")
    resolved = resolve_chat_media_path(filename)
    if not resolved:
        return Response(status_code=404)
    target, mime = resolved
    return FileResponse(
        target,
        media_type=mime,
        headers={
            "Cache-Control": "private, max-age=604800",
            "X-Content-Type-Options": "nosniff",
        },
    )


class AvoKingHostIsolationMiddleware(BaseHTTPMiddleware):
    """Strictly isolate the AvoKing custom domain (`avoking.shop`) from all FrogKing/Telegram/Admin routes."""

    _ASSET_MAP = {
        "/avoking-logo.png": ("avoking-logo.png", "image/png"),
        "/avoking-favicon.png": ("avoking-favicon.png", "image/png"),
        "/avoking-apple-touch-icon.png": ("avoking-apple-touch-icon.png", "image/png"),
        "/avoking-icon-192.png": ("avoking-icon-192.png", "image/png"),
        "/avoking-icon-512.png": ("avoking-icon-512.png", "image/png"),
        "/favicon.ico": ("avoking-favicon.png", "image/png"),
        "/favicon.png": ("avoking-favicon.png", "image/png"),
        "/apple-touch-icon.png": ("avoking-apple-touch-icon.png", "image/png"),
    }

    async def dispatch(self, request: Request, call_next):
        if not await is_avoking_host(request):
            return await call_next(request)

        path = request.url.path or "/"
        if path in ("/", "/index.html"):
            return await render_avoking_storefront(request, preview_mode=False)
        if path == "/manifest.webmanifest":
            return await avoking_manifest(request)
        if path == "/sw.js":
            return await avoking_sw(request)
        if path in self._ASSET_MAP:
            fname, mtype = self._ASSET_MAP[path]
            return _serve_asset(fname, mtype)
        if path == "/health":
            return JSONResponse({"status": "ok", "service": "avoking"})
        if path.startswith("/api/avoking/"):
            return await call_next(request)

        # Strictly hide /admin, /webapp, /metrics, /qr-bot.svg, FrogKing logos, etc. on avoking.shop!
        return HTMLResponse(
            "<!DOCTYPE html><html lang='ar' dir='rtl'><head><meta charset='UTF-8'/><title>404 — AvoKing</title>"
            "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;font-family:system-ui;"
            "background:#f5f7f3;color:#1d1d1f;text-align:center}a{color:#3a7716;font-weight:700;text-decoration:none}</style>"
            "</head><body><div><h2>الصفحة غير موجودة</h2><a href='/'>← العودة لمتجر AvoKing</a></div></body></html>",
            status_code=404,
        )


async def api_avoking_spin_play(request: Request) -> Response:
    """Tamper-proof server-side Spin & Win draw for AvoKing storefront visitors."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = {}

    uid, _ = _get_or_issue_visitor_uid(request, body)
    fwd_ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    raw_ip = fwd_ip or (request.client.host if request.client else "")
    ip_hash = hash_client_ip(raw_ip)

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")
        await ensure_visitor_member_code(session, visitor)
        settings = await get_or_create_web_settings(session)
        res = await execute_visitor_spin(session, visitor, settings, ip_hash=ip_hash)
        await session.commit()

    resp = JSONResponse(res, status_code=200 if res.get("ok") else 400)
    return _attach_vid_cookie(resp, visitor.visitor_uid, request)


avoking_public_routes = [
    Route("/manifest.webmanifest", avoking_manifest, methods=["GET"]),
    Route("/sw.js", avoking_sw, methods=["GET"]),
    Route("/avoking-logo.png", lambda r: _serve_asset("avoking-logo.png", "image/png"), methods=["GET"]),
    Route("/avoking-favicon.png", lambda r: _serve_asset("avoking-favicon.png", "image/png"), methods=["GET"]),
    Route("/avoking-apple-touch-icon.png", lambda r: _serve_asset("avoking-apple-touch-icon.png", "image/png"), methods=["GET"]),
    Route("/avoking-icon-192.png", lambda r: _serve_asset("avoking-icon-192.png", "image/png"), methods=["GET"]),
    Route("/avoking-icon-512.png", lambda r: _serve_asset("avoking-icon-512.png", "image/png"), methods=["GET"]),
    Route("/api/avoking/bootstrap", api_avoking_bootstrap, methods=["GET"]),
    Route("/api/avoking/track", api_avoking_track, methods=["POST"]),
    Route("/api/avoking/coupon/validate", api_avoking_coupon_validate, methods=["POST"]),
    Route("/api/avoking/order", api_avoking_create_order, methods=["POST"]),
    Route("/api/avoking/order/{pub_id:str}/status", api_avoking_order_status, methods=["GET"]),
    Route("/api/avoking/order/{pub_id:str}/claim", api_avoking_order_claim, methods=["POST"]),
    Route("/api/avoking/order/{pub_id:str}/confirm-invite", api_avoking_order_confirm_invite, methods=["POST"]),
    Route("/api/avoking/promo-media/{filename:str}", api_avoking_promo_media, methods=["GET"]),
    Route("/api/avoking/webhooks/cliq-sms", api_avoking_cliq_sms_webhook, methods=["POST"]),
    Route("/api/avoking/restock", api_avoking_restock, methods=["POST"]),
    Route("/api/avoking/identity/link", api_avoking_identity_link, methods=["POST"]),
    Route("/api/avoking/review", api_avoking_submit_review, methods=["POST"]),
    Route("/api/avoking/spin/play", api_avoking_spin_play, methods=["POST"]),
    Route("/api/avoking/push/subscribe", api_avoking_push_subscribe, methods=["POST"]),
    Route("/api/avoking/assistant", api_avoking_assistant, methods=["POST"]),
    Route("/api/avoking/chat/messages", api_avoking_chat_messages, methods=["GET"]),
    Route("/api/avoking/chat/send", api_avoking_chat_send, methods=["POST"]),
    Route("/api/avoking/chat/reset", api_avoking_chat_reset, methods=["POST"]),
    Route("/api/avoking/chat/media/{filename:str}", api_avoking_chat_media, methods=["GET"]),
]
