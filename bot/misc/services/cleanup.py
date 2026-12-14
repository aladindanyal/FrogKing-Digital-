import asyncio
import logging
from datetime import datetime, timedelta, timezone, time as dt_time

from sqlalchemy import delete, select, func, update

logger = logging.getLogger(__name__)


class CleanupManager:
    """Periodic cleanup of old audit_log entries and expired payments."""

    def __init__(self):
        self.tasks = []
        self.running = False

    async def start(self):
        logger.info("Starting cleanup manager...")
        self.running = True
        self.tasks.append(asyncio.create_task(self._safe_run(self.daily_cleanup)))

    async def stop(self):
        self.running = False
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        logger.info("Cleanup manager stopped")

    async def _safe_run(self, coro_func):
        while self.running:
            try:
                await coro_func()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Cleanup task error: {e}", exc_info=True)
                await asyncio.sleep(30)

    async def daily_cleanup(self):
        while self.running:
            # Wait until 4:00 UTC
            now = datetime.now(timezone.utc)
            target = datetime.combine(now.date(), dt_time(4, 0), tzinfo=timezone.utc)
            if now >= target:
                target += timedelta(days=1)
            wait_seconds = (target - now).total_seconds()
            await asyncio.sleep(wait_seconds)

            try:
                from bot.database import Database
                from bot.database.models.main import AuditLog, Payments, CheckoutIntakeDraft, PaymentIntent
                from bot.misc.env import EnvKeys
                from bot.database.methods.audit import log_audit

                now_utc = datetime.now(timezone.utc)
                audit_cutoff = now_utc - timedelta(days=EnvKeys.AUDIT_RETENTION_DAYS)
                payments_cutoff = now_utc - timedelta(days=EnvKeys.PAYMENTS_RETENTION_DAYS)

                async with Database().session() as s:
                    # 1. Delete old audit_log entries
                    audit_result = await s.execute(
                        delete(AuditLog).where(AuditLog.timestamp < audit_cutoff)
                    )
                    audit_deleted = audit_result.rowcount

                    # 2. Delete old pending/failed payments
                    payments_result = await s.execute(
                        delete(Payments).where(
                            Payments.status.in_(['pending', 'failed']),
                            Payments.created_at < payments_cutoff
                        )
                    )
                    payments_deleted = payments_result.rowcount

                    # 3. Delete expired intake drafts
                    drafts_result = await s.execute(
                        delete(CheckoutIntakeDraft).where(
                            CheckoutIntakeDraft.expires_at < now_utc
                        )
                    )
                    drafts_deleted = drafts_result.rowcount

                    # 4. Mark expired unpaid PaymentIntents
                    intents_result = await s.execute(
                        update(PaymentIntent)
                        .where(
                            PaymentIntent.status == "awaiting_tx",
                            PaymentIntent.expires_at < now_utc,
                        )
                        .values(status="expired")
                    )
                    intents_expired = intents_result.rowcount

                    await s.commit()

                await log_audit(
                    "daily_cleanup",
                    details=(
                        f"audit_deleted={audit_deleted}, payments_deleted={payments_deleted}, "
                        f"drafts_deleted={drafts_deleted}, intents_expired={intents_expired}"
                    )
                )
                logger.info(
                    f"Daily cleanup: audit={audit_deleted}, payments={payments_deleted}, "
                    f"drafts={drafts_deleted}, intents_expired={intents_expired}"
                )

            except Exception as e:
                logger.error(f"Daily cleanup failed: {e}", exc_info=True)
