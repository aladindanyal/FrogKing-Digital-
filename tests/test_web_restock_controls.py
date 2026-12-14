"""Tests for Phase 6C.1 Web Admin Restock Controls, Bulk Stock Import, and All-Users Restock Announcements."""

from decimal import Decimal
import io
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from bot.database.main import Database
from bot.database.models.main import (
    BroadcastCampaign,
    BroadcastRecipient,
    Categories,
    Goods,
    ItemValues,
    Permission,
    ProductRestockSubscription,
    StoreSettings,
)
from bot.misc.env import EnvKeys
from bot.misc.services.broadcast_dispatcher import BroadcastDispatcher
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


async def _seed_store_and_product(
    *,
    name: str = "VIP Key",
    name_ar: str = "مفتاح VIP",
    price: str = "15.50",
    global_mode: str = "manual",
    product_mode: str | None = None,
    is_enabled: bool = True,
    stock_values: list[str] | None = None,
) -> tuple[int, int]:
    async with Database().session() as session:
        sett = await session.get(StoreSettings, 1)
        if sett is None:
            sett = StoreSettings(id=1, restock_notification_mode=global_mode)
            session.add(sett)
        else:
            sett.restock_notification_mode = global_mode

        cat = Categories(name=f"Cat_{name}")
        session.add(cat)
        await session.flush()

        item = Goods(
            name=name,
            name_en=name,
            name_ar=name_ar,
            price=Decimal(price),
            description="Test product",
            category_id=cat.id,
            is_enabled=is_enabled,
            restock_notification_mode=product_mode,
        )
        session.add(item)
        await session.flush()

        for val in stock_values or []:
            session.add(ItemValues(item_id=item.id, value=val, is_infinity=False))

        await session.commit()
        return cat.id, item.id


def test_restock_controls_unauthenticated_rejected(admin_app):
    client = TestClient(admin_app)
    res = client.get("/admin/restock-controls", follow_redirects=False)
    assert res.status_code in (302, 303, 401, 403)


@pytest.mark.asyncio
async def test_restock_controls_rbac_and_csrf(admin_app, monkeypatch, user_factory, role_factory):
    # User with USE only -> 403 on GET
    client_use = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7001, role_name="OnlyUse", perms=Permission.USE,
    )
    res = client_use.get("/admin/restock-controls", follow_redirects=False)
    assert res.status_code == 403

    # User with SETTINGS_MANAGE only -> can GET, can update global mode, 403 on bulk stock / announce
    client_settings = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7002, role_name="OnlySettings", perms=Permission.SETTINGS_MANAGE,
    )
    res_get = client_settings.get("/admin/restock-controls", follow_redirects=False)
    assert res_get.status_code == 200
    csrf = _extract_csrf(res_get.text)

    res_bulk_forbidden = client_settings.post(
        "/admin/restock-controls/bulk-stock",
        data={"csrf_token": csrf, "product_id": "1", "stock_values": "k1"},
        follow_redirects=False,
    )
    assert res_bulk_forbidden.status_code == 403

    res_announce_forbidden = client_settings.post(
        "/admin/restock-controls/announce-all",
        data={"csrf_token": csrf, "product_id": "1"},
        follow_redirects=False,
    )
    assert res_announce_forbidden.status_code == 403

    # Missing / wrong CSRF -> 403
    res_bad_csrf = client_settings.post(
        "/admin/restock-controls/global-mode",
        data={"csrf_token": "wrong", "global_mode": "automatic"},
        follow_redirects=False,
    )
    assert res_bad_csrf.status_code == 403


