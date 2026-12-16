"""Shared order pricing helper ensuring consistent fixed and percentage promo calculations."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Optional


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
