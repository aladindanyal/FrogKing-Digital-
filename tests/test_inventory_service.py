"""Phase 6C.1 Gate 3 — InventoryService.import_stock_bulk() tests (V3).

Uses the repository's established isolated PostgreSQL test fixture pattern.
Never targets production telegram_shop.  Rejects unsafe database names
exactly as the existing Gate 2 PostgreSQL fixtures do.
"""

import asyncio
import contextlib
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    async_sessionmaker,
    AsyncSession,
)

from bot.database.main import Database
from bot.database.models.main import (
    BoughtGoods,
    Categories,
    Goods,
    ItemValues,
    ProductRestockSubscription,
    Role,
    StoreSettings,
    User,
)
from bot.misc.services.inventory_service import (
    BulkStockResult,
    InventoryError,
    InventoryService,
    ProductNotFoundError,
    StockModeConflictError,
    UnlimitedBatchError,
)


# ---------------------------------------------------------------------------
# Safety helpers
# ---------------------------------------------------------------------------

def _validate_safe_test_db(database_url: str) -> str:
    """Ensure DATABASE_URL strictly points to an isolated test database."""
    _, db_name = database_url.rsplit("/", 1)
    db_name = db_name.split("?", 1)[0]
    if not db_name or not re.fullmatch(r"[A-Za-z0-9_]+", db_name):
        raise ValueError(f"Invalid database name in DATABASE_URL: {db_name}")
    if db_name.lower() in ("telegram_shop", "postgres", "production", "prod"):
        raise RuntimeError(
            f"CRITICAL SAFETY VIOLATION: Refusing to run tests against "
            f"database '{db_name}'"
        )
    if "test" not in db_name.lower():
        raise RuntimeError(
            f"PostgreSQL test requires a database name containing 'test' "
            f"(got: '{db_name}')"
        )
    return db_name


# ---------------------------------------------------------------------------
# IDs — isolated namespace to avoid collisions with Gate 2 fixtures
# ---------------------------------------------------------------------------