@pytest.mark.asyncio
async def test_global_and_product_mode_updates_through_service(admin_app, monkeypatch, user_factory, role_factory):
    _, item_id = await _seed_store_and_product(name="Game Pass", global_mode="manual")
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7010,
        role_name="FullAdmin",
        perms=Permission.SETTINGS_MANAGE | Permission.CATALOG_MANAGE | Permission.BROADCAST,
    )

    page = client.get("/admin/restock-controls")
    assert page.status_code == 200
    csrf = _extract_csrf(page.text)

    res = client.post(
        "/admin/restock-controls/global-mode",
        data={"csrf_token": csrf, "global_mode": "automatic"},
        follow_redirects=False,
    )
    assert res.status_code == 303

    async with Database().session() as session:
        sett = await session.get(StoreSettings, 1)
        assert sett.restock_notification_mode == "automatic"

    page2 = client.get("/admin/restock-controls")
    csrf2 = _extract_csrf(page2.text)
    res2 = client.post(
        "/admin/restock-controls/product-mode",
        data={"csrf_token": csrf2, "product_id": str(item_id), "product_mode": "off"},
        follow_redirects=False,
    )
    assert res2.status_code == 303

    async with Database().session() as session:
        item = await session.get(Goods, item_id)
        assert item.restock_notification_mode == "off"

    # Reset back to inherit (SQL NULL)
    page3 = client.get("/admin/restock-controls")
    csrf3 = _extract_csrf(page3.text)
    client.post(
        "/admin/restock-controls/product-mode",
        data={"csrf_token": csrf3, "product_id": str(item_id), "product_mode": "inherit"},
        follow_redirects=False,
    )
    async with Database().session() as session:
        item = await session.get(Goods, item_id)
        assert item.restock_notification_mode is None


