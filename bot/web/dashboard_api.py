"""Group 3 Executive Dashboard APIs: Interactive Analytics Charts + Ctrl+K Spotlight Global Search."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from bot.database import Database
from bot.database.models.main import (
    Categories,
    Goods,
    ManualFulfillmentJob,
    Order,
    OrderItem,
    PaymentIntent,
    User,
)
from bot.misc import EnvKeys

logger = logging.getLogger(__name__)

_PROVIDER_LABELS = {
    "usdt_bep20": "USDT BEP20",
    "usdt_trc20": "USDT TRC20",
    "binance_pay": "Binance Pay",
    "bybit_uid": "Bybit UID",
    "telegram_stars": "Telegram Stars",
    "wallet": "Wallet Balance",
}


async def analytics_endpoint(request: Request) -> JSONResponse:
    """Return 7-day or 30-day revenue series, top products, payment mix & executive KPIs."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    try:
        days = int(request.query_params.get("days", "7"))
    except ValueError:
        days = 7
    days = 30 if days >= 30 else 7

    now = datetime.now(timezone.utc)
    start_dt = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    today_key = now.strftime("%Y-%m-%d")

    date_keys = [(start_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
    rev_by_day = {k: 0.0 for k in date_keys}
    cnt_by_day = {k: 0 for k in date_keys}

    async with Database().session() as s:
        # 1. Completed orders in window -> daily revenue & count
        orders_rows = (
            await s.execute(
                select(Order.created_at, Order.total)
                .where(Order.status == "completed", Order.created_at >= start_dt)
            )
        ).all()

        period_revenue = 0.0
        period_orders = 0
        for created_at, total in orders_rows:
            if not created_at:
                continue
            day_k = created_at.astimezone(timezone.utc).strftime("%Y-%m-%d")
            val = float(total or 0)
            if day_k in rev_by_day:
                rev_by_day[day_k] = round(rev_by_day[day_k] + val, 2)
                cnt_by_day[day_k] += 1
            period_revenue += val
            period_orders += 1

        # 2. Pending manual fulfillment count
        pending_manual = int(
            (
                await s.execute(
                    select(func.count(ManualFulfillmentJob.id)).where(
                        ManualFulfillmentJob.status.in_(["queued", "in_progress", "waiting_customer"])
                    )
                )
            ).scalar()
            or 0
        )

        # 3. Top 5 Best-Selling Products (by revenue)
        top_rows = (
            await s.execute(
                select(
                    OrderItem.product_name_snapshot,
                    func.coalesce(func.sum(OrderItem.quantity), 0),
                    func.coalesce(func.sum(OrderItem.total), 0),
                )
                .join(Order, Order.id == OrderItem.order_id)
                .where(Order.status == "completed")
                .group_by(OrderItem.product_name_snapshot)
                .order_by(func.sum(OrderItem.total).desc())
                .limit(5)
            )
        ).all()
        top_products = [
            {
                "name": str(name or "Product")[:34],
                "units": int(units or 0),
                "revenue": round(float(rev or 0), 2),
            }
            for name, units, rev in top_rows
        ]

        # 4. Payment Method Breakdown (Direct PaymentIntents + Wallet Orders)
        pi_rows = (
            await s.execute(
                select(
                    PaymentIntent.provider_key,
                    func.coalesce(func.sum(PaymentIntent.expected_amount), 0),
                    func.count(PaymentIntent.id),
                )
                .where(PaymentIntent.status.in_(["verified", "fulfilled", "credited_wallet"]))
                .group_by(PaymentIntent.provider_key)
            )
        ).all()

        pay_map: dict[str, dict] = {}
        direct_total_sum = 0.0
        for pkey, psum, pcnt in pi_rows:
            k = str(pkey or "other")
            amt = round(float(psum or 0), 2)
            direct_total_sum += amt
            pay_map[k] = {
                "key": k,
                "label": _PROVIDER_LABELS.get(k, k.replace("_", " ").title()),
                "amount": amt,
                "count": int(pcnt or 0),
            }

        # Add wallet checkout volume (all completed orders minus verified direct-order intents)
        all_completed_sum = float(
            (await s.execute(select(func.coalesce(func.sum(Order.total), 0)).where(Order.status == "completed"))).scalar() or 0
        )
        all_completed_cnt = int(
            (await s.execute(select(func.count(Order.id)).where(Order.status == "completed"))).scalar() or 0
        )
        direct_order_sum = float(
            (
                await s.execute(
                    select(func.coalesce(func.sum(PaymentIntent.expected_amount), 0)).where(
                        PaymentIntent.purpose == "direct_order",
                        PaymentIntent.status.in_(["verified", "fulfilled"]),
                    )
                )
            ).scalar()
            or 0
        )
        wallet_amt = max(0.0, round(all_completed_sum - direct_order_sum, 2))
        if wallet_amt > 0 or (all_completed_cnt > 0 and not pay_map):
            pay_map["wallet"] = {
                "key": "wallet",
                "label": _PROVIDER_LABELS["wallet"],
                "amount": wallet_amt,
                "count": all_completed_cnt,
            }

        payment_mix = sorted(pay_map.values(), key=lambda x: x["amount"], reverse=True)

    short_labels = [
        datetime.strptime(k, "%Y-%m-%d").strftime("%b %d") for k in date_keys
    ]

    return JSONResponse(
        {
            "ok": True,
            "currency": EnvKeys.PAY_CURRENCY or "USD",
            "days": days,
            "summary": {
                "today_revenue": round(rev_by_day.get(today_key, 0.0), 2),
                "period_revenue": round(period_revenue, 2),
                "period_orders": period_orders,
                "avg_order": round(period_revenue / period_orders, 2) if period_orders else 0.0,
                "pending_manual": pending_manual,
            },
            "series": {
                "labels": short_labels,
                "revenue": [rev_by_day[k] for k in date_keys],
                "orders": [cnt_by_day[k] for k in date_keys],
            },
            "top_products": top_products,
            "payment_mix": payment_mix,
        }
    )


async def spotlight_search_endpoint(request: Request) -> JSONResponse:
    """Global Ctrl+K Spotlight Search across Products, Orders, Customers & Categories."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    q = (request.query_params.get("q") or "").strip()
    results: list[dict] = []

    if not q:
        return JSONResponse({"ok": True, "results": []})

    like_pat = f"%{q}%"
    is_num = q.lstrip("#").isdigit()
    num_val = int(q.lstrip("#")) if is_num else None

    async with Database().session() as s:
        # 1. Products
        p_conds = [Goods.name.ilike(like_pat)]
        if hasattr(Goods, "name_ar"):
            p_conds.append(Goods.name_ar.ilike(like_pat))
        if num_val is not None:
            p_conds.append(Goods.id == num_val)
        prods = (
            await s.execute(select(Goods).where(or_(*p_conds)).order_by(Goods.id.desc()).limit(6))
        ).scalars().all()
        for g in prods:
            status_dot = "🟢" if g.is_enabled else "⚪"
            results.append(
                {
                    "group": "Products",
                    "icon": "fa-solid fa-box-open",
                    "title": f"{status_dot} {g.name}",
                    "subtitle": f"#{g.id} · {Decimal(str(g.price or 0)).quantize(Decimal('0.01'))} {EnvKeys.PAY_CURRENCY or 'USD'} · {g.fulfillment_mode}",
                    "url": f"/admin/goods/edit/{g.id}",
                }
            )

        # 2. Orders
        o_conds = [Order.public_id.ilike(like_pat)]
        if num_val is not None:
            o_conds.append(Order.id == num_val)
            o_conds.append(Order.user_id == num_val)
        orders = (
            await s.execute(select(Order).where(or_(*o_conds)).order_by(Order.created_at.desc()).limit(5))
        ).scalars().all()
        for o in orders:
            results.append(
                {
                    "group": "Orders",
                    "icon": "fa-solid fa-receipt",
                    "title": f"{o.public_id}",
                    "subtitle": f"{o.status.upper()} · {o.total} {o.currency} · User #{o.user_id}",
                    "url": f"/admin/order/details/{o.id}",
                }
            )

        # 3. Customers
        u_conds = [
            User.telegram_username.ilike(like_pat),
            User.first_name.ilike(like_pat),
            User.last_name.ilike(like_pat),
        ]
        if num_val is not None:
            u_conds.append(User.telegram_id == num_val)
        users = (
            await s.execute(select(User).where(or_(*u_conds)).order_by(User.registration_date.desc()).limit(5))
        ).scalars().all()
        for u in users:
            full_name = " ".join(x for x in [u.first_name, u.last_name] if x) or f"User {u.telegram_id}"
            uname = f"@{u.telegram_username}" if u.telegram_username else f"ID {u.telegram_id}"
            results.append(
                {
                    "group": "Customers",
                    "icon": "fa-solid fa-user",
                    "title": full_name,
                    "subtitle": f"{uname} · Balance: {u.balance} · Tier: {str(u.vip_tier or 'member').upper()}",
                    "url": f"/admin/user/edit/{u.telegram_id}",
                }
            )

        # 4. Categories
        c_conds = [Categories.name.ilike(like_pat)]
        if num_val is not None:
            c_conds.append(Categories.id == num_val)
        cats = (
            await s.execute(select(Categories).where(or_(*c_conds)).order_by(Categories.display_order.asc()).limit(4))
        ).scalars().all()
        for c in cats:
            results.append(
                {
                    "group": "Categories",
                    "icon": "fa-solid fa-folder",
                    "title": c.name,
                    "subtitle": f"Category #{c.id}",
                    "url": f"/admin/categories/edit/{c.id}",
                }
            )

    return JSONResponse({"ok": True, "results": results})


async def support_summary_endpoint(request: Request) -> JSONResponse:
    """Lightweight live polling endpoint for the sidebar Support Inbox badge & new-ticket toast."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    from bot.database.models.main import SupportMessage, SupportTicket

    async with Database().session() as s:
        open_count = int(
            (
                await s.execute(
                    select(func.count(SupportTicket.id)).where(SupportTicket.status == "open")
                )
            ).scalar()
            or 0
        )
        latest = (
            await s.execute(
                select(SupportTicket)
                .where(SupportTicket.status == "open")
                .order_by(SupportTicket.last_message_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        latest_msg_id = 0
        if latest:
            latest_msg_id = int(
                (
                    await s.execute(
                        select(func.max(SupportMessage.id)).where(
                            SupportMessage.ticket_id == latest.id,
                            SupportMessage.sender_role == "customer",
                        )
                    )
                ).scalar()
                or 0
            )

    return JSONResponse(
        {
            "ok": True,
            "open_count": open_count,
            "latest_ticket_id": latest.id if latest else None,
            "latest_code": latest.ticket_code if latest else None,
            "latest_subject": latest.subject if latest else None,
            "latest_customer_msg_id": latest_msg_id,
        }
    )


async def support_feed_endpoint(request: Request) -> JSONResponse:
    """Live JSON feed for Support Inbox (counts, ticket list, and active thread) without page reload."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    from bot.database.models.main import SupportMessage, SupportTicket

    status_filter = (request.query_params.get("status") or "all").strip().lower()
    if status_filter not in ("all", "open", "answered", "closed"):
        status_filter = "all"
    raw_tid = (request.query_params.get("ticket_id") or "").strip()
    selected_tid = int(raw_tid) if raw_tid.isdigit() else None

    async with Database().session() as s:
        count_rows = (
            await s.execute(select(SupportTicket.status, func.count(SupportTicket.id)).group_by(SupportTicket.status))
        ).all()
        counts = {"open": 0, "answered": 0, "closed": 0}
        for st, cnt in count_rows:
            if st in counts:
                counts[st] = int(cnt or 0)
        counts["total"] = sum(counts.values())

        q = select(SupportTicket).order_by(SupportTicket.last_message_at.desc()).limit(60)
        if status_filter != "all":
            q = q.where(SupportTicket.status == status_filter)
        tickets = list((await s.execute(q)).scalars().all())

        user_ids = list({t.user_id for t in tickets})
        user_map: dict[int, User] = {}
        if user_ids:
            u_rows = list((await s.execute(select(User).where(User.telegram_id.in_(user_ids)))).scalars().all())
            user_map = {int(u.telegram_id): u for u in u_rows}

        ticket_payload = []
        for t in tickets:
            u = user_map.get(int(t.user_id))
            cname = (
                (u.first_name if u and u.first_name else None)
                or (f"@{u.telegram_username}" if u and u.telegram_username else None)
                or f"User {t.user_id}"
            )
            ticket_payload.append(
                {
                    "id": t.id,
                    "code": t.ticket_code,
                    "user_id": t.user_id,
                    "customer_name": cname,
                    "customer_username": u.telegram_username if u else None,
                    "order_public_id": t.order_public_id,
                    "subject": t.subject,
                    "status": t.status,
                    "last_time": t.last_message_at.strftime("%d %b · %H:%M") if t.last_message_at else "",
                }
            )

        selected_payload = None
        messages_payload = []
        if selected_tid is None and tickets:
            selected_tid = tickets[0].id
        if selected_tid is not None:
            sel = await s.get(SupportTicket, selected_tid)
            if sel:
                su = user_map.get(int(sel.user_id)) or await s.get(User, int(sel.user_id))
                selected_payload = {
                    "id": sel.id,
                    "code": sel.ticket_code,
                    "user_id": sel.user_id,
                    "customer_name": (su.first_name if su and su.first_name else None) or f"User {sel.user_id}",
                    "customer_username": su.telegram_username if su else None,
                    "order_public_id": sel.order_public_id,
                    "status": sel.status,
                }
                msgs = list(
                    (
                        await s.execute(
                            select(SupportMessage)
                            .where(SupportMessage.ticket_id == sel.id)
                            .order_by(SupportMessage.created_at.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                from bot.web.support_admin import support_attachment_url_for
                messages_payload = [
                    {
                        "id": m.id,
                        "sender_role": m.sender_role,
                        "body": m.body,
                        "attachment_url": support_attachment_url_for(getattr(m, "attachment_path", None)),
                        "created_at": m.created_at.strftime("%d %b %H:%M") if m.created_at else "",
                    }
                    for m in msgs
                ]

    return JSONResponse(
        {
            "ok": True,
            "counts": counts,
            "tickets": ticket_payload,
            "selected": selected_payload,
            "messages": messages_payload,
        }
    )


dashboard_api_routes = [
    Route("/api/admin/analytics", analytics_endpoint, methods=["GET"]),
    Route("/api/admin/spotlight", spotlight_search_endpoint, methods=["GET"]),
    Route("/api/admin/support/summary", support_summary_endpoint, methods=["GET"]),
    Route("/api/admin/support/feed", support_feed_endpoint, methods=["GET"]),
]
