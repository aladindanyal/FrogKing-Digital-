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
    WebOrder,
    WebProductConfig,
    WebRestockAlert,
    WebStoreSettings,
    WebVisitor,
)
from bot.misc.services.avoking_service import (
    build_public_storefront_catalog,
    compute_product_jod_pricing,
    create_web_order,
    get_eligible_recovery_offer,
    get_or_create_web_settings,
    normalize_jordan_phone,
    record_checkout_intent,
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


def invalidate_avoking_domain_cache() -> None:
    global _cached_domains_at
    _cached_domains_at = 0.0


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
    if not _TEMPLATE_PATH.exists():
        return HTMLResponse("<h1>AvoKing Jordan</h1>", status_code=200)

    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        s_dict = serialize_settings(settings)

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

    html_src = _TEMPLATE_PATH.read_text(encoding="utf-8")
    boot_config = {
        "store_name": s_dict["store_name"],
        "tagline": s_dict["tagline"],
        "default_theme": s_dict["default_theme"],
        "default_product_layout": s_dict["default_product_layout"],
        "icon_motion_enabled": s_dict["icon_motion_enabled"],
        "meta_pixel_id": s_dict["meta_pixel_id"],
        "tiktok_pixel_id": s_dict["tiktok_pixel_id"],
        "snap_pixel_id": s_dict["snap_pixel_id"],
        "preview_mode": preview_mode,
    }
    html_src = html_src.replace("__AVOKING_BOOT_JSON__", json.dumps(boot_config, ensure_ascii=False))
    html_src = html_src.replace("__AVOKING_TITLE__", f"{s_dict['store_name']} — {s_dict['tagline']}")

    uid, _ = _get_or_issue_visitor_uid(request)
    resp = HTMLResponse(html_src, headers={"Cache-Control": "no-cache"})
    return _attach_vid_cookie(resp, uid, request)


async def avoking_manifest(request: Request) -> Response:
    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        name = settings.store_name or "AvoKing"
        tagline = settings.tagline or "الأردن · تسليم رقمي فوري"

    manifest = {
        "name": f"{name} — {tagline}",
        "short_name": name,
        "description": "متجر الاشتراكات الرقمية والذكاء الاصطناعي في الأردن بتسليم فوري عبر كليك CliQ وزين كاش.",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#f5f7f3",
        "theme_color": "#549c22",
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
self.addEventListener('install', (e) => { self.skipWaiting(); });
self.addEventListener('activate', (e) => { e.waitUntil(self.clients.claim()); });
self.addEventListener('push', (event) => {
  let data = { title: 'AvoKing 🥑👑', body: 'عرض فلاش سيل جديد بانتظارك!', url: '/' };
  try { if (event.data) data = Object.assign(data, event.data.json()); } catch (e) {}
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/avoking-icon-192.png',
      badge: '/avoking-favicon.png',
      data: { url: data.url || '/' }
    })
  );
});
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const target = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(self.clients.openWindow(target));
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
    ua = (request.headers.get("user-agent") or "").lower()
    device = "mobile" if any(k in ua for k in ("iphone", "android", "mobile", "ipad")) else "desktop"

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
        catalog = await build_public_storefront_catalog(session)
        settings = await get_or_create_web_settings(session)
        recovery = await get_eligible_recovery_offer(session, visitor, settings)

        # Return visitor's recent web orders for the "طلباتي" tab
        recent_rows = (
            await session.execute(
                select(WebOrder)
                .where(WebOrder.visitor_id == visitor.id)
                .order_by(WebOrder.created_at.desc())
                .limit(12)
            )
        ).scalars().all()
        recent_orders = [
            {
                "public_id": o.public_id,
                "product_name": o.product_name_snapshot,
                "quantity": int(o.quantity),
                "total_jod": float(o.total_jod),
                "payment_method": o.payment_method,
                "promo_code": o.promo_code,
                "status": o.status,
                "created_at": o.created_at.isoformat() if o.created_at else "",
            }
            for o in recent_rows
        ]
        await session.commit()

    payload = {
        "visitor_uid": visitor.visitor_uid,
        "visitor_phone": visitor.phone or "",
        "visitor_name": visitor.customer_name or "",
        "recovery_offer": recovery,
        "recent_orders": recent_orders,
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
    customer_note = str(body.get("customer_note") or "").strip() or None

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
            customer_note=customer_note,
        )
        await session.commit()

    resp = JSONResponse(res, status_code=200 if res.get("ok") else 400)
    return _attach_vid_cookie(resp, uid, request)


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
            visitor.phone = phone
        alert = WebRestockAlert(goods_id=goods_id, visitor_id=visitor.id, phone=phone, notified=False)
        session.add(alert)
        await session.commit()

    resp = JSONResponse({"ok": True, "message": "تم تسجيل طلب التنبيه بنجاح! سنبلغك فور توفر المنتج 🥑✨"})
    return _attach_vid_cookie(resp, uid, request)


async def api_avoking_push_subscribe(request: Request) -> Response:
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False}, status_code=400)

    uid, _ = _get_or_issue_visitor_uid(request, body)
    sub = body.get("subscription")
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        return JSONResponse({"ok": False, "error": "Invalid subscription"}, status_code=400)

    async with Database().session() as session:
        visitor = await upsert_web_visitor(session, visitor_uid=uid, event_type="pageview")
        visitor.push_subscription = sub
        await session.commit()

    return JSONResponse({"ok": True})


