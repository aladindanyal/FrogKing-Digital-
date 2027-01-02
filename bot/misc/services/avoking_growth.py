"""AvoKing Phase 3 Growth Engine: Verified Reviews, Trust Ticker, Cashback Club, Referrals & Auto-Renewal Push."""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

import aiohttp
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.main import Database
from bot.database.models.main import (
    Categories,
    DiscountCampaign,
    Goods,
    PromoCodes,
    WebAbandonedIntent,
    WebIncomingPayment,
    WebNotification,
    WebOrder,
    WebRestockAlert,
    WebReview,
    WebStoreSettings,
    WebVisitor,
)
from bot.misc.services.avoking_push import ensure_vapid_keys, send_web_push

logger = logging.getLogger(__name__)


def _q2(val: Decimal | float | str | int) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def infer_subscription_days(*texts: Optional[str]) -> Optional[int]:
    """Detect subscription validity in days from Arabic/English product name or specs (None for one-time items)."""
    joined = " ".join(str(t or "") for t in texts).lower()
    if not joined.strip():
        return None
    if any(k in joined for k in ("otp", "كود تحقق", "تأكيد رقم", "credit", "كريدت", "token", "رصيد", "شحن")):
        if not any(k in joined for k in ("شهر", "سنة", "month", "year", "يوم", "day")):
            return None

    # Years
    m_yr = re.search(r"(\d+)\s*(?:year|years|yr|yrs|سنوات|سنة|سنه|عام)", joined)
    if m_yr:
        return min(730, max(30, int(m_yr.group(1)) * 365))
    if any(k in joined for k in ("سنة كاملة", "سنة", "سنوي", "annual", "yearly", "1y")):
        return 365

    # Months
    m_mo = re.search(r"(\d+)\s*(?:month|months|mo|mos|m\b|أشهر|اشهر|شهر|شهور)", joined)
    if m_mo:
        n = int(m_mo.group(1))
        if 1 <= n <= 24:
            return n * 30
    if "شهرين" in joined or "شهران" in joined:
        return 60
    if any(k in joined for k in ("شهر واحد", "شهري", "monthly", "شهر")):
        return 30

    # Days / Weeks
    m_d = re.search(r"(\d+)\s*(?:day|days|يوم|أيام|ايام)", joined)
    if m_d:
        d = int(m_d.group(1))
        if 7 <= d <= 365:
            return d
    if any(k in joined for k in ("أسبوع", "اسبوع", "week")):
        return 7

    return None


def compute_vip_tier(completed_orders: int, total_spent_jod: float) -> dict[str, str]:
    cnt = int(completed_orders or 0)
    spent = float(total_spent_jod or 0)
    if cnt >= 5 or spent >= 50.0:
        return {"key": "gold", "label": "👑 ملكي VIP", "color": "#b45309"}
    if cnt >= 2 or spent >= 15.0:
        return {"key": "silver", "label": "🥈 عضو فضي", "color": "#475569"}
    if cnt >= 1:
        return {"key": "bronze", "label": "🥉 عضو برونزي", "color": "#92400e"}
    return {"key": "member", "label": "🥑 عضو AvoKing", "color": "#2c7a0e"}


async def send_visitor_web_push(
    session: AsyncSession,
    visitor: Optional[WebVisitor],
    *,
    title: str,
    body: str,
    url: str = "/",
    settings: Optional[WebStoreSettings] = None,
) -> bool:
    """Send a free instant Web Push notification to a single AvoKing visitor if subscribed."""
    if visitor is None:
        return False
    sub = visitor.push_subscription
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        return False
    try:
        from bot.misc.services.avoking_service import get_or_create_web_settings

        s = settings or await get_or_create_web_settings(session)
        pub_b64, priv_key = await ensure_vapid_keys(session)
        domain = (s.domain or "avoking.shop").strip()
        async with aiohttp.ClientSession() as http:
            ok, status_code, _ = await send_web_push(
                http,
                sub,
                title=title[:120],
                body=body[:240],
                url=url or "/",
                pub_b64=pub_b64,
                priv_key=priv_key,
                subject=f"mailto:support@{domain}",
            )
            if status_code in (404, 410):
                visitor.push_subscription = None
            return ok
    except Exception as exc:
        logger.debug("send_visitor_web_push skipped/failed: %s", exc)
        return False


async def bind_visitor_referral_if_eligible(
    session: AsyncSession,
    visitor: WebVisitor,
    ref_raw: Optional[str],
) -> bool:
    """Bind `?ref=ID-XXXX` referral attribution on first visit (never self-referral, never overwrites)."""
    if not ref_raw or visitor.referred_by_visitor_id is not None or int(visitor.total_orders or 0) > 0:
        return False
    from bot.misc.services.avoking_service import normalize_member_code

    mcode = normalize_member_code(ref_raw)
    if not mcode:
        return False
    referrer = (
        await session.execute(select(WebVisitor).where(func.upper(WebVisitor.member_code) == mcode))
    ).scalar_one_or_none()
    if referrer is None or int(referrer.id) == int(visitor.id):
        return False
    visitor.referred_by_visitor_id = int(referrer.id)
    if not visitor.acquisition_source or visitor.acquisition_source == "organic":
        visitor.acquisition_source = f"ref:{mcode}"
    await session.flush()
    return True


