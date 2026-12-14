"""Phase 6D-2 & 6D-3 Tests: Post-Purchase Follow-up, Abandoned Intent Recovery, Web Dashboard, and Migration."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3
from unittest.mock import AsyncMock

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from bot.database.main import Database
from bot.database.models.main import (
    AbandonedPurchaseIntent,
    AutomationSettings,
    Categories,
    Goods,
    ItemValues,
    Order,
    OrderFollowupLog,
    OrderItem,
    Permission,
    PromoCodes,
    User,
)
from bot.misc.env import EnvKeys
from bot.misc.services.followup_worker import (
    FollowupAutomationWorker,
    record_purchase_intent,
)
from bot.web.admin import create_admin_app


@pytest.fixture
def admin_app():
    return create_admin_app()


async def _login_with_perms(admin_app, monkeypatch, user_factory, role_factory, *, tid: int, role_name: str, perms: int) -> TestClient:
    role = await role_factory(name=role_name, permissions=perms)
    await user_factory(telegram_id=tid, role_id=role)
    monkeypatch.setattr(EnvKeys, "DASHBOARD_ADMIN_TELEGRAM_ID", str(tid))
    monkeypatch.setattr(EnvKeys, "ADMIN_USERNAME", "testadmin")
    monkeypatch.setattr(EnvKeys, "ADMIN_PASSWORD", "testpass")

    client = TestClient(admin_app)
    res = client.post(
        "/admin/login",
        data={"username": "testadmin", "password": "testpass"},
        follow_redirects=False,
    )
    assert res.status_code in (302, 303)
    return client


def _extract_csrf(html_text: str) -> str:
    return html_text.split('name="csrf_token" value="')[1].split('"')[0]


@pytest.mark.asyncio
async def test_post_purchase_followup_with_auto_private_coupon_and_idempotency(user_factory):
    await user_factory(telegram_id=9501, role_id=1)
    now = datetime.now(timezone.utc)

    async with Database().session() as session:
        u = await session.get(User, 9501)
        u.language_code = "ar"
        cat = Categories(name="FUCat")
        session.add(cat)
        await session.flush()
        item = Goods(name="FUProd", price=Decimal("20.00"), description="d", category_id=cat.id)
        session.add(item)
        await session.flush()

        # Due order (25h ago)
        o_due = Order(
            public_id="ORD-DUE-1",
            user_id=9501,
            status="completed",
            subtotal=Decimal("20.00"),
            total=Decimal("20.00"),
            completed_at=now - timedelta(hours=25),
        )
        # Too recent order (2h ago)
        o_recent = Order(
            public_id="ORD-REC-2",
            user_id=9501,
            status="completed",
            subtotal=Decimal("20.00"),
            total=Decimal("20.00"),
            completed_at=now - timedelta(hours=2),
        )
        session.add_all([o_due, o_recent])
        await session.flush()
        session.add(
            OrderItem(
                order_id=o_due.id,
                item_id=item.id,
                product_name_snapshot="FUProd",
                unit_price=Decimal("20.00"),
                subtotal=Decimal("20.00"),
                total=Decimal("20.00"),
                fulfillment_status="delivered",
            )
        )
        session.add(
            AutomationSettings(
                id=1,
                followup_enabled=True,
                followup_delay_hours=24,
                followup_attach_coupon=True,
                followup_coupon_type="percent",
                followup_coupon_value=Decimal("15.00"),
                followup_coupon_expiry_hours=48,
            )
        )
        await session.commit()
        due_order_id = o_due.id

    worker = FollowupAutomationWorker()
    worker.bot = AsyncMock()
    worker.bot.send_message = AsyncMock()

    sent = await worker.process_post_purchase_followups()
    assert sent == 1
    worker.bot.send_message.assert_awaited_once()
    kwargs = worker.bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == 9501
    assert "ORD-DUE-1" in kwargs["text"]
    assert "15% OFF" in kwargs["text"]
    # Review button present
    cb_list = [btn.callback_data for row in kwargs["reply_markup"].inline_keyboard for btn in row]
    assert any(cb.startswith("review:start:") for cb in cb_list)

    # Verify private coupon created in DB & log recorded
    async with Database().session() as session:
        log = (await session.execute(select(OrderFollowupLog).where(OrderFollowupLog.order_id == due_order_id))).scalar_one()
        assert log.status == "sent"
        assert log.promo_code is not None
        promo = (await session.execute(select(PromoCodes).where(PromoCodes.code == log.promo_code))).scalar_one()
        assert promo.target_user_id == 9501
        assert promo.max_uses == 1
        assert promo.is_public_listed is False

    # Second run is idempotent (0 new sends)
    assert await worker.process_post_purchase_followups() == 0


@pytest.mark.asyncio
async def test_abandoned_intent_recovery_conversion_coupon_and_cooldown(user_factory):
    await user_factory(telegram_id=9601, role_id=1)
    await user_factory(telegram_id=9602, role_id=1)
    now = datetime.now(timezone.utc)

    async with Database().session() as session:
        u1 = await session.get(User, 9601)
        u1.language_code = "en"
        cat = Categories(name="AbCat")
        session.add(cat)
        await session.flush()
        item1 = Goods(name="CapCut Pro", price=Decimal("30.00"), description="d", category_id=cat.id, is_enabled=True)
        item2 = Goods(name="Spotify Pro", price=Decimal("12.00"), description="d", category_id=cat.id, is_enabled=True)
        session.add_all([item1, item2])
        await session.flush()
        session.add(ItemValues(item_id=item1.id, value="K1", is_infinity=False))
        session.add(ItemValues(item_id=item2.id, value="K2", is_infinity=False))
        session.add(
            AutomationSettings(
                id=1,
                abandoned_enabled=True,
                abandoned_delay_minutes=30,
                abandoned_cooldown_hours=24,
                abandoned_attach_coupon=True,
                abandoned_coupon_type="percent",
                abandoned_coupon_value=Decimal("10.00"),
                abandoned_coupon_expiry_hours=24,
            )
        )
        await session.commit()
        item1_id, item2_id = item1.id, item2.id

    # Upsert test: recording twice for same (user, item) keeps 1 open row with updated qty
    await record_purchase_intent(9601, item1_id, 1)
    await record_purchase_intent(9601, item1_id, 3)
    # Second product for same user to test cooldown
    await record_purchase_intent(9601, item2_id, 1)
    # User 9602 records intent AND converts by placing an order
    await record_purchase_intent(9602, item1_id, 1)

    async with Database().session() as session:
        intents = (await session.execute(select(AbandonedPurchaseIntent))).scalars().all()
        assert len(intents) == 3
        # Backdate all intents by 90 minutes so they are due
        for i in intents:
            i.updated_at = now - timedelta(minutes=90)
        # User 9602 bought 10 minutes ago -> must convert, not remind
        session.add(
            Order(
                public_id="ORD-CONV-9602",
                user_id=9602,
                status="completed",
                subtotal=Decimal("30.00"),
                total=Decimal("30.00"),
                created_at=now - timedelta(minutes=10),
            )
        )
        await session.commit()

    worker = FollowupAutomationWorker()
    worker.bot = AsyncMock()
    worker.bot.send_message = AsyncMock()

    sent = await worker.process_abandoned_intents()
    # Only 1 sent to 9601 (item1); item2 skipped by 24h cooldown; 9602 converted!
    assert sent == 1
    kwargs = worker.bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == 9601
    assert "CapCut Pro" in kwargs["text"]
    assert "30.00" in kwargs["text"]
    assert "10% OFF" in kwargs["text"]
    assert kwargs["reply_markup"].inline_keyboard[0][0].callback_data == f"direct_item:{item1_id}"

    async with Database().session() as session:
        i_conv = (
            await session.execute(
                select(AbandonedPurchaseIntent).where(AbandonedPurchaseIntent.user_id == 9602)
            )
        ).scalar_one()
        assert i_conv.status == "converted"

        i_rem = (
            await session.execute(
                select(AbandonedPurchaseIntent).where(
                    AbandonedPurchaseIntent.user_id == 9601,
                    AbandonedPurchaseIntent.item_id == item1_id,
                )
            )
        ).scalar_one()
        assert i_rem.status == "reminded"
        assert i_rem.promo_code is not None
        promo = (await session.execute(select(PromoCodes).where(PromoCodes.code == i_rem.promo_code))).scalar_one()
        assert promo.target_user_id == 9601
        assert promo.item_id == item1_id
        assert promo.max_uses == 1

        i_cool = (
            await session.execute(
                select(AbandonedPurchaseIntent).where(
                    AbandonedPurchaseIntent.user_id == 9601,
                    AbandonedPurchaseIntent.item_id == item2_id,
                )
            )
        ).scalar_one()
        assert i_cool.status == "skipped"


@pytest.mark.asyncio
async def test_web_followup_center_sidebar_and_settings_persistence(admin_app, monkeypatch, user_factory, role_factory):
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=9700,
        role_name="SettingsAdmin",
        perms=Permission.SETTINGS_MANAGE,
    )

    idx = client.get("/admin/")
    assert idx.status_code == 200
    assert '/admin/followup-center"' in idx.text or "/admin/followup-center'" in idx.text
    assert "/admin/followup-center/save-followup" not in idx.text

    page = client.get("/admin/followup-center")
    assert page.status_code == 200
    csrf = _extract_csrf(page.text)

    res1 = client.post(
        "/admin/followup-center/save-followup",
        data={
            "csrf_token": csrf,
            "followup_enabled": "1",
            "followup_delay_hours": "12",
            "followup_attach_coupon": "1",
            "followup_coupon_type": "fixed",
            "followup_coupon_value": "5.00",
            "followup_coupon_expiry_hours": "96",
        },
        follow_redirects=True,
    )
    assert res1.status_code == 200
    assert "Post-Purchase Follow-up settings saved" in res1.text

    res2 = client.post(
        "/admin/followup-center/save-abandoned",
        data={
            "csrf_token": csrf,
            "abandoned_enabled": "1",
            "abandoned_delay_minutes": "45",
            "abandoned_cooldown_hours": "48",
            "abandoned_attach_coupon": "1",
            "abandoned_coupon_type": "percent",
            "abandoned_coupon_value": "7.50",
            "abandoned_coupon_expiry_hours": "18",
        },
        follow_redirects=True,
    )
    assert res2.status_code == 200
    assert "Abandoned Checkout Recovery settings saved" in res2.text

    async with Database().session() as session:
        sett = await session.get(AutomationSettings, 1)
        assert sett.followup_enabled is True
        assert sett.followup_delay_hours == 12
        assert sett.followup_attach_coupon is True
        assert sett.followup_coupon_type == "fixed"
        assert Decimal(str(sett.followup_coupon_value)) == Decimal("5.00")
        assert sett.abandoned_enabled is True
        assert sett.abandoned_delay_minutes == 45
        assert sett.abandoned_cooldown_hours == 48
        assert Decimal(str(sett.abandoned_coupon_value)) == Decimal("7.50")


def test_alembic_phase6d23_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_6d23.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE users (telegram_id BIGINT PRIMARY KEY)")
    conn.execute("CREATE TABLE goods (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version (version_num) VALUES ('a7b8c9d0e1f2')")
    conn.commit()
    conn.close()

    cfg = Config("alembic.ini")
    monkeypatch.setattr(EnvKeys, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")

    command.upgrade(cfg, "b8c9d0e1f2a3")
    conn = sqlite3.connect(db_path)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    row = conn.execute("SELECT id, followup_delay_hours, abandoned_delay_minutes FROM automation_settings").fetchone()
    ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert {"automation_settings", "order_followup_logs", "abandoned_purchase_intents"}.issubset(tables)
    assert row == (1, 24, 60)
    assert ver == "b8c9d0e1f2a3"

    command.downgrade(cfg, "a7b8c9d0e1f2")
    conn = sqlite3.connect(db_path)
    tables_after = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    ver_after = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert "automation_settings" not in tables_after
    assert "order_followup_logs" not in tables_after
    assert "abandoned_purchase_intents" not in tables_after
    assert ver_after == "a7b8c9d0e1f2"
