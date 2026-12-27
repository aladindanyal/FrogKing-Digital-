"""Executive Store Intelligence Hub & Customer Segmentation APIs.

Provides a unified, date-range-filterable (Today / Yesterday / 7D / 30D / All Time / Custom From-To)
command center covering:
- Revenue, Net Dropship Profit, Orders & Average Order Value
- Bot Visitors (New & Active), Real Buyers, Repeat Customers (2+ orders), Window Shoppers (Visited & Didn't Buy)
- Official Channel Subscribers (live Telegram count + bot-visitor overlap + 1-click Sync)
- Ad & Group Campaign Attribution (?start=ad_<code>)
- Coupons Impact, Follow-Up / Abandoned Cart Recovery Wins, Flash Sale Performance, VIP Rank Progression
- Actionable Customer Segments with 1-click Direct DM or Targeted Segment Messaging
"""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    AbandonedPurchaseIntent,
    DigitalSupplierOrder,
    DiscountCampaign,
    Goods,
    GrowthSettings,
    Order,
    OrderFollowupLog,
    OrderItem,
    Permission,
    TrafficCampaign,
    User,
)
from bot.misc import EnvKeys
from bot.misc.services.bot_runtime import bot_runtime
from bot.misc.services.growth_service import _normalize_channel_target

