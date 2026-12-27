"""Group 3 Executive Dashboard APIs: Interactive Analytics Charts + Ctrl+K Spotlight Global Search."""

from __future__ import annotations

import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from bot.database import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    Categories,
    Goods,
    ManualFulfillmentJob,
    Order,
    OrderItem,
    PaymentIntent,
    Permission,
    TrafficCampaign,
    User,
)
from bot.misc import EnvKeys
from bot.misc.services.bot_runtime import bot_runtime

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
    """Return 1-day, 7-day, or 30-day revenue, new/active visitors, conversion & campaign attribution."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    try:
        days = int(request.query_params.get("days", "7"))
    except ValueError:
        days = 7
    if days <= 1:
        days = 1
    elif days >= 30:
        days = 30
    else:
        days = 7

    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    d7_start = today_start - timedelta(days=6)
    d30_start = today_start - timedelta(days=29)
    start_dt = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    today_key = now.strftime("%Y-%m-%d")

    date_keys = [(start_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
    rev_by_day = {k: 0.0 for k in date_keys}
    cnt_by_day = {k: 0 for k in date_keys}
    usr_by_day = {k: 0 for k in date_keys}

    bot_username = str(getattr(bot_runtime, "bot_username", "") or "").lstrip("@").strip()

    async with Database().session() as s:
        # 1. Completed orders in window -> daily revenue & count
        orders_rows = (
            await s.execute(
                select(Order.created_at, Order.total, Order.user_id)
                .where(Order.status == "completed", Order.created_at >= start_dt)
            )
        ).all()

        period_revenue = 0.0
        period_orders = 0
        period_buyers: set[int] = set()
        for created_at, total, uid in orders_rows:
            if not created_at:
                continue
            day_k = created_at.astimezone(timezone.utc).strftime("%Y-%m-%d")
            val = float(total or 0)
            if day_k in rev_by_day:
                rev_by_day[day_k] = round(rev_by_day[day_k] + val, 2)
                cnt_by_day[day_k] += 1
            period_revenue += val
            period_orders += 1
            if uid is not None:
                period_buyers.add(int(uid))

        # 1b. Visitor / Registration KPIs (Today, 7D, 30D, Total + daily new users series)
        all_users_rows = (
            await s.execute(
                select(User.telegram_id, User.registration_date, User.last_active_at, User.acquisition_source)
            )
        ).all()

        total_users = len(all_users_rows)
        new_today = 0
        new_7d = 0
        new_30d = 0
        period_new_users = 0
        active_today = 0
        active_period = 0
        user_source_map: dict[int, str] = {}
        source_new_total: dict[str, int] = {}
        source_new_period: dict[str, int] = {}

        for uid, reg_dt, last_act, acq_src in all_users_rows:
            src_key = str(acq_src or "organic").strip() or "organic"
            user_source_map[int(uid)] = src_key
            source_new_total[src_key] = source_new_total.get(src_key, 0) + 1

            reg_utc = reg_dt.astimezone(timezone.utc) if (reg_dt and reg_dt.tzinfo) else (reg_dt.replace(tzinfo=timezone.utc) if reg_dt else None)
            act_utc = last_act.astimezone(timezone.utc) if (last_act and last_act.tzinfo) else (last_act.replace(tzinfo=timezone.utc) if last_act else reg_utc)

            if reg_utc:
                if reg_utc >= today_start:
                    new_today += 1
                if reg_utc >= d7_start:
                    new_7d += 1
                if reg_utc >= d30_start:
                    new_30d += 1
                if reg_utc >= start_dt:
                    period_new_users += 1
                    source_new_period[src_key] = source_new_period.get(src_key, 0) + 1
                    dk = reg_utc.strftime("%Y-%m-%d")
                    if dk in usr_by_day:
                        usr_by_day[dk] += 1

            if act_utc:
                if act_utc >= today_start:
                    active_today += 1
                if act_utc >= start_dt:
                    active_period += 1

        # All-time completed orders grouped by user acquisition_source (for campaign ROI table!)
        all_completed_orders_rows = (
            await s.execute(select(Order.user_id, Order.total).where(Order.status == "completed"))
        ).all()
        source_orders: dict[str, int] = {}
        source_revenue: dict[str, float] = {}
        source_buyers: dict[str, set[int]] = {}
        all_buyers_set: set[int] = set()
        buyer_order_counts: dict[int, int] = {}
        for uid, total in all_completed_orders_rows:
            if uid is None:
                continue
            uid_i = int(uid)
            all_buyers_set.add(uid_i)
            buyer_order_counts[uid_i] = buyer_order_counts.get(uid_i, 0) + 1
            sk = user_source_map.get(uid_i, "organic")
            source_orders[sk] = source_orders.get(sk, 0) + 1
            source_revenue[sk] = round(source_revenue.get(sk, 0.0) + float(total or 0), 2)
            source_buyers.setdefault(sk, set()).add(uid_i)
        repeat_buyers_cnt = sum(1 for _uid, c in buyer_order_counts.items() if c >= 2)
        ranked_up_cnt = int(
            (await s.execute(select(func.count(User.telegram_id)).where(User.vip_tier.in_(["pro", "elite", "king"])))).scalar() or 0
        )

        # Named Traffic Campaigns
        camp_rows = list(
            (await s.execute(select(TrafficCampaign).order_by(TrafficCampaign.created_at.desc()))).scalars().all()
        )
        campaigns_payload = []
        seen_src_keys: set[str] = set()
        for c in camp_rows:
            sk = f"ad_{c.code}"
            seen_src_keys.add(sk)
            u_tot = source_new_total.get(sk, 0)
            u_per = source_new_period.get(sk, 0)
            b_cnt = len(source_buyers.get(sk, set()))
            o_cnt = source_orders.get(sk, 0)
            rev_v = source_revenue.get(sk, 0.0)
            conv = round((b_cnt / u_tot) * 100.0, 1) if u_tot > 0 else 0.0
            link = f"https://t.me/{bot_username}?start=ad_{c.code}" if bot_username else f"?start=ad_{c.code}"
            campaigns_payload.append(
                {
                    "id": c.id,
                    "code": c.code,
                    "name": c.name,
                    "notes": c.notes or "",
                    "link": link,
                    "clicks": int(c.total_clicks or 0),
                    "users_total": u_tot,
                    "users_period": u_per,
                    "buyers": b_cnt,
                    "orders": o_cnt,
                    "revenue": round(rev_v, 2),
                    "conversion_pct": conv,
                    "is_named": True,
                }
            )

        # Append Organic / Direct & Referrals baseline rows so total attribution adds up 100%
        for special_key, special_name in (("organic", "Direct / Organic"), ("referral", "User Referrals")):
            u_tot = source_new_total.get(special_key, 0)
            o_cnt = source_orders.get(special_key, 0)
            if u_tot > 0 or o_cnt > 0:
                b_cnt = len(source_buyers.get(special_key, set()))
                rev_v = source_revenue.get(special_key, 0.0)
                campaigns_payload.append(
                    {
                        "id": None,
                        "code": special_key,
                        "name": special_name,
                        "notes": "",
                        "link": f"https://t.me/{bot_username}" if (special_key == "organic" and bot_username) else "",
                        "clicks": u_tot,
                        "users_total": u_tot,
                        "users_period": source_new_period.get(special_key, 0),
                        "buyers": b_cnt,
                        "orders": o_cnt,
                        "revenue": round(rev_v, 2),
                        "conversion_pct": round((b_cnt / u_tot) * 100.0, 1) if u_tot > 0 else 0.0,
                        "is_named": False,
                    }
                )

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
            "bot_username": bot_username,
            "days": days,
            "summary": {
                "today_revenue": round(rev_by_day.get(today_key, 0.0), 2),
                "period_revenue": round(period_revenue, 2),
                "period_orders": period_orders,
                "avg_order": round(period_revenue / period_orders, 2) if period_orders else 0.0,
                "pending_manual": pending_manual,
                "total_users": total_users,
                "new_users_today": new_today,
                "new_users_7d": new_7d,
                "new_users_30d": new_30d,
                "period_new_users": period_new_users,
                "active_users_today": active_today,
                "active_users_period": active_period,
                "total_buyers": len(all_buyers_set),
                "repeat_buyers": repeat_buyers_cnt,
                "non_buyers": max(0, total_users - len(all_buyers_set)),
                "ranked_up_count": ranked_up_cnt,
                "period_buyers": len(period_buyers),
                "conversion_rate": round((len(all_buyers_set) / total_users) * 100.0, 1) if total_users > 0 else 0.0,
            },
            "series": {
                "labels": short_labels,
                "revenue": [rev_by_day[k] for k in date_keys],
                "orders": [cnt_by_day[k] for k in date_keys],
                "new_users": [usr_by_day[k] for k in date_keys],
            },
            "campaigns": campaigns_payload,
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


async def categories_reorder_endpoint(request: Request) -> JSONResponse:
    """Persist Drag & Drop category display_order atomically (Admin session + CSRF + RBAC required)."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized — please log in to Admin Panel."}, status_code=401)

    expected_csrf = request.session.get("admin_api_csrf")
    issued_at = request.session.get("admin_api_csrf_at", 0)
    provided_csrf = (request.headers.get("X-CSRF-Token") or "").strip()
    if not (
        expected_csrf
        and provided_csrf
        and (time.time() - issued_at) <= 7200
        and secrets.compare_digest(expected_csrf, provided_csrf)
    ):
        return JSONResponse({"ok": False, "error": "Forbidden: Invalid CSRF token."}, status_code=403)

    user_id = request.session.get("authenticated_user_id")
    if not user_id:
        return JSONResponse({"ok": False, "error": "Forbidden: Admin permission required."}, status_code=403)
    async with Database().session() as s:
        user = await s.get(User, int(user_id), options=[selectinload(User.role)])
        perms = int(user.role.permissions or 0) if (user and user.role) else 0
    if not (
        (perms & Permission.CATALOG_MANAGE) == Permission.CATALOG_MANAGE
        or (perms & Permission.SETTINGS_MANAGE) == Permission.SETTINGS_MANAGE
    ):
        return JSONResponse({"ok": False, "error": "Forbidden: CATALOG_MANAGE permission required."}, status_code=403)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)

    raw_ids = payload.get("ordered_ids")
    if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 1000:
        return JSONResponse({"ok": False, "error": "ordered_ids must be a non-empty list."}, status_code=400)

    ordered_ids: list[int] = []
    seen: set[int] = set()
    for val in raw_ids:
        try:
            cid = int(val)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": f"Invalid category id: {val}"}, status_code=400)
        if cid <= 0 or cid in seen:
            continue
        seen.add(cid)
        ordered_ids.append(cid)

    if not ordered_ids:
        return JSONResponse({"ok": False, "error": "No valid category IDs provided."}, status_code=400)

    raw_parent = payload.get("parent_id", "__UNSET__")
    scoped_parent: int | None | str = "__UNSET__"
    if raw_parent is None or raw_parent == "" or raw_parent == "root":
        scoped_parent = None
    elif raw_parent != "__UNSET__":
        try:
            scoped_parent = int(raw_parent)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "Invalid parent_id."}, status_code=400)

    updated_orders: dict[str, int] = {}
    async with Database().session() as s:
        stmt = select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc())
        if scoped_parent != "__UNSET__":
            if scoped_parent is None:
                stmt = stmt.where(Categories.parent_id.is_(None))
            else:
                stmt = stmt.where(Categories.parent_id == scoped_parent)
        else:
            stmt = stmt.where(Categories.id.in_(ordered_ids))

        rows = list((await s.execute(stmt)).scalars().all())
        if not rows:
            return JSONResponse({"ok": False, "error": "No matching categories found."}, status_code=404)

        by_id = {int(c.id): c for c in rows}
        # Group by parent_id so root categories and each parent's subcategories get clean 1..N ordering
        groups: dict[int | None, list[Categories]] = {}
        for cid in ordered_ids:
            cat = by_id.get(cid)
            if cat is not None:
                groups.setdefault(cat.parent_id, []).append(cat)

        # If scoped to a parent, also preserve any sibling not included in ordered_ids at the tail
        if scoped_parent != "__UNSET__":
            tail_list = groups.setdefault(scoped_parent, [])
            placed = {int(c.id) for c in tail_list}
            for cat in rows:
                if int(cat.id) not in placed:
                    tail_list.append(cat)

        for _pid, grp in groups.items():
            for idx, cat in enumerate(grp, start=1):
                cat.display_order = idx
                updated_orders[str(cat.id)] = idx

        await s.commit()

    await log_audit(
        "category_reorder",
        user_id=int(user_id),
        resource_type="Category",
        details=f"parent={scoped_parent}, ordered_ids={ordered_ids[:40]}",
        ip_address=request.client.host if request.client else None,
    )
    return JSONResponse({"ok": True, "updated": len(updated_orders), "orders": updated_orders})