@pytest.mark.asyncio
async def test_web_bulk_stock_import_textarea_and_file(admin_app, monkeypatch, user_factory, role_factory):
    _, item_id = await _seed_store_and_product(
        name="Steam Key",
        global_mode="manual",
        stock_values=["LIVE-1"],
    )
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7020,
        role_name="CatalogAdmin",
        perms=Permission.CATALOG_MANAGE,
    )

    page = client.get("/admin/restock-controls")
    csrf = _extract_csrf(page.text)

    res = client.post(
        "/admin/restock-controls/bulk-stock",
        data={
            "csrf_token": csrf,
            "product_id": str(item_id),
            "stock_mode": "finite",
            "stock_values": "LIVE-1\nNEW-1\nNEW-1\n  \n",
        },
        files={
            "stock_file": ("keys.txt", io.BytesIO(b"NEW-2\nNEW-3\n"), "text/plain"),
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert "Inserted:</strong> 3" in res.text
    assert "Batch Dups:</strong> 1" in res.text
    assert "Live Dups:</strong> 1" in res.text

    async with Database().session() as session:
        vals = (
            await session.execute(select(ItemValues.value).where(ItemValues.item_id == item_id))
        ).scalars().all()
        assert set(vals) == {"LIVE-1", "NEW-1", "NEW-2", "NEW-3"}


@pytest.mark.asyncio
async def test_web_manual_authorize_subscribers(admin_app, monkeypatch, user_factory, role_factory):
    _, item_id = await _seed_store_and_product(
        name="Netflix Account",
        global_mode="manual",
        stock_values=["ACC-1"],
    )
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7030,
        role_name="CatalogAdmin2",
        perms=Permission.CATALOG_MANAGE,
    )
    await user_factory(telegram_id=7031, role_id=1)
    async with Database().session() as session:
        session.add(
            ProductRestockSubscription(
                item_id=item_id,
                user_id=7031,
                status="active",
                notification_pending=False,
            )
        )
        await session.commit()

    page = client.get("/admin/restock-controls")
    csrf = _extract_csrf(page.text)

    with patch("bot.misc.services.restock_dispatcher.wake_restock_dispatcher") as mock_wake:
        res = client.post(
            "/admin/restock-controls/authorize-subscribers",
            data={"csrf_token": csrf, "product_id": str(item_id)},
            follow_redirects=True,
        )
        assert res.status_code == 200
        assert "Authorized restock notifications for 1 waiting subscriber(s)" in res.text
        mock_wake.assert_called_once()

    async with Database().session() as session:
        sub = (
            await session.execute(
                select(ProductRestockSubscription).where(ProductRestockSubscription.item_id == item_id)
            )
        ).scalar_one()
        assert sub.notification_pending is True


@pytest.mark.asyncio
async def test_manual_all_users_restock_announcement_preview_confirm_and_dispatch(
    admin_app, monkeypatch, user_factory, role_factory
):
    monkeypatch.setattr(EnvKeys, "PAY_CURRENCY", "USD")
    _, item_id = await _seed_store_and_product(
        name="ChatGPT Plus",
        name_ar="تشات جي بي تي بلس",
        price="19.99",
        stock_values=["KEY-AAA"],
    )
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7040,
        role_name="BroadcastCatalogAdmin",
        perms=Permission.BROADCAST | Permission.CATALOG_MANAGE,
    )

    # Seed bot users (English + Arabic + blocked user)
    await user_factory(telegram_id=8001, role_id=1)
    await user_factory(telegram_id=8002, role_id=1)
    async with Database().session() as session:
        from bot.database.models.main import User
        u1 = await session.get(User, 8001)
        u2 = await session.get(User, 8002)
        u1.language_code = "en"
        u2.language_code = "ar"
        session.add(User(telegram_id=8003, role_id=1, is_blocked=True))
        await session.commit()

    page = client.get("/admin/restock-controls")
    csrf = _extract_csrf(page.text)

    # 1. Create draft — must NOT wake dispatcher or create recipients yet
    with patch("bot.misc.services.broadcast_dispatcher.BroadcastDispatcher.wake_up") as mock_wake:
        res = client.post(
            "/admin/restock-controls/announce-all",
            data={
                "csrf_token": csrf,
                "product_id": str(item_id),
                "target_locale": "",
                "custom_note": "Fresh batch!",
            },
            follow_redirects=False,
        )
        assert res.status_code == 303
        assert "/admin/broadcasts/preview?id=" in res.headers["location"]
        mock_wake.assert_not_called()

    campaign_id = int(res.headers["location"].split("id=")[1])
    async with Database().session() as session:
        camp = await session.get(BroadcastCampaign, campaign_id)
        assert camp.status == "draft"
        assert camp.restock_item_id == item_id
        recips = (
            await session.execute(
                select(BroadcastRecipient).where(BroadcastRecipient.campaign_id == campaign_id)
            )
        ).scalars().all()
        assert len(recips) == 0

    # 2. Preview page renders product name, price, and View Product button
    preview = client.get(res.headers["location"])
    assert preview.status_code == 200
    assert "ChatGPT Plus" in preview.text
    assert "19.99 USD" in preview.text
    assert "View Product" in preview.text or "عرض المنتج" in preview.text
    confirm_csrf = _extract_csrf(preview.text)

    # 3. Manual Confirm snapshots all non-blocked bot users and wakes dispatcher
    with patch("bot.misc.services.broadcast_dispatcher.BroadcastDispatcher.wake_up") as mock_wake:
        confirm_res = client.post(
            f"/admin/broadcasts/confirm?id={campaign_id}",
            data={"csrf_token": confirm_csrf},
            follow_redirects=False,
        )
        assert confirm_res.status_code == 303
        mock_wake.assert_called_once()

    async with Database().session() as session:
        recips = (
            await session.execute(
                select(BroadcastRecipient).where(BroadcastRecipient.campaign_id == campaign_id)
            )
        ).scalars().all()
        # 7040 (admin user) + 8001 + 8002 are non-blocked; 8003 is blocked
        assert {r.user_id for r in recips} == {7040, 8001, 8002}

    # 4. BroadcastDispatcher delivers localized text + price + direct_item:<id> button
    dispatcher = BroadcastDispatcher()
    dispatcher.bot = AsyncMock()
    dispatcher.bot.send_message = AsyncMock()

    assert await dispatcher._process_active_campaign() is True  # confirmed -> running
    assert await dispatcher._process_active_campaign() is True  # processes batch

    sent_calls = {
        call.kwargs["chat_id"]: call.kwargs
        for call in dispatcher.bot.send_message.await_args_list
    }
    assert set(sent_calls.keys()) == {7040, 8001, 8002}

    en_msg = sent_calls[8001]
    assert "ChatGPT Plus" in en_msg["text"]
    assert "19.99 USD" in en_msg["text"]
    assert "Fresh batch!" in en_msg["text"]
    assert en_msg["reply_markup"].inline_keyboard[0][0].callback_data == f"direct_item:{item_id}"

    ar_msg = sent_calls[8002]
    assert "تشات جي بي تي بلس" in ar_msg["text"]
    assert "19.99 USD" in ar_msg["text"]
    assert ar_msg["reply_markup"].inline_keyboard[0][0].text == "🛒 عرض المنتج"
    assert ar_msg["reply_markup"].inline_keyboard[0][0].callback_data == f"direct_item:{item_id}"


