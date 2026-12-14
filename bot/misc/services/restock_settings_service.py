"""Restock notification mode settings and resolution service.

Provides authoritative management of restock notification modes (off, manual, automatic)
and ensures atomic persistence and side-effect processing.
"""

from typing import Literal, Optional
from sqlalchemy import select, update
import datetime
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database import Database
from bot.database.models.main import Goods, ProductRestockSubscription, StoreSettings, ItemValues

RestockMode = Literal["off", "manual", "automatic"]
ProductRestockInput = Literal["inherit", "", "off", "manual", "automatic", None]

VALID_GLOBAL_MODES = {"off", "manual", "automatic"}
VALID_PRODUCT_INPUTS = {"inherit", "", "off", "manual", "automatic", None}


class RestockSettingsError(Exception):
    """Base exception for restock settings service."""


class StoreSettingsNotFoundError(RestockSettingsError, RuntimeError):
    """Authoritative StoreSettings row (id=1) was not found."""


class ProductNotFoundError(RestockSettingsError, ValueError):
    """Requested product row was not found."""


def resolve_effective_mode(global_mode: str, product_mode: Optional[str]) -> str:
    """Pure resolver for effective restock notification mode.

    Rules:
    - global off always returns off;
    - product NULL (or 'inherit' or '') inherits global;
    - otherwise product override wins;
    - invalid values are rejected.
    """
    if global_mode not in VALID_GLOBAL_MODES:
        raise ValueError(f"Invalid global restock mode: {global_mode!r}")

    if product_mode in ("inherit", ""):
        product_mode = None

    if product_mode is not None and product_mode not in VALID_GLOBAL_MODES:
        raise ValueError(f"Invalid product restock mode: {product_mode!r}")

    if global_mode == "off":
        return "off"

    if product_mode is None:
        return global_mode

    return product_mode


def _normalize_product_input(new_mode: ProductRestockInput) -> Optional[str]:
    """Normalize product restock input: 'inherit', '', and None persist as SQL NULL."""
    if new_mode in ("inherit", "", None):
        return None
    if new_mode in VALID_GLOBAL_MODES:
        return new_mode
    raise ValueError(f"Invalid product restock mode: {new_mode!r}")


async def _apply_global_mode_mutation(session: AsyncSession, new_mode: str) -> str:
    """Internal mutation helper for global restock mode without commit.

    Queries and locks authoritative StoreSettings row (id=1) using SELECT ... FOR UPDATE.
    Applies mode change and subscription side effects atomically within the caller's transaction.
    Returns the final persisted mode.
    """
    if new_mode not in VALID_GLOBAL_MODES:
        raise ValueError(f"Invalid global restock mode: {new_mode!r}")

    stmt = select(StoreSettings).where(StoreSettings.id == 1).with_for_update()
    settings = (await session.execute(stmt)).scalar_one_or_none()
    if settings is None:
        raise StoreSettingsNotFoundError("Authoritative StoreSettings row (id=1) not found")

    settings.restock_notification_mode = new_mode

    if new_mode == "off":
        await session.execute(
            update(ProductRestockSubscription)
            .values(notification_pending=False)
        )
        await session.execute(
            update(ProductRestockSubscription)
            .where(ProductRestockSubscription.status == "processing")
            .values(
                status="active",
                processing_started_at=None,
            )
        )

    return settings.restock_notification_mode


async def _apply_product_mode_mutation(
    session: AsyncSession,
    product_id: int,
    new_mode: ProductRestockInput,
) -> Optional[str]:
    """Internal mutation helper for product restock mode without commit.

    Queries and locks target Goods row using SELECT ... FOR UPDATE.
    Applies mode change and scoped subscription side effects atomically within the caller's transaction.
    Returns the final persisted mode.
    """
    normalized_mode = _normalize_product_input(new_mode)

    stmt = select(Goods).where(Goods.id == product_id).with_for_update()
    goods = (await session.execute(stmt)).scalar_one_or_none()
    if goods is None:
        raise ProductNotFoundError(f"Product with id {product_id} not found")

    goods.restock_notification_mode = normalized_mode

    if normalized_mode == "off":
        await session.execute(
            update(ProductRestockSubscription)
            .where(ProductRestockSubscription.item_id == product_id)
            .values(notification_pending=False)
        )
        await session.execute(
            update(ProductRestockSubscription)
            .where(ProductRestockSubscription.item_id == product_id)
            .where(ProductRestockSubscription.status == "processing")
            .values(
                status="active",
                processing_started_at=None,
            )
        )

    return goods.restock_notification_mode