async def api_avoking_assistant(request: Request) -> Response:
    """Fast 24/7 Jordanian AvoKing Smart Assistant grounded in live JOD catalog & payment rules."""
    if not await _ensure_avoking_api_allowed(request):
        return JSONResponse({"error": "Not found"}, status_code=404)

    try:
        body = await request.json()
    except Exception:
        body = {}

    q = str(body.get("query") or "").strip()
    q_low = q.lower()

    async with Database().session() as session:
        catalog = await build_public_storefront_catalog(session)

    settings = catalog["settings"]
    sym = settings.get("currency_symbol", "د.أ")
    products = [p for p in catalog["products"] if p["in_stock"]]

    # 1. Payment / CliQ / ZainCash / Orange Money questions
    if any(w in q_low for w in ("cliq", "كليك", "زين", "zain", "أورانج", "اورانج", "orange", "دفع", "احول", "تحويل", "كيف اشتري", "طريقة")):
        methods = " · ".join(m.get("label", "") for m in settings.get("payment_methods", []) if m.get("enabled", True))
        return JSONResponse({
            "reply": (
                f"طريقة الشراء في <strong>{settings['store_name']}</strong> سريعة جداً خلال 30 ثانية ⚡:<br>"
                f"1️⃣ اختر المنتج والكمية واضغط <strong>«شراء الآن عبر واتساب»</strong>.<br>"
                f"2️⃣ الدفع متاح محلياً عبر: <strong>{methods}</strong>.<br>"
                f"3️⃣ بعد التحويل مباشرة يتم التسليم الفوري على واتساب مع ضمان حسب الشروط 🛡️"
            ),
            "products": products[:2],
        })

    # 2. Flash sale / discounts / cheapest
    if any(w in q_low for w in ("عرض", "عروض", "خصم", "فلاش", "سيل", "sale", "offer", "رخيص", "أرخص", "ارخص", "أوفر", "اوفر")):
        on_sale = [p for p in products if p["sale_percent"] > 0]
        picks = (sorted(on_sale, key=lambda x: x["sale_percent"], reverse=True)[:3] if on_sale else sorted(products, key=lambda x: x["price_jod"])[:3])
        if on_sale:
            msg = f"🔥 عندنا حالياً <strong>{len(on_sale)} منتج عليها خصم فلاش سيل فعال</strong> بالأردن! هاي أقوى العروض المتوفرة الآن:"
        else:
            msg = f"✨ هاي أوفر المنتجات المتوفرة للتسليم الفوري في <strong>{settings['store_name']}</strong> الآن:"
        return JSONResponse({"reply": msg, "products": picks})

    # 3. Video / editing / design / voice / coding / AI keyword matching
    keyword_map = {
        ("مونتاج", "فيديو", "فيديوهات", "تعديل", "capcut", "كاب كات", "video"): ("video", "capcut", "runway", "kling", "adobe"),
        ("كتابة", "بحث", "دراسة", "جامعة", "شات", "chatgpt", "gpt", "جبت", "ذكاء"): ("gpt", "gemini", "claude"),
        ("صوت", "تعليق", "موسيقى", "voice", "eleven"): ("voice", "eleven"),
        ("تصميم", "صور", "فوتوشوب", "كانفا", "canva", "adobe", "midjourney"): ("adobe", "image"),
        ("برمجة", "كود", "cursor", "claude", "api", "deepseek", "grok"): ("cursor", "claude", "gpt"),
        ("vpn", "حجب", "تلغرام", "سريع", "حماية"): ("vpn",),
    }
    matched_prods = []
    for triggers, icon_keys in keyword_map.items():
        if any(t in q_low for t in triggers):
            matched_prods = [
                p for p in products
                if p["icon_key"] in icon_keys or any(t in (p["name"] + " " + p["subtitle"]).lower() for t in triggers)
            ]
            break

    # Direct text search across product name & description
    if not matched_prods and q_low:
        tokens = [t for t in q_low.split() if len(t) >= 2]
        if tokens:
            scored = []
            for p in products:
                hay = f"{p['name']} {p['subtitle']} {p['description']}".lower()
                score = sum(1 for t in tokens if t in hay)
                if score > 0:
                    scored.append((score, p))
            scored.sort(key=lambda x: (-x[0], x[1]["price_jod"]))
            matched_prods = [p for _, p in scored[:3]]

    if matched_prods:
        top3 = sorted(matched_prods, key=lambda x: x["price_jod"])[:3]
        best = top3[0]
        return JSONResponse({
            "reply": (
                f"أفضل خيار مناسب إلك حالياً هو <strong>{best['name']}</strong> بسعر "
                f"<strong>{best['price_jod']:.2f} {sym}</strong> بتسليم فوري ⚡ — اضغط على أي باقة بالأسفل لإكمال الطلب:"
            ),
            "products": top3,
        })

    # Fallback helpful answer
    picks = products[:3]
    return JSONResponse({
        "reply": (
            f"أهلاً بك في <strong>{settings['store_name']} 🥑👑</strong>! عندنا <strong>{len(products)} منتج</strong> جاهز للتسليم الفوري بالدينار الأردني.<br>"
            "اكتبلي اسم البرنامج اللي بتدور عليه (مثل ChatGPT، CapCut، Gemini، Canva) أو اسألني عن الدفع بـ CliQ وبساعدك فوراً!"
        ),
        "products": picks,
    })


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
    Route("/api/avoking/restock", api_avoking_restock, methods=["POST"]),
    Route("/api/avoking/push/subscribe", api_avoking_push_subscribe, methods=["POST"]),
    Route("/api/avoking/assistant", api_avoking_assistant, methods=["POST"]),
]
