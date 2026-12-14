"""Tests for Phase 8 (8A/8B/8C): SMM Provider Core, Order Submission, Sync, Idempotent Auto-Refunds, and SMM Center Web UI."""

from __future__ import annotations

from decimal import Decimal
import os
from unittest.mock import AsyncMock, patch

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.applications import Starlette
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from bot.database.main import Database
from bot.database.models.main import (
    Categories,
    Goods,
    Permission,
    Role,
    SmmOrder,
    SmmProductMapping,
    SmmProvider,
    User,
)
from bot.misc.services.smm_service import (
    calculate_smm_cost,
    normalize_provider_status,
    place_smm_order,
    sync_smm_order_status,
)
from bot.misc.services.smm_worker import SmmOrderStatusWorker


def test_alembic_phase8_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    import sqlite3
    from bot.misc.env import EnvKeys

    db_path = tmp_path / "phase8_alembic.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE users (telegram_id BIGINT PRIMARY KEY)")
    conn.execute("CREATE TABLE goods (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version (version_num) VALUES ('c9d0e1f2a3b4')")
    conn.commit()
    conn.close()

    cfg = Config("alembic.ini")
    monkeypatch.setattr(EnvKeys, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")

    command.upgrade(cfg, "d0e1f2a3b4c5")
    conn = sqlite3.connect(db_path)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert {"smm_providers", "smm_product_mappings", "smm_orders"}.issubset(tables)
    assert ver == "d0e1f2a3b4c5"

    command.downgrade(cfg, "c9d0e1f2a3b4")
    conn = sqlite3.connect(db_path)
    tables_after = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    ver_after = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert "smm_orders" not in tables_after
    assert "smm_product_mappings" not in tables_after
    assert "smm_providers" not in tables_after
    assert ver_after == "c9d0e1f2a3b4"


def test_smm_cost_and_status_normalization():
    assert calculate_smm_cost(Decimal("2.50"), 1000) == Decimal("2.50")
    assert calculate_smm_cost(Decimal("2.50"), 500) == Decimal("1.25")
    assert calculate_smm_cost(Decimal("0.50"), 10) == Decimal("0.01")  # minimum floor

    assert normalize_provider_status("Completed") == "completed"
    assert normalize_provider_status("Partial") == "partial"
    assert normalize_provider_status("Canceled") == "canceled"
    assert normalize_provider_status("Cancelled") == "canceled"
    assert normalize_provider_status("In progress") == "in_progress"
    assert normalize_provider_status("Pending") == "processing"


@pytest.fixture
async def smm_db(tmp_path):
    db_path = tmp_path / "phase8_smm.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Database.BASE.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    db = Database()
    old_engine, old_factory = db._Database__engine, db._Database__SessionLocal
    db._Database__engine = engine
    db._Database__SessionLocal = session_factory

    async with session_factory() as session:
        role = Role(id=1, name="ADMIN", permissions=Permission.SETTINGS_MANAGE)
        session.add(role)
        await session.flush()
        user = User(telegram_id=88001, role_id=1, balance=Decimal("50.00"))
        cat = Categories(name="SMM")
        session.add_all([user, cat])
        await session.flush()
        item = Goods(name="IG Followers HQ", price=Decimal("4.00"), description="HQ", category_id=cat.id)
        prov = SmmProvider(name="TestPanel", api_url="https://panel.test/api/v2", api_key="secret_key", is_enabled=True)
        session.add_all([item, prov])
        await session.flush()
        mapping = SmmProductMapping(
            item_id=item.id,
            provider_id=prov.id,
            service_id="101",
            min_quantity=100,
            max_quantity=10000,
            is_enabled=True,
        )
        session.add(mapping)
        await session.commit()
        ids = {"item_id": item.id, "provider_id": prov.id}

    yield ids

    db._Database__engine = old_engine
    db._Database__SessionLocal = old_factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_smm_order_submit_and_provider_failure_auto_refund(smm_db):
    # 1. Provider failure -> automatic full refund back to $50.00
    with patch(
        "bot.misc.services.smm_service.SmmApiClient.add_order",
        new=AsyncMock(return_value=(False, "", "Not enough funds on provider")),
    ):
        ok, msg, details = await place_smm_order(
            user_id=88001,
            item_id=smm_db["item_id"],
            target_link="https://instagram.com/testuser",
            quantity=1000,
        )
        assert ok is False
        assert "refunded" in msg.lower()
        assert details is not None
        assert "not enough funds" in details["provider_error"].lower()

    async with Database().session() as session:
        u = await session.get(User, 88001)
        assert Decimal(str(u.balance)) == Decimal("50.00")

    # Notify waiting customers once provider balance is topped up
    from bot.misc.services.smm_service import notify_failed_smm_customers
    mock_bot = AsyncMock()
    sent, failed = await notify_failed_smm_customers(smm_db["provider_id"], bot=mock_bot)
    assert sent == 1
    assert failed == 0
    mock_bot.send_message.assert_awaited_once()

    # Second call should send 0 (already notified)
    sent2, _ = await notify_failed_smm_customers(smm_db["provider_id"], bot=mock_bot)
    assert sent2 == 0

    # 2. Provider success -> deducts $4.00, balance becomes $46.00
    with patch(
        "bot.misc.services.smm_service.SmmApiClient.add_order",
        new=AsyncMock(return_value=(True, "PANEL-555", "")),
    ):
        ok, msg, details = await place_smm_order(
            user_id=88001,
            item_id=smm_db["item_id"],
            target_link="https://instagram.com/testuser",
            quantity=1000,
        )
        assert ok is True
        assert details["provider_order_id"] == "PANEL-555"
        assert details["total_cost"] == Decimal("4.00")

    async with Database().session() as session:
        u = await session.get(User, 88001)
        assert Decimal(str(u.balance)) == Decimal("46.00")


@pytest.mark.asyncio
async def test_smm_sync_partial_and_canceled_idempotent_refunds(smm_db):
    # Create two submitted orders ($4.00 each -> balance drops from $50 to $42)
    with patch(
        "bot.misc.services.smm_service.SmmApiClient.add_order",
        new=AsyncMock(side_effect=[(True, "P-PARTIAL", ""), (True, "P-CANCEL", "")]),
    ):
        ok1, _, d1 = await place_smm_order(
            user_id=88001, item_id=smm_db["item_id"], target_link="https://ig.com/a", quantity=1000
        )
        ok2, _, d2 = await place_smm_order(
            user_id=88001, item_id=smm_db["item_id"], target_link="https://ig.com/b", quantity=1000
        )
        assert ok1 and ok2

    # Partial with 250 remains out of 1000 -> refund $1.00 ($42 -> $43)
    with patch(
        "bot.misc.services.smm_service.SmmApiClient.get_order_status",
        new=AsyncMock(return_value=(True, {"status": "Partial", "remains": "250"}, "")),
    ):
        ok, _, info = await sync_smm_order_status(d1["id"])
        assert ok is True
        assert info["status"] == "partial"
        assert info["refunded"] == Decimal("1.00")

        # Syncing a second time MUST NOT double-refund!
        ok_dup, _, info_dup = await sync_smm_order_status(d1["id"])
        assert ok_dup is True
        assert info_dup["refunded"] == Decimal("0.00")

    # Canceled -> full $4.00 refund ($43 -> $47)
    mock_bot = AsyncMock()
    worker = SmmOrderStatusWorker()
    worker._bot = mock_bot
    with patch(
        "bot.misc.services.smm_service.SmmApiClient.get_order_status",
        new=AsyncMock(return_value=(True, {"status": "Canceled", "remains": "1000"}, "")),
    ):
        synced = await worker.poll_once()
        assert synced == 1

    async with Database().session() as session:
        u = await session.get(User, 88001)
        assert Decimal(str(u.balance)) == Decimal("47.00")
        o2 = await session.get(SmmOrder, d2["id"])
        assert o2.status == "canceled"
        assert o2.refund_applied is True
        assert Decimal(str(o2.refunded_amount)) == Decimal("4.00")
        assert o2.notified_terminal is True

    mock_bot.send_message.assert_awaited_once()


def test_smm_center_web_admin_view(smm_db):
    from bot.web.admin import ShopAdmin
    from bot.web.smm_admin import SmmActionView, SmmCenterView

    async def _login_ok(request: Request):
        request.session["authenticated"] = True
        request.session["authenticated_user_id"] = 88001
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/_test_login", _login_ok)])
    app.add_middleware(SessionMiddleware, secret_key="test-secret-phase8")
    admin = ShopAdmin(app=app, engine=Database().engine, templates_dir="bot/web/templates")
    admin.add_view(SmmCenterView)
    admin.add_view(SmmActionView)

    with TestClient(app) as client:
        assert client.get("/_test_login").status_code == 200
        resp = client.get("/admin/smm-center")
        assert resp.status_code == 200
        assert "TestPanel" in resp.text
        assert "IG Followers HQ" in resp.text

        # Extract CSRF token and add a second provider
        import re
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.text)
        assert m is not None
        csrf = m.group(1)

        post_resp = client.post(
            "/admin/smm-center/save-provider",
            data={
                "csrf_token": csrf,
                "name": "SecondPanel",
                "api_url": "https://second.panel/api/v2",
                "api_key": "key123",
                "is_enabled": "1",
            },
            follow_redirects=True,
        )
        assert post_resp.status_code == 200
        assert "SecondPanel" in post_resp.text

        # Browse & bulk-import services from TestPanel with +50% markup
        fake_catalog = [
            {"service": "501", "name": "TikTok Views Instant", "category": "TikTok", "rate": "0.20", "min": "100", "max": "50000"},
            {"service": "502", "name": "Instagram Likes Real", "category": "Instagram", "rate": "1.00", "min": "50", "max": "10000"},
        ]
        with patch(
            "bot.misc.services.smm_service.SmmApiClient.get_services",
            new=AsyncMock(return_value=(True, fake_catalog, "")),
        ):
            browse_resp = client.get(f"/admin/smm-center/services?provider_id={smm_db['provider_id']}&refresh=1")
            assert browse_resp.status_code == 200
            assert "TikTok Views Instant" in browse_resp.text
            assert "Instagram Likes Real" in browse_resp.text

            imp_resp = client.post(
                "/admin/smm-center/import-services",
                data={
                    "csrf_token": csrf,
                    "provider_id": str(smm_db["provider_id"]),
                    "category_id": "1",
                    "markup_percent": "50",
                    "service_ids": ["501", "502"],
                },
                follow_redirects=True,
            )
            assert imp_resp.status_code == 200
            assert "Imported 2 SMM service(s)" in imp_resp.text
            assert "Already Imported" in imp_resp.text
