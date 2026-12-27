"""Flash Sale / Price Discount Campaigns service with TTL cache & ready-to-broadcast copy generator."""

from __future__ import annotations

import html
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import select

from bot.database.main import Database
from bot.database.models.main import Categories, DiscountCampaign, Goods

_CACHE_TTL = 15.0
_cache_loaded_at: float = 0.0
_cached_campaigns: list[dict[str, Any]] = []
_cached_cat_parents: dict[int, Optional[int]] = {}


def invalidate_sales_cache() -> None:
    global _cache_loaded_at
    _cache_loaded_at = 0.0


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_pct(val: Decimal | float | str) -> str:
    d = Decimal(str(val or 0)).quantize(Decimal("0.01"))
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _fmt_price_str(val: Decimal, currency: str = "USD") -> str:
    q = Decimal(str(val or 0)).quantize(Decimal("0.01"))
    cur = (currency or "USD").upper()
    if cur in ("USD", "USDT"):
        return f"${q:,.2f}"
    return f"{q:,.2f} {cur}"


def _campaign_is_live_now(camp: dict[str, Any], now: Optional[datetime] = None) -> bool:
    if not camp.get("is_active"):
        return False
    now = now or datetime.now(timezone.utc)
    starts = _ensure_utc(camp.get("starts_at"))
    ends = _ensure_utc(camp.get("ends_at"))
    if starts and now < starts:
        return False
    if ends and now >= ends:
        return False
    return True


def _serialize_campaign(row: DiscountCampaign) -> dict[str, Any]:
    cat_ids = [int(x) for x in (row.category_ids or []) if str(x).isdigit()]
    prod_ids = [int(x) for x in (row.product_ids or []) if str(x).isdigit()]
    raw_min = getattr(row, "min_price", None)
    raw_max = getattr(row, "max_price", None)
    return {
        "id": row.id,
        "name": row.name,
        "discount_percent": Decimal(str(row.discount_percent or 0)),
        "scope_type": row.scope_type or "all",
        "category_ids": set(cat_ids),
        "product_ids": set(prod_ids),
        "min_price": Decimal(str(raw_min)).quantize(Decimal("0.01")) if raw_min is not None else None,
        "max_price": Decimal(str(raw_max)).quantize(Decimal("0.01")) if raw_max is not None else None,
        "target_channel": (getattr(row, "target_channel", None) or "all").strip().lower(),
        "allow_promo_stacking": bool(row.allow_promo_stacking),
        "is_active": bool(row.is_active),
        "starts_at": _ensure_utc(row.starts_at),
        "ends_at": _ensure_utc(row.ends_at),
    }


def _campaign_matches_channel(camp: dict[str, Any], channel: Optional[str]) -> bool:
    if not channel or channel == "any":
        return True
    tc = (camp.get("target_channel") or "all").strip().lower()
    if tc == "all":
        return True
    return tc == channel.strip().lower()


async def get_active_sales_context(
    *,
    force_refresh: bool = False,
    session=None,
    channel: str = "telegram",
) -> tuple[list[dict[str, Any]], dict[int, Optional[int]]]:
    """Return (active_campaigns_list, category_parent_map) using a lightweight 15s cache.

    `channel` filters campaigns by `target_channel`:
      - 'telegram' (default): returns 'all' + 'telegram' campaigns
      - 'avoking': returns 'all' + 'avoking' campaigns
      - 'any': returns all active campaigns regardless of channel
    """
    global _cache_loaded_at, _cached_campaigns, _cached_cat_parents
    now_mono = time.monotonic()
    if not force_refresh and session is None and _cache_loaded_at > 0 and (now_mono - _cache_loaded_at) < _CACHE_TTL:
        now_dt = datetime.now(timezone.utc)
        live = [c for c in _cached_campaigns if _campaign_is_live_now(c, now_dt) and _campaign_matches_channel(c, channel)]
        return live, _cached_cat_parents

    async def _load(s):
        rows = (
            await s.execute(
                select(DiscountCampaign)
                .where(DiscountCampaign.is_active.is_(True))
                .order_by(DiscountCampaign.discount_percent.desc(), DiscountCampaign.id.desc())
            )
        ).scalars().all()
        cat_rows = (await s.execute(select(Categories.id, Categories.parent_id))).all()
        return rows, cat_rows

    if session is not None:
        rows, cat_rows = await _load(session)
    else:
        async with Database().session() as s:
            rows, cat_rows = await _load(s)

    serialized = [_serialize_campaign(r) for r in rows]
    cat_parents = {int(cid): (int(pid) if pid is not None else None) for cid, pid in cat_rows}
    if session is None:
        _cached_campaigns = serialized
        _cached_cat_parents = cat_parents
        _cache_loaded_at = now_mono

    now_dt = datetime.now(timezone.utc)
    live = [c for c in serialized if _campaign_is_live_now(c, now_dt) and _campaign_matches_channel(c, channel)]
    return live, cat_parents


