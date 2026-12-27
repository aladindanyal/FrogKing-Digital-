"""Modern Executive Orders Console (/admin/orders) — Newest-First, Rich Customer/Product Context & Multi-Filter."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from bot.database.main import Database
from bot.database.models.main import (
    AbandonedPurchaseIntent,
    DiscountCampaign,
    Goods,
    ManualFulfillmentJob,
    Order,
    OrderFollowupLog,
    OrderItem,
    PaymentIntent,
    Permission,
    User,
)
from bot.misc import EnvKeys
from bot.web.intelligence_admin import _get_admin_perms, _in_window, _utc, parse_date_window

_PAY_LABELS = {
    "wallet": "Wallet",
    "usdt_bep20": "USDT BEP20",
    "usdt_trc20": "USDT TRC20",
    "usdt_polygon": "USDT Polygon",
    "usdt_ton": "USDT TON",
    "ton": "TON",
    "binance_pay": "Binance Pay",
    "bybit_uid": "Bybit UID",
    "cryptobot": "CryptoBot",
    "telegram_stars": "Telegram Stars",
}


async def _query_enriched_orders(request: Request) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    preset, start_dt, end_dt, period_label = parse_date_window(request)
    # Default to "all" on Orders page unless user picked a specific preset or custom date
    if not request.query_params.get("preset") and not request.query_params.get("from") and not request.query_params.get("to"):
        preset, start_dt, end_dt, period_label = "all", None, None, "All Time"

    q_text = (request.query_params.get("q") or "").strip().lower()
    status_f = (request.query_params.get("status") or "all").strip().lower()
    tag_f = (request.query_params.get("tag") or "all").strip().lower()
    pay_f = (request.query_params.get("payment") or "all").strip().lower()
    sort_f = (request.query_params.get("sort") or "newest").strip().lower()

    async with Database().session() as s:
        orders = list((await s.execute(select(Order).order_by(Order.created_at.desc(), Order.id.desc()))).scalars().all())
        order_items = list((await s.execute(select(OrderItem))).scalars().all())
        users = list((await s.execute(select(User))).scalars().all())
        pis = list((await s.execute(select(PaymentIntent).where(PaymentIntent.fulfilled_order_id.isnot(None)))).scalars().all())
        manual_jobs = list((await s.execute(select(ManualFulfillmentJob))).scalars().all())
        flash_camps = list((await s.execute(select(DiscountCampaign))).scalars().all())
        goods_prices = {int(gid): float(gp or 0) for gid, gp in (await s.execute(select(Goods.id, Goods.price))).all()}
        ab_rows = list((await s.execute(select(AbandonedPurchaseIntent).where(AbandonedPurchaseIntent.reminded_at.isnot(None)))).scalars().all())
        fl_rows = list((await s.execute(select(OrderFollowupLog).where(OrderFollowupLog.status == "sent"))).scalars().all())

    user_map = {int(u.telegram_id): u for u in users}
    items_by_order: dict[int, list[OrderItem]] = {}
    for oi in order_items:
        items_by_order.setdefault(int(oi.order_id), []).append(oi)

    pay_by_order: dict[int, str] = {}
    for pi in pis:
        if pi.fulfilled_order_id:
            pay_by_order[int(pi.fulfilled_order_id)] = str(pi.provider_key or "wallet").lower()

    manual_item_ids = {int(j.order_item_id) for j in manual_jobs}

    # Count total completed orders per user to badge Repeat Buyers
    user_comp_cnt: dict[int, int] = {}
    for o in orders:
        if o.status == "completed" and o.user_id is not None:
            uid = int(o.user_id)
            user_comp_cnt[uid] = user_comp_cnt.get(uid, 0) + 1

    reminded_by_user: dict[int, list[datetime]] = {}
    for ab in ab_rows:
        reminded_by_user.setdefault(int(ab.user_id), []).append(_utc(ab.reminded_at))
    followup_by_user: dict[int, list[datetime]] = {}
    for fl in fl_rows:
        if fl.user_id and fl.sent_at:
            followup_by_user.setdefault(int(fl.user_id), []).append(_utc(fl.sent_at))

    enriched: list[dict[str, Any]] = []
    for o in orders:
        if not _in_window(o.created_at, start_dt, end_dt):
            continue
        if status_f != "all" and str(o.status or "").lower() != status_f:
            continue

        ois = items_by_order.get(int(o.id), [])
        prod_summary = ", ".join(f"{oi.product_name_snapshot}" + (f" ×{oi.quantity}" if oi.quantity > 1 else "") for oi in ois) or "—"
        total_qty = sum(int(oi.quantity or 1) for oi in ois) or 1
        is_manual = any(int(oi.id) in manual_item_ids for oi in ois)

        u = user_map.get(int(o.user_id)) if o.user_id is not None else None
        cust_name = (
            " ".join(x for x in [u.first_name, u.last_name] if x).strip()
            if u
            else (f"User {o.user_id}" if o.user_id else "Guest / System")
        )
        cust_uname = (u.telegram_username or "") if u else ""
        cust_tier = str(getattr(u, "vip_tier", "member") or "member").lower() if u else "member"
        is_repeat = bool(o.user_id is not None and user_comp_cnt.get(int(o.user_id), 0) >= 2)

        promo_code = str(o.promo_code_snapshot or "").strip()
        has_coupon = bool(promo_code)

        # Follow-up attribution
        is_followup = promo_code.upper().startswith(("BACK-", "THX-"))
        if not is_followup and o.user_id is not None and o.created_at is not None:
            o_dt = _utc(o.created_at)
            for r_dt in reminded_by_user.get(int(o.user_id), ()):
                if timedelta(0) <= (o_dt - r_dt) <= timedelta(hours=72):
                    is_followup = True
                    break
            if not is_followup:
                for f_dt in followup_by_user.get(int(o.user_id), ()):
                    if timedelta(0) <= (o_dt - f_dt) <= timedelta(hours=96):
                        is_followup = True
                        break

        # Flash Sale attribution
        is_flash = bool(getattr(o, "sale_campaign_id", None) is not None or float(getattr(o, "sale_discount_total", 0) or 0) > 0)
        if not is_flash and flash_camps and o.created_at is not None:
            o_dt = _utc(o.created_at)
            for fc in flash_camps:
                fc_s = _utc(fc.starts_at) or _utc(fc.created_at)
                fc_e = _utc(fc.ends_at)
                if fc_s and o_dt < fc_s:
                    continue
                if fc_e and o_dt > fc_e:
                    continue
                for oi in ois:
                    bp = goods_prices.get(int(oi.item_id or 0), 0.0)
                    if bp > 0 and float(oi.unit_price or 0) < (bp - 0.009):
                        is_flash = True
                        break
                if is_flash:
                    break

        pay_key = pay_by_order.get(int(o.id), "wallet")
        if pay_f != "all" and pay_key != pay_f:
            continue

        if tag_f == "coupon" and not has_coupon:
            continue
        if tag_f == "flash" and not is_flash:
            continue
        if tag_f == "followup" and not is_followup:
            continue
        if tag_f == "repeat" and not is_repeat:
            continue
        if tag_f == "manual" and not is_manual:
            continue

        if q_text:
            hay = f"{o.id} {o.public_id} {o.user_id or ''} {cust_name} {cust_uname} {prod_summary} {promo_code} {pay_key}".lower()
            if q_text not in hay:
                continue

        cdt = _utc(o.created_at)
        enriched.append(
            {
                "id": int(o.id),
                "public_id": o.public_id,
                "user_id": int(o.user_id) if o.user_id is not None else None,
                "customer_name": cust_name,
                "customer_username": cust_uname,
                "customer_tier": cust_tier,
                "is_repeat": is_repeat,
                "products": prod_summary,
                "qty": total_qty,
                "is_manual": is_manual,
                "subtotal": round(float(o.subtotal or 0), 2),
                "discount_total": round(float(o.discount_total or 0), 2),
                "sale_discount_total": round(float(getattr(o, "sale_discount_total", 0) or 0), 2),
                "total": round(float(o.total or 0), 2),
                "currency": o.currency or EnvKeys.PAY_CURRENCY or "USD",
                "status": str(o.status or "pending").lower(),
                "promo_code": promo_code,
                "is_flash": is_flash,
                "is_followup": is_followup,
                "payment_key": pay_key,
                "payment_label": _PAY_LABELS.get(pay_key, pay_key.replace("_", " ").title()),
                "created_ts": cdt.timestamp() if cdt else 0,
                "created_display": cdt.strftime("%d %b %Y · %H:%M") if cdt else "—",
                "details_url": f"/admin/order/details/{o.id}",
                "user_edit_url": f"/admin/user/edit/{o.user_id}" if o.user_id else None,
            }
        )

    # Sort
    if sort_f == "oldest":
        enriched.sort(key=lambda r: (r["created_ts"], r["id"]))
    elif sort_f == "amount_desc":
        enriched.sort(key=lambda r: (r["total"], r["created_ts"]), reverse=True)
    elif sort_f == "amount_asc":
        enriched.sort(key=lambda r: (r["total"], r["created_ts"]))
    else:
        enriched.sort(key=lambda r: (r["created_ts"], r["id"]), reverse=True)

    comp = [r for r in enriched if r["status"] == "completed"]
    pend = [r for r in enriched if r["status"] in ("pending", "paid", "processing")]
    tot_rev = round(sum(r["total"] for r in comp), 2)
    meta = {
        "preset": preset,
        "period_label": period_label,
        "total_matching": len(enriched),
        "completed_count": len(comp),
        "pending_count": len(pend),
        "revenue": tot_rev,
        "avg_order": round(tot_rev / len(comp), 2) if comp else 0.0,
        "currency": EnvKeys.PAY_CURRENCY or "USD",
    }
    return enriched, meta


async def orders_console_list_api(request: Request) -> JSONResponse:
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    rows, meta = await _query_enriched_orders(request)
    try:
        page = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        page = 1
    try:
        per_page = min(100, max(10, int(request.query_params.get("per_page", "25"))))
    except ValueError:
        per_page = 25

    total = len(rows)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    start = (page - 1) * per_page
    sliced = rows[start : start + per_page]

    return JSONResponse(
        {
            "ok": True,
            "meta": meta,
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            "orders": sliced,
        }
    )


async def orders_console_export_api(request: Request) -> Response:
    if not request.session.get("authenticated"):
        return PlainTextResponse("Unauthorized", status_code=401)

    rows, _ = await _query_enriched_orders(request)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Order ID", "Date (UTC)", "Status", "Customer", "Username", "Telegram ID", "Products", "Qty", "Subtotal", "Total", "Currency", "Payment", "Promo Code", "Flash Sale", "Follow-Up"])
    for r in rows:
        writer.writerow([
            r["public_id"],
            r["created_display"],
            r["status"],
            r["customer_name"],
            r["customer_username"],
            r["user_id"] or "",
            r["products"],
            r["qty"],
            r["subtotal"],
            r["total"],
            r["currency"],
            r["payment_label"],
            r["promo_code"],
            "Yes" if r["is_flash"] else "No",
            "Yes" if r["is_followup"] else "No",
        ])
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="frogking_orders.csv"'},
    )


class OrdersConsoleView(BaseView):
    """Visible sidebar entry for modern Orders Console (/admin/orders)."""

    name = "Orders"
    icon = "fa-solid fa-box"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/orders", methods=["GET"])
    async def orders_console_get(self, request: Request):
        admin_id, perms = await _get_admin_perms(request)
        if not admin_id or not (
            (perms & Permission.STATS_VIEW) == Permission.STATS_VIEW
            or (perms & Permission.USERS_MANAGE) == Permission.USERS_MANAGE
            or (perms & Permission.SETTINGS_MANAGE) == Permission.SETTINGS_MANAGE
        ):
            return PlainTextResponse("Forbidden", status_code=403)

        return await self.templates.TemplateResponse(
            request,
            "admin/orders_console.html",
            context={
                "request": request,
                "currency": EnvKeys.PAY_CURRENCY or "USD",
                "init_preset": (request.query_params.get("preset") or "all").strip().lower(),
                "init_from": (request.query_params.get("from") or "").strip(),
                "init_to": (request.query_params.get("to") or "").strip(),
            },
        )


orders_console_api_routes = [
    Route("/api/admin/orders/list", orders_console_list_api, methods=["GET"]),
    Route("/api/admin/orders/export.csv", orders_console_export_api, methods=["GET"]),
]