async def award_loyalty_and_renewal_on_order_complete(
    session: AsyncSession,
    order: WebOrder,
    settings: Optional[WebStoreSettings] = None,
) -> dict[str, Any]:
    """Idempotently credit Cashback Club wallet, reward Referrer, & stamp subscription expiry on completion."""
    from bot.misc.services.avoking_service import get_or_create_web_settings

    s = settings or await get_or_create_web_settings(session)
    now = datetime.now(timezone.utc)
    info: dict[str, Any] = {
        "cashback_earned_jod": Decimal("0.00"),
        "referrer_visitor_id": None,
        "referrer_reward_jod": Decimal("0.00"),
        "subscription_days": order.subscription_days,
    }

    # 1. Auto-detect & stamp subscription expiry for Auto-Renewal Push Reminders
    if order.expires_at is None:
        days = order.subscription_days or infer_subscription_days(order.product_name_snapshot)
        if days and days >= 7:
            order.subscription_days = int(days)
            base_dt = _utc(order.completed_at) or now
            order.expires_at = base_dt + timedelta(days=int(days))
            info["subscription_days"] = int(days)

    if order.visitor_id is None:
        return info

    visitor = await session.get(WebVisitor, int(order.visitor_id))
    if visitor is None:
        return info

    # 2. Cashback Club credit (idempotent: only credits once when order.cashback_earned_jod == 0)
    if bool(getattr(s, "cashback_enabled", True)) and _q2(order.cashback_earned_jod or 0) <= Decimal("0.00"):
        pct = Decimal(str(getattr(s, "cashback_percent", Decimal("5.00")) or 0))
        if pct > 0 and _q2(order.total_jod or 0) > Decimal("0.00"):
            earned = _q2(Decimal(str(order.total_jod)) * pct / Decimal("100"))
            if earned > Decimal("0.00"):
                order.cashback_earned_jod = earned
                visitor.cashback_balance_jod = _q2(Decimal(str(visitor.cashback_balance_jod or 0)) + earned)
                info["cashback_earned_jod"] = earned

    # 3. Referrer Reward once referred friend's CUMULATIVE confirmed purchases reach min spend threshold (anti-fraud!)
    if (
        bool(getattr(s, "referral_enabled", True))
        and visitor.referred_by_visitor_id is not None
        and not bool(visitor.referral_rewarded)
    ):
        min_spend = _q2(getattr(s, "referral_min_friend_spend_jod", Decimal("5.00")) or 0)
        # Sum all paid/completed orders belonging to this invited friend (including the current order just completed)
        db_friend_spend = _q2(
            (
                await session.execute(
                    select(func.coalesce(func.sum(WebOrder.total_jod), 0)).where(
                        WebOrder.visitor_id == visitor.id,
                        WebOrder.status.in_(("paid", "completed")),
                    )
                )
            ).scalar_one()
            or 0
        )
        cum_spend = max(db_friend_spend, _q2(visitor.total_spent_jod or 0))
        if cum_spend >= min_spend:
            referrer = await session.get(WebVisitor, int(visitor.referred_by_visitor_id))
            reward_jod = _q2(getattr(s, "referral_referrer_reward_jod", Decimal("0.50")) or 0)
            if referrer is not None and int(referrer.id) != int(visitor.id) and reward_jod > Decimal("0.00"):
                referrer.cashback_balance_jod = _q2(Decimal(str(referrer.cashback_balance_jod or 0)) + reward_jod)
                visitor.referral_rewarded = True
                info["referrer_visitor_id"] = int(referrer.id)
                info["referrer_reward_jod"] = reward_jod

    await session.flush()
    return info


async def refund_order_cashback_on_cancel(session: AsyncSession, order: WebOrder) -> Decimal:
    """Safely return any reserved cashback_used_jod back to visitor's wallet if an unconfirmed order is cancelled."""
    used = _q2(getattr(order, "cashback_used_jod", 0) or 0)
    if used <= Decimal("0.00") or order.visitor_id is None:
        return Decimal("0.00")
    visitor = await session.get(WebVisitor, int(order.visitor_id))
    if visitor is None:
        return Decimal("0.00")
    visitor.cashback_balance_jod = _q2(Decimal(str(visitor.cashback_balance_jod or 0)) + used)
    order.cashback_used_jod = Decimal("0.00")
    await session.flush()
    return used


