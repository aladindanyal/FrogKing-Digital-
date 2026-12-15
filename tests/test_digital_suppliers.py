"""Tests for Digital Suppliers Hub: Warzone v1 adapter, margin-safe pricing, encryption & admin templates."""

from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from bot.misc.services.digital_supplier_service import (
    WarzoneV1Adapter,
    compute_retail_price,
    decrypt_supplier_api_key,
    encrypt_supplier_api_key,
    normalize_base_url,
)
from types import SimpleNamespace


def test_normalize_base_url_handles_api_v1_suffix():
    assert normalize_base_url("https://api.warzoneshop.in/") == "https://api.warzoneshop.in"
    assert normalize_base_url("https://api.warzoneshop.in/api/v1") == "https://api.warzoneshop.in"
    assert normalize_base_url("https://api.warzoneshop.in/api/v1/") == "https://api.warzoneshop.in"


def test_compute_retail_price_protects_margin():
    # Percent markup rounds UP to nearest cent so we never undercut profit margin
    assert compute_retail_price(Decimal("0.50"), "percent", Decimal("25")) == Decimal("0.63")
    assert compute_retail_price(Decimal("3.00"), "percent", Decimal("20")) == Decimal("3.60")
    # Fixed markup
    assert compute_retail_price(Decimal("1.50"), "fixed", Decimal("0.75")) == Decimal("2.25")
    # Manual preserves admin price
    assert compute_retail_price(Decimal("1.50"), "manual", Decimal("0"), current_price=Decimal("4.99")) == Decimal("4.99")
    # Unavailable/None wholesale price falls back cleanly
    assert compute_retail_price(None, "percent", Decimal("25"), current_price=Decimal("2.50")) == Decimal("2.50")


def test_supplier_api_key_encryption_roundtrip():
    plain = "WAR_test_secret_key_123456"
    enc = encrypt_supplier_api_key(plain)
    assert enc
    sup = SimpleNamespace(api_key_encrypted=enc)
    assert decrypt_supplier_api_key(sup) == plain


@pytest.mark.asyncio
async def test_warzone_adapter_balance_products_and_order():
    adapter = WarzoneV1Adapter("https://api.warzoneshop.in/api/v1", "WAR_DUMMY_KEY")
    assert adapter.base_url == "https://api.warzoneshop.in"

    with patch.object(
        adapter,
        "_request",
        new=AsyncMock(return_value=(200, {"chat_id": 123, "first_name": "Alex", "wallet_balance": 42.75})),
    ):
        bal = await adapter.get_balance()
        assert bal.balance == Decimal("42.7500")
        assert bal.account_name == "Alex"

    sample_products = {
        "services": [
            {
                "service_id": "S_01",
                "name": "Gemini AI Pro 18M",
                "price": 0.50,
                "stock": 120,
                "in_stock": True,
                "orderable": True,
                "pricing": "tiered",
            },
            {
                "service_id": "S_02",
                "name": "Paused Service",
                "price": None,
                "stock": 0,
                "in_stock": False,
                "orderable": False,
                "pricing": "unavailable",
            },
        ]
    }
    with patch.object(adapter, "_request", new=AsyncMock(return_value=(200, sample_products))):
        items = await adapter.list_products()
        assert len(items) == 2
        assert items[0].service_id == "S_01"
        assert items[0].price == Decimal("0.50")
        assert items[0].stock == 120
        assert items[0].orderable is True
        assert items[1].orderable is False
        assert items[1].price is None

    order_ok = {
        "success": True,
        "order_id": "ORD-04621-9a84",
        "service_id": "S_01",
        "quantity": 2,
        "unit_price": 0.50,
        "total_cost": 1.00,
        "new_balance": 41.75,
        "products": ["KEY-AAA-111", "KEY-BBB-222"],
    }
    with patch.object(adapter, "_request", new=AsyncMock(return_value=(200, order_ok))):
        res = await adapter.place_order("S_01", 2)
        assert res.ok is True
        assert res.remote_order_id == "ORD-04621-9a84"
        assert res.items == ["KEY-AAA-111", "KEY-BBB-222"]
        assert res.total_cost == Decimal("1.00")
        assert res.new_balance == Decimal("41.75")

    order_fail = {"error": "Insufficient Wallet Balance! You need $6.05 but have $2.10."}
    with patch.object(adapter, "_request", new=AsyncMock(return_value=(400, order_fail))):
        res_fail = await adapter.place_order("S_01", 10)
        assert res_fail.ok is False
        assert "Insufficient Wallet Balance" in res_fail.error