async def _resolve_product_effective_mode(session: AsyncSession, product_id: int) -> str:
    """Internal helper to fetch modes and compute effective mode without mutation."""
    stmt_settings = select(StoreSettings.restock_notification_mode).where(StoreSettings.id == 1)
    global_mode = (await session.execute(stmt_settings)).scalar_one_or_none()
    if global_mode is None:
        raise StoreSettingsNotFoundError("Authoritative StoreSettings row (id=1) not found")

    stmt_goods = select(Goods.id, Goods.restock_notification_mode).where(Goods.id == product_id)
    goods_row = (await session.execute(stmt_goods)).first()
    if goods_row is None:
        raise ProductNotFoundError(f"Product with id {product_id} not found")

    product_mode = goods_row[1]
    return resolve_effective_mode(global_mode, product_mode)


class RestockSettingsService:
    """Authoritative service for managing restock notification modes with strict transaction ownership."""

    def __init__(self, db: Optional[Database] = None):
        self._db = db

    def _get_db(self) -> Database:
        return self._db if self._db is not None else Database()

    async def update_global_mode(self, new_mode: RestockMode) -> str:
        """Atomically update authoritative global restock mode with side effects.

        Opens and owns Database().session(). Returns the final persisted mode.
        """
        async with self._get_db().session() as session:
            return await _apply_global_mode_mutation(session, new_mode)

    async def update_product_mode(self, product_id: int, new_mode: ProductRestockInput) -> Optional[str]:
        """Atomically update product restock mode with scoped side effects.

        Opens and owns Database().session(). Returns the final persisted mode.
        """
        async with self._get_db().session() as session:
            return await _apply_product_mode_mutation(session, product_id, new_mode)

    async def get_effective_mode(self, product_id: int) -> str:
        """Resolve effective restock notification mode for a product.

        Opens and owns Database().session(). Returns the effective mode.
        """
        async with self._get_db().session() as session:
            return await _resolve_product_effective_mode(session, product_id)

    async def _internal_authorize(self, session: AsyncSession, product_id: int) -> tuple[bool, str, int]:
        stmt_settings = select(StoreSettings).where(StoreSettings.id == 1).with_for_update()
        settings = (await session.execute(stmt_settings)).scalar_one_or_none()
        if not settings:
            return False, "store_settings_not_found", 0

        stmt_goods = select(Goods).where(Goods.id == product_id).with_for_update()
        goods = (await session.execute(stmt_goods)).scalar_one_or_none()
        if not goods:
            return False, "product_not_found", 0

        if not goods.is_enabled:
            return False, "product_disabled", 0

        eff_mode = resolve_effective_mode(settings.restock_notification_mode, goods.restock_notification_mode)
        if eff_mode == "off":
            return False, "mode_off", 0

        # Check inventory using existence of ItemValues
        stmt_stock = select(1).where(ItemValues.item_id == product_id).limit(1)
        stock_exists = (await session.execute(stmt_stock)).scalar_one_or_none()
        if not stock_exists:
            return False, "out_of_stock", 0

        now = datetime.datetime.now(datetime.timezone.utc)
        stmt_update = (
            update(ProductRestockSubscription)
            .where(ProductRestockSubscription.item_id == product_id)
            .where(ProductRestockSubscription.status == 'active')
            .where(ProductRestockSubscription.notification_pending == False)
            .values(
                notification_pending=True,
                updated_at=now
            )
        )
        result = await session.execute(stmt_update)
        updated_count = result.rowcount

        return True, "authorized", updated_count

    async def manual_authorize_product_restock(self, product_id: int) -> tuple[bool, str, int]:
        """Manually authorize a restock for a product.

        Requires effective mode to not be 'off'.
        Updates notification_pending=True for active subscriptions.
        Calls wake_restock_dispatcher() after the transaction commits.

        Returns:
            tuple of (success, reason/error_code, updated_subscription_count)
        """
        async with self._get_db().session() as session:
            success, reason, updated_count = await self._internal_authorize(
                session,
                product_id,
            )
            if not success:
                return success, reason, updated_count

        from bot.misc.services.restock_dispatcher import wake_restock_dispatcher
        wake_restock_dispatcher()
        return True, "authorized", updated_count