logger = logging.getLogger(__name__)


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_date_window(request: Request) -> tuple[str, Optional[datetime], Optional[datetime], str]:
    """Parse preset / from / to query params into (preset, start_utc, end_utc_exclusive, human_label)."""
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_start = today_start + timedelta(days=1)

    preset = (request.query_params.get("preset") or "").strip().lower()
    raw_from = (request.query_params.get("from") or "").strip()
    raw_to = (request.query_params.get("to") or "").strip()

    # Backwards-compat support for ?days=1|7|30
    if not preset and request.query_params.get("days"):
        try:
            d = int(request.query_params.get("days", "7"))
            preset = "today" if d <= 1 else ("30d" if d >= 30 else "7d")
        except ValueError:
            preset = "7d"

    if preset == "custom" or (raw_from or raw_to):
        start_dt = None
        end_dt = None
        try:
            if raw_from:
                start_dt = datetime.strptime(raw_from[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            start_dt = None
        try:
            if raw_to:
                end_dt = datetime.strptime(raw_to[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
        except ValueError:
            end_dt = None
        if start_dt and end_dt and end_dt <= start_dt:
            end_dt = start_dt + timedelta(days=1)
        lbl = f"{raw_from or 'Start'} → {raw_to or 'Today'}"
        return "custom", start_dt, end_dt, lbl

    if preset == "today":
        return "today", today_start, tomorrow_start, "Today"
    if preset == "yesterday":
        return "yesterday", today_start - timedelta(days=1), today_start, "Yesterday"
    if preset == "30d":
        return "30d", today_start - timedelta(days=29), tomorrow_start, "Last 30 Days"
    if preset == "all":
        return "all", None, None, "All Time"
    return "7d", today_start - timedelta(days=6), tomorrow_start, "Last 7 Days"


def _in_window(dt: Optional[datetime], start_dt: Optional[datetime], end_dt: Optional[datetime]) -> bool:
    if dt is None:
        return start_dt is None and end_dt is None
    u = _utc(dt)
    if start_dt is not None and u < start_dt:
        return False
    if end_dt is not None and u >= end_dt:
        return False
    return True


def _verify_api_csrf(request: Request) -> bool:
    expected = request.session.get("admin_api_csrf")
    issued_at = request.session.get("admin_api_csrf_at", 0)
    provided = (request.headers.get("X-CSRF-Token") or "").strip()
    return bool(
        expected
        and provided
        and (time.time() - issued_at) <= 7200
        and secrets.compare_digest(expected, provided)
    )


async def _get_admin_perms(request: Request) -> tuple[Optional[int], int]:
    uid = request.session.get("authenticated_user_id")
    if not uid:
        return None, 0
    async with Database().session() as s:
        u = await s.get(User, int(uid), options=[selectinload(User.role)])
        if not u or not u.role:
            return int(uid), 0
        return int(uid), int(u.role.permissions or 0)


async def _compute_intelligence_dataset(
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
) -> dict[str, Any]:
    """Load & compute all store intelligence metrics and customer segment IDs consistently."""
    async with Database().session() as s:
        users = list((await s.execute(select(User))).scalars().all())
        orders = list((await s.execute(select(Order).order_by(Order.created_at.desc()))).scalars().all())
        order_items = list((await s.execute(select(OrderItem))).scalars().all())
        goods_rows = list((await s.execute(select(Goods.id, Goods.price))).all())
        campaigns = list(
            (await s.execute(select(TrafficCampaign).order_by(TrafficCampaign.created_at.desc()))).scalars().all()
        )
        flash_campaigns = list((await s.execute(select(DiscountCampaign))).scalars().all())
        abandoned_rows = list((await s.execute(select(AbandonedPurchaseIntent))).scalars().all())
        followup_rows = list((await s.execute(select(OrderFollowupLog))).scalars().all())
        supplier_orders = list((await s.execute(select(DigitalSupplierOrder))).scalars().all())
        growth_cfg = await s.get(GrowthSettings, 1)

    goods_price_map = {int(gid): float(gp or 0) for gid, gp in goods_rows}
    items_by_order: dict[int, list[OrderItem]] = {}
    for oi in order_items:
        items_by_order.setdefault(int(oi.order_id), []).append(oi)

    # Index follow-up & abandoned reminder timestamps per user so we attribute Follow-Up conversions accurately
    reminded_by_user: dict[int, list[datetime]] = {}
    for ab in abandoned_rows:
        if ab.reminded_at is not None:
            reminded_by_user.setdefault(int(ab.user_id), []).append(_utc(ab.reminded_at))
    followup_by_user: dict[int, list[datetime]] = {}
    for fl in followup_rows:
        if fl.user_id and fl.status == "sent" and fl.sent_at is not None:
            followup_by_user.setdefault(int(fl.user_id), []).append(_utc(fl.sent_at))

    # Helper to classify an order as Follow-Up driven or Flash Sale driven
    def _is_followup_order(o: Order) -> bool:
        code = str(o.promo_code_snapshot or "").strip().upper()
        if code.startswith(("BACK-", "THX-")):
            return True
        if o.user_id is None or o.created_at is None:
            return False
        o_dt = _utc(o.created_at)
        for r_dt in reminded_by_user.get(int(o.user_id), ()):
            if timedelta(seconds=0) <= (o_dt - r_dt) <= timedelta(hours=72):
                return True
        for f_dt in followup_by_user.get(int(o.user_id), ()):
            if timedelta(seconds=0) <= (o_dt - f_dt) <= timedelta(hours=96):
                return True
        return False

    def _is_flash_sale_order(o: Order) -> bool:
        if getattr(o, "sale_campaign_id", None) is not None or float(getattr(o, "sale_discount_total", 0) or 0) > 0:
            return True
        # Historical fallback: order placed inside a Flash Sale campaign window with item unit_price < base Goods.price
        if not flash_campaigns or o.created_at is None:
            return False
        o_dt = _utc(o.created_at)
        ois = items_by_order.get(int(o.id), [])
        for fc in flash_campaigns:
            fc_start = _utc(fc.starts_at) or _utc(fc.created_at)
            fc_end = _utc(fc.ends_at)
            if fc_start and o_dt < fc_start:
                continue
            if fc_end and o_dt > fc_end:
                continue
            for oi in ois:
                if oi.item_id and oi.item_id in goods_price_map:
                    base_p = goods_price_map[oi.item_id]
                    if base_p > 0 and float(oi.unit_price or 0) < (base_p - 0.009):
                        return True
        return False

    # User indexing
    user_map: dict[int, User] = {int(u.telegram_id): u for u in users}
    all_user_completed_orders: dict[int, int] = {}
    all_user_spent: dict[int, float] = {}
    for o in orders:
        if o.status == "completed" and o.user_id is not None:
            uid = int(o.user_id)
            all_user_completed_orders[uid] = all_user_completed_orders.get(uid, 0) + 1
            all_user_spent[uid] = round(all_user_spent.get(uid, 0.0) + float(o.total or 0), 2)

    # Filter orders & users to the selected window
    win_orders = [o for o in orders if _in_window(o.created_at, start_dt, end_dt)]
    win_completed = [o for o in win_orders if o.status == "completed"]
    win_pending = [o for o in win_orders if o.status in ("pending", "paid", "processing")]
    win_failed = [o for o in win_orders if o.status in ("failed", "cancelled", "refunded")]

    win_new_users = [u for u in users if _in_window(u.registration_date, start_dt, end_dt)]
    win_active_users = [
        u for u in users if _in_window(u.last_active_at or u.registration_date, start_dt, end_dt)
    ]

    # Supplier net profit in window
    win_sup_profit = 0.0
    win_sup_cost = 0.0
    for so in supplier_orders:
        if so.status == "completed" and _in_window(so.created_at, start_dt, end_dt):
            win_sup_profit += float(so.net_profit or 0)
            win_sup_cost += float(so.supplier_cost or 0)

    # Revenue & Attribution stats in window
    period_revenue = round(sum(float(o.total or 0) for o in win_completed), 2)
    period_orders_cnt = len(win_completed)
    avg_order = round(period_revenue / period_orders_cnt, 2) if period_orders_cnt else 0.0
    period_cashback = round(sum(float(getattr(o, "cashback_awarded", 0) or 0) for o in win_completed), 2)

    # Period buyer sets & segment sets
    period_buyer_ids: set[int] = set()
    period_buyer_order_counts: dict[int, int] = {}
    coupon_orders_cnt = 0
    coupon_revenue = 0.0
    coupon_discount_total = 0.0
    coupon_buyer_ids: set[int] = set()

    followup_orders_cnt = 0
    followup_revenue = 0.0
    followup_buyer_ids: set[int] = set()

    flash_orders_cnt = 0
    flash_revenue = 0.0
    flash_discount_total = 0.0
    flash_buyer_ids: set[int] = set()

    for o in win_completed:
        uid = int(o.user_id) if o.user_id is not None else None
        tot = float(o.total or 0)
        if uid is not None:
            period_buyer_ids.add(uid)
            period_buyer_order_counts[uid] = period_buyer_order_counts.get(uid, 0) + 1

        if o.promo_code_snapshot and str(o.promo_code_snapshot).strip():
            coupon_orders_cnt += 1
            coupon_revenue += tot
            coupon_discount_total += float(o.discount_total or 0)
            if uid is not None:
                coupon_buyer_ids.add(uid)

        if _is_followup_order(o):
            followup_orders_cnt += 1
            followup_revenue += tot
            if uid is not None:
                followup_buyer_ids.add(uid)

        if _is_flash_sale_order(o):
            flash_orders_cnt += 1
            flash_revenue += tot
            flash_discount_total += float(getattr(o, "sale_discount_total", 0) or 0)
            if uid is not None:
                flash_buyer_ids.add(uid)

    # Reminders sent in window
    win_abandoned_reminded = sum(1 for ab in abandoned_rows if ab.reminded_at and _in_window(ab.reminded_at, start_dt, end_dt))
    win_abandoned_open = sum(1 for ab in abandoned_rows if ab.status == "open" and _in_window(ab.created_at, start_dt, end_dt))
    win_followup_sent = sum(1 for fl in followup_rows if fl.status == "sent" and _in_window(fl.sent_at, start_dt, end_dt))
    total_reminders_sent = win_abandoned_reminded + win_followup_sent
    recovery_rate = round((followup_orders_cnt / total_reminders_sent) * 100.0, 1) if total_reminders_sent > 0 else 0.0

    # Global & Period customer cohort sets
    # For "all" preset, cohorts are across all users; for scoped periods, window-registered/active visitors are highlighted
    cohort_users = users if (start_dt is None and end_dt is None) else list(
        {int(u.telegram_id): u for u in (win_new_users + win_active_users)}.values()
    )
    all_real_buyer_ids = {uid for uid, cnt in all_user_completed_orders.items() if cnt >= 1}
    all_repeat_buyer_ids = {uid for uid, cnt in all_user_completed_orders.items() if cnt >= 2}
    non_buyer_ids = {int(u.telegram_id) for u in cohort_users if int(u.telegram_id) not in all_real_buyer_ids}

    # VIP rank counts across all users
    rank_counts = {"member": 0, "pro": 0, "elite": 0, "king": 0}
    ranked_up_ids: set[int] = set()
    for u in users:
        t = str(getattr(u, "vip_tier", "member") or "member").lower()
        if t not in rank_counts:
            t = "member"
        rank_counts[t] += 1
        if t in ("pro", "elite", "king"):
            ranked_up_ids.add(int(u.telegram_id))

    # Channel subscription overlap among bot users
    channel_joined_ids = {int(u.telegram_id) for u in users if getattr(u, "is_channel_member", None) is True}
    channel_checked_cnt = sum(1 for u in users if getattr(u, "is_channel_member", None) is not None)
    channel_missing_ids = {int(u.telegram_id) for u in users if getattr(u, "is_channel_member", None) is not True}
    sales_channel = str(getattr(growth_cfg, "sales_feed_channel", "") or "").strip() if growth_cfg else ""

    # Campaign attribution table (scoped cleanly to selected date window!)
    bot_username = str(getattr(bot_runtime, "bot_username", "") or "").lstrip("@").strip()
    source_new_win: dict[str, int] = {}
    source_new_all: dict[str, int] = {}
    source_users_all: dict[str, set[int]] = {}
    for u in users:
        sk = str(getattr(u, "acquisition_source", "") or "organic").strip() or "organic"
        uid = int(u.telegram_id)
        source_new_all[sk] = source_new_all.get(sk, 0) + 1
        source_users_all.setdefault(sk, set()).add(uid)
        if _in_window(u.registration_date, start_dt, end_dt):
            source_new_win[sk] = source_new_win.get(sk, 0) + 1

    source_win_orders: dict[str, int] = {}
    source_win_rev: dict[str, float] = {}
    source_win_buyers: dict[str, set[int]] = {}
    for o in win_completed:
        if o.user_id is None:
            continue
        uid = int(o.user_id)
        u_obj = user_map.get(uid)
        sk = str(getattr(u_obj, "acquisition_source", "") or "organic").strip() if u_obj else "organic"
        sk = sk or "organic"
        source_win_orders[sk] = source_win_orders.get(sk, 0) + 1
        source_win_rev[sk] = round(source_win_rev.get(sk, 0.0) + float(o.total or 0), 2)
        source_win_buyers.setdefault(sk, set()).add(uid)

    campaign_rows_payload: list[dict[str, Any]] = []
    for c in campaigns:
        sk = f"ad_{c.code}"
        u_tot = source_new_all.get(sk, 0)
        u_win = source_new_win.get(sk, 0)
        b_cnt = len(source_win_buyers.get(sk, set()))
        o_cnt = source_win_orders.get(sk, 0)
        rev_v = source_win_rev.get(sk, 0.0)
        denom = u_win if (start_dt is not None and u_win > 0) else u_tot
        conv = round((b_cnt / denom) * 100.0, 1) if denom > 0 else 0.0
        link = f"https://t.me/{bot_username}?start=ad_{c.code}" if bot_username else f"?start=ad_{c.code}"
        campaign_rows_payload.append(
            {
                "id": c.id,
                "code": c.code,
                "source_key": sk,
                "name": c.name,
                "link": link,
                "clicks": int(c.total_clicks or 0),
                "users_period": u_win,
                "users_total": u_tot,
                "buyers": b_cnt,
                "orders": o_cnt,
                "revenue": round(rev_v, 2),
                "conversion_pct": conv,
                "is_named": True,
            }
        )

    for special_key, special_name in (("organic", "Direct / Organic"), ("referral", "User Referrals")):
        u_tot = source_new_all.get(special_key, 0)
        o_cnt = source_win_orders.get(special_key, 0)
        if u_tot > 0 or o_cnt > 0:
            u_win = source_new_win.get(special_key, 0)
            b_cnt = len(source_win_buyers.get(special_key, set()))
            rev_v = source_win_rev.get(special_key, 0.0)
            denom = u_win if (start_dt is not None and u_win > 0) else u_tot
            campaign_rows_payload.append(
                {
                    "id": None,
                    "code": special_key,
                    "source_key": special_key,
                    "name": special_name,
                    "link": f"https://t.me/{bot_username}" if (special_key == "organic" and bot_username) else "",
                    "clicks": u_tot,
                    "users_period": u_win,
                    "users_total": u_tot,
                    "buyers": b_cnt,
                    "orders": o_cnt,
                    "revenue": round(rev_v, 2),
                    "conversion_pct": round((b_cnt / denom) * 100.0, 1) if denom > 0 else 0.0,
                    "is_named": False,
                }
            )

    # Daily velocity series for chart
    now = datetime.now(timezone.utc)
    if start_dt and end_dt:
        span_days = max(1, min(90, (end_dt - start_dt).days))
        series_start = end_dt - timedelta(days=span_days)
    else:
        span_days = 30
        series_start = (now - timedelta(days=29)).replace(hour=0, minute=0, second=0, microsecond=0)

    day_keys = [(series_start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(span_days)]
    rev_day = {k: 0.0 for k in day_keys}
    ord_day = {k: 0 for k in day_keys}
    vis_day = {k: 0 for k in day_keys}
    for o in win_completed:
        if o.created_at:
            dk = _utc(o.created_at).strftime("%Y-%m-%d")
            if dk in rev_day:
                rev_day[dk] = round(rev_day[dk] + float(o.total or 0), 2)
                ord_day[dk] += 1
    for u in win_new_users:
        if u.registration_date:
            dk = _utc(u.registration_date).strftime("%Y-%m-%d")
            if dk in vis_day:
                vis_day[dk] += 1

    # Segment map for instant customer drilldown & targeted messaging
    segments_ids: dict[str, set[int]] = {
        "non_buyers": non_buyer_ids,
        "buyers": period_buyer_ids if (start_dt is not None) else all_real_buyer_ids,
        "all_buyers": all_real_buyer_ids,
        "repeat_buyers": all_repeat_buyer_ids,
        "ranked_up": ranked_up_ids,
        "channel_joined": channel_joined_ids,
        "channel_missing": channel_missing_ids,
        "coupon_users": coupon_buyer_ids,
        "followup_converted": followup_buyer_ids,
        "flash_sale_buyers": flash_buyer_ids,
        "new_visitors": {int(u.telegram_id) for u in win_new_users},
    }
    for sk, uids in source_users_all.items():
        segments_ids[f"source:{sk}"] = uids

    return {
        "users_map": user_map,
        "all_user_completed_orders": all_user_completed_orders,
        "all_user_spent": all_user_spent,
        "segments_ids": segments_ids,
        "sales_channel": sales_channel,
        "bot_username": bot_username,
        "summary": {
            "revenue": period_revenue,
            "net_profit": round(win_sup_profit, 2),
            "supplier_cost": round(win_sup_cost, 2),
            "cashback_awarded": period_cashback,
            "orders_completed": period_orders_cnt,
            "orders_pending": len(win_pending),
            "orders_failed": len(win_failed),
            "avg_order": avg_order,
            "total_users": len(users),
            "new_visitors": len(win_new_users),
            "active_visitors": len(win_active_users),
            "period_buyers": len(period_buyer_ids),
            "real_buyers_total": len(all_real_buyer_ids),
            "repeat_buyers_total": len(all_repeat_buyer_ids),
            "repeat_rate_pct": round((len(all_repeat_buyer_ids) / len(all_real_buyer_ids)) * 100.0, 1) if all_real_buyer_ids else 0.0,
            "non_buyers_count": len(non_buyer_ids),
            "conversion_rate_pct": round((len(all_real_buyer_ids) / len(users)) * 100.0, 1) if users else 0.0,
            "channel_name": sales_channel,
            "channel_bot_subscribers": len(channel_joined_ids),
            "channel_checked_users": channel_checked_cnt,
            "channel_missing_users": len(channel_missing_ids),
            "channel_overlap_pct": round((len(channel_joined_ids) / len(users)) * 100.0, 1) if users else 0.0,
            "coupons_orders": coupon_orders_cnt,
            "coupons_buyers": len(coupon_buyer_ids),
            "coupons_revenue": round(coupon_revenue, 2),
            "coupons_discount": round(coupon_discount_total, 2),
            "followup_reminders_sent": total_reminders_sent,
            "followup_open_abandoned": win_abandoned_open,
            "followup_orders": followup_orders_cnt,
            "followup_buyers": len(followup_buyer_ids),
            "followup_revenue": round(followup_revenue, 2),
            "followup_recovery_pct": recovery_rate,
            "flash_orders": flash_orders_cnt,
            "flash_buyers": len(flash_buyer_ids),
            "flash_revenue": round(flash_revenue, 2),
            "flash_discount": round(flash_discount_total, 2),
            "ranks": rank_counts,
            "ranked_up_count": len(ranked_up_ids),
        },
        "series": {
            "labels": [datetime.strptime(k, "%Y-%m-%d").strftime("%b %d") for k in day_keys],
            "revenue": [rev_day[k] for k in day_keys],
            "orders": [ord_day[k] for k in day_keys],
            "visitors": [vis_day[k] for k in day_keys],
        },
        "campaigns": campaign_rows_payload,
    }


def _serialize_customer_row(
    u: User,
    orders_cnt: int,
    spent: float,
) -> dict[str, Any]:
    full_name = " ".join(x for x in [u.first_name, u.last_name] if x).strip() or f"User {u.telegram_id}"
    reg = _utc(u.registration_date)
    act = _utc(u.last_active_at or u.registration_date)
    return {
        "telegram_id": int(u.telegram_id),
        "name": full_name,
        "username": u.telegram_username or "",
        "vip_tier": str(getattr(u, "vip_tier", "member") or "member").lower(),
        "balance": round(float(u.balance or 0), 2),
        "orders": int(orders_cnt),
        "spent": round(float(spent or 0), 2),
        "source": str(getattr(u, "acquisition_source", "") or "organic"),
        "is_channel_member": getattr(u, "is_channel_member", None),
        "is_blocked": bool(u.is_blocked),
        "registered_at": reg.strftime("%d %b %Y") if reg else "—",
        "last_active": act.strftime("%d %b · %H:%M") if act else "—",
        "edit_url": f"/admin/user/edit/{u.telegram_id}?return_to=/admin/intelligence",
    }


# ---------------------------------------------------------------------------
# JSON API Endpoints
# ---------------------------------------------------------------------------

async def intelligence_summary_api(request: Request) -> JSONResponse:
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    preset, start_dt, end_dt, label = parse_date_window(request)
    ds = await _compute_intelligence_dataset(start_dt, end_dt)

    # Fetch live Telegram total channel subscriber count (cached 60s on function attribute)
    live_channel_members: Optional[int] = None
    ch_name = ds["sales_channel"]
    if ch_name and bot_runtime.connected and bot_runtime.bot is not None:
        cache = getattr(intelligence_summary_api, "_ch_cache", None)
        now_t = time.monotonic()
        if cache and cache.get("ch") == ch_name and (now_t - cache.get("ts", 0)) < 60:
            live_channel_members = cache.get("count")
        else:
            try:
                live_channel_members = int(
                    await bot_runtime.bot.get_chat_member_count(_normalize_channel_target(ch_name))
                )
                intelligence_summary_api._ch_cache = {"ch": ch_name, "count": live_channel_members, "ts": now_t}
            except Exception:
                live_channel_members = None

    ds["summary"]["channel_live_members"] = live_channel_members

    return JSONResponse(
        {
            "ok": True,
            "currency": EnvKeys.PAY_CURRENCY or "USD",
            "preset": preset,
            "label": label,
            "bot_username": ds["bot_username"],
            "summary": ds["summary"],
            "series": ds["series"],
            "campaigns": ds["campaigns"],
            "segment_counts": {k: len(v) for k, v in ds["segments_ids"].items() if not k.startswith("source:")},
        }
    )


async def intelligence_segment_api(request: Request) -> JSONResponse:
    """Return actionable list of customers belonging to a specific segment (for viewing & direct outreach)."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    preset, start_dt, end_dt, label = parse_date_window(request)
    seg = (request.query_params.get("segment") or "non_buyers").strip()
    search_q = (request.query_params.get("q") or "").strip().lower()

    ds = await _compute_intelligence_dataset(start_dt, end_dt)
    uids = ds["segments_ids"].get(seg, set())
    u_map = ds["users_map"]
    o_cnts = ds["all_user_completed_orders"]
    u_spent = ds["all_user_spent"]

    rows: list[dict[str, Any]] = []
    for uid in uids:
        u = u_map.get(uid)
        if not u:
            continue
        item = _serialize_customer_row(u, o_cnts.get(uid, 0), u_spent.get(uid, 0.0))
        if search_q:
            hay = f"{item['telegram_id']} {item['name']} {item['username']} {item['source']} {item['vip_tier']}".lower()
            if search_q not in hay:
                continue
        rows.append(item)

    # Sort richest/most-recent first
    rows.sort(key=lambda r: (r["spent"], r["orders"], r["telegram_id"]), reverse=True)
    return JSONResponse(
        {
            "ok": True,
            "segment": seg,
            "label": label,
            "total": len(rows),
            "currency": EnvKeys.PAY_CURRENCY or "USD",
            "customers": rows[:250],
        }
    )


async def intelligence_sync_channel_api(request: Request) -> JSONResponse:
    """Actively verify which bot visitors are currently subscribed to the Official Telegram Channel."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    if not _verify_api_csrf(request):
        return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
    if not bot_runtime.connected or bot_runtime.bot is None:
        return JSONResponse({"ok": False, "error": "Bot is offline — reconnect in Bot Control first."}, status_code=400)

    async with Database().session() as s:
        gs = await s.get(GrowthSettings, 1)
        raw_ch = str(getattr(gs, "sales_feed_channel", "") or "").strip() if gs else ""
        if not raw_ch:
            return JSONResponse({"ok": False, "error": "No Official Channel configured yet in Growth & Loyalty."}, status_code=400)
        users = list((await s.execute(select(User).order_by(User.registration_date.desc()).limit(300))).scalars().all())

    ch_target = _normalize_channel_target(raw_ch)
    bot = bot_runtime.bot
    now = datetime.now(timezone.utc)
    joined = 0
    checked = 0
    results: list[tuple[int, bool]] = []

    for u in users:
        try:
            mem = await bot.get_chat_member(chat_id=ch_target, user_id=int(u.telegram_id))
            st = str(getattr(mem, "status", "") or "").lower()
            is_in = st in ("member", "administrator", "creator", "restricted")
            results.append((int(u.telegram_id), is_in))
            if is_in:
                joined += 1
            checked += 1
            await asyncio.sleep(0.03)
        except Exception:
            results.append((int(u.telegram_id), False))
            checked += 1

    async with Database().session() as s:
        for uid, is_in in results:
            u_obj = await s.get(User, uid)
            if u_obj:
                u_obj.is_channel_member = is_in
                u_obj.channel_checked_at = now
        await s.commit()

    live_count = None
    try:
        live_count = int(await bot.get_chat_member_count(ch_target))
        intelligence_summary_api._ch_cache = {"ch": raw_ch, "count": live_count, "ts": time.monotonic()}
    except Exception:
        pass

    return JSONResponse(
        {
            "ok": True,
            "channel": raw_ch,
            "checked": checked,
            "joined": joined,
            "live_members": live_count,
        }
    )


async def intelligence_message_api(request: Request) -> JSONResponse:
    """Send a direct targeted Telegram message to 1 specific customer OR an entire customer segment."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    if not _verify_api_csrf(request):
        return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)

    admin_id, perms = await _get_admin_perms(request)
    if not admin_id or not (
        (perms & Permission.BROADCAST) == Permission.BROADCAST
        or (perms & Permission.USERS_MANAGE) == Permission.USERS_MANAGE
    ):
        return JSONResponse({"ok": False, "error": "Forbidden: BROADCAST or USERS_MANAGE permission required."}, status_code=403)

    if not bot_runtime.connected or bot_runtime.bot is None:
        return JSONResponse({"ok": False, "error": "Bot is offline — reconnect in Bot Control first."}, status_code=400)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)

    text_body = str(payload.get("message") or "").strip()
    if not text_body:
        return JSONResponse({"ok": False, "error": "Message text cannot be empty."}, status_code=400)
    if len(text_body) > 3800:
        return JSONResponse({"ok": False, "error": "Message is too long (max 3800 characters)."}, status_code=400)

    raw_ids = payload.get("user_ids") or []
    target_ids: list[int] = []
    seen: set[int] = set()
    for rid in raw_ids:
        try:
            uid = int(rid)
        except (TypeError, ValueError):
            continue
        if uid > 0 and uid not in seen:
            seen.add(uid)
            target_ids.append(uid)

    if not target_ids:
        return JSONResponse({"ok": False, "error": "No target customers selected."}, status_code=400)
    if len(target_ids) > 250:
        return JSONResponse({"ok": False, "error": "Direct segment messaging supports up to 250 users at once. Use Broadcast Center for larger lists."}, status_code=400)

    from aiogram.exceptions import TelegramRetryAfter

    safe_html = html.escape(text_body)
    bot = bot_runtime.bot
    sent = 0
    failed = 0
    for uid in target_ids:
        try:
            await bot.send_message(chat_id=uid, text=safe_html, parse_mode="HTML", disable_web_page_preview=True)
            sent += 1
        except TelegramRetryAfter as ra:
            await asyncio.sleep(min(float(getattr(ra, "retry_after", 2) or 2), 10.0) + 0.2)
            try:
                await bot.send_message(chat_id=uid, text=safe_html, parse_mode="HTML", disable_web_page_preview=True)
                sent += 1
            except Exception:
                failed += 1
        except Exception:
            failed += 1
        if len(target_ids) > 1:
            await asyncio.sleep(0.06)

    await log_audit(
        "intelligence_segment_message",
        user_id=admin_id,
        resource_type="CustomerSegment",
        details=f"segment={payload.get('segment', 'direct')}, targets={len(target_ids)}, sent={sent}, failed={failed}",
        ip_address=request.client.host if request.client else None,
    )
    return JSONResponse({"ok": True, "sent": sent, "failed": failed, "total": len(target_ids)})


# ---------------------------------------------------------------------------
# Visible SQLAdmin View: /admin/intelligence
# ---------------------------------------------------------------------------

class StoreIntelligenceView(BaseView):
    """Executive Store Intelligence Hub (Analytics, Funnels, Channel & Customer Segments)."""

    name = "Store Intelligence"
    icon = "fa-solid fa-chart-line"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/intelligence", methods=["GET"])
    async def intelligence_page_get(self, request: Request):
        admin_id, perms = await _get_admin_perms(request)
        if not admin_id or not (
            (perms & Permission.STATS_VIEW) == Permission.STATS_VIEW
            or (perms & Permission.SETTINGS_MANAGE) == Permission.SETTINGS_MANAGE
        ):
            return PlainTextResponse("Forbidden: STATS_VIEW permission required", status_code=403)

        async with Database().session() as s:
            gs = await s.get(GrowthSettings, 1)
            sales_channel = str(getattr(gs, "sales_feed_channel", "") or "").strip() if gs else ""

        return await self.templates.TemplateResponse(
            request,
            "admin/store_intelligence.html",
            context={
                "request": request,
                "currency": EnvKeys.PAY_CURRENCY or "USD",
                "sales_channel": sales_channel,
                "bot_username": str(getattr(bot_runtime, "bot_username", "") or "").lstrip("@").strip(),
            },
        )


intelligence_api_routes = [
    Route("/api/admin/intelligence/summary", intelligence_summary_api, methods=["GET"]),
    Route("/api/admin/intelligence/segment", intelligence_segment_api, methods=["GET"]),
    Route("/api/admin/intelligence/sync-channel", intelligence_sync_channel_api, methods=["POST"]),
    Route("/api/admin/intelligence/message", intelligence_message_api, methods=["POST"]),
]