def test_supplier_admin_templates_exist():
    assert Path("bot/web/templates/admin/suppliers_center.html").exists()
    assert Path("bot/web/templates/admin/supplier_import.html").exists()


@pytest.mark.asyncio
async def test_remove_or_disable_supplier_goods_real_columns():
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from bot.database.models.main import Categories, Goods, CartItems, ProductRestockSubscription, User, Role
    from bot.misc.services.digital_supplier_service import (
        remove_or_disable_supplier_goods,
        ensure_restock_subscription_for_user,
    )

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Role.__table__.create)
        await conn.run_sync(User.__table__.create)
        await conn.run_sync(Categories.__table__.create)
        await conn.run_sync(Goods.__table__.create)
        await conn.run_sync(CartItems.__table__.create)
        await conn.run_sync(ProductRestockSubscription.__table__.create)
        from bot.database.models.main import Order, OrderItem, BoughtGoods, CheckoutIntakeDraft
        await conn.run_sync(Order.__table__.create)
        await conn.run_sync(OrderItem.__table__.create)
        await conn.run_sync(BoughtGoods.__table__.create)
        await conn.run_sync(CheckoutIntakeDraft.__table__.create)

    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        s.add(Role(id=1, name="USER", permissions=1))
        s.add(User(telegram_id=1001, role_id=1, balance=0))
        cat = Categories(name="AI")
        s.add(cat)
        await s.flush()
        g = Goods(name="Temp Supplier Product", price=Decimal("2.50"), description="d", category_id=cat.id)
        s.add(g)
        await s.flush()
        s.add(CartItems(user_id=1001, item_name=g.name))
        await ensure_restock_subscription_for_user(s, 1001, g.id)
        await s.flush()

        res = await remove_or_disable_supplier_goods(s, g.id)
        await s.commit()
        assert res == "deleted"
        assert (await s.get(Goods, g.id)) is None

    await engine.dispose()


@pytest.mark.asyncio
async def test_uncategorized_goods_and_no_description_en_shadowing():
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from bot.database.models.main import Categories, Goods, DigitalSupplier, DigitalSupplierProduct
    from bot.misc.services.digital_supplier_service import (
        SupplierProductDTO,
        import_supplier_products,
    )
    from bot.i18n.dynamic import get_localized_field

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Categories.__table__.create)
        await conn.run_sync(Goods.__table__.create)
        await conn.run_sync(DigitalSupplier.__table__.create)
        await conn.run_sync(DigitalSupplierProduct.__table__.create)

    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        sup = DigitalSupplier(
            name="Warzone",
            base_url="https://api.warzoneshop.in",
            api_key_encrypted="enc",
            adapter_type="warzone_v1",
            default_markup_percent=Decimal("25"),
        )
        s.add(sup)
        await s.commit()

        remote = [
            SupplierProductDTO(
                service_id="S_VEO",
                name="Veo3 45K Credits (W25D)",
                price=Decimal("3.00"),
                stock=14,
                in_stock=True,
                orderable=True,
            )
        ]
        # Import WITHOUT category (category_id=None)
        class _FakeDB:
            def session(self_inner):
                return Session()

        with (
            patch(
                "bot.misc.services.digital_supplier_service.fetch_supplier_catalog_cached",
                new=AsyncMock(return_value=(True, "", remote)),
            ),
            patch(
                "bot.misc.services.digital_supplier_service.Database",
                return_value=_FakeDB(),
            ),
        ):
            imported, skipped, err = await import_supplier_products(
                supplier_id=sup.id,
                service_ids=["S_VEO"],
                category_id=None,
                markup_mode="percent",
                markup_value=Decimal("25"),
            )
        assert err == ""
        assert imported == 1
        assert skipped == 0

        from sqlalchemy import select
        async with Session() as s2:
            g = (await s2.execute(select(Goods).where(Goods.name == "Veo3 45K Credits (W25D)"))).scalar_one()
            assert g.category_id is None
            assert g.description_en is None
            assert g.name_en is None

            # Manual edit to g.description is immediately reflected by get_localized_field(..., "en")!
            g.description = "Custom video tutorial https://youtu.be/H_JmWzpPnEU"
            await s2.commit()
            assert get_localized_field(g, "description", "en") == "Custom video tutorial https://youtu.be/H_JmWzpPnEU"

    await engine.dispose()
