"""Gate 2 V6 Complete Tests."""
import asyncio
import datetime
import contextlib
import os
import re
from unittest.mock import patch, AsyncMock

import pytest
from sqlalchemy import select, update, delete
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from bot.database.main import Database
from bot.database.models.main import (
    User, Goods, Categories, ItemValues, StoreSettings, ProductRestockSubscription, Role
)
from bot.misc.services.restock_dispatcher import RestockDispatcher
from bot.misc.services.restock_settings_service import RestockSettingsService
from bot.database.methods.restock_subscriptions import (
    claim_ready_restock_subscriptions,
    get_dispatchable_restock_count,
    cancel_restock_subscription,
    subscribe_to_restock,
    recover_stale_processing_subscriptions,
    return_restock_to_active,
    mark_restock_notified,
    mark_restock_failed,
    release_restock_for_retry,
)
from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError

class MockRateLimiter:
    def __init__(self):
        self.acquisitions = 0
        self.events = []
    async def acquire(self):
        self.acquisitions += 1
        self.events.append("limiter_acquired")

class MockBot:
    def __init__(self):
        self.exception_to_raise = None
        self.sends = 0
        self.events = []
    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None):
        self.events.append("telegram_send")
        if self.exception_to_raise:
            raise self.exception_to_raise
        self.sends += 1

@contextlib.asynccontextmanager
async def manage_store_settings(s, target_mode='automatic', delete_it=False):
    sett = (await s.execute(select(StoreSettings).where(StoreSettings.id == 1))).scalar_one_or_none()
    existed = sett is not None
    orig_mode = sett.restock_notification_mode if existed else None

    if delete_it:
        if existed:
            await s.execute(delete(StoreSettings).where(StoreSettings.id == 1))
    else:
        if existed:
            sett.restock_notification_mode = target_mode
        else:
            s.add(StoreSettings(id=1, restock_notification_mode=target_mode))
    await s.flush()
    try:
        yield
    finally:
        async with Database().session() as sf:
            if existed:
                await sf.execute(
                    update(StoreSettings).where(StoreSettings.id == 1).values(restock_notification_mode=orig_mode)
                )
            else:
                await sf.execute(delete(StoreSettings).where(StoreSettings.id == 1))
            await sf.commit()

async def safe_cleanup(s, user_id, item_id, cat_id, sub_id):
    await s.execute(delete(ProductRestockSubscription).where(ProductRestockSubscription.id == sub_id))
    await s.execute(delete(ProductRestockSubscription).where(ProductRestockSubscription.item_id == item_id))
    await s.execute(delete(ItemValues).where(ItemValues.item_id == item_id))
    await s.execute(delete(Goods).where(Goods.id == item_id))
    await s.execute(delete(Categories).where(Categories.id == cat_id))
    await s.execute(delete(User).where(User.telegram_id == user_id))
    await s.flush()

@contextlib.asynccontextmanager
async def build_fixture_cm(
    s, user_id=99000, item_id=99000, cat_id=99000, sub_id=99000,
    notification_pending=False, status='active', attempts=0, created_at=None,
    stock_infinity=None
):
    if created_at is None:
        created_at = datetime.datetime.now(datetime.timezone.utc)

    await safe_cleanup(s, user_id, item_id, cat_id, sub_id)

    await Role.insert_roles()
    await s.flush()
    cat = Categories(id=cat_id, name=f"cat{cat_id}")
    cat = await s.merge(cat)
    user = User(telegram_id=user_id, role_id=1, is_blocked=False, balance=0.0)
    user = await s.merge(user)
    goods = Goods(id=item_id, category_id=cat_id, name=f"g{item_id}", is_enabled=True, price=10, description="desc")
    goods = await s.merge(goods)
    sub = ProductRestockSubscription(
        id=sub_id,
        user_id=user_id,
        item_id=item_id,
        status=status,
        notification_pending=notification_pending,
        attempts=attempts,
        created_at=created_at,
        updated_at=created_at
    )
    sub = await s.merge(sub)
    if stock_infinity is not None:
        iv = ItemValues(item_id=item_id, value="val", is_infinity=stock_infinity)
        s.add(iv)
    await s.flush()
    try:
        yield user, goods, sub
    finally:
        async with Database().session() as sf:
            await safe_cleanup(sf, user_id, item_id, cat_id, sub_id)
            await sf.commit()


