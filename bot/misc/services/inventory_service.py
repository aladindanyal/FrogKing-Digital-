"""Inventory Service — Atomic bulk-stock import engine for Phase 6C.1 Gate 3.

Provides InventoryService.import_stock_bulk() which inserts ItemValues rows
atomically in a single transaction, performs duplicate detection (batch, live,
sold), enforces stock mode invariants (finite vs. unlimited), and conditionally
triggers restock notification authorization within the same transaction.

Post-commit side effects (cache invalidation, dispatcher wake) execute only
after a successful commit and only when warranted.

Note on BoughtGoods sold-value deduplication:
    BoughtGoods.item_name is a mutable String(100) column with no foreign key
    to goods.id.  When a product is renamed, update.py bulk-rewrites
    BoughtGoods.item_name to the new name, but localized names stored via
    the cart checkout path may diverge.  Therefore sold-value matching uses
    the current canonical Goods.name and is best-effort for the current name.
    It cannot be guaranteed across every historical rename or localization
    scenario.  This limitation is documented here and is not resolved by this
    module.  No migration is added.

Single unlimited-row invariant:
    A product may contain at most one unlimited ItemValues row.  Importing
    the same unlimited value is a live duplicate; importing a different
    unlimited value when one already exists raises StockModeConflictError.
    More than one pre-existing unlimited row is treated as corrupt stored
    state and also raises StockModeConflictError.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Optional

from sqlalchemy import select

from bot.database import Database
from bot.database.models.main import (
    BoughtGoods,
    Goods,
    ItemValues,
    StoreSettings,
)
from bot.misc.services.restock_settings_service import (
    RestockSettingsService,
    resolve_effective_mode,
)


# ---------------------------------------------------------------------------
# Public result / error types
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True, slots=True)
class BulkStockResult:
    """Immutable result of a bulk stock import operation."""

    product_id: int
    inserted: int
    skipped_batch_dup: int
    skipped_live_dup: int
    skipped_sold_dup: int
    skipped_invalid: int
    pre_stock_count: int
    post_stock_count: int
    authorized_count: int
    dispatcher_woken: bool


class InventoryError(Exception):
    """Base exception for inventory service errors."""


class ProductNotFoundError(InventoryError, ValueError):
    """The requested product does not exist."""


class StockModeConflictError(InventoryError, ValueError):
    """Import mode conflicts with existing stock mode for this product."""


class UnlimitedBatchError(InventoryError, ValueError):
    """An unlimited batch contained more than one distinct normalized value."""


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class InventoryService:
    """Shared atomic bulk-stock inventory engine.

    Usage::

        svc = InventoryService()
        result = await svc.import_stock_bulk(product_id=42, values=["k1", "k2"])
    """

    def __init__(self, db: Optional[Database] = None) -> None:
        self._db = db

    def _get_db(self) -> Database:
        return self._db if self._db is not None else Database()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def import_stock_bulk(
        self,
        product_id: int,
        values: Sequence[str],
        *,
        is_infinity: bool = False,
    ) -> BulkStockResult:
        """Atomically import stock values for a single product.

        All insertions, duplicate checks, mode validation, and restock
        authorization occur within a single database transaction.  Cache
        invalidation and dispatcher wake happen only after a successful
        commit.

        Args:
            product_id: The ``Goods.id`` to import stock for.
            values: Raw value strings to import.
            is_infinity: When ``True`` the entire batch is unlimited stock.
                         Unlimited batches must contain exactly one distinct
                         normalized value.

        Returns:
            A ``BulkStockResult`` with detailed counters.

        Raises:
            ProductNotFoundError: ``product_id`` does not exist.
            StockModeConflictError: Import mode conflicts with existing stock.
            UnlimitedBatchError: Unlimited batch has >1 distinct value.
            InventoryError: Unexpected database error (original cause chained).
        """
        # ---------------------------------------------------------------
        # Phase 1: Pre-session input normalization (no DB access)
        # ---------------------------------------------------------------
        skipped_invalid = 0
        skipped_batch_dup = 0
        ordered_unique: list[str] = []
        seen: set[str] = set()

        for raw in values:
            norm = (raw or "").strip()
            if not norm:
                skipped_invalid += 1
                continue
            if norm in seen:
                skipped_batch_dup += 1
                continue
            seen.add(norm)
            ordered_unique.append(norm)

        # Unlimited validation — before DB access
        if is_infinity and len(ordered_unique) > 1:
            raise UnlimitedBatchError(
                f"Unlimited batch must contain exactly one distinct normalized "
                f"value, got {len(ordered_unique)}: {ordered_unique!r}"
            )

        # Note: empty effective batch still proceeds to the DB session
        # so that product existence, stored state, and stock counts are
        # validated and reported accurately.

        # ---------------------------------------------------------------
        # Phase 2: Single-transaction DB work
        # ---------------------------------------------------------------
        inserted = 0
        skipped_live_dup = 0
        skipped_sold_dup = 0
        pre_stock_count = 0
        post_stock_count = 0
        authorized_count = 0
        goods_name: str = ""

        try:
            async with self._get_db().session() as session:
                # --- Lock order: StoreSettings(id=1) → Goods(product_id) ---

                # Lock StoreSettings if it exists (consistent with
                # _internal_authorize lock order).
                settings = (
                    await session.execute(
                        select(StoreSettings)
                        .where(StoreSettings.id == 1)
                        .with_for_update()
                    )
                ).scalar_one_or_none()

                # Lock Goods row
                goods = (
                    await session.execute(
                        select(Goods)
                        .where(Goods.id == product_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()

                if goods is None:
                    raise ProductNotFoundError(
                        f"Product with id {product_id} not found"
                    )

                goods_name = goods.name

                # --- Read existing stock state (after lock) ---
                existing_rows = (
                    await session.execute(
                        select(
                            ItemValues.value,
                            ItemValues.is_infinity,
                        ).where(ItemValues.item_id == product_id)
                    )
                ).all()

                existing_values: set[str] = set()
                has_finite = False
                has_unlimited = False
                unlimited_count = 0
                existing_unlimited_value: str | None = None
                for row in existing_rows:
                    val, inf = row
                    if val is not None:
                        existing_values.add(val)
                    if inf:
                        has_unlimited = True
                        unlimited_count += 1
                        existing_unlimited_value = val
                    else:
                        has_finite = True

                # --- Stored-state corruption check ---
                if has_finite and has_unlimited:
                    raise StockModeConflictError(
                        f"Product {product_id} has mixed finite/unlimited "
                        f"ItemValues — cannot import until resolved"
                    )

                if unlimited_count > 1:
                    raise StockModeConflictError(
                        f"Product {product_id} has {unlimited_count} "
                        f"unlimited rows — corrupt state, cannot import "
                        f"until resolved"
                    )

                # --- Import mode vs existing state checks ---
                # Only enforced when there are actual candidates to import.
                if ordered_unique:
                    if is_infinity and has_finite:
                        raise StockModeConflictError(
                            f"Cannot import unlimited stock into product "
                            f"{product_id} which has existing finite stock"
                        )

                    if not is_infinity and has_unlimited:
                        raise StockModeConflictError(
                            f"Cannot import finite stock into product "
                            f"{product_id} which has existing unlimited stock"
                        )

                # --- Compute pre_stock_count ---
                if has_unlimited:
                    pre_stock_count = -1
                else:
                    finite_count = sum(
                        1 for _, inf in existing_rows if not inf
                    )
                    pre_stock_count = finite_count

                # --- Empty effective batch: report state and exit ---
                if not ordered_unique:
                    post_stock_count = pre_stock_count
                    # Session exits cleanly → auto-commit (no mutations)

                else:
                    # --- Single unlimited-row invariant ---
                    if is_infinity and has_unlimited:
                        # Phase 1 guarantees at most one distinct value
                        # when is_infinity is True (UnlimitedBatchError
                        # raised for >1).  Use ordered_unique[0] directly.
                        candidate = ordered_unique[0]
                        if candidate == existing_unlimited_value:
                            skipped_live_dup += 1
                        else:
                            raise StockModeConflictError(
                                f"Cannot import unlimited value "
                                f"{candidate!r} into product "
                                f"{product_id} which already has unlimited "
                                f"value {existing_unlimited_value!r}"
                            )
                        post_stock_count = -1

                    else:
                        # --- Sold-value set (finite mode only, limited) ---
                        sold_values: set[str] = set()
                        if not is_infinity and ordered_unique:
                            sold_rows = (
                                await session.execute(
                                    select(BoughtGoods.value).where(
                                        BoughtGoods.item_name == goods_name,
                                        BoughtGoods.value.in_(ordered_unique),
                                    )
                                )
                            ).scalars().all()
                            sold_values = set(sold_rows)

                        # --- Filter candidates ---
                        to_insert: list[str] = []
                        for val in ordered_unique:
                            if val in existing_values:
                                skipped_live_dup += 1
                                continue
                            if not is_infinity and val in sold_values:
                                skipped_sold_dup += 1
                                continue
                            to_insert.append(val)

                        # --- Insert accepted rows ---
                        for val in to_insert:
                            session.add(
                                ItemValues(
                                    item_id=product_id,
                                    value=val,
                                    is_infinity=is_infinity,
                                )
                            )
                        inserted = len(to_insert)

                        if inserted > 0:
                            await session.flush()

                        # --- Compute post_stock_count ---
                        if is_infinity and inserted > 0:
                            post_stock_count = -1
                        elif is_infinity:
                            post_stock_count = 0
                        else:
                            post_stock_count = pre_stock_count + inserted

                    # --- Automatic restock authorization (in-transaction) ---
                    if (
                        inserted > 0
                        and pre_stock_count == 0
                        and post_stock_count != 0
                        and settings is not None
                    ):
                        eff_mode = resolve_effective_mode(
                            settings.restock_notification_mode,
                            goods.restock_notification_mode,
                        )
                        if eff_mode == "automatic":
                            restock_svc = RestockSettingsService(
                                db=self._get_db()
                            )
                            success, _reason, updated = (
                                await restock_svc._internal_authorize(
                                    session, product_id
                                )
                            )
                            if success:
                                authorized_count = updated

                # Session block exit → Database().session() commits
                # On any exception → Database().session() rolls back & raises

        except (
            ProductNotFoundError,
            StockModeConflictError,
            UnlimitedBatchError,
        ):
            # Domain exceptions propagate unmodified — no side effects.
            raise
        except Exception as exc:
            raise InventoryError(
                f"Unexpected error during stock import for product "
                f"{product_id}: {exc}"
            ) from exc

        # ---------------------------------------------------------------
        # Phase 3: Post-commit side effects
        # ---------------------------------------------------------------
        dispatcher_woken = False

        if inserted > 0:
            from bot.database.methods.read import invalidate_item_cache
            from bot.database.methods.cache_utils import safe_create_task

            safe_create_task(invalidate_item_cache(goods_name))

        if authorized_count > 0:
            from bot.misc.services.restock_dispatcher import (
                wake_restock_dispatcher,
            )

            wake_restock_dispatcher()
            dispatcher_woken = True

        return BulkStockResult(
            product_id=product_id,
            inserted=inserted,
            skipped_batch_dup=skipped_batch_dup,
            skipped_live_dup=skipped_live_dup,
            skipped_sold_dup=skipped_sold_dup,
            skipped_invalid=skipped_invalid,
            pre_stock_count=pre_stock_count,
            post_stock_count=post_stock_count,
            authorized_count=authorized_count,
            dispatcher_woken=dispatcher_woken,
        )
