"""Phase 6D-1 Tests: Private Coupons, Public Listed Coupons, Main Menu Coupons UI, Web Coupons Center, and Migration."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from bot.database.main import Database
from bot.database.methods.create import create_promo_code
from bot.database.methods.read import validate_promo_for_item
from bot.database.methods.transactions import buy_item_transaction, redeem_balance_promo
from bot.database.models.main import (
    BroadcastCampaign,
    Categories,
    Goods,
    ItemValues,
    Permission,
    PromoCodes,
    User,
)
from bot.keyboards.inline import main_menu
from bot.misc.env import EnvKeys
from bot.misc.services.coupon_service import (
    get_visible_coupons_for_user,
    render_user_coupons_text,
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
async def test_private_coupon_enforced_in_validation_purchase_and_balance_redeem(user_factory):
    await user_factory(telegram_id=9101, role_id=1, balance=100)
    await user_factory(telegram_id=9102, role_id=1, balance=100)

    async with Database().session() as session:
        cat = Categories(name="CouponCat")
        session.add(cat)
        await session.flush()
        item = Goods(name="CouponProd", price=Decimal("50.00"), description="desc", category_id=cat.id)
        session.add(item)
        await session.flush()
        session.add(ItemValues(item_id=item.id, value="SECRET-KEY-1", is_infinity=False))
        await session.commit()

    # Private 20% discount coupon bound strictly to 9101
    promo_id = await create_promo_code(
        code="PRIV20",
        discount_type="percent",
        discount_value=20,
        max_uses=1,
        target_user_id=9101,
        is_public_listed=True,  # Must be forced to False by invariant
    )
    assert promo_id is not None

    async with Database().session() as session:
        p = await session.get(PromoCodes, promo_id)
        assert p.is_public_listed is False
        assert p.target_user_id == 9101

    # Other user 9102 rejected by validate_promo_for_item
    ok, err, _ = await validate_promo_for_item("PRIV20", "CouponProd", 9102)
    assert not ok
    assert err == "promo.not_for_user"

    # Other user 9102 rejected by buy_item_transaction
    ok_buy, err_buy, _ = await buy_item_transaction(9102, "CouponProd", promo_code="PRIV20")
    assert not ok_buy
    assert err_buy == "promo_not_for_user"

    # Target user 9101 succeeds with 20% discount (50 -> 40)
    ok_v, err_v, _ = await validate_promo_for_item("PRIV20", "CouponProd", 9101)
    assert ok_v and err_v == ""

    ok_buy2, _, buy_data = await buy_item_transaction(9101, "CouponProd", promo_code="PRIV20")
    assert ok_buy2
    assert Decimal(str(buy_data["price"])) == Decimal("40.00")

    # Private balance coupon bound to 9101
    bal_id = await create_promo_code(
        code="BAL10",
        discount_type="balance",
        discount_value=10,
        max_uses=1,
        target_user_id=9101,
    )
    assert bal_id is not None

    ok_bal_other, err_bal_other, _ = await redeem_balance_promo("BAL10", 9102)
    assert not ok_bal_other
    assert err_bal_other == "promo.not_for_user"

    ok_bal_owner, err_bal_owner, amt = await redeem_balance_promo("BAL10", 9101)
    assert ok_bal_owner and err_bal_owner == ""
    assert amt == Decimal("10.00")


@pytest.mark.asyncio
async def test_visible_coupons_filtering_and_main_menu_button(user_factory):
    await user_factory(telegram_id=9201, role_id=1)
    await user_factory(telegram_id=9202, role_id=1)

    await create_promo_code(code="MYPRIV", discount_type="percent", discount_value=15, target_user_id=9201, description="Just for you")
    await create_promo_code(code="OTHERPRIV", discount_type="percent", discount_value=30, target_user_id=9202)
    await create_promo_code(code="PUBOPEN", discount_type="fixed", discount_value=5, is_public_listed=True, description="Store Deal")
    await create_promo_code(code="SECRETGEN", discount_type="fixed", discount_value=7, is_public_listed=False)
    await create_promo_code(
        code="EXPIRED1",
        discount_type="percent",
        discount_value=50,
        is_public_listed=True,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )

    visible = await get_visible_coupons_for_user(9201)
    assert [c["code"] for c in visible["private"]] == ["MYPRIV"]
    assert [c["code"] for c in visible["public"]] == ["PUBOPEN"]

    text_ar = render_user_coupons_text(visible, "ar")
    assert "MYPRIV" in text_ar
    assert "PUBOPEN" in text_ar
    assert "OTHERPRIV" not in text_ar
    assert "SECRETGEN" not in text_ar
    assert "EXPIRED1" not in text_ar

    # Verify main_menu keyboard maps "coupons" -> "coupons_menu"
    btn = SimpleNamespace(
        id=1, action_key="coupons", label_en="🎟️ Coupons", label_ar="🎟️ الكوبونات",
        is_enabled=True, row_order=1, column_order=0, owner_only=False,
    )
    kb = main_menu(role=Permission.USE, buttons_config=[btn], locale="ar")
    assert kb.inline_keyboard[0][0].callback_data == "coupons_menu"
    assert kb.inline_keyboard[0][0].text == "🎟️ الكوبونات"


@pytest.mark.asyncio
async def test_web_coupons_center_sidebar_create_send_and_broadcast(admin_app, monkeypatch, user_factory, role_factory):
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=9300,
        role_name="PromoBroadcastAdmin",
        perms=Permission.PROMO_MANAGE | Permission.BROADCAST,
    )
    await user_factory(telegram_id=9301, role_id=1)
    async with Database().session() as session:
        u = await session.get(User, 9301)
        u.language_code = "ar"
        await session.commit()

    # 1. Sidebar link targets GET /admin/coupons-center (never a POST action)
    idx = client.get("/admin/")
    assert idx.status_code == 200
    assert '/admin/coupons-center"' in idx.text or "/admin/coupons-center'" in idx.text
    assert "/admin/coupons-center/new-coupon" not in idx.text

    # 2. Create private coupon + send immediately in bot
    page = client.get("/admin/coupons-center")
    assert page.status_code == 200
    csrf = _extract_csrf(page.text)

    fake_bot = AsyncMock()
    fake_bot.send_message = AsyncMock()
    with patch("bot.misc.services.broadcast_dispatcher.broadcast_dispatcher.bot", fake_bot):
        res = client.post(
            "/admin/coupons-center/new-coupon",
            data={
                "csrf_token": csrf,
                "audience_mode": "private",
                "code": "VIP9301",
                "target_user_id": "9301",
                "discount_type": "percent",
                "discount_value": "25",
                "expires_hours": "48",
                "description": "VIP Reward",
                "send_now": "1",
            },
            follow_redirects=True,
        )
        assert res.status_code == 200
        assert "VIP9301" in res.text
        fake_bot.send_message.assert_awaited_once()
        sent_kwargs = fake_bot.send_message.await_args.kwargs
        assert sent_kwargs["chat_id"] == 9301
        assert "VIP9301" in sent_kwargs["text"]
        assert "25% OFF" in sent_kwargs["text"]

    # 3. Create public listed coupon and launch broadcast preview (manual confirmation)
    page2 = client.get("/admin/coupons-center")
    csrf2 = _extract_csrf(page2.text)
    res2 = client.post(
        "/admin/coupons-center/new-coupon",
        data={
            "csrf_token": csrf2,
            "audience_mode": "public_listed",
            "code": "ALL10",
            "discount_type": "percent",
            "discount_value": "10",
            "description": "Weekend Sale",
        },
        follow_redirects=True,
    )
    assert res2.status_code == 200
    assert "ALL10" in res2.text

    async with Database().session() as session:
        pub = (await session.execute(select(PromoCodes).where(PromoCodes.code == "ALL10"))).scalar_one()
        assert pub.is_public_listed is True
        assert pub.target_user_id is None
        pub_id = pub.id

    page3 = client.get("/admin/coupons-center")
    csrf3 = _extract_csrf(page3.text)
    bc_res = client.post(
        "/admin/coupons-center/broadcast",
        data={"csrf_token": csrf3, "promo_id": str(pub_id)},
        follow_redirects=False,
    )
    assert bc_res.status_code == 303
    assert "/admin/broadcasts/preview?id=" in bc_res.headers["location"]

    camp_id = int(bc_res.headers["location"].split("id=")[1])
    async with Database().session() as session:
        camp = await session.get(BroadcastCampaign, camp_id)
        assert camp.status == "draft"
        assert "ALL10" in camp.message_text


def test_alembic_phase6d1_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_6d1.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE users (telegram_id BIGINT PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE promo_codes ("
        "id INTEGER PRIMARY KEY, code VARCHAR(50) NOT NULL, discount_type VARCHAR(10) NOT NULL, "
        "discount_value NUMERIC(12,2) NOT NULL, max_uses INTEGER NOT NULL DEFAULT 0, "
        "current_uses INTEGER NOT NULL DEFAULT 0, expires_at DATETIME, category_id INTEGER, "
        "item_id INTEGER, is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME)"
    )
    conn.execute(
        "CREATE TABLE main_menu_button_settings ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, action_key VARCHAR(50) UNIQUE NOT NULL, "
        "label_en VARCHAR(255), label_ar VARCHAR(255), label_ru VARCHAR(255), "
        "label_zh VARCHAR(255), label_vi VARCHAR(255), label_tr VARCHAR(255), label_es VARCHAR(255), "
        "is_enabled BOOLEAN NOT NULL DEFAULT 1, row_order INTEGER NOT NULL DEFAULT 0, "
        "column_order INTEGER NOT NULL DEFAULT 0, owner_only BOOLEAN NOT NULL DEFAULT 0)"
    )
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version (version_num) VALUES ('f1a2b3c4d5e6')")
    conn.commit()
    conn.close()

    cfg = Config("alembic.ini")
    monkeypatch.setattr(EnvKeys, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")

    command.upgrade(cfg, "a7b8c9d0e1f2")
    conn = sqlite3.connect(db_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(promo_codes)").fetchall()}
    btn = conn.execute("SELECT action_key, label_ar FROM main_menu_button_settings WHERE action_key='coupons'").fetchone()
    ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert {"target_user_id", "is_public_listed", "description"}.issubset(cols)
    assert btn == ("coupons", "🎟️ الكوبونات")
    assert ver == "a7b8c9d0e1f2"

    command.downgrade(cfg, "f1a2b3c4d5e6")
    conn = sqlite3.connect(db_path)
    cols_after = {row[1] for row in conn.execute("PRAGMA table_info(promo_codes)").fetchall()}
    btn_after = conn.execute("SELECT action_key FROM main_menu_button_settings WHERE action_key='coupons'").fetchone()
    ver_after = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert "target_user_id" not in cols_after
    assert "is_public_listed" not in cols_after
    assert "description" not in cols_after
    assert btn_after is None
    assert ver_after == "f1a2b3c4d5e6"