async def create_campaign_endpoint(request: Request) -> JSONResponse:
    """Create a named deep-link TrafficCampaign (?start=ad_<code>) for group/ad attribution."""
    import re as _re

    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    expected_csrf = request.session.get("admin_api_csrf")
    issued_at = request.session.get("admin_api_csrf_at", 0)
    provided_csrf = (request.headers.get("X-CSRF-Token") or "").strip()
    if not (expected_csrf and provided_csrf and (time.time() - issued_at) <= 7200 and secrets.compare_digest(expected_csrf, provided_csrf)):
        return JSONResponse({"ok": False, "error": "Forbidden: Invalid CSRF token."}, status_code=403)

    user_id = request.session.get("authenticated_user_id")
    if not user_id:
        return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)

    name = str(payload.get("name") or "").strip()[:120]
    raw_code = str(payload.get("code") or "").strip().lower()
    notes = str(payload.get("notes") or "").strip()[:255] or None
    if not name:
        return JSONResponse({"ok": False, "error": "Campaign name is required."}, status_code=400)

    slug_src = raw_code or name.lower().replace(" ", "_")
    code = _re.sub(r"[^a-z0-9_-]", "", slug_src).strip("_-")[:40]
    if not code:
        code = f"ad{secrets.token_hex(3)}"

    async with Database().session() as s:
        exists_row = (await s.execute(select(TrafficCampaign).where(TrafficCampaign.code == code))).scalar_one_or_none()
        if exists_row is not None:
            return JSONResponse({"ok": False, "error": f"Code 'ad_{code}' already exists — choose another slug."}, status_code=409)
        camp = TrafficCampaign(code=code, name=name, notes=notes, total_clicks=0, is_active=True)
        s.add(camp)
        await s.commit()
        await s.refresh(camp)

    bot_username = str(getattr(bot_runtime, "bot_username", "") or "").lstrip("@").strip()
    link = f"https://t.me/{bot_username}?start=ad_{camp.code}" if bot_username else f"?start=ad_{camp.code}"
    await log_audit("traffic_campaign_create", user_id=int(user_id), resource_type="TrafficCampaign", resource_id=str(camp.id), details=f"code=ad_{camp.code}, name={camp.name}")
    return JSONResponse({"ok": True, "campaign": {"id": camp.id, "code": camp.code, "name": camp.name, "link": link}})


