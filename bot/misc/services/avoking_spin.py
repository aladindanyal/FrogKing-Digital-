"""AvoKing Apple Liquid Glass Viral Spin & Win («لف واربح») Engine.

Features:
- 100% tamper-proof server-side cryptographically secure weighted draw (`secrets.SystemRandom`).
- Supports 4 clean prize types:
  - `coupon_pct`   : Auto-generates unique 1-use % PromoCode (`AVK-WINXXXX`)
  - `coupon_fixed` : Auto-generates unique 1-use fixed JOD PromoCode
  - `wallet_jod`   : Instant JOD balance credit directly into `visitor.cashback_balance_jod`
  - `none`         : Friendly try-again slice encouraging viral 1-friend bonus spin
- Viral Synergy (ZERO conflict with the 0.50 JOD / 5.00 JOD Referral Cashback program!):
  - Shares the exact same `/?ref=ID-XXXX&spin=1` referral URL.
  - When a referred friend plays their first spin, the referrer immediately unlocks `+1` bonus spin
    (capped at `spin_max_bonus_spins_per_day`) + receives free Web Push & an In-App Offers card.
  - Separately, when that same friend spends >= 5.00 JOD, the referrer STILL earns the 0.50 JOD cashback!
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.models.main import (
    PromoCodes,
    WebSpinHistory,
    WebStoreSettings,
    WebVisitor,
)

logger = logging.getLogger(__name__)

VALID_PRIZE_TYPES = ("coupon_pct", "coupon_fixed", "wallet_jod", "none")
VALID_COLORS = ("pearl", "mint", "avocado", "honey", "gold", "sky")

DEFAULT_SPIN_PRIZES: list[dict[str, Any]] = [
    {"id": "p1", "label": "خصم 5%", "type": "coupon_pct", "value": 5.0, "weight": 38, "coupon_days": 3, "color": "pearl"},
    {"id": "p2", "label": "0.25 د.أ رصيد", "type": "wallet_jod", "value": 0.25, "weight": 26, "coupon_days": 3, "color": "mint"},
    {"id": "p3", "label": "خصم 10%", "type": "coupon_pct", "value": 10.0, "weight": 18, "coupon_days": 3, "color": "avocado"},
    {"id": "p4", "label": "حظ أوفر ✨", "type": "none", "value": 0.0, "weight": 10, "coupon_days": 3, "color": "pearl"},
    {"id": "p5", "label": "0.50 د.أ رصيد", "type": "wallet_jod", "value": 0.50, "weight": 6, "coupon_days": 3, "color": "honey"},
    {"id": "p6", "label": "👑 خصم 25%", "type": "coupon_pct", "value": 25.0, "weight": 2, "coupon_days": 3, "color": "gold"},
]


def _q2(val: Decimal | float | str | int) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_client_ip(raw_ip: str) -> Optional[str]:
    clean = str(raw_ip or "").strip()
    if not clean:
        return None
    return hashlib.sha256(f"avk-spin:{clean}".encode("utf-8")).hexdigest()[:48]


def normalize_spin_prizes(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) < 3:
        return [dict(x) for x in DEFAULT_SPIN_PRIZES]
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw[:8]):
        if not isinstance(item, dict):
            continue
        lbl = str(item.get("label") or "").strip()[:32]
        if not lbl:
            continue
        ptype = str(item.get("type") or "none").strip().lower()
        if ptype not in VALID_PRIZE_TYPES:
            ptype = "none"
        try:
            val = round(max(0.0, float(item.get("value") or 0)), 2)
        except (TypeError, ValueError):
            val = 0.0
        if ptype == "coupon_pct":
            val = min(90.0, val)
        elif ptype in ("coupon_fixed", "wallet_jod"):
            val = min(50.0, val)
        else:
            val = 0.0
        try:
            wt = max(0, min(1000, int(round(float(item.get("weight") or 0)))))
        except (TypeError, ValueError):
            wt = 0
        try:
            cdays = max(1, min(60, int(item.get("coupon_days") or 3)))
        except (TypeError, ValueError):
            cdays = 3
        col = str(item.get("color") or VALID_COLORS[idx % len(VALID_COLORS)]).strip().lower()
        if col not in VALID_COLORS:
            col = VALID_COLORS[idx % len(VALID_COLORS)]
        out.append({
            "id": str(item.get("id") or f"p{idx + 1}")[:24],
            "label": lbl,
            "type": ptype,
            "value": val,
            "weight": wt,
            "coupon_days": cdays,
            "color": col,
        })
    if len(out) < 3:
        return [dict(x) for x in DEFAULT_SPIN_PRIZES]
    if sum(x["weight"] for x in out) <= 0:
        for x in out:
            x["weight"] = 10
    return out


async def build_visitor_spin_status(
    session: AsyncSession,
    visitor: WebVisitor,
    settings: WebStoreSettings,
) -> dict[str, Any]:
    """Return sanitized public Spin & Win state for a storefront visitor (never exposes raw probability weights!)."""
    enabled = bool(getattr(settings, "spin_enabled", False))
    prizes_full = normalize_spin_prizes(getattr(settings, "spin_prizes", None))
    prizes_public = [
        {"id": p["id"], "label": p["label"], "type": p["type"], "value": p["value"], "color": p["color"]}
        for p in prizes_full
    ]
    domain = (settings.domain or "avoking.shop").strip().replace("https://", "").replace("http://", "").split("/")[0]
    mcode = visitor.member_code or ""
    viral_url = f"https://{domain}/?ref={mcode}&spin=1" if mcode else f"https://{domain}/?spin=1"

    cooldown_h = max(0, int(getattr(settings, "spin_cooldown_hours", 24) if getattr(settings, "spin_cooldown_hours", None) is not None else 24))
    max_bonus_day = max(0, int(getattr(settings, "spin_max_bonus_spins_per_day", 3) if getattr(settings, "spin_max_bonus_spins_per_day", None) is not None else 3))
    require_phone = bool(getattr(settings, "spin_require_phone", False))
    bonus_spins = max(0, int(getattr(visitor, "bonus_spins", 0) or 0))

    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(hours=24)

    recent_spins = (
        await session.execute(
            select(WebSpinHistory)
            .where(WebSpinHistory.visitor_id == visitor.id)
            .order_by(desc(WebSpinHistory.created_at))
            .limit(20)
        )
    ).scalars().all()

    last_free_spin = next((s for s in recent_spins if not s.used_bonus_spin), None)
    spins_24h = sum(1 for s in recent_spins if _utc(s.created_at) and _utc(s.created_at) >= day_ago)
    bonus_used_24h = sum(1 for s in recent_spins if s.used_bonus_spin and _utc(s.created_at) and _utc(s.created_at) >= day_ago)

    free_spin_ready = False
    next_free_iso = None
    if last_free_spin is None:
        free_spin_ready = True
    elif cooldown_h > 0:
        last_dt = _utc(last_free_spin.created_at)
        next_dt = last_dt + timedelta(hours=cooldown_h) if last_dt else now
        if now >= next_dt:
            free_spin_ready = True
        else:
            next_free_iso = next_dt.isoformat()
    else:
        # cooldown_h == 0 -> one free spin per member ever (additional spins only via viral friend invites!)
        free_spin_ready = False

    can_use_bonus = bonus_spins > 0 and (max_bonus_day == 0 or bonus_used_24h < max_bonus_day)
    can_spin_now = enabled and (free_spin_ready or can_use_bonus)

    last_win = None
    for sp in recent_spins:
        if sp.prize_type != "none":
            last_win = {
                "label": sp.prize_label,
                "type": sp.prize_type,
                "value": float(_q2(sp.prize_value)),
                "coupon_code": sp.coupon_code or "",
                "created_at": _utc(sp.created_at).isoformat() if sp.created_at else "",
            }
            break

    return {
        "enabled": enabled,
        "title": (getattr(settings, "spin_title", None) or "").strip() or "جرّب حظك مع AvoKing 🎡",
        "subtitle": (getattr(settings, "spin_subtitle", None) or "").strip() or "لف العجلة الزجاجية واربح خصم فوري أو رصيد لمحفظتك!",
        "show_floating_btn": bool(getattr(settings, "spin_show_floating_btn", True)),
        "require_phone": require_phone,
        "has_phone": bool(visitor.phone),
        "prizes": prizes_public,
        "can_spin_now": can_spin_now,
        "free_spin_ready": free_spin_ready,
        "bonus_spins": bonus_spins,
        "next_free_spin_at": next_free_iso,
        "max_bonus_spins_per_day": max_bonus_day,
        "spins_24h": spins_24h,
        "viral_share_url": viral_url,
        "last_win": last_win,
    }


async def execute_visitor_spin(
    session: AsyncSession,
    visitor: WebVisitor,
    settings: WebStoreSettings,
    *,
    ip_hash: Optional[str] = None,
) -> dict[str, Any]:
    """Execute one tamper-proof server-side spin, award prize atomically, and unlock referrer viral bonus spin!"""
    from bot.misc.services.avoking_growth import create_web_notification, send_visitor_web_push

    if not bool(getattr(settings, "spin_enabled", False)):
        return {"ok": False, "error": "عجلة الحظ متوقفة حالياً"}

    if bool(getattr(settings, "spin_require_phone", False)) and not visitor.phone:
        return {"ok": False, "needs_phone": True, "error": "أدخل رقم واتسابك أولاً لحفظ جائزتك في محفظتك!"}

    status = await build_visitor_spin_status(session, visitor, settings)
    if not status["can_spin_now"]:
        return {
            "ok": False,
            "error": "استخدمت لفّتك المتاحة حالياً! شارك رابطك مع صديق لتحصل على لفّة إضافية فوراً 🎁",
            "spin": status,
        }

    # Soft IP throttle against mass anonymous reload farming (max 6 spins/IP/24h)
    now = datetime.now(timezone.utc)
    if ip_hash:
        ip_cnt = int(
            (
                await session.execute(
                    select(func.count(WebSpinHistory.id)).where(
                        WebSpinHistory.ip_hash == ip_hash,
                        WebSpinHistory.created_at >= now - timedelta(hours=24),
                    )
                )
            ).scalar_one()
            or 0
        )
        if ip_cnt >= 6:
            return {"ok": False, "error": "وصلت للحد اليومي المسموح من هذا الجهاز — عد غداً! ⏳", "spin": status}

    used_bonus = False
    if not status["free_spin_ready"]:
        if int(visitor.bonus_spins or 0) <= 0:
            return {"ok": False, "error": "لا توجد لفّات متاحة حالياً", "spin": status}
        visitor.bonus_spins = max(0, int(visitor.bonus_spins or 0) - 1)
        used_bonus = True

    prizes_full = normalize_spin_prizes(getattr(settings, "spin_prizes", None))
    weights = [max(0, int(p["weight"])) for p in prizes_full]
    rng = secrets.SystemRandom()
    winning_index = rng.choices(range(len(prizes_full)), weights=weights, k=1)[0]
    prize = prizes_full[winning_index]

    ptype = prize["type"]
    pval = _q2(prize["value"])
    coupon_code = None
    sym = settings.currency_symbol or "د.أ"

    if ptype in ("coupon_pct", "coupon_fixed") and pval > Decimal("0.00"):
        code = f"AVK-W{secrets.token_hex(2).upper()}{secrets.randbelow(90) + 10}"
        while (await session.execute(select(PromoCodes.id).where(func.upper(PromoCodes.code) == code))).scalar_one_or_none():
            code = f"AVK-W{secrets.token_hex(2).upper()}{secrets.randbelow(90) + 10}"
        cdays = max(1, min(60, int(prize.get("coupon_days") or 3)))
        p_obj = PromoCodes(
            code=code,
            discount_type="fixed" if ptype == "coupon_fixed" else "percent",
            discount_value=pval,
            max_uses=1,
            current_uses=0,
            expires_at=now + timedelta(days=cdays),
            description=f"Spin & Win prize ({visitor.member_code or visitor.id})",
            is_active=True,
        )
        session.add(p_obj)
        await session.flush()
        coupon_code = code
    elif ptype == "wallet_jod" and pval > Decimal("0.00"):
        visitor.cashback_balance_jod = _q2(Decimal(str(visitor.cashback_balance_jod or 0)) + pval)

    hist = WebSpinHistory(
        visitor_id=visitor.id,
        prize_id=prize["id"],
        prize_label=prize["label"],
        prize_type=ptype,
        prize_value=pval,
        coupon_code=coupon_code,
        used_bonus_spin=used_bonus,
        ip_hash=ip_hash,
    )
    session.add(hist)

    # Viral Bonus Spin Reward for Referrer (ZERO conflict with the 0.50 JOD / 5.00 JOD purchase referral!)
    if visitor.referred_by_visitor_id and not bool(getattr(visitor, "spin_referral_rewarded", False)):
        ref_id = int(visitor.referred_by_visitor_id)
        if ref_id != int(visitor.id):
            ref_vis = await session.get(WebVisitor, ref_id)
            if ref_vis is not None:
                visitor.spin_referral_rewarded = True
                max_b = max(1, int(getattr(settings, "spin_max_bonus_spins_per_day", 3) or 3))
                if int(ref_vis.bonus_spins or 0) < max_b * 3:
                    ref_vis.bonus_spins = int(ref_vis.bonus_spins or 0) + 1
                    await create_web_notification(
                        session,
                        title="🎡 صديقك جرّب حظه — فتحتلك لفّة إضافية!",
                        body="أهلاً بك في AvoKing 👑! صديقك دخل عبر رابطك ولف العجلة — أضفنا لك +1 لفّة إضافية جاهزة الآن!",
                        badge_text="🎡 +1 لفّة مجانية",
                        click_url="/?spin=1",
                        style="followup",
                        target_scope="visitors",
                        target_segment="spin_bonus",
                        target_visitor_ids=[ref_id],
                        expire_hours=72,
                    )
                    await send_visitor_web_push(
                        session,
                        ref_vis,
                        title="🎡 فتحتلك لفّة مجانية إضافية في AvoKing!",
                        body="صديقك جرّب حظه عبر رابطك — اضغط الآن للف العجلة واربح جائزتك!",
                        url="/?spin=1",
                        settings=settings,
                    )

    await session.flush()
    new_status = await build_visitor_spin_status(session, visitor, settings)

    return {
        "ok": True,
        "winning_index": winning_index,
        "prize": {
            "id": prize["id"],
            "label": prize["label"],
            "type": ptype,
            "value": float(pval),
            "color": prize["color"],
            "coupon_code": coupon_code or "",
            "currency_symbol": sym,
        },
        "wallet_balance_jod": float(_q2(visitor.cashback_balance_jod or 0)),
        "spin": new_status,
    }


async def build_admin_spin_overview(
    session: AsyncSession,
    settings: WebStoreSettings,
) -> dict[str, Any]:
    """Admin overview for Growth & Loyalty -> Apple Spin & Win studio."""
    prizes = normalize_spin_prizes(getattr(settings, "spin_prizes", None))
    rows = (
        await session.execute(
            select(WebSpinHistory, WebVisitor)
            .join(WebVisitor, WebVisitor.id == WebSpinHistory.visitor_id)
            .order_by(desc(WebSpinHistory.id))
            .limit(40)
        )
    ).all()

    total_spins = int((await session.execute(select(func.count(WebSpinHistory.id)))).scalar_one() or 0)
    coupons_won = int(
        (
            await session.execute(
                select(func.count(WebSpinHistory.id)).where(WebSpinHistory.prize_type.in_(("coupon_pct", "coupon_fixed")))
            )
        ).scalar_one()
        or 0
    )
    wallet_won = float(
        _q2(
            (
                await session.execute(
                    select(func.coalesce(func.sum(WebSpinHistory.prize_value), 0)).where(WebSpinHistory.prize_type == "wallet_jod")
                )
            ).scalar_one()
            or 0
        )
    )
    viral_unlocks = int(
        (
            await session.execute(
                select(func.count(WebVisitor.id)).where(WebVisitor.spin_referral_rewarded.is_(True))
            )
        ).scalar_one()
        or 0
    )

    recent_out = []
    for sp, vis in rows[:20]:
        recent_out.append({
            "id": int(sp.id),
            "member_code": vis.member_code or f"ID-{vis.id}",
            "customer_name": vis.customer_name or "",
            "prize_label": sp.prize_label,
            "prize_type": sp.prize_type,
            "prize_value": float(_q2(sp.prize_value)),
            "coupon_code": sp.coupon_code or "",
            "used_bonus_spin": bool(sp.used_bonus_spin),
            "created_at": _utc(sp.created_at).strftime("%Y-%m-%d %H:%M") if sp.created_at else "",
        })

    return {
        "enabled": bool(getattr(settings, "spin_enabled", False)),
        "title": (getattr(settings, "spin_title", None) or "").strip() or "جرّب حظك مع AvoKing 🎡",
        "subtitle": (getattr(settings, "spin_subtitle", None) or "").strip() or "لف العجلة الزجاجية واربح خصم فوري أو رصيد لمحفظتك!",
        "show_floating_btn": bool(getattr(settings, "spin_show_floating_btn", True)),
        "require_phone": bool(getattr(settings, "spin_require_phone", False)),
        "cooldown_hours": int(getattr(settings, "spin_cooldown_hours", 24) if getattr(settings, "spin_cooldown_hours", None) is not None else 24),
        "max_bonus_spins_per_day": int(getattr(settings, "spin_max_bonus_spins_per_day", 3) if getattr(settings, "spin_max_bonus_spins_per_day", None) is not None else 3),
        "prizes": prizes,
        "kpis": {
            "total_spins": total_spins,
            "coupons_won": coupons_won,
            "wallet_jod_won": wallet_won,
            "viral_unlocks": viral_unlocks,
        },
        "recent_winners": recent_out,
    }