def _validate_safe_test_db(database_url: str) -> str:
    """Ensure DATABASE_URL strictly points to an isolated test database."""
    base_url, db_name = database_url.rsplit("/", 1)
    db_name = db_name.split("?", 1)[0]
    if not db_name or not re.fullmatch(r"[A-Za-z0-9_]+", db_name):
        raise ValueError(f"Invalid database name in DATABASE_URL: {db_name}")
    if db_name.lower() in ("telegram_shop", "postgres", "production", "prod"):
        raise RuntimeError(f"CRITICAL SAFETY VIOLATION: Refusing to run tests against database '{db_name}'")
    if "test" not in db_name.lower():
        raise RuntimeError(f"PostgreSQL concurrency test requires a database name containing 'test' (got: '{db_name}')")
    return db_name


@pytest.fixture
async def pg_database():
    """Local pg_database fixture for requirement 31 SKIP LOCKED concurrency test."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url or "postgres" not in database_url.lower():
        pytest.skip("DATABASE_URL pointing to isolated PostgreSQL required for this test")

    _validate_safe_test_db(database_url)

    engine = create_async_engine(database_url, echo=False, pool_size=10, max_overflow=10)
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


@pytest.mark.asyncio
async def test_req_01():
    async with Database().session() as s:
        async with build_fixture_cm(s, 101, 101, 101, 101, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                g.restock_notification_mode = 'manual'
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(101)
                assert success is True
                assert reason == "authorized"
                assert count == 1

@pytest.mark.asyncio
async def test_req_02():
    async with Database().session() as s:
        async with build_fixture_cm(s, 102, 102, 102, 102, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'manual'):
                g.restock_notification_mode = 'automatic'
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(102)
                assert success is True
                assert reason == "authorized"
                assert count == 1

@pytest.mark.asyncio
async def test_req_03():
    async with Database().session() as s:
        async with build_fixture_cm(s, 103, 103, 103, 103, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'off'):
                g.restock_notification_mode = 'automatic'
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(103)
                assert success is False
                assert reason == "mode_off"
                assert count == 0
                async with Database().session() as s2:
                    db_sub = (await s2.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 103))).scalar_one()
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_04():
    async with Database().session() as s:
        async with build_fixture_cm(s, 104, 104, 104, 104, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                g.restock_notification_mode = 'off'
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(104)
                assert success is False
                assert reason == "mode_off"
                assert count == 0
                async with Database().session() as s2:
                    db_sub = (await s2.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 104))).scalar_one()
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_05():
    async with Database().session() as s:
        async with build_fixture_cm(s, 105, 105, 105, 105, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                g.is_enabled = False
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(105)
                assert success is False
                assert reason == "product_disabled"

@pytest.mark.asyncio
async def test_req_06():
    async with Database().session() as s:
        async with build_fixture_cm(s, 106, 106, 106, 106, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.execute(delete(ProductRestockSubscription).where(ProductRestockSubscription.item_id == 106))
                await s.execute(delete(ItemValues).where(ItemValues.item_id == 106))
                await s.execute(delete(Goods).where(Goods.id == 106))
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(106)
                assert success is False
                assert reason == "product_not_found"

@pytest.mark.asyncio
async def test_req_07():
    async with Database().session() as s:
        async with build_fixture_cm(s, 107, 107, 107, 107, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, delete_it=True):
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(107)
                assert success is False
                assert reason == "store_settings_not_found"

@pytest.mark.asyncio
async def test_req_08():
    """Prove StoreSettings(id=2) is never authoritative when id=1 is absent."""
    async with Database().session() as s:
        async with build_fixture_cm(s, 108, 108, 108, 108, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                # Remove id=1 and create id=2
                async with Database().session() as s2:
                    await s2.execute(delete(StoreSettings).where(StoreSettings.id == 1))
                    s2.add(StoreSettings(id=2, restock_notification_mode='automatic'))
                    await s2.commit()

                try:
                    svc = RestockSettingsService()
                    success, reason, count = await svc.manual_authorize_product_restock(108)
                    assert success is False
                    assert reason == "store_settings_not_found"
                    assert count == 0

                    async with Database().session() as s3:
                        db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 108))).scalar_one()
                        assert db_sub.notification_pending is False
                finally:
                    # Clean up id=2 and restore id=1
                    async with Database().session() as sf:
                        await sf.execute(delete(StoreSettings).where(StoreSettings.id == 2))
                        existing = (await sf.execute(select(StoreSettings).where(StoreSettings.id == 1))).scalar_one_or_none()
                        if not existing:
                            sf.add(StoreSettings(id=1, restock_notification_mode='automatic'))
                        await sf.commit()

@pytest.mark.asyncio
async def test_req_09():
    async with Database().session() as s:
        async with build_fixture_cm(s, 109, 109, 109, 109) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(109)
                assert success is False
                assert reason == "out_of_stock"

@pytest.mark.asyncio
async def test_req_10():
    async with Database().session() as s:
        async with build_fixture_cm(s, 110, 110, 110, 110, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(110)
                assert success is True

@pytest.mark.asyncio
async def test_req_11():
    async with Database().session() as s:
        async with build_fixture_cm(s, 111, 111, 111, 111, stock_infinity=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(111)
                assert success is True

@pytest.mark.asyncio
async def test_req_12():
    async with Database().session() as s:
        async with build_fixture_cm(s, 112, 112, 112, 112, stock_infinity=False, status='failed') as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(112)
                assert success is True
                assert count == 0

@pytest.mark.asyncio
async def test_req_13():
    async with Database().session() as s:
        async with build_fixture_cm(s, 113, 113, 113, 113, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(113)
                assert success is True
                assert count == 0

@pytest.mark.asyncio
async def test_req_14():
    async with Database().session() as s:
        async with build_fixture_cm(s, 1141, 1141, 1141, 1141, stock_infinity=False) as (u1, g1, sub1):
            async with build_fixture_cm(s, 1142, 1142, 1142, 1142, stock_infinity=False) as (u2, g2, sub2):
                async with manage_store_settings(s, 'automatic'):
                    await s.commit()
                    svc = RestockSettingsService()
                    success, reason, count = await svc.manual_authorize_product_restock(1141)
                    assert count == 1
                    async with Database().session() as s2:
                        db_sub2 = (await s2.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 1142))).scalar_one()
                        assert db_sub2.notification_pending is False

@pytest.mark.asyncio
async def test_req_15():
    async with Database().session() as s:
        async with build_fixture_cm(s, 115, 115, 115, 115, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                svc = RestockSettingsService()
                s1, r1, c1 = await svc.manual_authorize_product_restock(115)
                assert c1 == 1
                s2, r2, c2 = await svc.manual_authorize_product_restock(115)
                assert c2 == 0

@pytest.mark.asyncio
async def test_req_16():
    async with Database().session() as s:
        async with build_fixture_cm(s, 116, 116, 116, 116, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                svc = RestockSettingsService()
                t1 = svc.manual_authorize_product_restock(116)
                t2 = svc.manual_authorize_product_restock(116)
                results = await asyncio.gather(t1, t2)
                counts = sorted([r[2] for r in results])
                assert counts == [0, 1]

@pytest.mark.asyncio
async def test_req_17():
    async with Database().session() as s:
        async with build_fixture_cm(s, 117, 117, 117, 117, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                async with Database().session() as before_session:
                    orig_updated = (
                        await before_session.execute(
                            select(ProductRestockSubscription.updated_at).where(
                                ProductRestockSubscription.id == 117
                            )
                        )
                    ).scalar_one()

                svc = RestockSettingsService()
                success, reason, count = await svc.manual_authorize_product_restock(117)

                assert success is True
                assert reason == "authorized"
                assert count == 1

                async with Database().session() as after_session:
                    new_updated = (
                        await after_session.execute(
                            select(ProductRestockSubscription.updated_at).where(
                                ProductRestockSubscription.id == 117
                            )
                        )
                    ).scalar_one()

                assert new_updated > orig_updated

@pytest.mark.asyncio
async def test_req_18():
    async with Database().session() as s:
        async with build_fixture_cm(s, 118, 118, 118, 118, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                events = []


                def patched_wake():
                    events.append("wake_called")

                original_session = Database.session
                from contextlib import asynccontextmanager
                @asynccontextmanager
                async def tracking_session(*args, **kwargs):
                    async with original_session(Database()) as db:
                        yield db
                    events.append("session_exited")

                with patch.object(Database, 'session', new=tracking_session):
                    with patch('bot.misc.services.restock_dispatcher.wake_restock_dispatcher', side_effect=patched_wake):
                        svc = RestockSettingsService()
                        await svc.manual_authorize_product_restock(118)

                assert events == ["session_exited", "wake_called"]

@pytest.mark.asyncio
async def test_req_19():
    async with Database().session() as s:
        async with build_fixture_cm(s, 119, 119, 119, 119, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                original_session = Database.session
                from contextlib import asynccontextmanager
                @asynccontextmanager
                async def failing_session(*args, **kwargs):
                    async with original_session(Database()) as db:
                        yield db
                        raise RuntimeError("Injected Commit Failure")

                with patch.object(Database, 'session', new=failing_session):
                    svc = RestockSettingsService()
                    with pytest.raises(RuntimeError, match="Injected Commit Failure"):
                        await svc.manual_authorize_product_restock(119)

@pytest.mark.asyncio
async def test_req_20():
    async with Database().session() as s:
        async with build_fixture_cm(s, 120, 120, 120, 120, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                original_session = Database.session
                from contextlib import asynccontextmanager
                @asynccontextmanager
                async def failing_session(*args, **kwargs):
                    async with original_session(Database()) as db:
                        yield db
                        raise RuntimeError("Injected Commit Failure")

                with patch.object(Database, 'session', new=failing_session):
                    svc = RestockSettingsService()
                    with pytest.raises(RuntimeError):
                        await svc.manual_authorize_product_restock(120)

                # Verify rollback in fresh session
                async with Database().session() as s2:
                    db_sub = (await s2.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 120))).scalar_one()
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_21():
    async with Database().session() as s:
        async with build_fixture_cm(s, 121, 121, 121, 121, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                original_session = Database.session
                from contextlib import asynccontextmanager
                @asynccontextmanager
                async def failing_session(*args, **kwargs):
                    async with original_session(Database()) as db:
                        yield db
                        raise RuntimeError("Injected Commit Failure")

                with patch('bot.misc.services.restock_dispatcher.wake_restock_dispatcher') as wake_mock:
                    with patch.object(Database, 'session', new=failing_session):
                        svc = RestockSettingsService()
                        with pytest.raises(RuntimeError):
                            await svc.manual_authorize_product_restock(121)
                    wake_mock.assert_not_called()

@pytest.mark.asyncio
async def test_req_22():
    async with Database().session() as s:
        async with build_fixture_cm(s, 122, 122, 122, 122, stock_infinity=False) as (u, g, sub):
            async with manage_store_settings(s, 'off'):
                await s.commit()

                with patch('bot.misc.services.restock_dispatcher.wake_restock_dispatcher') as wake_mock:
                    svc = RestockSettingsService()
                    await svc.manual_authorize_product_restock(122)
                    wake_mock.assert_not_called()


@pytest.mark.asyncio
async def test_req_23():
    async with Database().session() as s:
        async with build_fixture_cm(s, 123, 123, 123, 123, stock_infinity=False, notification_pending=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                count = await get_dispatchable_restock_count()
                assert count == 0

@pytest.mark.asyncio
async def test_req_24():
    async with Database().session() as s:
        async with build_fixture_cm(s, 124, 124, 124, 124, stock_infinity=False, notification_pending=False) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)
                assert len(c) == 0

@pytest.mark.asyncio
async def test_req_25():
    async with Database().session() as s:
        async with build_fixture_cm(s, 125, 125, 125, 125, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'off'):
                await s.commit()
                count = await get_dispatchable_restock_count()
                assert count == 0

@pytest.mark.asyncio
async def test_req_26():
    async with Database().session() as s:
        async with build_fixture_cm(s, 126, 126, 126, 126, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'off'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)
                assert len(c) == 0
                async with Database().session() as s2:
                    db_sub = (await s2.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 126))).scalar_one()
                    assert db_sub.status == 'active'

@pytest.mark.asyncio
async def test_req_27():
    async with Database().session() as s:
        async with build_fixture_cm(s, 1271, 1271, 1271, 1271, stock_infinity=False, notification_pending=True) as (u1, g1, sub1):
            async with build_fixture_cm(s, 1272, 1272, 1272, 1272, stock_infinity=False, notification_pending=True) as (u2, g2, sub2):
                async with manage_store_settings(s, 'automatic'):
                    g1.restock_notification_mode = 'off'
                    g2.restock_notification_mode = 'automatic'
                    await s.commit()
                    c = await claim_ready_restock_subscriptions(10)
                    assert len(c) == 1
                    assert c[0].item_id == 1272

@pytest.mark.asyncio
async def test_req_28():
    async with Database().session() as s:
        async with build_fixture_cm(s, 128, 128, 128, 128, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, delete_it=True):
                await s.commit()
                count = await get_dispatchable_restock_count()
                assert count == 0
                c = await claim_ready_restock_subscriptions(1)
                assert len(c) == 0

@pytest.mark.asyncio
async def test_req_29():
    async with Database().session() as s:
        async with build_fixture_cm(s, 129, 129, 129, 129, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                g.restock_notification_mode = None
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)
                assert len(c) == 1


@contextlib.asynccontextmanager
async def build_shared_product_two_subs(s):
    """Create one shared product with two distinct users and two distinct subscriptions for req 30/31."""
    item_id = 1300
    cat_id = 1300
    user_id_1 = 1301
    user_id_2 = 1302
    sub_id_1 = 1311
    sub_id_2 = 1312

    dt1 = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    dt2 = datetime.datetime(2026, 1, 2, 0, 0, 0, tzinfo=datetime.timezone.utc)

    # Pre-cleanup
    await s.execute(delete(ProductRestockSubscription).where(ProductRestockSubscription.id.in_([sub_id_1, sub_id_2])))
    await s.execute(delete(ProductRestockSubscription).where(ProductRestockSubscription.item_id == item_id))
    await s.execute(delete(ItemValues).where(ItemValues.item_id == item_id))
    await s.execute(delete(Goods).where(Goods.id == item_id))
    await s.execute(delete(Categories).where(Categories.id == cat_id))
    await s.execute(delete(User).where(User.telegram_id.in_([user_id_1, user_id_2])))
    await s.flush()

    await Role.insert_roles()
    await s.flush()

    cat = Categories(id=cat_id, name=f"cat{cat_id}")
    cat = await s.merge(cat)
    goods = Goods(id=item_id, category_id=cat_id, name=f"g{item_id}", is_enabled=True, price=10, description="desc")
    goods = await s.merge(goods)
    iv = ItemValues(item_id=item_id, value="val", is_infinity=False)
    s.add(iv)

    user1 = User(telegram_id=user_id_1, role_id=1, is_blocked=False, balance=0.0)
    user1 = await s.merge(user1)
    user2 = User(telegram_id=user_id_2, role_id=1, is_blocked=False, balance=0.0)
    user2 = await s.merge(user2)

    sub1 = ProductRestockSubscription(
        id=sub_id_1, user_id=user_id_1, item_id=item_id,
        status='active', notification_pending=True, attempts=0,
        created_at=dt1, updated_at=dt1,
    )
    sub1 = await s.merge(sub1)
    sub2 = ProductRestockSubscription(
        id=sub_id_2, user_id=user_id_2, item_id=item_id,
        status='active', notification_pending=True, attempts=0,
        created_at=dt2, updated_at=dt2,
    )
    sub2 = await s.merge(sub2)
    await s.flush()

    try:
        yield sub1, sub2, goods
    finally:
        async with Database().session() as sf:
            await sf.execute(delete(ProductRestockSubscription).where(ProductRestockSubscription.id.in_([sub_id_1, sub_id_2])))
            await sf.execute(delete(ProductRestockSubscription).where(ProductRestockSubscription.item_id == item_id))
            await sf.execute(delete(ItemValues).where(ItemValues.item_id == item_id))
            await sf.execute(delete(Goods).where(Goods.id == item_id))
            await sf.execute(delete(Categories).where(Categories.id == cat_id))
            await sf.execute(delete(User).where(User.telegram_id.in_([user_id_1, user_id_2])))
            await sf.commit()


@pytest.mark.asyncio
async def test_req_30():
    """FIFO ordering: sub 1311 (older created_at) is claimed before 1312."""
    async with Database().session() as s:
        async with build_shared_product_two_subs(s) as (sub1, sub2, goods):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)
                assert len(c) == 1
                assert c[0].id == 1311

@pytest.mark.asyncio
async def test_req_31(pg_database):
    """PostgreSQL SKIP LOCKED: Session A locks 1311, Session B claims 1312, then 1311 after release."""
    async with Database().session() as s:
        async with build_shared_product_two_subs(s) as (sub1, sub2, goods):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                ev_locked = asyncio.Event()
                ev_release = asyncio.Event()

                async def locker_a():
                    async with Database().session() as sa:
                        result = await sa.execute(
                            select(ProductRestockSubscription)
                            .where(ProductRestockSubscription.id == 1311)
                            .with_for_update()
                        )
                        locked_sub = result.scalars().first()
                        locked_id = locked_sub.id
                        ev_locked.set()
                        try:
                            await asyncio.wait_for(ev_release.wait(), timeout=5.0)
                        finally:
                            ev_release.clear()
                        return locked_id

                claims_from_b = []

                async def locker_b():
                    await asyncio.wait_for(ev_locked.wait(), timeout=5.0)
                    c = await claim_ready_restock_subscriptions(1)
                    claims_from_b.extend(c)
                    ev_release.set()

                try:
                    res_a, _ = await asyncio.wait_for(
                        asyncio.gather(locker_a(), locker_b()),
                        timeout=10.0,
                    )
                except BaseException:
                    ev_release.set()
                    raise

                assert res_a == 1311
                assert len(claims_from_b) == 1
                assert claims_from_b[0].id == 1312

                # After Session A releases, next claim returns 1311
                # First reset 1311 back to claimable state (it was not transitioned by claim_ready)
                async with Database().session() as sr:
                    await sr.execute(
                        update(ProductRestockSubscription)
                        .where(ProductRestockSubscription.id == 1311)
                        .values(status='active', notification_pending=True, processing_started_at=None)
                    )
                    await sr.commit()

                c3 = await claim_ready_restock_subscriptions(1)
                assert len(c3) == 1
                assert c3[0].id == 1311


@pytest.mark.asyncio
async def test_req_32():
    async with Database().session() as s:
        async with build_fixture_cm(s, 132, 132, 132, 132, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                async with Database().session() as s2:
                    await s2.execute(update(ProductRestockSubscription).where(ProductRestockSubscription.id == 132).values(notification_pending=False))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter
                await dispatcher.process_subscription(c[0])

                assert bot.sends == 0
                assert limiter.acquisitions == 0

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 132))).scalar_one()
                    assert db_sub.attempts == 0
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_33():
    async with Database().session() as s:
        async with build_fixture_cm(s, 133, 133, 133, 133, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                async with Database().session() as s2:
                    await s2.execute(update(StoreSettings).where(StoreSettings.id == 1).values(restock_notification_mode='off'))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter
                await dispatcher.process_subscription(c[0])

                assert bot.sends == 0
                assert limiter.acquisitions == 0
                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 133))).scalar_one()
                    assert db_sub.attempts == 0
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_34():
    async with Database().session() as s:
        async with build_fixture_cm(s, 134, 134, 134, 134, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                async with Database().session() as s2:
                    await s2.execute(update(Goods).where(Goods.id == 134).values(restock_notification_mode='off'))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter
                await dispatcher.process_subscription(c[0])

                assert bot.sends == 0
                assert limiter.acquisitions == 0
                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 134))).scalar_one()
                    assert db_sub.attempts == 0
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_35():
    async with Database().session() as s:
        async with build_fixture_cm(s, 135, 135, 135, 135, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                async with Database().session() as s2:
                    await s2.execute(update(Goods).where(Goods.id == 135).values(is_enabled=False))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter
                await dispatcher.process_subscription(c[0])

                assert bot.sends == 0
                assert limiter.acquisitions == 0
                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 135))).scalar_one()
                    assert db_sub.attempts == 0
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_36():
    async with Database().session() as s:
        async with build_fixture_cm(s, 136, 136, 136, 136, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                async with Database().session() as s2:
                    # The live product is deleted after the subscription is claimed.
                    await s2.execute(delete(Goods).where(Goods.id == 136))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter
                await dispatcher.process_subscription(c[0])

                assert bot.sends == 0
                assert limiter.acquisitions == 0
                async with Database().session() as s3:
                    db_sub = (
                        await s3.execute(
                            select(ProductRestockSubscription).where(
                                ProductRestockSubscription.id == 136
                            )
                        )
                    ).scalar_one()

                    assert db_sub.status == "active"
                    assert db_sub.notification_pending is False
                    assert db_sub.attempts == 0

@pytest.mark.asyncio
async def test_req_37():
    async with Database().session() as s:
        async with build_fixture_cm(s, 137, 137, 137, 137, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                async with Database().session() as s2:
                    await s2.execute(delete(ItemValues).where(ItemValues.item_id == 137))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter
                await dispatcher.process_subscription(c[0])

                assert bot.sends == 0
                assert limiter.acquisitions == 0
                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 137))).scalar_one()
                    assert db_sub.attempts == 0
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_38():
    """Verify complete dispatcher rejection contract via mocked methods."""
    async with Database().session() as s:
        async with build_fixture_cm(s, 138, 138, 138, 138, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)
                assert len(c) == 1

                # Invalidate: turn mode off so dispatcher rejects
                async with Database().session() as s2:
                    await s2.execute(update(StoreSettings).where(StoreSettings.id == 1).values(restock_notification_mode='off'))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter

                with patch('bot.misc.services.restock_dispatcher.return_restock_to_active', new_callable=AsyncMock, wraps=return_restock_to_active) as mock_return_active, \
                     patch('bot.misc.services.restock_dispatcher.mark_restock_notified', new_callable=AsyncMock) as mock_notified, \
                     patch('bot.misc.services.restock_dispatcher.mark_restock_failed', new_callable=AsyncMock) as mock_failed, \
                     patch('bot.misc.services.restock_dispatcher.release_restock_for_retry', new_callable=AsyncMock) as mock_retry:

                    await dispatcher.process_subscription(c[0])

                    # return_restock_to_active invoked exactly once with sub id and clear_pending=True
                    mock_return_active.assert_called_once_with(c[0].id, clear_pending=True)

                    # Telegram send is not called
                    assert bot.sends == 0
                    assert "telegram_send" not in bot.events

                    # Rate limiter is not acquired
                    assert limiter.acquisitions == 0

                    # mark_restock_notified is not called
                    mock_notified.assert_not_called()

                    # mark_restock_failed is not called
                    mock_failed.assert_not_called()

                    # release_restock_for_retry is not called
                    mock_retry.assert_not_called()

                # Verify persisted DB state via a fresh independent session
                async with Database().session() as s3:
                    db_sub = (await s3.execute(
                        select(ProductRestockSubscription).where(ProductRestockSubscription.id == 138)
                    )).scalar_one()
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is False
                    assert db_sub.attempts == 0    # attempts remain unchanged


@pytest.mark.asyncio
async def test_req_39():
    async with Database().session() as s:
        async with build_fixture_cm(s, 139, 139, 139, 139, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                bot = MockBot()
                dispatcher = RestockDispatcher(bot)
                await dispatcher.process_subscription(c[0])

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 139))).scalar_one()
                    assert bot.sends == 1
                    assert db_sub.status == 'notified'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_40():
    async with Database().session() as s:
        async with build_fixture_cm(s, 140, 140, 140, 140, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                bot = MockBot()
                bot.exception_to_raise = TelegramRetryAfter("method", "message", retry_after=5)
                dispatcher = RestockDispatcher(bot)
                await dispatcher.process_subscription(c[0])

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 140))).scalar_one()
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is True
                    assert db_sub.attempts == 1

@pytest.mark.asyncio
async def test_req_41():
    async with Database().session() as s:
        async with build_fixture_cm(s, 141, 141, 141, 141, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                bot = MockBot()
                bot.exception_to_raise = TelegramForbiddenError("method", "message")
                dispatcher = RestockDispatcher(bot)
                await dispatcher.process_subscription(c[0])

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 141))).scalar_one()
                    assert db_sub.status == 'failed'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_42():
    async with Database().session() as s:
        async with build_fixture_cm(s, 142, 142, 142, 142, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                await cancel_restock_subscription(142, 142)

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 142))).scalar_one()
                    assert db_sub.status == 'cancelled'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_43():
    async with Database().session() as s:
        async with build_fixture_cm(s, 143, 143, 143, 143, status='cancelled', notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()

                result = await subscribe_to_restock(143, 143)
                assert result == "subscribed"

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.user_id == 143))).scalar_one()
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is False

@pytest.mark.asyncio
async def test_req_44():
    async with Database().session() as s:
        stale_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=400)
        async with build_fixture_cm(s, 144, 144, 144, 144, stock_infinity=False, notification_pending=True, status='processing', created_at=stale_time) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                sub.processing_started_at = stale_time
                await s.commit()

                recovered = await recover_stale_processing_subscriptions(stale_timeout_seconds=300)
                assert recovered == 1

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 144))).scalar_one()
                    assert db_sub.status == 'active'
                    assert db_sub.notification_pending is True

@pytest.mark.asyncio
async def test_req_45():
    async with Database().session() as s:
        async with build_fixture_cm(s, 145, 145, 145, 145, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                shared_log = []

                bot = MockBot()
                bot.events = shared_log
                limiter = MockRateLimiter()
                limiter.events = shared_log

                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter

                def fake_resolve(*args):
                    shared_log.append("validation_complete")
                    return "automatic"

                with patch("bot.misc.services.restock_dispatcher.resolve_effective_mode", side_effect=fake_resolve):
                    await dispatcher.process_subscription(c[0])

                assert shared_log == ["validation_complete", "limiter_acquired", "telegram_send"]

@pytest.mark.asyncio
async def test_req_46():
    async with Database().session() as s:
        async with build_fixture_cm(s, 146, 146, 146, 146, stock_infinity=False, notification_pending=True) as (u, g, sub):
            async with manage_store_settings(s, 'automatic'):
                await s.commit()
                c = await claim_ready_restock_subscriptions(1)

                async with Database().session() as s2:
                    await s2.execute(update(StoreSettings).where(StoreSettings.id == 1).values(restock_notification_mode='off'))
                    await s2.commit()

                bot = MockBot()
                limiter = MockRateLimiter()
                dispatcher = RestockDispatcher(bot)
                dispatcher.rate_limiter = limiter

                await dispatcher.process_subscription(c[0])

                assert limiter.acquisitions == 0
                assert bot.sends == 0

                async with Database().session() as s3:
                    db_sub = (await s3.execute(select(ProductRestockSubscription).where(ProductRestockSubscription.id == 146))).scalar_one()
                    assert db_sub.attempts == 0
