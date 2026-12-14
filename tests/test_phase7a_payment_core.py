"""Phase 7A Payment Core Tests: Provider Settings, Direct Order Pay, Wallet Top-Up, Replay/Fallback Safety, Web Admin, and Migration."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import select
from starlette.testclient import TestClient

from bot.database.main import Database
from bot.database.models.main import (
    Categories,
    Goods,
    ItemValues,
    PaymentIntent,
    PaymentProviderSettings,
    Permission,
    User,
)
from bot.keyboards.inline import checkout_confirmation_keyboard
from bot.misc.env import EnvKeys
from bot.misc.services.payment_core import (
    BasePaymentVerifier,
    PROVIDER_VERIFIERS,
    VerificationResult,
    create_payment_intent,
    ensure_default_providers,
    get_enabled_providers,
    register_payment_verifier,
    submit_and_verify_payment_intent,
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


class _FakeConfirmedVerifier(BasePaymentVerifier):
    def __init__(self, key: str, amount: Decimal):
        self.provider_key = key
        self._amount = amount

    async def verify(self, *, intent, provider_settings, tx_reference: str) -> VerificationResult:
        return VerificationResult(status="confirmed", received_amount=self._amount, confirmations=5)


@pytest.mark.asyncio
async def test_web_payment_center_sidebar_validation_and_save(admin_app, monkeypatch, user_factory, role_factory):
    client = await _login_with_perms(
        admin_app, monkeypatch, user_factory, role_factory,
        tid=9800,
        role_name="PaySettingsAdmin",
        perms=Permission.SETTINGS_MANAGE,
    )

    idx = client.get("/admin/")
    assert idx.status_code == 200
    assert '/admin/payment-center"' in idx.text or "/admin/payment-center'" in idx.text
    assert "/admin/payment-center/save-provider" not in idx.text

    page = client.get("/admin/payment-center")
    assert page.status_code == 200
    csrf = _extract_csrf(page.text)

    # Invalid BEP20 address rejected
    bad_res = client.post(
        "/admin/payment-center/save-provider",
        data={
            "csrf_token": csrf,
            "provider_key": "usdt_bep20",
            "is_enabled": "1",
            "destination": "NOT_A_BSC_ADDRESS",
            "min_amount": "0.50",
            "max_amount": "5000.00",
            "expiry_minutes": "30",
            "required_confirmations": "3",
        },
        follow_redirects=True,
    )
    assert bad_res.status_code == 200
    assert "must start with" in bad_res.text

    # Valid BEP20 Trust Wallet address saved & enabled
    valid_bsc = "0x9B122fa7d4b0CA8Ac07E79aB35D5Ff287666A555"
    ok_res = client.post(
        "/admin/payment-center/save-provider",
        data={
            "csrf_token": csrf,
            "provider_key": "usdt_bep20",
            "is_enabled": "1",
            "destination": valid_bsc,
            "min_amount": "0.50",
            "max_amount": "5000.00",
            "expiry_minutes": "30",
            "required_confirmations": "3",
        },
        follow_redirects=True,
    )
    assert ok_res.status_code == 200
    assert "Saved settings for" in ok_res.text

    enabled = await get_enabled_providers(amount=Decimal("10.00"))
    assert len(enabled) == 1
    assert enabled[0]["provider_key"] == "usdt_bep20"
    assert enabled[0]["destination"] == valid_bsc

    kb = checkout_confirmation_keyboard(item_id=1, can_purchase=False, direct_pay_providers=enabled)
    cbs = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "direct_pay:usdt_bep20:1" in cbs


@pytest.mark.asyncio
async def test_direct_order_settlement_fallback_and_replay_protection(user_factory):
    await user_factory(telegram_id=9851, role_id=1, balance=0)
    await user_factory(telegram_id=9852, role_id=1, balance=0)

    async with Database().session() as session:
        await ensure_default_providers(session)
        prov = (
            await session.execute(
                select(PaymentProviderSettings).where(PaymentProviderSettings.provider_key == "usdt_bep20")
            )
        ).scalar_one()
        prov.is_enabled = True
        prov.destination = "0x9B122fa7d4b0CA8Ac07E79aB35D5Ff287666A555"

        cat = Categories(name="PayCat")
        session.add(cat)
        await session.flush()
        item = Goods(name="Netflix 1M", price=Decimal("5.00"), description="d", category_id=cat.id, is_enabled=True)
        session.add(item)
        await session.flush()
        # Only 1 stock item -> first buyer gets instant delivery, second buyer gets wallet fallback!
        session.add(ItemValues(item_id=item.id, value="NF-KEY-001", is_infinity=False))
        await session.commit()
        item_id = item.id

    old_verifier = PROVIDER_VERIFIERS.get("usdt_bep20")
    register_payment_verifier(_FakeConfirmedVerifier("usdt_bep20", Decimal("5.00")))
    try:
        # 1. User 9851 pays direct order -> instant fulfillment!
        ok1, _, intent1 = await create_payment_intent(
            user_id=9851,
            provider_key="usdt_bep20",
            purpose="direct_order",
            expected_amount=Decimal("5.00"),
            item_id=item_id,
            item_name_snapshot="Netflix 1M",
            quantity=1,
        )
        assert ok1

        outcome1, _, details1 = await submit_and_verify_payment_intent(
            intent_id=intent1["id"],
            user_id=9851,
            tx_reference="0xTXHASH_FIRST_0001",
        )
        assert outcome1 == "fulfilled"
        assert details1["buy_details"]["delivered_values"] == ["NF-KEY-001"]

        # 2. Replay attack: User 9852 tries to reuse the SAME TxID -> rejected as duplicate!
        ok2, _, intent2 = await create_payment_intent(
            user_id=9852,
            provider_key="usdt_bep20",
            purpose="direct_order",
            expected_amount=Decimal("5.00"),
            item_id=item_id,
            item_name_snapshot="Netflix 1M",
            quantity=1,
        )
        assert ok2

        dup_outcome, _, _ = await submit_and_verify_payment_intent(
            intent_id=intent2["id"],
            user_id=9852,
            tx_reference="0xTXHASH_FIRST_0001",
        )
        assert dup_outcome == "duplicate"

        # 3. Safe fallback: User 9852 submits a valid new TxID, but stock is now 0 -> funds safely credited to wallet!
        fb_outcome, _, _ = await submit_and_verify_payment_intent(
            intent_id=intent2["id"],
            user_id=9852,
            tx_reference="0xTXHASH_SECOND_0002",
        )
        assert fb_outcome == "credited_wallet"

        async with Database().session() as session:
            u2 = await session.get(User, 9852)
            assert Decimal(str(u2.balance)) == Decimal("5.00")
    finally:
        if old_verifier is None:
            PROVIDER_VERIFIERS.pop("usdt_bep20", None)
        else:
            PROVIDER_VERIFIERS["usdt_bep20"] = old_verifier


def test_alembic_phase7a_migration_upgrade_and_downgrade(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_7a.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE users (telegram_id BIGINT PRIMARY KEY)")
    conn.execute("CREATE TABLE goods (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
    conn.execute("INSERT INTO alembic_version (version_num) VALUES ('b8c9d0e1f2a3')")
    conn.commit()
    conn.close()

    cfg = Config("alembic.ini")
    monkeypatch.setattr(EnvKeys, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path.as_posix()}")

    command.upgrade(cfg, "c9d0e1f2a3b4")
    conn = sqlite3.connect(db_path)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    provs = {row[0] for row in conn.execute("SELECT provider_key FROM payment_provider_settings").fetchall()}
    ver = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert {"payment_provider_settings", "payment_intents"}.issubset(tables)
    assert provs == {"usdt_bep20", "usdt_trc20", "binance_pay", "bybit_uid"}
    assert ver == "c9d0e1f2a3b4"

    command.downgrade(cfg, "b8c9d0e1f2a3")
    conn = sqlite3.connect(db_path)
    tables_after = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    ver_after = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    conn.close()
    assert "payment_provider_settings" not in tables_after
    assert "payment_intents" not in tables_after
    assert ver_after == "b8c9d0e1f2a3"
