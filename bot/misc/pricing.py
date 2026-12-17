"""Shared order pricing helper: tiered bulk quantity pricing + promo code calculations."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
import json
from typing import Any, Optional


def _to_dec(val: Any) -> Optional[Decimal]:
    if val is None or str(val).strip() == "":
        return None
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None


def _fmt_currency(amount: Decimal, currency: str = "USD") -> str:
    q = Decimal(str(amount or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    cur = (currency or "USD").upper()
    s = f"{q:,.2f}"
    # Trim trailing .00 only for clean compact display if exact whole dollar? Keep .2f for crystal clarity ($2.00 / $1.60)
    if cur in ("USD", "USDT"):
        return f"${s}"
    return f"{s} {cur}"


def normalize_price_tiers(raw_tiers: Any) -> list[dict[str, Any]]:
    """Validate, sort, deduplicate and normalize a product's bulk quantity price tiers.

    Canonical element shape:
        {"min_qty": int (>=1), "max_qty": int | None, "unit_price": "1.60"}
    """
    if not raw_tiers:
        return []

    parsed = raw_tiers
    if isinstance(raw_tiers, str):
        s = raw_tiers.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
        except Exception:
            return []

    if not isinstance(parsed, list):
        return []

    by_min: dict[int, dict[str, Any]] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        raw_min = entry.get("min_qty", entry.get("min"))
        raw_max = entry.get("max_qty", entry.get("max"))
        raw_price = entry.get("unit_price", entry.get("price"))
        try:
            min_q = int(str(raw_min).strip())
        except Exception:
            continue
        if min_q < 1 or min_q > 100000:
            continue

        max_q: Optional[int] = None
        if raw_max is not None and str(raw_max).strip() != "":
            try:
                parsed_max = int(str(raw_max).strip())
                if parsed_max >= min_q:
                    max_q = min(parsed_max, 1000000)
            except Exception:
                max_q = None

        price_dec = _to_dec(raw_price)
        if price_dec is None or price_dec <= Decimal("0"):
            continue
        price_q = price_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if price_q <= Decimal("0.00"):
            price_q = Decimal("0.01")

        by_min[min_q] = {
            "min_qty": min_q,
            "max_qty": max_q,
            "unit_price": f"{price_q:.2f}",
        }

    tiers = [by_min[k] for k in sorted(by_min.keys())]

    # Ensure non-overlapping contiguous upper bounds when admin leaves max_qty blank or overlapping
    for idx in range(len(tiers) - 1):
        next_min = tiers[idx + 1]["min_qty"]
        cur_max = tiers[idx]["max_qty"]
        if cur_max is None or cur_max >= next_min:
            tiers[idx]["max_qty"] = max(tiers[idx]["min_qty"], next_min - 1)

    return tiers


def has_meaningful_tiers(base_price: Decimal | float | int | str, raw_tiers: Any) -> bool:
    """Return True only when price tiers actually provide multi-tier / volume pricing."""
    tiers = normalize_price_tiers(raw_tiers)
    if not tiers:
        return False
    base = (_to_dec(base_price) or Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    distinct_prices = {Decimal(t["unit_price"]) for t in tiers}
    if len(distinct_prices) >= 2:
        return True
    # Single tier starting at qty >= 2 that differs from base_price (e.g. base $2.00 + tier 5+ at $1.60)
    if len(tiers) == 1 and tiers[0]["min_qty"] >= 2 and Decimal(tiers[0]["unit_price"]) != base:
        return True
    return False


def resolve_tiered_unit_price(
    base_price: Decimal | float | int | str,
    raw_tiers: Any,
    quantity: int = 1,
) -> tuple[Decimal, Optional[dict[str, Any]]]:
    """Resolve the active unit price for a given quantity.

    Returns (unit_price_decimal, matched_tier_dict_or_None).
    """
    base = (_to_dec(base_price) or Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    qty = max(1, int(quantity or 1))

    tiers = normalize_price_tiers(raw_tiers)
    if not tiers or not has_meaningful_tiers(base, tiers):
        return base, None

    matched: Optional[dict[str, Any]] = None
    for t in tiers:
        min_q = int(t["min_qty"])
        max_q = t["max_qty"]
        if qty >= min_q and (max_q is None or qty <= int(max_q)):
            matched = t
            break

    # Fallback when quantity exceeds the highest tier's explicit max_qty (e.g., supplier capped max_qty at 1000)
    if matched is None:
        eligible = [t for t in tiers if qty >= int(t["min_qty"])]
        if eligible:
            matched = eligible[-1]

    if matched is None:
        return base, None

    return Decimal(matched["unit_price"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), matched


def compute_retail_tiers(
    remote_tiers: Any,
    markup_mode: str,
    markup_value: Decimal | float | str,
    *,
    base_wholesale_price: Optional[Decimal] = None,
) -> Optional[list[dict[str, Any]]]:
    """Convert raw supplier wholesale tiers into margin-safe retail price tiers.

    Always rounds UP to nearest cent (ROUND_CEILING) so target profit margin is protected on every tier.
    Returns None when markup_mode == 'manual' or when the supplier only has flat (single-price) pricing.
    """
    mode = (markup_mode or "percent").lower()
    if mode == "manual":
        return None

    raw_list = remote_tiers
    if isinstance(raw_list, str):
        try:
            raw_list = json.loads(raw_list)
        except Exception:
            return None
    if not isinstance(raw_list, list) or not raw_list:
        return None

    mv = max(Decimal("0.00"), _to_dec(markup_value) or Decimal("0.00"))
    converted: list[dict[str, Any]] = []

    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        raw_min = entry.get("min_qty", entry.get("min"))
        raw_max = entry.get("max_qty", entry.get("max"))
        raw_cost = entry.get("unit_price", entry.get("price"))
        try:
            min_q = int(str(raw_min).strip())
        except Exception:
            continue
        if min_q < 1:
            continue

        cost = _to_dec(raw_cost)
        if cost is None or cost <= Decimal("0"):
            continue

        if mode == "fixed":
            raw_retail = cost + mv
        else:
            raw_retail = cost * (Decimal("1") + mv / Decimal("100"))
        retail_unit = max(Decimal("0.01"), raw_retail.quantize(Decimal("0.01"), rounding=ROUND_CEILING))

        max_q: Optional[int] = None
        if raw_max is not None and str(raw_max).strip() != "":
            try:
                pm = int(str(raw_max).strip())
                if pm >= min_q:
                    max_q = pm
            except Exception:
                max_q = None

        converted.append({
            "min_qty": min_q,
            "max_qty": max_q,
            "unit_price": f"{retail_unit:.2f}",
        })

    normalized = normalize_price_tiers(converted)
    if not normalized:
        return None

    # Display open-ended last tier cleanly (e.g. 6+ instead of 6–1000 or 500–100000)
    last = normalized[-1]
    if last["max_qty"] is not None and int(last["max_qty"]) >= 500:
        last["max_qty"] = None

    # Compute reference base retail price to verify whether tiers actually differ
    ref_base = Decimal(normalized[0]["unit_price"])
    if base_wholesale_price is not None and base_wholesale_price > 0:
        if mode == "fixed":
            ref_base = max(Decimal("0.01"), (base_wholesale_price + mv).quantize(Decimal("0.01"), rounding=ROUND_CEILING))
        else:
            ref_base = max(
                Decimal("0.01"),
                (base_wholesale_price * (Decimal("1") + mv / Decimal("100"))).quantize(
                    Decimal("0.01"), rounding=ROUND_CEILING
                ),
            )

    if not has_meaningful_tiers(ref_base, normalized):
        return None
    return normalized


def format_bulk_tiers_block(
    base_price: Decimal | float | int | str,
    raw_tiers: Any,
    *,
    quantity: int = 1,
    currency: str = "USD",
    locale: str = "en",
    sale_percent: Optional[Decimal | float | str] = None,
) -> str:
    """Render a clean Telegram HTML 'Bulk Discounts / عروض الكميات' block for product cards."""
    base = (_to_dec(base_price) or Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    tiers = normalize_price_tiers(raw_tiers)
    if not has_meaningful_tiers(base, tiers):
        return ""

    # Build full display ladder (prepend implicit 1..(first_min-1) base row when tiers start at qty > 1)
    display_rows: list[dict[str, Any]] = []
    if tiers[0]["min_qty"] > 1:
        display_rows.append({
            "min_qty": 1,
            "max_qty": tiers[0]["min_qty"] - 1,
            "unit_price": f"{base:.2f}",
        })
    display_rows.extend(tiers)

    sale_pct = _to_dec(sale_percent) or Decimal("0.00")

    def _apply_sale(p: Decimal) -> Decimal:
        if sale_pct > Decimal("0.00"):
            return max(
                Decimal("0.01"),
                (p * (Decimal("100") - sale_pct) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            )
        return p

    ref_unit = _apply_sale(Decimal(display_rows[0]["unit_price"]))
    qty = max(1, int(quantity or 1))
    is_ar = (locale or "en").lower() == "ar"

    header = "⭐ <b>عروض الكميات (أسعار الجملة)</b>" if is_ar else "⭐ <b>Special Bulk Offers</b>"
    lines = [header]

    for idx, row in enumerate(display_rows):
        min_q = int(row["min_qty"])
        max_q = row["max_qty"]
        is_last = idx == len(display_rows) - 1
        unit_p = _apply_sale(Decimal(row["unit_price"]))
        price_str = _fmt_currency(unit_p, currency)

        if max_q is None or (is_last and int(max_q) >= 500):
            qty_label = f"{min_q}+"
        elif min_q == int(max_q):
            qty_label = f"{min_q}"
        else:
            qty_label = f"{min_q}–{int(max_q)}"

        is_active = qty >= min_q and (max_q is None or qty <= int(max_q) or is_last)
        bullet = "✅" if (is_active and qty >= 2) else "•"

        save_tag = ""
        if ref_unit > Decimal("0.00") and unit_p < ref_unit:
            pct_off = int(((ref_unit - unit_p) * Decimal("100") / ref_unit).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if pct_off >= 1:
                save_tag = f"  <i>(-{pct_off}%)</i>"

        if is_ar:
            lines.append(f"{bullet} اشترِ <b>{qty_label}</b> بسعر <code>{price_str}</code> للحبة{save_tag}")
        else:
            lines.append(f"{bullet} Buy <b>{qty_label}</b> at <code>{price_str}</code> each{save_tag}")

    return "\n".join(lines)


def calculate_order_pricing(
    unit_price: Decimal | float | int | str,
    quantity: int,
    discount_type: Optional[str] = None,
    discount_value: Decimal | float | int | str | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Compute (subtotal, discount_total, total) for an order.

    Fixed-amount promo codes apply ONCE across the entire order subtotal (never
    multiplied by quantity). Percentage promos apply to the order subtotal and
    are clamped to [0, 100]%.
    """
    qty = max(1, int(quantity))
    unit = Decimal(str(unit_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    subtotal = (unit * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    discount = Decimal("0.00")
    if discount_type and discount_value is not None:
        raw_val = max(Decimal("0.00"), Decimal(str(discount_value)))
        if discount_type == "percent":
            pct = min(raw_val, Decimal("100"))
            discount = (subtotal * pct / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            discount = min(raw_val, subtotal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    discount = min(max(discount, Decimal("0.00")), subtotal)
    total = max(subtotal - discount, Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return subtotal, discount, total
