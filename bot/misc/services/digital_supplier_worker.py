"""Background worker that auto-syncs all enabled Digital Suppliers (balance, live stock & auto-prices) every 5 minutes."""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from bot.database import Database
from bot.database.models.main import DigitalSupplier
from bot.misc.services.digital_supplier_service import (
    poll_processing_supplier_orders,
    sync_supplier_and_products,
)

logger = logging.getLogger(__name__)


class DigitalSupplierSyncWorker:
    def __init__(self, interval_seconds: int = 300):
        self.interval_seconds = max(60, int(interval_seconds))
        self._task: asyncio.Task | None = None
        self._running = False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="digital_supplier_sync_worker")
        logger.info("DigitalSupplierSyncWorker started (interval=%ss)", self.interval_seconds)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        # Short initial delay so bot startup finishes cleanly
        await asyncio.sleep(15)
        tick_seconds = 60
        sync_every_ticks = max(1, self.interval_seconds // tick_seconds)
        tick = 0
        while self._running:
            try:
                # 1. Poll any in-flight async supplier orders (catalog slots / account upgrades) every minute
                comp, ref = await poll_processing_supplier_orders()
                if comp or ref:
                    logger.info(
                        "DigitalSupplierSyncWorker resolved async orders: completed=%s refunded=%s",
                        comp,
                        ref,
                    )

                # 1b. Auto-complete AvoKing manual invites (`invite_sent`) past timeout (default 60m)
                try:
                    from bot.misc.services.avoking_service import auto_complete_stale_sent_invites

                    async with Database().session() as avk_s:
                        auto_done = await auto_complete_stale_sent_invites(avk_s)
                        if auto_done > 0:
                            await avk_s.commit()
                            logger.info("AvoKing auto-completed %d invite_sent orders after timeout", auto_done)
                except Exception as exc:
                    logger.debug("AvoKing invite auto-complete check error: %s", exc)

                # 2. Full catalog/balance sync on configured interval (default 5 minutes)
                if tick % sync_every_ticks == 0:
                    async with Database().session() as s:
                        supplier_ids = list(
                            (
                                await s.execute(
                                    select(DigitalSupplier.id).where(
                                        DigitalSupplier.is_enabled.is_(True),
                                        DigitalSupplier.auto_sync_enabled.is_(True),
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                    for sid in supplier_ids:
                        if not self._running:
                            break
                        ok, msg, _ = await sync_supplier_and_products(sid)
                        if not ok:
                            logger.warning("DigitalSupplierSyncWorker sync failed for supplier %s: %s", sid, msg)
                        await asyncio.sleep(1.0)
                tick += 1
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("DigitalSupplierSyncWorker loop error: %s", exc)
            await asyncio.sleep(tick_seconds)