@pytest.mark.asyncio
async def test_announce_out_of_stock_product_rejected(admin_app, monkeypatch, user_factory, role_factory):
    _, item_id = await _seed_store_and_product(name="Empty Item", stock_values=[])
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7050,
        role_name="BroadcastAdmin5",
        perms=Permission.BROADCAST,
    )
    page = client.get("/admin/restock-controls")
    csrf = _extract_csrf(page.text)

    res = client.post(
        "/admin/restock-controls/announce-all",
        data={"csrf_token": csrf, "product_id": str(item_id)},
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert "Cannot announce an out-of-stock product" in res.text


@pytest.mark.asyncio
async def test_sidebar_link_targets_get_restock_controls(admin_app, monkeypatch, user_factory, role_factory):
    """Regression: sidebar menu link for Restock & Bulk Stock must point to GET /admin/restock-controls, not a POST action."""
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=7060,
        role_name="SidebarAdmin",
        perms=Permission.CATALOG_MANAGE | Permission.SETTINGS_MANAGE | Permission.BROADCAST,
    )
    index_res = client.get("/admin/")
    assert index_res.status_code == 200
    assert "/admin/restock-controls\"" in index_res.text or "/admin/restock-controls'" in index_res.text
    assert "/admin/restock-controls/announce-all" not in index_res.text


def test_alembic_restock_announcement_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    """Verify f1a2b3c4d5e6 upgrades cleanly from e955edac91f3 and downgrades back."""
    import sqlite3
    from alembic import command
    from alembic.config import Config

    db_path = tmp_path / "mig_test.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE goods (id INTEGER PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE broadcast_campaigns ("
        "id INTEGER PRIMARY KEY, admin_id INTEGER, target_locale VARCHAR(16), "
        "message_text TEXT, photo_file_id TEXT, parse_mode VARCHAR(16), "
        "status VARCHAR(20) NOT NULL DEFAULT 'draft', "
        "created_at DATETIME, updated_at DATETIME, run_started_at DATETIME, run_ended_at DATETIME)"
    )
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version (version_num) VALUES ('e955edac91f3')")
    conn.commit()
    conn.close()

    cfg = Config("alembic.ini")
    monkeypatch.setattr(EnvKeys, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")

    command.upgrade(cfg, "f1a2b3c4d5e6")
    conn = sqlite3.connect(db_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(broadcast_campaigns)").fetchall()}
    ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert "restock_item_id" in cols
    assert ver == "f1a2b3c4d5e6"

    command.downgrade(cfg, "e955edac91f3")
    conn = sqlite3.connect(db_path)
    cols_after = {row[1] for row in conn.execute("PRAGMA table_info(broadcast_campaigns)").fetchall()}
    ver_after = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert "restock_item_id" not in cols_after
    assert ver_after == "e955edac91f3"