_BASE = 70000
_CAT_ID = _BASE + 1
_ITEM_ID = _BASE + 2
_USER_ID = _BASE + 3
_SUB_ID = _BASE + 4


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
async def pg_database():
    """Isolated PostgreSQL database fixture."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url or "postgres" not in database_url.lower():
        pytest.skip(
            "DATABASE_URL pointing to isolated PostgreSQL required"
        )

    _validate_safe_test_db(database_url)

    engine = create_async_engine(
        database_url, echo=False, pool_size=10, max_overflow=10
    )
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )

    db = Database()
    old_engine = getattr(db, "_Database__engine", None)
    old_session = getattr(db, "_Database__SessionLocal", None)

    db.__dict__["_Database__engine"] = engine
    db.__dict__["_Database__SessionLocal"] = session_factory

    try:
        yield db
    finally:
        db.__dict__["_Database__engine"] = old_engine
        db.__dict__["_Database__SessionLocal"] = old_session
        await engine.dispose()


async def _cleanup(session: AsyncSession, item_id: int = _ITEM_ID) -> None:
    """Remove all test-namespaced rows for the given item_id."""
    await session.execute(
        delete(ProductRestockSubscription).where(
            ProductRestockSubscription.id == _SUB_ID
        )
    )
    await session.execute(
        delete(ProductRestockSubscription).where(
            ProductRestockSubscription.item_id == item_id
        )
    )
    await session.execute(
        delete(BoughtGoods).where(BoughtGoods.item_name == f"g{item_id}")
    )
    await session.execute(
        delete(ItemValues).where(ItemValues.item_id == item_id)
    )
    await session.execute(delete(Goods).where(Goods.id == item_id))
    await session.execute(
        delete(Categories).where(Categories.id == _CAT_ID)
    )
    await session.execute(
        delete(User).where(User.telegram_id == _USER_ID)
    )
    await session.flush()


@contextlib.asynccontextmanager
async def _build_product(
    db: Database,
    *,
    item_id: int = _ITEM_ID,
    store_mode: str = "manual",
    product_mode: str | None = None,
    stock_values: list[tuple[str, bool]] | None = None,
    sold_values: list[str] | None = None,
    add_subscription: bool = False,
):
    """Context manager that sets up a product with optional stock, sold
    records, store settings, and restock subscription, then cleans up.

    StoreSettings(id=1) is modified only for restock_notification_mode and
    restored to its prior state during teardown.
    """
    # --- Record prior StoreSettings state ---
    prior_settings_existed: bool = False
    prior_settings_mode: str | None = None
    async with db.session() as s_pre:
        prior = (
            await s_pre.execute(
                select(StoreSettings).where(StoreSettings.id == 1)
            )
        ).scalar_one_or_none()
        if prior is not None:
            prior_settings_existed = True
            prior_settings_mode = prior.restock_notification_mode

    async with db.session() as s:
        await _cleanup(s, item_id)
        await Role.insert_roles()

        cat = Categories(id=_CAT_ID, name=f"cat{_CAT_ID}")
        cat = await s.merge(cat)

        goods = Goods(
            id=item_id,
            category_id=_CAT_ID,
            name=f"g{item_id}",
            is_enabled=True,
            price=10,
            description="test",
            restock_notification_mode=product_mode,
        )
        goods = await s.merge(goods)

        user = User(
            telegram_id=_USER_ID,
            role_id=1,
            is_blocked=False,
            balance=Decimal("0.00"),
        )
        user = await s.merge(user)

        # Ensure StoreSettings(id=1) has the desired mode
        sett = (
            await s.execute(
                select(StoreSettings).where(StoreSettings.id == 1)
            )
        ).scalar_one_or_none()
        if sett:
            sett.restock_notification_mode = store_mode
        else:
            s.add(
                StoreSettings(
                    id=1, restock_notification_mode=store_mode
                )
            )

        if stock_values:
            for val, inf in stock_values:
                s.add(ItemValues(item_id=item_id, value=val, is_infinity=inf))

        if sold_values:
            from uuid import uuid4

            for sv in sold_values:
                s.add(
                    BoughtGoods(
                        name=f"g{item_id}",
                        value=sv,
                        price=Decimal("10.00"),
                        buyer_id=_USER_ID,
                        bought_datetime=datetime.now(timezone.utc),
                        unique_id=uuid4().int >> 65,
                    )
                )

        if add_subscription:
            now = datetime.now(timezone.utc)
            sub = ProductRestockSubscription(
                id=_SUB_ID,
                user_id=_USER_ID,
                item_id=item_id,
                status="active",
                notification_pending=False,
                attempts=0,
                created_at=now,
                updated_at=now,
            )
            sub = await s.merge(sub)

        await s.flush()

    try:
        yield goods
    finally:
        async with db.session() as sf:
            await _cleanup(sf, item_id)
            # --- Restore StoreSettings(id=1) to its prior state ---
            if prior_settings_existed:
                existing = (
                    await sf.execute(
                        select(StoreSettings).where(StoreSettings.id == 1)
                    )
                ).scalar_one_or_none()
                if existing:
                    existing.restock_notification_mode = prior_settings_mode
                else:
                    # Should not happen, but restore the mode-only row
                    sf.add(
                        StoreSettings(
                            id=1,
                            restock_notification_mode=prior_settings_mode,
                        )
                    )
            else:
                # Fixture created id=1; delete the fixture-created row
                await sf.execute(
                    delete(StoreSettings).where(StoreSettings.id == 1)
                )
            await sf.flush()


# ---------------------------------------------------------------------------
# Read helpers — always use a fresh independent session
# ---------------------------------------------------------------------------

async def _read_item_values(
    db: Database, item_id: int
) -> list[tuple[str, bool]]:
    """Read persisted ItemValues from a fresh session."""
    async with db.session() as s:
        rows = (
            await s.execute(
                select(ItemValues.value, ItemValues.is_infinity)
                .where(ItemValues.item_id == item_id)
                .order_by(ItemValues.id)
            )
        ).all()
        return [(r[0], r[1]) for r in rows]


async def _count_item_values(db: Database, item_id: int) -> int:
    """Count persisted ItemValues from a fresh session."""
    async with db.session() as s:
        return (
            await s.execute(
                select(func.count(ItemValues.id)).where(
                    ItemValues.item_id == item_id
                )
            )
        ).scalar() or 0


async def _read_subscription_pending(
    db: Database, sub_id: int
) -> bool | None:
    """Read notification_pending from a fresh session."""
    async with db.session() as s:
        return (
            await s.execute(
                select(ProductRestockSubscription.notification_pending).where(
                    ProductRestockSubscription.id == sub_id
                )
            )
        ).scalar_one_or_none()


async def _read_subscription_attempts(
    db: Database, sub_id: int
) -> int | None:
    """Read attempts from a fresh session."""
    async with db.session() as s:
        return (
            await s.execute(
                select(ProductRestockSubscription.attempts).where(
                    ProductRestockSubscription.id == sub_id
                )
            )
        ).scalar_one_or_none()


def _close_coroutine_safely(coro):
    """Close a coroutine without awaiting it to prevent
    'coroutine was never awaited' warnings."""
    coro.close()


# ===================================================================
# TESTS
# ===================================================================


# ------------------------------------------------------------------
# 1. Atomic finite batch success
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_01_finite_batch_success(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["k1", "k2", "k3"]
        )
        assert result.inserted == 3
        assert result.product_id == _ITEM_ID
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 3
        assert all(not inf for _, inf in persisted)
        assert {v for v, _ in persisted} == {"k1", "k2", "k3"}


# ------------------------------------------------------------------
# 2. Single-session ownership — exactly one Database session entered
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_02_single_session_ownership(pg_database):
    async with _build_product(pg_database) as goods:
        session_entries = 0
        original_session = Database.session

        @contextlib.asynccontextmanager
        async def counting_session(self_db):
            nonlocal session_entries
            session_entries += 1
            async with original_session(self_db) as s:
                yield s

        svc = InventoryService(db=pg_database)
        with patch.object(Database, "session", new=counting_session):
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["a", "b", "c", "d"]
            )

        assert session_entries == 1, (
            f"InventoryService must open exactly 1 session, got {session_entries}"
        )
        assert result.inserted == 4

        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 4
        assert {v for v, _ in persisted} == {"a", "b", "c", "d"}


# ------------------------------------------------------------------
# 3. Whitespace normalization
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_03_whitespace_normalization(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["  k1  ", "k2\t", "\nk3\n"]
        )
        assert result.inserted == 3
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert {v for v, _ in persisted} == {"k1", "k2", "k3"}


# ------------------------------------------------------------------
# 4. Blank values skipped
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_04_blank_values_skipped(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["", "  ", "\t", "k1"]
        )
        assert result.skipped_invalid == 3
        assert result.inserted == 1


# ------------------------------------------------------------------
# 5. Intra-batch duplicates counted
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_05_batch_duplicates(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["k1", "k1", "k2", "k2", "k2"]
        )
        assert result.skipped_batch_dup == 3
        assert result.inserted == 2
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 2


# ------------------------------------------------------------------
# 6. Live duplicates counted
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_06_live_duplicates(pg_database):
    async with _build_product(
        pg_database, stock_values=[("k1", False), ("k2", False)]
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["k1", "k2", "k3"]
        )
        assert result.skipped_live_dup == 2
        assert result.inserted == 1
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 3


# ------------------------------------------------------------------
# 7. Current-name sold duplicates counted for finite stock
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_07_sold_duplicates_finite(pg_database):
    async with _build_product(
        pg_database, sold_values=["sold1", "sold2"]
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["sold1", "sold2", "new1"]
        )
        assert result.skipped_sold_dup == 2
        assert result.inserted == 1
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0][0] == "new1"


# ------------------------------------------------------------------
# 8. Sold duplicate lookup skipped for unlimited stock
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_08_sold_dup_skipped_unlimited(pg_database):
    async with _build_product(
        pg_database, sold_values=["sold1"]
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID,
            values=["sold1"],
            is_infinity=True,
        )
        assert result.skipped_sold_dup == 0
        assert result.inserted == 1
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0][1] is True


# ------------------------------------------------------------------
# 9. Product-not-found rollback
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_09_product_not_found(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        with pytest.raises(ProductNotFoundError):
            await svc.import_stock_bulk(
                product_id=999999, values=["k1"]
            )


# ------------------------------------------------------------------
# 10. Atomic rollback — stock + authorization rolled back together
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_10_atomic_rollback_stock_and_auth(pg_database):
    """Inject failure after flush + _internal_authorize but before commit.
    Prove both stock insertion and subscription authorization are rolled back."""
    async with _build_product(
        pg_database, store_mode="automatic", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)
        original_session = Database.session

        @contextlib.asynccontextmanager
        async def failing_session(self_db):
            async with original_session(self_db) as s:
                yield s
                raise RuntimeError("Injected pre-commit failure")

        with patch.object(Database, "session", new=failing_session):
            with patch(
                "bot.database.methods.cache_utils.safe_create_task"
            ) as mock_cache:
                with patch(
                    "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
                ) as mock_wake:
                    with pytest.raises(InventoryError, match="pre-commit"):
                        await svc.import_stock_bulk(
                            product_id=_ITEM_ID, values=["k1", "k2"]
                        )
                    mock_cache.assert_not_called()
                    mock_wake.assert_not_called()

        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 0

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is False

        attempts = await _read_subscription_attempts(pg_database, _SUB_ID)
        assert attempts == 0


# ------------------------------------------------------------------
# 11. No cache invalidation after rollback
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_11_no_cache_invalidation_after_rollback(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        original_session = Database.session

        @contextlib.asynccontextmanager
        async def failing_session(self_db):
            async with original_session(self_db) as s:
                yield s
                raise RuntimeError("Injected failure")

        with patch.object(Database, "session", new=failing_session):
            with patch(
                "bot.database.methods.cache_utils.safe_create_task"
            ) as mock_cache:
                with pytest.raises(InventoryError):
                    await svc.import_stock_bulk(
                        product_id=_ITEM_ID, values=["k1"]
                    )
                mock_cache.assert_not_called()


# ------------------------------------------------------------------
# 12. No dispatcher wake after rollback
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_12_no_wake_after_rollback(pg_database):
    async with _build_product(
        pg_database, store_mode="automatic", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)
        original_session = Database.session

        @contextlib.asynccontextmanager
        async def failing_session(self_db):
            async with original_session(self_db) as s:
                yield s
                raise RuntimeError("Injected failure")

        with patch.object(Database, "session", new=failing_session):
            with patch(
                "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
            ) as mock_wake:
                with pytest.raises(InventoryError):
                    await svc.import_stock_bulk(
                        product_id=_ITEM_ID, values=["k1"]
                    )
                mock_wake.assert_not_called()


# ------------------------------------------------------------------
# 13. Goods row FOR UPDATE blocking — genuine concurrent lock proof
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_13_for_update_blocking(pg_database):
    """Session A manually locks the Goods row via FOR UPDATE.
    A concurrent import (session B) opens its session but cannot proceed
    past the Goods lock.  After A releases, B completes."""
    async with _build_product(pg_database) as goods:
        lock_acquired = asyncio.Event()
        release_lock = asyncio.Event()
        importer_session_opened = asyncio.Event()

        async def hold_goods_lock():
            """Session A: lock the Goods row and hold until released."""
            async with pg_database.session() as sa:
                await sa.execute(
                    select(Goods)
                    .where(Goods.id == _ITEM_ID)
                    .with_for_update()
                )
                lock_acquired.set()
                await asyncio.wait_for(release_lock.wait(), timeout=10.0)
                # sa commits on exit, releasing the lock

        # Step 1: Create task A and wait until it owns the lock
        task_a = asyncio.create_task(hold_goods_lock())
        await asyncio.wait_for(lock_acquired.wait(), timeout=5.0)

        # Step 2: Build a signaling wrapper that signals when B's session
        # opens, without globally patching Database.session.
        class _SignalingDB:
            """Thin wrapper that signals when session() is entered."""
            def __init__(self, real_db: Database):
                self._real_db = real_db

            @contextlib.asynccontextmanager
            async def session(self):
                async with self._real_db.session() as s:
                    importer_session_opened.set()
                    yield s

        signaling_db = _SignalingDB(pg_database)
        svc_b = InventoryService(db=signaling_db)

        # Step 3: Start import task B
        task_b = asyncio.create_task(
            svc_b.import_stock_bulk(product_id=_ITEM_ID, values=["locked_val"])
        )

        # Step 4: Wait for B to open its session
        await asyncio.wait_for(importer_session_opened.wait(), timeout=5.0)

        # Step 5: Prove B cannot finish while A holds the Goods lock
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(task_b),
                    timeout=0.5,
                )
        finally:
            # Step 6: Release A from finally so cancellation cannot deadlock
            release_lock.set()

        # Step 7: Await both tasks with bounded timeouts
        await asyncio.wait_for(task_a, timeout=5.0)
        result = await asyncio.wait_for(task_b, timeout=5.0)

        # Step 8: Verify
        assert task_a.done()
        assert task_b.done()
        assert result.inserted == 1
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0][0] == "locked_val"


# ------------------------------------------------------------------
# 14. Concurrent overlapping imports — no duplicate live values
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_14_concurrent_overlapping_imports(pg_database):
    """Two tasks import overlapping batches concurrently.  Both complete
    without IntegrityError.  Exactly one inserts each overlapping value;
    the other reports it as skipped_live_dup."""
    async with _build_product(pg_database) as goods:
        gate = asyncio.Event()

        async def gated_import(vals: list[str]) -> BulkStockResult:
            svc = InventoryService(db=pg_database)
            await gate.wait()
            return await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=vals
            )

        task_a = asyncio.create_task(
            gated_import(["shared1", "shared2", "only_a"])
        )
        task_b = asyncio.create_task(
            gated_import(["shared1", "shared2", "only_b"])
        )

        gate.set()

        r_a, r_b = await asyncio.wait_for(
            asyncio.gather(task_a, task_b), timeout=10.0
        )

        assert task_a.done()
        assert task_b.done()

        total_inserted = r_a.inserted + r_b.inserted
        total_live_dup = r_a.skipped_live_dup + r_b.skipped_live_dup

        # 6 total candidates (3+3), 4 unique values, 2 shared → 2 skipped
        assert total_inserted == 4
        assert total_live_dup == 2

        # Verify persisted: exactly 4 unique values
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        persisted_vals = [v for v, _ in persisted]
        assert len(persisted) == 4
        assert len(set(persisted_vals)) == 4  # no duplicates
        assert set(persisted_vals) == {"shared1", "shared2", "only_a", "only_b"}


# ------------------------------------------------------------------
# 15. Finite pre/post count representation
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_15_finite_counts(pg_database):
    async with _build_product(
        pg_database, stock_values=[("e1", False), ("e2", False)]
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["n1", "n2", "n3"]
        )
        assert result.pre_stock_count == 2
        assert result.post_stock_count == 5
        assert result.inserted == 3


# ------------------------------------------------------------------
# 16. Unlimited pre/post count representation using -1
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_16_unlimited_counts(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID,
            values=["unlimited_val"],
            is_infinity=True,
        )
        assert result.pre_stock_count == 0
        assert result.post_stock_count == -1
        assert result.inserted == 1


# ------------------------------------------------------------------
# 17. Empty→finite automatic authorization
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_17_empty_to_finite_auto_authorize(pg_database):
    async with _build_product(
        pg_database, store_mode="automatic", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
        ):
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["k1"]
            )

        assert result.pre_stock_count == 0
        assert result.post_stock_count == 1
        assert result.authorized_count == 1
        assert result.dispatcher_woken is True

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is True


# ------------------------------------------------------------------
# 18. Empty→unlimited automatic authorization
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_18_empty_to_unlimited_auto_authorize(pg_database):
    async with _build_product(
        pg_database, store_mode="automatic", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
        ):
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID,
                values=["inf_val"],
                is_infinity=True,
            )

        assert result.pre_stock_count == 0
        assert result.post_stock_count == -1
        assert result.authorized_count == 1
        assert result.dispatcher_woken is True

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is True


# ------------------------------------------------------------------
# 19. Positive→positive does not authorize
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_19_positive_to_positive_no_authorize(pg_database):
    async with _build_product(
        pg_database,
        store_mode="automatic",
        stock_values=[("e1", False)],
        add_subscription=True,
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["n1"]
        )
        assert result.pre_stock_count == 1
        assert result.post_stock_count == 2
        assert result.authorized_count == 0
        assert result.dispatcher_woken is False

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is False


# ------------------------------------------------------------------
# 20. Manual mode does not automatically authorize
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_20_manual_no_auto_authorize(pg_database):
    async with _build_product(
        pg_database, store_mode="manual", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["k1"]
        )
        assert result.authorized_count == 0
        assert result.dispatcher_woken is False

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is False


# ------------------------------------------------------------------
# 21. Off mode does not authorize
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_21_off_no_authorize(pg_database):
    async with _build_product(
        pg_database, store_mode="off", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["k1"]
        )
        assert result.authorized_count == 0
        assert result.dispatcher_woken is False


# ------------------------------------------------------------------
# 22. Authorization and insertion are atomic (commit before wake)
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_22_authorization_atomic_with_insertion(pg_database):
    async with _build_product(
        pg_database, store_mode="automatic", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)
        original_session = Database.session
        events: list[str] = []

        @contextlib.asynccontextmanager
        async def tracking_session(self_db):
            async with original_session(self_db) as s:
                yield s
            events.append("session_exited")

        with patch.object(Database, "session", new=tracking_session):
            with patch(
                "bot.misc.services.restock_dispatcher.wake_restock_dispatcher",
                side_effect=lambda: events.append("wake_called"),
            ):
                result = await svc.import_stock_bulk(
                    product_id=_ITEM_ID, values=["k1"]
                )

        assert events == ["session_exited", "wake_called"]
        assert result.authorized_count == 1

        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is True


# ------------------------------------------------------------------
# 23. Cache invalidation exactly once after commit (coroutine consumed)
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_23_cache_invalidation_after_commit(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        original_session = Database.session
        events: list[str] = []

        @contextlib.asynccontextmanager
        async def tracking_session(self_db):
            async with original_session(self_db) as s:
                yield s
            events.append("committed")

        def safe_mock_cache(coro):
            events.append("cache_invalidated")
            _close_coroutine_safely(coro)

        with patch.object(Database, "session", new=tracking_session):
            with patch(
                "bot.database.methods.cache_utils.safe_create_task",
                side_effect=safe_mock_cache,
            ) as mock_cache:
                result = await svc.import_stock_bulk(
                    product_id=_ITEM_ID, values=["k1", "k2"]
                )

        assert result.inserted == 2
        assert events == ["committed", "cache_invalidated"]
        mock_cache.assert_called_once()


# ------------------------------------------------------------------
# 24. No cache invalidation when every value is rejected
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_24_no_cache_when_all_rejected(pg_database):
    async with _build_product(
        pg_database, stock_values=[("k1", False)]
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.database.methods.cache_utils.safe_create_task"
        ) as mock_cache:
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["k1"]
            )

        assert result.inserted == 0
        assert result.skipped_live_dup == 1
        mock_cache.assert_not_called()


# ------------------------------------------------------------------
# 25. Dispatcher wakes exactly once when authorized_count > 0
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_25_dispatcher_wakes_once(pg_database):
    async with _build_product(
        pg_database, store_mode="automatic", add_subscription=True
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
        ) as mock_wake:
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["k1"]
            )

        assert result.authorized_count == 1
        assert result.dispatcher_woken is True
        mock_wake.assert_called_once()


# ------------------------------------------------------------------
# 26. No wake when authorization updates zero subscriptions
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_26_no_wake_zero_subscriptions(pg_database):
    async with _build_product(
        pg_database, store_mode="automatic", add_subscription=False
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
        ) as mock_wake:
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["k1"]
            )

        assert result.inserted == 1
        assert result.authorized_count == 0
        assert result.dispatcher_woken is False
        mock_wake.assert_not_called()


# ------------------------------------------------------------------
# 27. Finite→unlimited conflict
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_27_finite_to_unlimited_conflict(pg_database):
    async with _build_product(
        pg_database, stock_values=[("v1", False)]
    ) as goods:
        svc = InventoryService(db=pg_database)
        with pytest.raises(StockModeConflictError):
            await svc.import_stock_bulk(
                product_id=_ITEM_ID,
                values=["inf"],
                is_infinity=True,
            )
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0] == ("v1", False)


# ------------------------------------------------------------------
# 28. Unlimited→finite conflict
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_28_unlimited_to_finite_conflict(pg_database):
    async with _build_product(
        pg_database, stock_values=[("inf_val", True)]
    ) as goods:
        svc = InventoryService(db=pg_database)
        with pytest.raises(StockModeConflictError):
            await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["finite"]
            )
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0] == ("inf_val", True)


# ------------------------------------------------------------------
# 29. Existing mixed-mode state rejected
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_29_mixed_mode_rejected(pg_database):
    async with _build_product(
        pg_database,
        stock_values=[("v1", False), ("v2", True)],
    ) as goods:
        svc = InventoryService(db=pg_database)
        with pytest.raises(StockModeConflictError, match="mixed"):
            await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["new"]
            )


# ------------------------------------------------------------------
# 30. Multiple distinct unlimited values rejected before DB access
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_30_multiple_unlimited_values_rejected_pre_db(pg_database):
    """Inject a database stub that raises if session() is entered.
    UnlimitedBatchError must fire before any DB access."""
    class _ExplodingDB:
        def session(self):
            raise AssertionError("DB session must not be opened")

    svc = InventoryService(db=_ExplodingDB())
    with pytest.raises(UnlimitedBatchError):
        await svc.import_stock_bulk(
            product_id=_ITEM_ID,
            values=["val_a", "val_b"],
            is_infinity=True,
        )


# ------------------------------------------------------------------
# 31. Same unlimited value repeated is counted as batch duplicate
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_31_unlimited_repeats_are_batch_dups(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID,
            values=["inf_val", "inf_val", "inf_val"],
            is_infinity=True,
        )
        assert result.skipped_batch_dup == 2
        assert result.inserted == 1
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0] == ("inf_val", True)


# ------------------------------------------------------------------
# 32. Empty batch — validates product and reports actual stock state
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_32_empty_batch_validates_product(pg_database):
    async with _build_product(
        pg_database, stock_values=[("e1", False), ("e2", False)]
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.database.methods.cache_utils.safe_create_task"
        ) as mock_cache:
            with patch(
                "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
            ) as mock_wake:
                result = await svc.import_stock_bulk(
                    product_id=_ITEM_ID, values=["", "  ", "\t"]
                )

        assert result.inserted == 0
        assert result.skipped_invalid == 3
        assert result.pre_stock_count == 2
        assert result.post_stock_count == 2
        assert result.dispatcher_woken is False
        mock_cache.assert_not_called()
        mock_wake.assert_not_called()


# ------------------------------------------------------------------
# 33. BulkStockResult fields and counters are accurate
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_33_result_fields_accurate(pg_database):
    async with _build_product(
        pg_database,
        stock_values=[("live_dup", False)],
        sold_values=["sold_dup"],
        store_mode="automatic",
        add_subscription=True,
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
        ) as mock_wake:
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID,
                values=[
                    "live_dup",     # skipped_live_dup
                    "sold_dup",     # skipped_sold_dup
                    "",             # skipped_invalid
                    "new1",         # inserted
                    "new1",         # skipped_batch_dup
                    "new2",         # inserted
                ],
            )

        assert isinstance(result, BulkStockResult)
        assert result.product_id == _ITEM_ID
        assert result.inserted == 2
        assert result.skipped_batch_dup == 1
        assert result.skipped_live_dup == 1
        assert result.skipped_sold_dup == 1
        assert result.skipped_invalid == 1
        assert result.pre_stock_count == 1
        assert result.post_stock_count == 3
        assert result.authorized_count == 0
        assert result.dispatcher_woken is False
        mock_wake.assert_not_called()


# ------------------------------------------------------------------
# 34. Empty batch for existing finite product reports actual count
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_34_empty_batch_finite_reports_count(pg_database):
    async with _build_product(
        pg_database,
        stock_values=[("f1", False), ("f2", False), ("f3", False)],
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["", "  "]
        )
        assert result.pre_stock_count == 3
        assert result.post_stock_count == 3
        assert result.inserted == 0
        assert result.skipped_invalid == 2


# ------------------------------------------------------------------
# 35. Empty batch for existing unlimited product reports -1
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_35_empty_batch_unlimited_reports_minus1(pg_database):
    async with _build_product(
        pg_database,
        stock_values=[("inf_val", True)],
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["", "  "]
        )
        assert result.pre_stock_count == -1
        assert result.post_stock_count == -1
        assert result.inserted == 0


# ------------------------------------------------------------------
# 36. Empty batch for missing product raises ProductNotFoundError
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_36_empty_batch_missing_product(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)
        with pytest.raises(ProductNotFoundError):
            await svc.import_stock_bulk(
                product_id=999999, values=["", "  "]
            )


# ------------------------------------------------------------------
# 37. Empty batch — no cache or wake side effects
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_37_empty_batch_no_side_effects(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.database.methods.cache_utils.safe_create_task"
        ) as mock_cache:
            with patch(
                "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
            ) as mock_wake:
                result = await svc.import_stock_bulk(
                    product_id=_ITEM_ID, values=[]
                )

        assert result.inserted == 0
        assert result.pre_stock_count == 0
        assert result.post_stock_count == 0
        mock_cache.assert_not_called()
        mock_wake.assert_not_called()


# ------------------------------------------------------------------
# 38. Existing unlimited + same value → live duplicate
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_38_unlimited_same_value_live_dup(pg_database):
    async with _build_product(
        pg_database, stock_values=[("inf_val", True)]
    ) as goods:
        svc = InventoryService(db=pg_database)
        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID,
            values=["inf_val"],
            is_infinity=True,
        )
        assert result.inserted == 0
        assert result.skipped_live_dup == 1
        assert result.pre_stock_count == -1
        assert result.post_stock_count == -1

        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0] == ("inf_val", True)


# ------------------------------------------------------------------
# 39. Existing unlimited + different value → StockModeConflictError
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_39_unlimited_different_value_conflict(pg_database):
    async with _build_product(
        pg_database, stock_values=[("old_inf", True)]
    ) as goods:
        svc = InventoryService(db=pg_database)
        with pytest.raises(StockModeConflictError, match="already has unlimited"):
            await svc.import_stock_bulk(
                product_id=_ITEM_ID,
                values=["new_inf"],
                is_infinity=True,
            )
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0] == ("old_inf", True)


# ------------------------------------------------------------------
# 40. Exactly one unlimited row after every successful unlimited call
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_40_single_unlimited_row_after_insert(pg_database):
    async with _build_product(pg_database) as goods:
        svc = InventoryService(db=pg_database)

        r1 = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["the_inf"], is_infinity=True,
        )
        assert r1.inserted == 1
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1
        assert persisted[0] == ("the_inf", True)

        r2 = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["the_inf"], is_infinity=True,
        )
        assert r2.inserted == 0
        assert r2.skipped_live_dup == 1
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 1


# ------------------------------------------------------------------
# 41. Store manual + product automatic → authorization occurs
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_41_product_override_automatic(pg_database):
    async with _build_product(
        pg_database,
        store_mode="manual",
        product_mode="automatic",
        add_subscription=True,
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
        ):
            result = await svc.import_stock_bulk(
                product_id=_ITEM_ID, values=["k1"]
            )

        assert result.authorized_count == 1
        assert result.dispatcher_woken is True

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is True


# ------------------------------------------------------------------
# 42. Store automatic + product manual → no authorization
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_42_product_override_manual(pg_database):
    async with _build_product(
        pg_database,
        store_mode="automatic",
        product_mode="manual",
        add_subscription=True,
    ) as goods:
        svc = InventoryService(db=pg_database)

        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["k1"]
        )

        assert result.authorized_count == 0
        assert result.dispatcher_woken is False

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is False


# ------------------------------------------------------------------
# 43. Store automatic + product off → no authorization
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_43_product_override_off(pg_database):
    async with _build_product(
        pg_database,
        store_mode="automatic",
        product_mode="off",
        add_subscription=True,
    ) as goods:
        svc = InventoryService(db=pg_database)

        result = await svc.import_stock_bulk(
            product_id=_ITEM_ID, values=["k1"]
        )

        assert result.authorized_count == 0
        assert result.dispatcher_woken is False

        pending = await _read_subscription_pending(pg_database, _SUB_ID)
        assert pending is False


# ------------------------------------------------------------------
# 44. Dirty multiple-unlimited stored state → StockModeConflictError
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_44_dirty_multiple_unlimited_rows(pg_database):
    """Two distinct pre-existing unlimited rows for the same product.
    Import must raise StockModeConflictError indicating corrupt state."""
    async with _build_product(
        pg_database,
        stock_values=[("inf_a", True), ("inf_b", True)],
    ) as goods:
        svc = InventoryService(db=pg_database)

        with patch(
            "bot.database.methods.cache_utils.safe_create_task"
        ) as mock_cache:
            with patch(
                "bot.misc.services.restock_dispatcher.wake_restock_dispatcher"
            ) as mock_wake:
                with pytest.raises(StockModeConflictError, match="corrupt"):
                    await svc.import_stock_bulk(
                        product_id=_ITEM_ID, values=["new_val"]
                    )
                mock_cache.assert_not_called()
                mock_wake.assert_not_called()

        # Both original rows remain unchanged
        persisted = await _read_item_values(pg_database, _ITEM_ID)
        assert len(persisted) == 2
        persisted_vals = {v for v, _ in persisted}
        assert persisted_vals == {"inf_a", "inf_b"}
        assert all(inf for _, inf in persisted)