async def delete_campaign_endpoint(request: Request) -> JSONResponse:
    """Delete a named TrafficCampaign row (preserves historical user attribution)."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    expected_csrf = request.session.get("admin_api_csrf")
    issued_at = request.session.get("admin_api_csrf_at", 0)
    provided_csrf = (request.headers.get("X-CSRF-Token") or "").strip()
    if not (expected_csrf and provided_csrf and (time.time() - issued_at) <= 7200 and secrets.compare_digest(expected_csrf, provided_csrf)):
        return JSONResponse({"ok": False, "error": "Forbidden: Invalid CSRF token."}, status_code=403)

    user_id = request.session.get("authenticated_user_id")
    if not user_id:
        return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)

    try:
        payload = await request.json()
        cid = int(payload.get("id"))
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid campaign id."}, status_code=400)

    async with Database().session() as s:
        camp = await s.get(TrafficCampaign, cid)
        if not camp:
            return JSONResponse({"ok": False, "error": "Campaign not found."}, status_code=404)
        await s.delete(camp)
        await s.commit()
    await log_audit("traffic_campaign_delete", user_id=int(user_id), resource_type="TrafficCampaign", resource_id=str(cid))
    return JSONResponse({"ok": True})


dashboard_api_routes = [
    Route("/api/admin/analytics", analytics_endpoint, methods=["GET"]),
    Route("/api/admin/spotlight", spotlight_search_endpoint, methods=["GET"]),
    Route("/api/admin/support/summary", support_summary_endpoint, methods=["GET"]),
    Route("/api/admin/support/feed", support_feed_endpoint, methods=["GET"]),
    Route("/api/admin/categories/reorder", categories_reorder_endpoint, methods=["POST"]),
    Route("/api/admin/campaigns/create", create_campaign_endpoint, methods=["POST"]),
    Route("/api/admin/campaigns/delete", delete_campaign_endpoint, methods=["POST"]),
]