def _category_lineage(category_id: Optional[int], cat_parents: dict[int, Optional[int]]) -> set[int]:
    if category_id is None:
        return set()
    lineage: set[int] = set()
    cur: Optional[int] = int(category_id)
    for _ in range(16):
        if cur is None or cur in lineage:
            break
        lineage.add(cur)
        cur = cat_parents.get(cur)
    return lineage


def compute_sale_for_item(
    item_id: Optional[int],
    category_id: Optional[int],
    base_price: Decimal | float | str,
    campaigns: list[dict[str, Any]],
    cat_parents: dict[int, Optional[int]],
) -> dict[str, Any]:
    """Synchronously compute the best active Flash Sale price for a single product."""
    base = Decimal(str(base_price or 0)).quantize(Decimal("0.01"))
    best: Optional[dict[str, Any]] = None
    best_pct = Decimal("0.00")

    if base > Decimal("0.00") and campaigns:
        lineage = _category_lineage(category_id, cat_parents)
        iid = int(item_id) if item_id is not None else None
        for camp in campaigns:
            scope = camp.get("scope_type", "all")
            matched = False
            if scope == "all":
                matched = True
            elif scope == "categories" and lineage:
                matched = bool(lineage & camp.get("category_ids", set()))
            elif scope == "products" and iid is not None:
                matched = iid in camp.get("product_ids", set())
            if matched:
                min_p = camp.get("min_price")
                max_p = camp.get("max_price")
                if min_p is not None and base < min_p:
                    matched = False
                if max_p is not None and base > max_p:
                    matched = False
            if matched:
                pct = Decimal(str(camp.get("discount_percent") or 0))
                if pct > best_pct:
                    best_pct = pct
                    best = camp

    if best is None or best_pct <= Decimal("0.00"):
        return {
            "has_sale": False,
            "base_price": base,
            "effective_price": base,
            "discount_amount": Decimal("0.00"),
            "discount_percent": Decimal("0.00"),
            "percent_str": "",
            "campaign_id": None,
            "campaign_name": None,
            "allow_promo_stacking": True,
            "ends_at": None,
        }

    discount_amt = (base * best_pct / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    eff = max(Decimal("0.01"), (base - discount_amt).quantize(Decimal("0.01")))
    actual_discount = max(Decimal("0.00"), (base - eff).quantize(Decimal("0.01")))
    return {
        "has_sale": actual_discount > Decimal("0.00"),
        "base_price": base,
        "effective_price": eff,
        "discount_amount": actual_discount,
        "discount_percent": best_pct,
        "percent_str": _fmt_pct(best_pct),
        "campaign_id": best["id"],
        "campaign_name": best["name"],
        "allow_promo_stacking": bool(best.get("allow_promo_stacking", False)),
        "ends_at": best.get("ends_at"),
    }


async def get_item_sale_pricing(
    item_id: Optional[int],
    category_id: Optional[int],
    base_price: Decimal | float | str,
    *,
    session=None,
) -> dict[str, Any]:
    """Async helper returning the live Flash Sale pricing dict for a single item."""
    campaigns, cat_parents = await get_active_sales_context(session=session)
    return compute_sale_for_item(item_id, category_id, base_price, campaigns, cat_parents)


async def get_storefront_sale_summary(*, session=None) -> Optional[dict[str, Any]]:
    """Return a concise global summary of live Flash Sales for Welcome & Shop Root banners."""
    campaigns, _ = await get_active_sales_context(session=session)
    if not campaigns:
        return None
    best_pct = Decimal("0.00")
    best_camp: Optional[dict[str, Any]] = None
    earliest_end: Optional[datetime] = None
    has_storewide = False

    for c in campaigns:
        pct = Decimal(str(c.get("discount_percent") or 0))
        if pct <= Decimal("0.00"):
            continue
        if pct > best_pct:
            best_pct = pct
            best_camp = c
        if c.get("scope_type") == "all" and c.get("min_price") is None and c.get("max_price") is None:
            has_storewide = True
        ends = c.get("ends_at")
        if ends is not None and (earliest_end is None or ends < earliest_end):
            earliest_end = ends

    if best_camp is None or best_pct <= Decimal("0.00"):
        return None

    return {
        "max_percent": best_pct,
        "max_percent_str": _fmt_pct(best_pct),
        "campaign_name": best_camp.get("name") or "Flash Sale",
        "is_storewide": has_storewide,
        "ends_at": earliest_end,
        "campaign_count": len(campaigns),
    }


async def get_category_sale_badges(
    category_ids: list[int],
    campaigns: list[dict[str, Any]],
    cat_parents: dict[int, Optional[int]],
    *,
    session=None,
) -> dict[int, dict[str, Any]]:
    """Compute active Flash Sale badge info for each requested category ID.

    Evaluates all live campaigns (`all`, `categories`, `products`, plus price ranges)
    against actual enabled products inside each category and its descendants so badges
    are 100% accurate and automatically bubble up to parent categories.
    """
    if not campaigns or not category_ids:
        return {}

    target_set = {int(cid) for cid in category_ids}
    children_map: dict[int, list[int]] = {}
    for cid, pid in cat_parents.items():
        if pid is not None:
            children_map.setdefault(int(pid), []).append(int(cid))

    relevant_cat_ids: set[int] = set()
    cat_to_ancestors: dict[int, list[int]] = {}
    for root_cid in target_set:
        stack = [root_cid]
        visited: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            relevant_cat_ids.add(cur)
            cat_to_ancestors.setdefault(cur, []).append(root_cid)
            for ch in children_map.get(cur, ()):
                stack.append(ch)

    async def _load_goods(s):
        return (
            await s.execute(
                select(Goods.id, Goods.category_id, Goods.price).where(
                    Goods.is_enabled.is_(True),
                    Goods.category_id.in_(relevant_cat_ids),
                )
            )
        ).all()

    if session is not None:
        goods_rows = await _load_goods(session)
    else:
        async with Database().session() as s:
            goods_rows = await _load_goods(s)

    total_by_target: dict[int, int] = {cid: 0 for cid in target_set}
    discounted_by_target: dict[int, int] = {cid: 0 for cid in target_set}
    best_by_target: dict[int, dict[str, Any]] = {}

    for gid, g_cat_id, g_price in goods_rows:
        if g_cat_id is None:
            continue
        ancestors = cat_to_ancestors.get(int(g_cat_id), ())
        if not ancestors:
            continue
        s_info = compute_sale_for_item(gid, g_cat_id, g_price, campaigns, cat_parents)
        for tcid in ancestors:
            total_by_target[tcid] = total_by_target.get(tcid, 0) + 1
            if s_info["has_sale"]:
                discounted_by_target[tcid] = discounted_by_target.get(tcid, 0) + 1
                pct = s_info["discount_percent"]
                prev = best_by_target.get(tcid)
                ends = s_info.get("ends_at")
                if prev is None or pct > prev["discount_percent"]:
                    best_by_target[tcid] = {
                        "discount_percent": pct,
                        "percent_str": s_info["percent_str"],
                        "ends_at": ends,
                        "campaign_name": s_info.get("campaign_name") or "Flash Sale",
                    }
                elif ends is not None and (prev.get("ends_at") is None or ends < prev["ends_at"]):
                    prev["ends_at"] = ends

    result: dict[int, dict[str, Any]] = {}
    for tcid, info in best_by_target.items():
        tot = total_by_target.get(tcid, 0)
        disc = discounted_by_target.get(tcid, 0)
        info["is_partial"] = bool(tot > 0 and disc < tot)
        info["discounted_count"] = disc
        info["total_count"] = tot
        result[tcid] = info
    return result


def get_campaign_status(row: DiscountCampaign, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    if not row.is_active:
        return "paused"
    starts = _ensure_utc(row.starts_at)
    ends = _ensure_utc(row.ends_at)
    if ends and now >= ends:
        return "expired"
    if starts and now < starts:
        return "scheduled"
    return "active"


def build_sale_announcement_text(
    campaign: DiscountCampaign,
    *,
    category_names: list[str],
    product_previews: list[dict[str, Any]],
    lang: str = "ar",
    currency: str = "USD",
) -> str:
    """Build a crisp, ready-to-publish HTML announcement message tailored to the campaign's exact scope."""
    pct_str = _fmt_pct(campaign.discount_percent)
    safe_name = html.escape(str(campaign.name or "Flash Sale"))
    scope = campaign.scope_type or "all"
    ends = _ensure_utc(campaign.ends_at)
    ends_str = ends.strftime("%Y-%m-%d %H:%M UTC") if ends else ""
    raw_min = getattr(campaign, "min_price", None)
    raw_max = getattr(campaign, "max_price", None)
    min_s = _fmt_price_str(Decimal(str(raw_min)), currency) if raw_min is not None else ""
    max_s = _fmt_price_str(Decimal(str(raw_max)), currency) if raw_max is not None else ""

    def _ar_block() -> str:
        from bot.misc.ui_theme import SALE_FIRE_HTML, render_animated_word
        sale_w = render_animated_word("SALE!")
        lines = [
            f"{SALE_FIRE_HTML} {sale_w}  <b>{safe_name} — خصم {pct_str}% الآن!</b>",
            "━━━━━━━━━━━━━━━━━━",
        ]
        if scope == "all":
            lines.append(f"🎁 <b>خصم فوري {pct_str}% على جميع منتجات المتجر!</b>")
            lines.append("✨ الأسعار مخصومة تلقائياً داخل البوت بدون أي كود.")
        elif scope == "categories":
            lines.append(f"🎯 <b>خصم {pct_str}% يشمل الأقسام التالية:</b>")
            for cname in category_names[:12]:
                lines.append(f"• <b>{html.escape(cname)}</b>")
            if len(category_names) > 12:
                lines.append(f"• <i>و {len(category_names) - 12} أقسام أخرى...</i>")
        else:
            lines.append(f"⚡ <b>المنتجات المشمولة بخصم {pct_str}%:</b>")
            for p in product_previews[:10]:
                old_p = _fmt_price_str(p["base_price"], currency)
                new_p = _fmt_price_str(p["effective_price"], currency)
                lines.append(f"• <b>{html.escape(p['name'])}</b>: <s>{old_p}</s> ➜ <b>{new_p}</b>")
            if len(product_previews) > 10:
                lines.append(f"• <i>و {len(product_previews) - 10} منتجات أخرى مخفضة...</i>")

        if min_s and max_s:
            lines.append(f"💎 <b>الفئة السعرية المشمولة:</b> من {min_s} إلى {max_s}")
        elif min_s:
            lines.append(f"💎 <b>يشمل المنتجات بسعر:</b> {min_s} فأكثر")
        elif max_s:
            lines.append(f"💎 <b>يشمل المنتجات بسعر:</b> حتى {max_s}")

        if ends_str:
            lines.append(f"\n⏳ <b>العرض ساري حتى:</b> <code>{ends_str}</code>")
        lines.append("\n🛒 <i>اطلب الآن قبل انتهاء العرض — التسليم تلقائي وفوري 24/7!</i>")
        return "\n".join(lines)

    def _en_block() -> str:
        from bot.misc.ui_theme import SALE_FIRE_HTML, render_animated_word
        sale_w = render_animated_word("SALE!")
        lines = [
            f"{SALE_FIRE_HTML} {sale_w}  <b>{safe_name} — {pct_str}% OFF Live Now!</b>",
            "━━━━━━━━━━━━━━━━━━",
        ]
        if scope == "all":
            lines.append(f"🎁 <b>Instant {pct_str}% OFF across ALL Store Products!</b>")
            lines.append("✨ Discounts are applied automatically — no promo code needed.")
        elif scope == "categories":
            lines.append(f"🎯 <b>{pct_str}% OFF on Selected Categories:</b>")
            for cname in category_names[:12]:
                lines.append(f"• <b>{html.escape(cname)}</b>")
            if len(category_names) > 12:
                lines.append(f"• <i>+{len(category_names) - 12} more categories...</i>")
        else:
            lines.append(f"⚡ <b>Discounted Products ({pct_str}% OFF):</b>")
            for p in product_previews[:10]:
                old_p = _fmt_price_str(p["base_price"], currency)
                new_p = _fmt_price_str(p["effective_price"], currency)
                lines.append(f"• <b>{html.escape(p['name'])}</b>: <s>{old_p}</s> ➜ <b>{new_p}</b>")
            if len(product_previews) > 10:
                lines.append(f"• <i>+{len(product_previews) - 10} more discounted items...</i>")

        if min_s and max_s:
            lines.append(f"💎 <b>Price Tier:</b> {min_s} – {max_s}")
        elif min_s:
            lines.append(f"💎 <b>Applies to items priced:</b> {min_s}+")
        elif max_s:
            lines.append(f"💎 <b>Applies to items priced up to:</b> {max_s}")

        if ends_str:
            lines.append(f"\n⏳ <b>Ends:</b> <code>{ends_str}</code>")
        lines.append("\n🛒 <i>Order now before the deal ends — Instant 24/7 Delivery!</i>")
        return "\n".join(lines)

    if lang == "en":
        return _en_block()
    if lang == "both":
        return _ar_block() + "\n\n" + _en_block()
    return _ar_block()


async def resolve_campaign_preview_data(
    campaign: DiscountCampaign,
) -> tuple[list[str], list[dict[str, Any]], int]:
    """Return (category_names, product_previews, total_affected_products_count)."""
    async with Database().session() as s:
        cat_rows = (await s.execute(select(Categories))).scalars().all()
        goods_rows = (
            await s.execute(select(Goods).where(Goods.is_enabled.is_(True)).order_by(Goods.name.asc()))
        ).scalars().all()

    cat_map = {c.id: c.name for c in cat_rows}
    cat_parents = {c.id: c.parent_id for c in cat_rows}
    camp_dict = _serialize_campaign(campaign)
    camp_dict["is_active"] = True
    camp_dict["starts_at"] = None
    camp_dict["ends_at"] = None

    selected_cat_names = [cat_map[cid] for cid in (campaign.category_ids or []) if cid in cat_map]
    previews: list[dict[str, Any]] = []
    for g in goods_rows:
        res = compute_sale_for_item(g.id, g.category_id, g.price, [camp_dict], cat_parents)
        if res["has_sale"]:
            previews.append(
                {
                    "id": g.id,
                    "name": g.name,
                    "base_price": res["base_price"],
                    "effective_price": res["effective_price"],
                }
            )
    return selected_cat_names, previews, len(previews)