async def dispatch_avoking_renewal_pushes() -> int:
    """Background task: send free Web Push renewal reminders to AvoKing subscribers expiring soon."""
    from bot.misc.services.avoking_service import get_or_create_web_settings

    sent = 0
    async with Database().session() as session:
        s = await get_or_create_web_settings(session)
        if not bool(getattr(s, "renewal_reminders_enabled", True)):
            return 0

        days_before = max(1, min(30, int(getattr(s, "renewal_remind_days_before", 3) or 3)))
        now = datetime.now(timezone.utc)
        win_end = now + timedelta(days=days_before)
        win_start = now - timedelta(days=2)

        rows = (
            await session.execute(
                select(WebOrder, WebVisitor)
                .join(WebVisitor, WebVisitor.id == WebOrder.visitor_id)
                .where(
                    WebOrder.status == "completed",
                    WebOrder.expires_at.isnot(None),
                    WebOrder.renewal_notified_at.is_(None),
                    WebOrder.expires_at <= win_end,
                    WebOrder.expires_at >= win_start,
                )
                .limit(50)
            )
        ).all()

        if not rows:
            return 0

        pub_b64, priv_key = await ensure_vapid_keys(session)
        domain = (s.domain or "avoking.shop").strip()
        store_name = s.store_name or "AvoKing"

        async with aiohttp.ClientSession() as http:
            for order, vis in rows:
                sub = vis.push_subscription
                if not isinstance(sub, dict) or not sub.get("endpoint"):
                    continue
                exp_dt = _utc(order.expires_at)
                days_left = max(0, int(((exp_dt - now).total_seconds() + 43200) // 86400)) if exp_dt else 1
                when_txt = "اليوم" if days_left == 0 else ("غداً" if days_left == 1 else f"خلال {days_left} أيام")
                title = f"⏳ تذكير تجديد اشتراكك في {store_name}"
                body = f"اشتراكك في {order.product_name_snapshot} ينتهي {when_txt} — جدّده الآن بضغطة واحدة مع رصيد الكاش باك الخاص بك!"
                try:
                    ok, status_code, _ = await send_web_push(
                        http,
                        sub,
                        title=title,
                        body=body,
                        url="/?open=orders",
                        pub_b64=pub_b64,
                        priv_key=priv_key,
                        subject=f"mailto:support@{domain}",
                    )
                    if ok:
                        order.renewal_notified_at = now
                        sent += 1
                    elif status_code in (404, 410):
                        vis.push_subscription = None
                except Exception as exc:
                    logger.debug("AvoKing renewal push failed for order %s: %s", order.public_id, exc)

        if sent > 0:
            await session.commit()
            logger.info("AvoKing Auto-Renewal Push Worker sent %s reminder(s)", sent)
    return sent


async def build_public_trust_and_reviews(session: AsyncSession, settings: WebStoreSettings) -> dict[str, Any]:
    """Assemble live verified reviews & subtle social proof trust ticker items for the storefront."""
    reviews_on = bool(getattr(settings, "reviews_enabled", True))
    ticker_on = bool(getattr(settings, "trust_ticker_enabled", True))

    approved_rows = (
        await session.execute(
            select(WebReview)
            .where(WebReview.is_approved.is_(True))
            .order_by(desc(WebReview.created_at))
            .limit(24)
        )
    ).scalars().all()

    completed_cnt = int(
        (
            await session.execute(
                select(func.count(WebOrder.id)).where(WebOrder.status.in_(("paid", "completed")))
            )
        ).scalar_one()
        or 0
    )

    avg_rating = 5.0
    if approved_rows:
        avg_rating = round(sum(int(r.rating or 5) for r in approved_rows) / len(approved_rows), 1)

    reviews_out = [
        {
            "id": int(r.id),
            "customer_name": r.customer_name,
            "customer_city": r.customer_city or "الأردن",
            "product_name": r.product_name,
            "rating": int(r.rating or 5),
            "comment": r.comment or "",
            "is_verified_buyer": bool(r.is_verified_buyer),
            "created_at": r.created_at.isoformat() if r.created_at else "",
        }
        for r in approved_rows
    ]

    # Build calm, authentic Apple-style rotating trust ticker lines (Admin custom phrases take priority!)
    ticker_items: list[str] = []
    if ticker_on:
        custom_raw = (getattr(settings, "trust_ticker_texts", None) or "").strip()
        if custom_raw:
            ticker_items = [ln.strip()[:90] for ln in custom_raw.splitlines() if ln.strip()][:12]
        if not ticker_items:
            recent_done = (
                await session.execute(
                    select(WebOrder)
                    .where(WebOrder.status.in_(("paid", "completed")))
                    .order_by(desc(WebOrder.completed_at), desc(WebOrder.created_at))
                    .limit(6)
                )
            ).scalars().all()
            for o in recent_done:
                nm = (o.customer_name or "").strip()
                if not nm or nm.lower().startswith(("زائر", "guest", "visitor", "id-")):
                    nm = "عميل"
                else:
                    nm = nm.split()[0]
                prod_short = (o.product_name_snapshot or "")[:24]
                ticker_items.append(f"✓ {nm} فعّل {prod_short}")
            for rv in reviews_out[:4]:
                if rv["rating"] >= 4 and rv["comment"]:
                    snippet = rv["comment"][:32] + ("…" if len(rv["comment"]) > 32 else "")
                    ticker_items.append(f"⭐ {rv['customer_name']}: «{snippet}»")
            if not ticker_items:
                ticker_items = [
                    "✓ تسليم رقمي فوري بالأردن",
                    "🛡️ ضمان مكتوب لكل اشتراك",
                    "🏦 دفع سريع عبر كليك CliQ",
                ]

    # Build real-time recent purchases feed for subtle floating Apple Glass Social Proof popups
    live_popups_on = bool(getattr(settings, "live_purchase_popups_enabled", True))
    live_purchases: list[dict[str, Any]] = []
    if live_popups_on:
        from bot.misc.services.avoking_service import infer_brand_icon_key

        now_utc = datetime.now(timezone.utc)
        recent_real = (
            await session.execute(
                select(WebOrder)
                .where(WebOrder.status.in_(("paid", "completed")))
                .order_by(desc(WebOrder.completed_at), desc(WebOrder.created_at))
                .limit(10)
            )
        ).scalars().all()
        for o in recent_real:
            nm = (o.customer_name or "").strip()
            if not nm or nm.lower().startswith(("زائر", "guest", "visitor", "id-")):
                first_name = "عميل من الأردن"
            else:
                first_name = nm.split()[0][:22]
            dt_ref = _utc(o.completed_at) or _utc(o.created_at) or now_utc
            mins_ago = max(1, int((now_utc - dt_ref).total_seconds() // 60))
            if mins_ago < 60:
                ago_txt = f"منذ {mins_ago} دقيقة"
            elif mins_ago < 1440:
                hrs = mins_ago // 60
                ago_txt = "منذ ساعة" if hrs == 1 else (f"منذ ساعتين" if hrs == 2 else f"منذ {hrs} ساعات")
            else:
                days = mins_ago // 1440
                ago_txt = "أمس" if days == 1 else f"منذ {min(days, 14)} يوم"
            live_purchases.append({
                "goods_id": int(o.goods_id) if o.goods_id else None,
                "buyer": first_name,
                "product_name": (o.product_name_snapshot or "")[:44],
                "icon_key": infer_brand_icon_key(o.product_name_snapshot or ""),
                "ago": ago_txt,
            })

    return {
        "reviews_enabled": reviews_on,
        "trust_ticker_enabled": ticker_on,
        "live_purchase_popups_enabled": live_popups_on,
        "avg_rating": avg_rating,
        "total_reviews": len(reviews_out),
        "completed_orders_count": completed_cnt,
        "reviews": reviews_out,
        "ticker_items": ticker_items[:10],
        "live_purchases": live_purchases,
    }


async def build_visitor_loyalty_payload(
    session: AsyncSession,
    visitor: WebVisitor,
    settings: WebStoreSettings,
) -> dict[str, Any]:
    """Build customer's personal Cashback Club wallet, VIP tier, and Referral invite link."""
    domain = (settings.domain or "avoking.shop").strip().replace("https://", "").replace("http://", "").split("/")[0]
    mcode = visitor.member_code or ""
    ref_count = int(
        (
            await session.execute(
                select(func.count(WebVisitor.id)).where(WebVisitor.referred_by_visitor_id == visitor.id)
            )
        ).scalar_one()
        or 0
    )
    tier = compute_vip_tier(int(visitor.total_orders or 0), float(visitor.total_spent_jod or 0))
    friend_disc_pct = float(getattr(settings, "referral_friend_discount_percent", Decimal("5.00")) or 0)
    friend_eligible = bool(
        getattr(settings, "referral_enabled", True)
        and visitor.referred_by_visitor_id is not None
        and int(visitor.total_orders or 0) == 0
        and friend_disc_pct > 0
    )
    return {
        "cashback_enabled": bool(getattr(settings, "cashback_enabled", True)),
        "cashback_percent": float(getattr(settings, "cashback_percent", Decimal("5.00")) or 0),
        "cashback_balance_jod": float(_q2(getattr(visitor, "cashback_balance_jod", 0) or 0)),
        "vip_tier": tier,
        "referral_enabled": bool(getattr(settings, "referral_enabled", True)),
        "referral_reward_jod": float(_q2(getattr(settings, "referral_referrer_reward_jod", Decimal("0.50")) or 0)),
        "referral_friend_discount_percent": friend_disc_pct,
        "referral_min_friend_spend_jod": float(_q2(getattr(settings, "referral_min_friend_spend_jod", Decimal("5.00")) or 0)),
        "referral_code": mcode,
        "referral_url": f"https://{domain}/?ref={mcode}" if mcode else f"https://{domain}/",
        "referral_count": ref_count,
        "friend_discount_eligible": friend_eligible,
    }


async def build_admin_growth_overview(session: AsyncSession) -> dict[str, Any]:
    """Unified payload for the Admin `🚀 Growth & Loyalty` tab inside `/admin/avoking`."""
    from bot.misc.services.avoking_service import format_jordan_local_phone, get_or_create_web_settings, serialize_settings

    settings = await get_or_create_web_settings(session)
    now = datetime.now(timezone.utc)

    # 1. Reviews
    rev_rows = (
        await session.execute(select(WebReview).order_by(WebReview.is_approved.asc(), desc(WebReview.created_at)).limit(80))
    ).scalars().all()
    approved_revs = [r for r in rev_rows if r.is_approved]
    pending_revs = [r for r in rev_rows if not r.is_approved]
    avg_rating = round(sum(int(r.rating or 5) for r in approved_revs) / len(approved_revs), 1) if approved_revs else 5.0

    reviews_out = [
        {
            "id": int(r.id),
            "order_id": int(r.order_id) if r.order_id else None,
            "customer_name": r.customer_name,
            "customer_city": r.customer_city or "",
            "product_name": r.product_name,
            "rating": int(r.rating or 5),
            "comment": r.comment or "",
            "is_verified_buyer": bool(r.is_verified_buyer),
            "is_approved": bool(r.is_approved),
            "created_at": r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else "",
        }
        for r in rev_rows
    ]

    # 2. Cashback & Referral KPIs + Top Members
    total_cb_jod = float(
        _q2(
            (await session.execute(select(func.coalesce(func.sum(WebVisitor.cashback_balance_jod), 0)))).scalar_one()
            or 0
        )
    )
    total_referrals = int(
        (await session.execute(select(func.count(WebVisitor.id)).where(WebVisitor.referred_by_visitor_id.isnot(None)))).scalar_one()
        or 0
    )
    ref_counts_rows = (
        await session.execute(
            select(WebVisitor.referred_by_visitor_id, func.count(WebVisitor.id))
            .where(WebVisitor.referred_by_visitor_id.isnot(None))
            .group_by(WebVisitor.referred_by_visitor_id)
        )
    ).all()
    ref_map = {int(rid): int(cnt) for rid, cnt in ref_counts_rows if rid is not None}

    top_vis = (
        await session.execute(
            select(WebVisitor)
            .where((WebVisitor.cashback_balance_jod > 0) | (WebVisitor.total_orders > 0))
            .order_by(desc(WebVisitor.cashback_balance_jod), desc(WebVisitor.total_spent_jod))
            .limit(25)
        )
    ).scalars().all()
    loyalty_members = [
        {
            "id": int(v.id),
            "member_code": v.member_code or f"ID-{v.id}",
            "customer_name": v.customer_name or "",
            "phone_local": format_jordan_local_phone(v.phone) if v.phone else "",
            "orders_completed": int(v.total_orders or 0),
            "total_spent_jod": float(_q2(v.total_spent_jod or 0)),
            "cashback_balance_jod": float(_q2(v.cashback_balance_jod or 0)),
            "referrals_count": ref_map.get(int(v.id), 0),
            "vip_tier": compute_vip_tier(int(v.total_orders or 0), float(v.total_spent_jod or 0))["label"],
        }
        for v in top_vis
    ]

    # 3. Upcoming Subscription Renewals (next 30 days + recently expired within 5 days)
    ren_rows = (
        await session.execute(
            select(WebOrder, WebVisitor)
            .outerjoin(WebVisitor, WebVisitor.id == WebOrder.visitor_id)
            .where(
                WebOrder.status == "completed",
                WebOrder.expires_at.isnot(None),
                WebOrder.expires_at >= now - timedelta(days=5),
                WebOrder.expires_at <= now + timedelta(days=35),
            )
            .order_by(WebOrder.expires_at.asc())
            .limit(40)
        )
    ).all()
    renewals_out = []
    for o, v in ren_rows:
        exp_dt = _utc(o.expires_at)
        days_left = int(((exp_dt - now).total_seconds() + 43200) // 86400) if exp_dt else 0
        phone = o.customer_phone or (v.phone if v else "") or ""
        renewals_out.append({
            "order_id": int(o.id),
            "public_id": o.public_id,
            "member_code": (v.member_code if v else "") or "",
            "customer_name": o.customer_name or (v.customer_name if v else "") or "",
            "phone": phone,
            "phone_local": format_jordan_local_phone(phone) if phone else "",
            "product_name": o.product_name_snapshot,
            "total_jod": float(_q2(o.total_jod or 0)),
            "days_left": days_left,
            "expires_at": exp_dt.strftime("%Y-%m-%d") if exp_dt else "",
            "notified": bool(o.renewal_notified_at),
            "has_push": bool(v and isinstance(v.push_subscription, dict) and v.push_subscription.get("endpoint")),
        })

    # 4. Active & Recent Coupons (shared PromoCodes managed right inside AvoKing!)
    promo_rows = (
        await session.execute(select(PromoCodes).order_by(desc(PromoCodes.id)).limit(60))
    ).scalars().all()
    coupons_out = []
    active_coupons_cnt = 0
    for pr in promo_rows:
        exp = _utc(pr.expires_at)
        is_expired = bool(exp and exp < now)
        is_exhausted = bool(pr.max_uses and int(pr.max_uses) > 0 and int(pr.current_uses or 0) >= int(pr.max_uses))
        eff_active = bool(pr.is_active) and not is_expired and not is_exhausted
        if eff_active:
            active_coupons_cnt += 1
        coupons_out.append({
            "id": int(pr.id),
            "code": pr.code,
            "discount_type": pr.discount_type,
            "discount_value": float(pr.discount_value or 0),
            "current_uses": int(pr.current_uses or 0),
            "max_uses": int(pr.max_uses or 0),
            "is_active": bool(pr.is_active),
            "effective_active": eff_active,
            "is_expired": is_expired,
            "expires_at": exp.strftime("%Y-%m-%d %H:%M") if exp else "",
            "description": pr.description or "",
        })

    # 5. AvoKing-ONLY Flash Sale Campaigns (100% separated from Telegram Bot Flash Sales!)
    cat_rows = (await session.execute(select(Categories).order_by(Categories.name.asc()))).scalars().all()
    prod_rows = (
        await session.execute(select(Goods).where(Goods.is_enabled.is_(True)).order_by(Goods.name.asc()))
    ).scalars().all()
    cat_name_map = {int(c.id): (c.name_ar or c.name) for c in cat_rows}
    prod_name_map = {int(p.id): (p.name_ar or p.name) for p in prod_rows}

    sale_rows = (
        await session.execute(
            select(DiscountCampaign)
            .where(DiscountCampaign.target_channel == "avoking")
            .order_by(desc(DiscountCampaign.id))
            .limit(40)
        )
    ).scalars().all()
    sales_out = []
    active_sales_cnt = 0
    for sc in sale_rows:
        exp = _utc(sc.ends_at)
        is_ended = bool(exp and exp < now)
        eff_on = bool(sc.is_active) and not is_ended
        if eff_on:
            active_sales_cnt += 1
        cids = [int(x) for x in (sc.category_ids or []) if str(x).isdigit()]
        pids = [int(x) for x in (sc.product_ids or []) if str(x).isdigit()]
        if sc.scope_type == "categories":
            names = [cat_name_map.get(cid, f"#{cid}") for cid in cids]
            scope_summary = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
        elif sc.scope_type == "products":
            names = [prod_name_map.get(pid, f"#{pid}") for pid in pids]
            scope_summary = ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "")
        else:
            scope_summary = "All AvoKing Store Products"
        min_p = float(sc.min_price) if getattr(sc, "min_price", None) is not None else None
        max_p = float(sc.max_price) if getattr(sc, "max_price", None) is not None else None
        sales_out.append({
            "id": int(sc.id),
            "name": sc.name,
            "discount_percent": float(sc.discount_percent or 0),
            "target_channel": "avoking",
            "scope_type": sc.scope_type or "all",
            "scope_summary": scope_summary,
            "min_price": min_p,
            "max_price": max_p,
            "allow_promo_stacking": bool(sc.allow_promo_stacking),
            "is_active": bool(sc.is_active),
            "effective_active": eff_on,
            "is_ended": is_ended,
            "ends_at": exp.strftime("%Y-%m-%d %H:%M UTC") if exp else "",
        })

    # 6. CliQ / Orange Money Instant Auto-Verify config & live incoming payments log
    from bot.misc.services.avoking_cliq import ensure_cliq_webhook_secret

    webhook_secret = await ensure_cliq_webhook_secret(session, settings)
    domain_clean = (settings.domain or "avoking.shop").strip().replace("https://", "").replace("http://", "").split("/")[0]
    webhook_url = f"https://{domain_clean}/api/avoking/webhooks/cliq-sms?secret={webhook_secret}"

    pay_rows = (
        await session.execute(select(WebIncomingPayment).order_by(desc(WebIncomingPayment.id)).limit(25))
    ).scalars().all()
    matched_oids = [int(p.matched_order_id) for p in pay_rows if p.matched_order_id]
    oid_pub_map: dict[int, str] = {}
    if matched_oids:
        for oid_val, pub_val in (
            await session.execute(select(WebOrder.id, WebOrder.public_id).where(WebOrder.id.in_(matched_oids)))
        ).all():
            oid_pub_map[int(oid_val)] = pub_val

    incoming_payments_out = [
        {
            "id": int(p.id),
            "source_provider": p.source_provider,
            "sender": p.sender or "",
            "raw_text": (p.raw_text or "")[:240],
            "parsed_amount_jod": float(p.parsed_amount_jod) if p.parsed_amount_jod is not None else None,
            "parsed_reference": p.parsed_reference or "",
            "parsed_sender_name": p.parsed_sender_name or "",
            "matched_order_id": int(p.matched_order_id) if p.matched_order_id else None,
            "matched_order_public_id": oid_pub_map.get(int(p.matched_order_id), "") if p.matched_order_id else "",
            "status": p.status,
            "created_at": p.created_at.strftime("%Y-%m-%d %H:%M") if p.created_at else "",
        }
        for p in pay_rows
    ]

    pending_ord_rows = (
        await session.execute(
            select(WebOrder)
            .where(WebOrder.status == "pending_whatsapp")
            .order_by(desc(WebOrder.created_at))
            .limit(25)
        )
    ).scalars().all()
    pending_orders_out = [
        {
            "id": int(o.id),
            "public_id": o.public_id,
            "product_name": o.product_name_snapshot,
            "total_jod": float(_q2(o.total_jod)),
            "expected_pay_jod": float(_q2(o.expected_pay_jod if o.expected_pay_jod is not None else o.total_jod)),
            "customer_name": o.customer_name or "",
        }
        for o in pending_ord_rows
    ]

    await session.commit()

    # 7. Active & Recent In-App Offers/Alerts Notifications (displayed inside storefront «العروض»)
    notif_rows = (
        await session.execute(select(WebNotification).order_by(desc(WebNotification.id)).limit(25))
    ).scalars().all()
    notifications_out = []
    for nf in notif_rows:
        exp_utc = _utc(nf.expires_at)
        is_expired = bool(exp_utc and exp_utc <= now)
        tids = nf.target_visitor_ids if isinstance(nf.target_visitor_ids, list) else []
        notifications_out.append({
            "id": int(nf.id),
            "title": nf.title,
            "body": nf.body,
            "badge_text": nf.badge_text or "",
            "click_url": nf.click_url or "",
            "style": nf.style or "promo",
            "target_scope": nf.target_scope or "all",
            "target_segment": nf.target_segment or "",
            "target_count": len(tids),
            "is_active": bool(nf.is_active) and not is_expired,
            "is_expired": is_expired,
            "expires_at": exp_utc.strftime("%Y-%m-%d %H:%M UTC") if exp_utc else "",
            "created_at": nf.created_at.strftime("%Y-%m-%d %H:%M") if nf.created_at else "",
        })

    from bot.misc.services.avoking_spin import build_admin_spin_overview
    spin_overview = await build_admin_spin_overview(session, settings)

    return {
        "ok": True,
        "settings": serialize_settings(settings),
        "kpis": {
            "approved_reviews": len(approved_revs),
            "pending_reviews": len(pending_revs),
            "avg_rating": avg_rating,
            "total_cashback_jod": total_cb_jod,
            "total_referrals": total_referrals,
            "upcoming_renewals": len(renewals_out),
            "active_coupons": active_coupons_cnt,
            "active_flash_sales": active_sales_cnt,
        },
        "reviews": reviews_out,
        "loyalty_members": loyalty_members,
        "upcoming_renewals": renewals_out,
        "coupons": coupons_out,
        "flash_sales": sales_out,
        "notifications": notifications_out,
        "spin": spin_overview,
        "sale_categories": [{"id": int(c.id), "name": c.name_ar or c.name} for c in cat_rows],
        "sale_products": [{"id": int(p.id), "name": p.name_ar or p.name, "price_usd": float(p.price or 0)} for p in prod_rows],
        "cliq_instant": {
            "enabled": bool(getattr(settings, "cliq_instant_enabled", False)),
            "auto_fulfill": bool(getattr(settings, "cliq_auto_fulfill", True)),
            "unique_fils_enabled": bool(getattr(settings, "cliq_unique_fils_enabled", True)),
            "webhook_secret": webhook_secret,
            "webhook_url": webhook_url,
            "incoming_payments": incoming_payments_out,
            "pending_orders": pending_orders_out,
        },
    }


async def resolve_all_segment_visitor_ids(session: AsyncSession, segment: str) -> list[int]:
    """Resolve ALL visitor IDs belonging to a marketing segment (including visitors WITHOUT Push!)."""
    seg = (segment or "all").strip().lower()
    if seg == "all":
        return [int(x) for x in (await session.execute(select(WebVisitor.id))).scalars().all()]

    order_rows = (
        await session.execute(select(WebOrder.visitor_id, WebOrder.status).where(WebOrder.visitor_id.isnot(None)))
    ).all()
    completed_cnt: dict[int, int] = {}
    pending_vids: set[int] = set()
    for vid, st in order_rows:
        v_id = int(vid)
        if st in ("paid", "completed"):
            completed_cnt[v_id] = completed_cnt.get(v_id, 0) + 1
        elif st == "pending_whatsapp":
            pending_vids.add(v_id)

    buyer_vids = set(completed_cnt.keys())
    if seg == "buyers":
        return sorted(buyer_vids)
    if seg == "repeat_vip":
        return sorted(v_id for v_id, cnt in completed_cnt.items() if cnt >= 2)
    if seg == "pending_orders":
        return sorted(pending_vids)
    if seg == "non_buyers":
        all_vids = [int(x) for x in (await session.execute(select(WebVisitor.id))).scalars().all()]
        return [v_id for v_id in all_vids if v_id not in buyer_vids]
    if seg == "abandoned":
        ab = (
            await session.execute(
                select(WebAbandonedIntent.visitor_id)
                .where(WebAbandonedIntent.status.in_(("open", "offered")))
                .distinct()
            )
        ).scalars().all()
        return sorted({int(x) for x in ab if x is not None})
    if seg == "restock":
        rs = (
            await session.execute(
                select(WebRestockAlert.visitor_id)
                .where(WebRestockAlert.notified.is_(False), WebRestockAlert.visitor_id.isnot(None))
                .distinct()
            )
        ).scalars().all()
        return sorted({int(x) for x in rs if x is not None})
    return []


async def create_web_notification(
    session: AsyncSession,
    *,
    title: str,
    body: str,
    badge_text: Optional[str] = None,
    click_url: Optional[str] = None,
    style: str = "promo",
    target_scope: str = "all",
    target_segment: Optional[str] = None,
    target_visitor_ids: Optional[list[int]] = None,
    expire_hours: Optional[int] = 72,
    expires_at: Optional[datetime] = None,
) -> WebNotification:
    """Create a durable In-App Notification card shown inside AvoKing's «العروض والتنبيهات» tab."""
    now = datetime.now(timezone.utc)
    exp = _utc(expires_at)
    if exp is None and expire_hours is not None and int(expire_hours) > 0:
        exp = now + timedelta(hours=int(expire_hours))

    clean_vids = sorted({int(x) for x in (target_visitor_ids or []) if str(x).isdigit()}) if target_visitor_ids else None
    scope = "visitors" if (target_scope == "visitors" or clean_vids is not None) else "all"
    nf = WebNotification(
        title=str(title or "").strip()[:160],
        body=str(body or "").strip()[:800],
        badge_text=(str(badge_text or "").strip()[:64] or None),
        click_url=(str(click_url or "").strip()[:300] or None),
        style=(style or "promo")[:24],
        target_scope=scope,
        target_segment=(str(target_segment or "").strip()[:32] or None),
        target_visitor_ids=clean_vids,
        is_active=True,
        expires_at=exp,
    )
    session.add(nf)
    await session.flush()
    return nf


async def load_visitor_notifications(
    session: AsyncSession,
    visitor: Optional[WebVisitor],
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Return active, non-expired In-App Offers & Alerts cards visible to this visitor."""
    now = datetime.now(timezone.utc)
    rows = (
        await session.execute(
            select(WebNotification)
            .where(WebNotification.is_active.is_(True))
            .order_by(desc(WebNotification.id))
            .limit(45)
        )
    ).scalars().all()

    vid = int(visitor.id) if visitor is not None else None
    out: list[dict[str, Any]] = []
    for nf in rows:
        exp = _utc(nf.expires_at)
        if exp is not None and exp <= now:
            continue
        if nf.target_scope != "all":
            if vid is None:
                continue
            tids = nf.target_visitor_ids if isinstance(nf.target_visitor_ids, list) else []
            if vid not in tids:
                continue
        created = _utc(nf.created_at)
        out.append({
            "id": int(nf.id),
            "title": nf.title,
            "body": nf.body,
            "badge_text": nf.badge_text or "",
            "click_url": nf.click_url or "",
            "style": nf.style or "promo",
            "expires_at": exp.isoformat() if exp else None,
            "created_at": created.isoformat() if created else None,
        })
        if len(out) >= limit:
            break
    return out


async def process_due_post_purchase_followups() -> int:
    """Background worker: sends smart Post-Purchase Follow-Up (Thank-You + optional Coupon or Wallet Credit).

    Delivers simultaneously into:
      1. Customer's In-App Assistant Chat («المساعد»)
      2. Customer's In-App Offers & Alerts Feed («العروض والتنبيهات»)
      3. Free Web Push notification (if subscribed)
    """
    from bot.misc.services.avoking_chat import append_chat_message, get_or_create_chat_session
    from bot.misc.services.avoking_service import get_or_create_web_settings

    sent_cnt = 0
    now = datetime.now(timezone.utc)

    async with Database().session() as session:
        settings = await get_or_create_web_settings(session)
        if not bool(getattr(settings, "post_followup_enabled", False)):
            return 0

        delay_hrs = max(1, int(getattr(settings, "post_followup_delay_hours", 24) or 24))
        mode = str(getattr(settings, "post_followup_mode", "none") or "none").strip().lower()
        reward_type = str(getattr(settings, "post_followup_reward_type", "percent") or "percent").strip().lower()
        reward_val = _q2(getattr(settings, "post_followup_reward_value", Decimal("10.00")) or 0)
        coupon_days = max(1, min(90, int(getattr(settings, "post_followup_coupon_days", 7) or 7)))
        custom_tpl = (getattr(settings, "post_followup_message", None) or "").strip()
        sym = settings.currency_symbol or "د.أ"
        store_name = settings.store_name or "AvoKing"

        cutoff = now - timedelta(hours=delay_hrs)
        earliest = now - timedelta(days=14)
        due_orders = (
            await session.execute(
                select(WebOrder)
                .where(
                    WebOrder.status == "completed",
                    WebOrder.visitor_id.isnot(None),
                    WebOrder.post_purchase_followup_sent_at.is_(None),
                    WebOrder.created_at >= earliest,
                    func.coalesce(WebOrder.completed_at, WebOrder.updated_at) <= cutoff,
                )
                .order_by(desc(WebOrder.created_at))
                .limit(35)
            )
        ).scalars().all()

        if not due_orders:
            return 0

        handled_vids: set[int] = set()
        for o in due_orders:
            vid = int(o.visitor_id)
            if vid in handled_vids:
                # Mark older orders from same buyer handled so we only send 1 warm follow-up for their latest order
                o.post_purchase_followup_sent_at = now
                continue
            handled_vids.add(vid)

            vis = await session.get(WebVisitor, vid)
            if vis is None:
                o.post_purchase_followup_sent_at = now
                continue

            raw_name = (o.customer_name or vis.customer_name or "").strip()
            if not raw_name or raw_name.lower().startswith(("id-", "زائر", "visitor", "guest")):
                first_name = "غالي"
            else:
                first_name = raw_name.split()[0]

            prod_name = (o.product_name_snapshot or "اشتراكك الأخير").strip()
            coupon_code = ""
            amount_txt = ""
            badge_lbl = "💚 متابعة ما بعد الشراء"
            notif_title = f"💚 كيف تجربتك مع {prod_name}؟"
            click_url = "/?open=ai"

            if mode == "coupon" and reward_val > Decimal("0.00"):
                code = f"AVK-{secrets.token_hex(2).upper()}{secrets.randbelow(90)+10}"
                while (await session.execute(select(PromoCodes.id).where(func.upper(PromoCodes.code) == code))).scalar_one_or_none():
                    code = f"AVK-{secrets.token_hex(2).upper()}{secrets.randbelow(90)+10}"
                dtype = "fixed" if reward_type == "fixed" else "percent"
                dval = min(Decimal("95.00"), reward_val) if dtype == "percent" else reward_val
                p_obj = PromoCodes(
                    code=code,
                    discount_type=dtype,
                    discount_value=dval,
                    max_uses=1,
                    current_uses=0,
                    expires_at=now + timedelta(days=coupon_days),
                    description=f"Post-purchase gift for #{o.public_id}",
                    is_active=True,
                )
                session.add(p_obj)
                await session.flush()
                coupon_code = code
                amount_txt = f"{int(dval)}%" if dtype == "percent" else f"{float(dval):.2f} {sym}"
                badge_lbl = f"🎁 هدية خاصة · كود {code}"
                notif_title = f"🎁 هدية شكر لطلبك: خصم {amount_txt}!"
                click_url = "/"
            elif mode == "wallet_credit" and reward_val > Decimal("0.00"):
                vis.cashback_balance_jod = _q2(Decimal(str(vis.cashback_balance_jod or 0)) + reward_val)
                amount_txt = f"{float(reward_val):.2f} {sym}"
                badge_lbl = f"🪙 رصيد هدية +{amount_txt}"
                notif_title = f"🪙 تمت إضافة {amount_txt} لرصيد محفظتك!"
                click_url = "/?open=orders"

            if custom_tpl:
                msg_text = (
                    custom_tpl
                    .replace("{name}", first_name)
                    .replace("{product}", prod_name)
                    .replace("{coupon}", coupon_code)
                    .replace("{amount}", amount_txt)
                    .strip()
                )
            else:
                if mode == "coupon" and coupon_code:
                    msg_text = (
                        f"أهلاً يا {first_name} 🥑👑!\n"
                        f"نتمنى تكون مستمتع باشتراكك الأخير ({prod_name}) ✨\n"
                        f"تقديراً لثقتك في {store_name}، جهزنالك كود خصم خاص ({amount_txt}) لطلبك القادم:\n"
                        f"🎟️ الكود: {coupon_code} (صالح لمدة {coupon_days} أيام)"
                    )
                elif mode == "wallet_credit" and amount_txt:
                    msg_text = (
                        f"أهلاً يا {first_name} 🥑👑!\n"
                        f"طمّنا كيف تجربتك مع اشتراك {prod_name}؟\n"
                        f"تقديراً إلك، أضفنا {amount_txt} هدية مباشرة إلى رصيد محفظتك في {store_name} — جاهزة للخصم الفوري بطلبك الجاي! 🪙✨"
                    )
                else:
                    msg_text = (
                        f"أهلاً يا {first_name} 🥑👑!\n"
                        f"حبّينا نطمن كيف تجربتك مع اشتراك {prod_name}؟\n"
                        f"إذا عندك أي استفسار أو تحتاج أي مساعدة، فريق {store_name} موجود معك هنا بأي وقت ✨"
                    )

            # 1. Deliver to Customer's In-App Assistant Chat («المساعد») preserving their AI/human mode
            cs = await get_or_create_chat_session(session, vis)
            prev_mode = cs.mode
            await append_chat_message(session, cs, sender_role="admin", body=msg_text[:2000])
            cs.mode = prev_mode

            # 2. Deliver to Customer's In-App Offers & Alerts Feed («العروض والتنبيهات»)
            exp_h = max(48, coupon_days * 24) if mode == "coupon" else 120
            await create_web_notification(
                session,
                title=notif_title,
                body=msg_text[:600],
                badge_text=badge_lbl,
                click_url=click_url,
                style="followup",
                target_scope="visitors",
                target_visitor_ids=[vid],
                expire_hours=exp_h,
            )

            # 3. Free Web Push notification (if subscribed)
            await send_visitor_web_push(
                session,
                vis,
                title=notif_title,
                body=msg_text.replace("\n", " ")[:220],
                url=click_url,
                settings=settings,
            )

            o.post_purchase_followup_sent_at = now
            sent_cnt += 1

        await session.commit()
    if sent_cnt:
        logger.info("AvoKing Post-Purchase Smart Follow-Up dispatched to %s buyer(s)", sent_cnt)
    return sent_cnt
