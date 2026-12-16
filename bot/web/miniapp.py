"""Group 1 Luxury UX: Telegram Mini App Storefront (/webapp) & Public Catalog API."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qsl

from sqlalchemy import func, select
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from bot.database import Database
from bot.database.methods.read import get_live_social_proof_stats, get_stock_for_items, get_store_settings
from bot.database.models.main import Categories, Goods, Reviews
from bot.misc import EnvKeys
from bot.misc.services.bot_runtime import bot_runtime

logger = logging.getLogger(__name__)

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "miniapp" / "store.html"
_REFERRAL_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "miniapp" / "referral.html"
_UPLOADS_ROOT = Path("data/uploads").resolve()
_ALLOWED_PUBLIC_MEDIA_PREFIXES = frozenset({"products", "categories", "store_settings", "store"})
_ALLOWED_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})


def verify_telegram_webapp_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age_seconds: int = 86400,
) -> dict | None:
    """Verify Telegram WebApp initData using official HMAC-SHA256 validation.

    Returns parsed dict containing ``user_id`` and ``user`` on success, or ``None`` if invalid/expired.
    """
    raw = (init_data or "").strip()
    token = (bot_token or "").strip()
    if not raw or not token:
        return None
    try:
        pairs = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=False))
    except Exception:
        return None

    received_hash = (pairs.pop("hash", "") or "").strip().lower()
    if not received_hash or len(received_hash) != 64:
        return None

    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except (TypeError, ValueError):
        return None
    now_ts = int(time.time())
    if auth_date <= 0 or (now_ts - auth_date) > max_age_seconds or auth_date > (now_ts + 300):
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not secrets.compare_digest(expected_hash, received_hash):
        return None

    user_raw = pairs.get("user")
    if not user_raw:
        return None
    try:
        user_obj = json.loads(user_raw)
        uid = int(user_obj.get("id", 0))
        if uid <= 0:
            return None
    except Exception:
        return None

    return {"user_id": uid, "user": user_obj, "auth_date": auth_date}


def _media_url_for(image_path: str | None) -> str | None:
    if not image_path:
        return None
    try:
        p = Path(image_path).resolve()
        if p.exists() and p.is_file() and p.is_relative_to(_UPLOADS_ROOT):
            rel = p.relative_to(_UPLOADS_ROOT).as_posix()
            return f"/webapp/media/{rel}"
    except Exception:
        pass
    return None


def _pick_localized(obj, base: str, lang: str) -> str:
    val = getattr(obj, f"{base}_{lang}", None)
    if val:
        return str(val)
    en_val = getattr(obj, f"{base}_en", None)
    if en_val:
        return str(en_val)
    raw = getattr(obj, base, None)
    return str(raw or "")


async def miniapp_page(request: Request) -> Response:
    if not _TEMPLATE_PATH.exists():
        return HTMLResponse("<h1>Store Mini App template missing</h1>", status_code=500)
    return HTMLResponse(_TEMPLATE_PATH.read_text(encoding="utf-8"))


async def miniapp_catalog_api(request: Request) -> JSONResponse:
    lang = (request.query_params.get("lang") or "en").lower()[:2]
    if lang not in ("en", "ar", "ru", "zh", "vi", "tr", "es"):
        lang = "en"

    settings = await get_store_settings()
    social_proof = await get_live_social_proof_stats()

    async with Database().session() as s:
        cats = list(
            (await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc()))).scalars().all()
        )
        goods = list(
            (
                await s.execute(
                    select(Goods)
                    .where(Goods.is_enabled == True)
                    .order_by(Goods.is_popular_deal.desc(), Goods.popular_deal_order.asc(), Goods.id.asc())
                )
            )
            .scalars()
            .all()
        )

        rev_rows = (
            await s.execute(
                select(Reviews.product_id, func.count(Reviews.id), func.avg(Reviews.rating))
                .where(Reviews.status == "approved", Reviews.product_id.isnot(None))
                .group_by(Reviews.product_id)
            )
        ).all()
        rev_map = {
            int(pid): {"count": int(cnt or 0), "avg": round(float(avg or 0.0), 1)}
            for pid, cnt, avg in rev_rows
            if pid is not None
        }

    stock_map = await get_stock_for_items([g.id for g in goods]) if goods else {}

    store_title = _pick_localized(settings, "main_menu_title", lang) if settings else "FrogKing Digital"
    store_desc = _pick_localized(settings, "main_menu_description", lang) if settings else "Instant verified digital storefront"

    cat_payload = [
        {
            "id": c.id,
            "name": _pick_localized(c, "name", lang) or c.name,
            "description": _pick_localized(c, "description", lang),
            "image_url": _media_url_for(getattr(c, "image_path", None)),
        }
        for c in cats
    ]

    prod_payload = []
    for g in goods:
        rv = rev_map.get(g.id, {"count": 0, "avg": 0.0})
        prod_payload.append(
            {
                "id": g.id,
                "category_id": g.category_id,
                "name": _pick_localized(g, "name", lang) or g.name,
                "description": _pick_localized(g, "description", lang),
                "price": float(g.price or 0),
                "stock": int(stock_map.get(g.id, 0)),
                "is_popular": bool(getattr(g, "is_popular_deal", False)),
                "fulfillment_mode": str(getattr(g, "fulfillment_mode", "instant") or "instant"),
                "image_url": _media_url_for(getattr(g, "image_path", None)),
                "avg_rating": rv["avg"],
                "review_count": rv["count"],
            }
        )

    return JSONResponse(
        {
            "ok": True,
            "store": {
                "title": store_title or "FrogKing Digital",
                "description": store_desc,
                "currency": EnvKeys.PAY_CURRENCY or "USD",
                "bot_username": bot_runtime.bot_username or "",
                "logo_url": _media_url_for(getattr(settings, "main_menu_image_path", None)) if settings else None,
                "social_proof_enabled": bool(getattr(settings, "social_proof_enabled", True)) if settings else True,
                "social_proof": social_proof,
            },
            "categories": cat_payload,
            "products": prod_payload,
        }
    )


async def miniapp_media(request: Request) -> Response:
    subpath = (request.path_params.get("subpath") or "").lstrip("/")
    if not subpath or ".." in subpath or "\\" in subpath or "\x00" in subpath:
        return Response(status_code=404)
    first_segment = subpath.split("/", 1)[0]
    if first_segment not in _ALLOWED_PUBLIC_MEDIA_PREFIXES:
        return Response(status_code=404)
    try:
        target = (_UPLOADS_ROOT / subpath).resolve()
        if (
            not target.exists()
            or not target.is_file()
            or not target.is_relative_to(_UPLOADS_ROOT)
            or target.suffix.lower() not in _ALLOWED_IMAGE_EXTENSIONS
        ):
            return Response(status_code=404)
        return FileResponse(target, headers={"X-Content-Type-Options": "nosniff"})
    except Exception:
        return Response(status_code=404)


async def miniapp_referral_page(request: Request) -> Response:
    if not _REFERRAL_TEMPLATE_PATH.exists():
        return HTMLResponse("<h1>Referral Dashboard template missing</h1>", status_code=500)
    return HTMLResponse(_REFERRAL_TEMPLATE_PATH.read_text(encoding="utf-8"))


async def miniapp_referral_api(request: Request) -> JSONResponse:
    import datetime as _dt
    from bot.database.methods.read import (
        check_user_referrals,
        get_referral_earnings_stats,
        get_referral_percent,
    )
    from bot.database.models.main import ReferralEarnings, User

    init_data = (request.headers.get("X-Telegram-Init-Data") or "").strip()
    bot_token = (bot_runtime.current_token or EnvKeys.TOKEN or "").strip()
    verified = verify_telegram_webapp_init_data(init_data, bot_token)
    if not verified:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    user_id = int(verified["user_id"])

    settings = await get_store_settings()
    percent = await get_referral_percent()
    bot_username = bot_runtime.bot_username or ""
    currency = EnvKeys.PAY_CURRENCY or "USD"
    store_title = getattr(settings, "main_menu_title", None) or "FrogKing Digital"

    verified_count = 0
    pending_count = 0
    today_count = 0
    total_earned = 0.0
    available_amount = 0.0
    pending_amount = 0.0
    recent_activity: list[dict] = []

    if user_id > 0:
        verified_count = int(await check_user_referrals(user_id) or 0)
        stats = await get_referral_earnings_stats(user_id)
        total_earned = float(stats.get("total_amount") or 0)
        available_amount = float(stats.get("available_amount") or 0)
        pending_amount = float(stats.get("pending_amount") or 0)

        today_start = _dt.datetime.now(_dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        async with Database().session() as s:
            today_count = int(
                (
                    await s.execute(
                        select(func.count(User.telegram_id)).where(
                            User.referral_id == user_id,
                            User.registration_date >= today_start,
                        )
                    )
                ).scalar()
                or 0
            )
            pending_count = int(
                (
                    await s.execute(
                        select(func.count(ReferralEarnings.id)).where(
                            ReferralEarnings.referrer_id == user_id,
                            ReferralEarnings.status == "pending",
                        )
                    )
                ).scalar()
                or 0
            )
            rows = list(
                (
                    await s.execute(
                        select(ReferralEarnings)
                        .where(ReferralEarnings.referrer_id == user_id)
                        .order_by(ReferralEarnings.created_at.desc())
                        .limit(12)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                ref_str = str(row.referral_id or "")
                masked = (ref_str[:2] + "•••" + ref_str[-2:]) if len(ref_str) >= 5 else "User"
                recent_activity.append(
                    {
                        "id": row.id,
                        "referral_masked": f"ID {masked}",
                        "amount": round(float(row.amount or 0), 2),
                        "status": str(row.status or "available").upper(),
                        "created_at": row.created_at.strftime("%d %b · %H:%M") if row.created_at else "",
                    }
                )

    invite_link = f"https://t.me/{bot_username}?start={user_id}" if (bot_username and user_id > 0) else (
        f"https://t.me/{bot_username}" if bot_username else ""
    )

    return JSONResponse(
        {
            "ok": True,
            "store_title": store_title,
            "currency": currency,
            "commission_percent": float(percent or 0),
            "user_id": user_id,
            "invite_link": invite_link,
            "stats": {
                "total_earned": round(total_earned, 2),
                "available_amount": round(available_amount, 2),
                "pending_amount": round(pending_amount, 2),
                "verified": verified_count,
                "pending": pending_count,
                "today": today_count,
            },
            "recent_activity": recent_activity,
        }
    )


miniapp_routes = [
    Route("/webapp", miniapp_page, methods=["GET"]),
    Route("/webapp/api/catalog", miniapp_catalog_api, methods=["GET"]),
    Route("/webapp/referral", miniapp_referral_page, methods=["GET"]),
    Route("/webapp/api/referral", miniapp_referral_api, methods=["GET"]),
    Route("/webapp/media/{subpath:path}", miniapp_media, methods=["GET"]),
]
