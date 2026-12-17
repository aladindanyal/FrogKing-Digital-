"""Multi-Supplier Digital Dropshipping Engine: Pluggable Adapters (Warzone v1 + Generic REST v1), Auto-Sync & 1-Click Importer."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import html
import logging
import time
from typing import Any, Optional

import aiohttp
from sqlalchemy import select

from bot.database import Database
from bot.database.models.main import (
    DigitalSupplier,
    DigitalSupplierOrder,
    DigitalSupplierProduct,
    Goods,
    ProductRestockSubscription,
)
from bot.misc import EnvKeys, encryption

logger = logging.getLogger(__name__)

# Short in-memory cache for supplier catalog browsing in Web Admin (prevents hammering 3 req/s rate limit)
_CATALOG_CACHE: dict[int, tuple[float, list["SupplierProductDTO"]]] = {}
_CATALOG_TTL_SECONDS = 45.0


@dataclass
class SupplierBalanceDTO:
    balance: Decimal
    currency: str = "USD"
    account_name: str = ""


@dataclass
class SupplierProductDTO:
    service_id: str
    name: str
    price: Optional[Decimal]
    stock: int
    in_stock: bool
    orderable: bool
    pricing: str = "custom"
    price_tiers: list[dict[str, Any]] = field(default_factory=list)
    description: str = ""


def _extract_remote_description(item: dict[str, Any]) -> str:
    """Pull rich product description, tutorial, video URL & website automatically whenever a supplier API exposes them."""
    parts: list[str] = []
    for k in ("description", "desc", "details", "info", "instructions", "notes"):
        v = str(item.get(k) or "").strip()
        if v and v not in parts:
            parts.append(v)
    vid = str(item.get("video_url") or item.get("tutorial_url") or item.get("tutorial") or "").strip()
    if vid and vid not in "\n".join(parts):
        parts.append(f"▶️ Tutorial: {vid}")
    web = str(item.get("website") or item.get("url") or "").strip()
    if web and web not in "\n".join(parts):
        parts.append(f"🌐 Website: {web}")
    return "\n\n".join(parts).strip()


@dataclass
class SupplierOrderResultDTO:
    ok: bool
    remote_order_id: Optional[str] = None
    items: list[str] = field(default_factory=list)
    unit_price: Decimal = Decimal("0.00")
    total_cost: Decimal = Decimal("0.00")
    new_balance: Optional[Decimal] = None
    error: str = ""
    retryable: bool = False


class DigitalSupplierError(RuntimeError):
    pass


def normalize_base_url(url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if clean.lower().endswith("/api/v1"):
        clean = clean[:-7]
    return clean.rstrip("/")


def compute_retail_price(
    wholesale_price: Optional[Decimal],
    markup_mode: str,
    markup_value: Decimal,
    current_price: Optional[Decimal] = None,
) -> Decimal:
    """Calculate margin-safe retail price (always rounded UP to nearest cent so we never sell below target margin)."""
    if wholesale_price is None or wholesale_price <= 0:
        return (current_price or Decimal("1.00")).quantize(Decimal("0.01"))

    mode = (markup_mode or "percent").lower()
    mv = Decimal(str(markup_value or 0))
    if mode == "manual" and current_price is not None and current_price > 0:
        return Decimal(str(current_price)).quantize(Decimal("0.01"))
    if mode == "fixed":
        raw = wholesale_price + max(Decimal("0.00"), mv)
    else:
        raw = wholesale_price * (Decimal("1") + max(Decimal("0.00"), mv) / Decimal("100"))

    rounded = raw.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    return max(Decimal("0.01"), rounded)


def decrypt_supplier_api_key(supplier: DigitalSupplier) -> str:
    raw = str(supplier.api_key_encrypted or "").strip()
    if not raw:
        return ""
    from bot.misc.services.payment_verifiers import decrypt_provider_secret
    return decrypt_provider_secret(raw)


def encrypt_supplier_api_key(plain_key: str) -> str:
    clean = (plain_key or "").strip()
    if not clean:
        return ""
    from bot.misc.services.payment_verifiers import encrypt_provider_secret
    return encrypt_provider_secret(clean)


class BaseSupplierAdapter:
    def __init__(self, base_url: str, api_key: str, auth_header: str = "X-API-Key"):
        from bot.misc.validators import validate_outbound_auth_header

        self.base_url = normalize_base_url(base_url)
        self.api_key = api_key
        self.auth_header = validate_outbound_auth_header(auth_header or "X-API-Key")

    def _headers(self) -> dict[str, str]:
        val = f"Bearer {self.api_key}" if self.auth_header.lower() == "authorization" and not self.api_key.lower().startswith("bearer ") else self.api_key
        return {
            self.auth_header: val,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def get_balance(self) -> SupplierBalanceDTO:
        raise NotImplementedError

    async def list_products(self) -> list[SupplierProductDTO]:
        raise NotImplementedError

    async def place_order(self, service_id: str, quantity: int) -> SupplierOrderResultDTO:
        raise NotImplementedError


class WarzoneV1Adapter(BaseSupplierAdapter):
    """Official adapter for Warzone Shop API v1 (and any compatible /api/v1 shop)."""

    async def _request(
        self,
        method: str,
        path: str,
        json_body: dict | None = None,
        allow_retry_transient: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        from bot.misc.validators import validate_safe_outbound_url

        try:
            validate_safe_outbound_url(url, require_dns_resolution=True)
        except ValueError as exc:
            raise DigitalSupplierError(f"Blocked unsafe supplier URL: {exc}") from exc

        attempts = 2 if allow_retry_transient else 1
        last_err = ""
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(attempts):
                try:
                    async with session.request(
                        method,
                        url,
                        headers=self._headers(),
                        json=json_body,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status in (429, 503) and attempt + 1 < attempts:
                            retry_after = float(resp.headers.get("Retry-After", "1") or "1")
                            await asyncio.sleep(min(max(retry_after, 0.5), 3.0))
                            continue
                        try:
                            data = await resp.json(content_type=None)
                        except Exception:
                            txt = await resp.text()
                            data = {"error": txt[:300] or f"HTTP {resp.status}"}
                        return resp.status, data if isinstance(data, dict) else {"data": data}
                except Exception as exc:
                    last_err = str(exc)
                    if attempt + 1 < attempts and method == "GET":
                        await asyncio.sleep(0.6)
                        continue
                    raise DigitalSupplierError(f"Connection failed: {last_err}") from exc
        raise DigitalSupplierError(last_err or "Supplier request failed")

    async def get_balance(self) -> SupplierBalanceDTO:
        status, data = await self._request("GET", "/api/v1/me")
        if status != 200:
            raise DigitalSupplierError(str(data.get("error") or f"HTTP {status}"))
        bal_raw = data.get("wallet_balance", data.get("balance", 0))
        return SupplierBalanceDTO(
            balance=Decimal(str(bal_raw or 0)).quantize(Decimal("0.0001")),
            currency=str(data.get("currency") or "USD").upper(),
            account_name=str(data.get("first_name") or data.get("username") or ""),
        )

    async def list_products(self) -> list[SupplierProductDTO]:
        status, data = await self._request("GET", "/api/v1/products")
        if status != 200:
            raise DigitalSupplierError(str(data.get("error") or f"HTTP {status}"))
        raw_list = data.get("services") or data.get("products") or data.get("data") or []
        results: list[SupplierProductDTO] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("service_id") or item.get("id") or "").strip()
            if not sid:
                continue
            raw_price = item.get("price")
            price = None
            if raw_price is not None and str(raw_price).strip() != "":
                try:
                    price = Decimal(str(raw_price))
                except Exception:
                    price = None
            stock = int(item.get("stock") or 0)
            in_stock = bool(item.get("in_stock", stock > 0))
            orderable = bool(item.get("orderable", in_stock and stock > 0 and price is not None))
            results.append(
                SupplierProductDTO(
                    service_id=sid,
                    name=str(item.get("name") or sid).strip(),
                    price=price,
                    stock=max(0, stock),
                    in_stock=in_stock,
                    orderable=orderable,
                    pricing=str(item.get("pricing") or "custom"),
                    price_tiers=list(item.get("price_tiers") or []) if isinstance(item.get("price_tiers"), list) else [],
                    description=_extract_remote_description(item),
                )
            )
        return results

    async def place_order(self, service_id: str, quantity: int) -> SupplierOrderResultDTO:
        # Per Warzone API docs: retry POST /order ONLY on 429/503 (never on 500 or 400!)
        status, data = await self._request(
            "POST",
            "/api/v1/order",
            json_body={"service_id": str(service_id), "quantity": int(quantity)},
            allow_retry_transient=True,
        )
        if status != 200 or not data.get("success", True):
            err = str(data.get("error") or data.get("message") or f"HTTP {status}")
            return SupplierOrderResultDTO(ok=False, error=err, retryable=status in (429, 503))

        raw_items = data.get("products") or data.get("delivered_products") or data.get("items") or data.get("keys") or []
        if isinstance(raw_items, str):
            raw_items = [raw_items]
        items = [str(x).strip() for x in raw_items if str(x).strip()]
        if not items:
            return SupplierOrderResultDTO(ok=False, error="Supplier returned empty product list")

        unit_price = Decimal(str(data.get("unit_price") or 0))
        total_cost = Decimal(str(data.get("total_cost") or (unit_price * quantity)))
        new_bal = Decimal(str(data["new_balance"])) if data.get("new_balance") is not None else None
        return SupplierOrderResultDTO(
            ok=True,
            remote_order_id=str(data.get("order_id") or "") or None,
            items=items,
            unit_price=unit_price,
            total_cost=total_cost,
            new_balance=new_bal,
        )


class GenericRestV1Adapter(WarzoneV1Adapter):
    """Flexible REST adapter for other Telegram shop APIs sharing /api/v1 or root /me /products /order conventions."""

    async def get_balance(self) -> SupplierBalanceDTO:
        for path in ("/api/v1/me", "/api/v1/balance", "/me", "/balance"):
            status, data = await self._request("GET", path, allow_retry_transient=False)
            if status == 200:
                bal_raw = data.get("wallet_balance", data.get("balance", 0))
                return SupplierBalanceDTO(
                    balance=Decimal(str(bal_raw or 0)).quantize(Decimal("0.0001")),
                    currency=str(data.get("currency") or "USD").upper(),
                    account_name=str(data.get("first_name") or data.get("username") or ""),
                )
        raise DigitalSupplierError("Could not read balance from generic REST supplier")

    async def list_products(self) -> list[SupplierProductDTO]:
        for path in ("/api/v1/products", "/api/v1/services", "/products", "/services"):
            status, data = await self._request("GET", path, allow_retry_transient=False)
            if status == 200:
                raw_list = data.get("services") or data.get("products") or data.get("data") or []
                if isinstance(raw_list, list):
                    out: list[SupplierProductDTO] = []
                    for item in raw_list:
                        if not isinstance(item, dict):
                            continue
                        sid = str(item.get("service_id") or item.get("product_id") or item.get("id") or "").strip()
                        if not sid:
                            continue
                        raw_p = item.get("price", item.get("unit_price"))
                        price = Decimal(str(raw_p)) if raw_p is not None and str(raw_p).strip() != "" else None
                        stock = int(item.get("stock", item.get("quantity", 0)) or 0)
                        orderable = bool(item.get("orderable", stock > 0 and price is not None))
                        out.append(
                            SupplierProductDTO(
                                service_id=sid,
                                name=str(item.get("name") or item.get("title") or sid).strip(),
                                price=price,
                                stock=max(0, stock),
                                in_stock=stock > 0,
                                orderable=orderable,
                                pricing=str(item.get("pricing") or "custom"),
                                price_tiers=list(item.get("price_tiers") or []) if isinstance(item.get("price_tiers"), list) else [],
                                description=_extract_remote_description(item),
                            )
                        )
                    return out
        raise DigitalSupplierError("Could not list products from generic REST supplier")


def build_supplier_adapter(supplier: DigitalSupplier) -> BaseSupplierAdapter:
    api_key = decrypt_supplier_api_key(supplier)
    atype = str(supplier.adapter_type or "warzone_v1").lower()
    if atype == "generic_rest_v1":
        return GenericRestV1Adapter(supplier.base_url, api_key, supplier.auth_header)
    return WarzoneV1Adapter(supplier.base_url, api_key, supplier.auth_header)


async def fetch_supplier_catalog_cached(
    supplier_id: int,
    *,
    force_refresh: bool = False,
) -> tuple[bool, str, list[SupplierProductDTO]]:
    now_mono = time.monotonic()
    if not force_refresh and supplier_id in _CATALOG_CACHE:
        ts, cached = _CATALOG_CACHE[supplier_id]
        if (now_mono - ts) < _CATALOG_TTL_SECONDS:
            return True, "", cached

    async with Database().session() as s:
        supplier = await s.get(DigitalSupplier, supplier_id)
        if not supplier:
            return False, "Supplier not found.", []

    try:
        adapter = build_supplier_adapter(supplier)
        products = await adapter.list_products()
        _CATALOG_CACHE[supplier_id] = (now_mono, products)
        return True, "", products
    except Exception as exc:
        return False, str(exc), []


async def sync_supplier_and_products(supplier_id: int) -> tuple[bool, str, dict[str, Any]]:
    """Sync supplier wallet balance + live stock & auto-priced retail rates for all mapped products."""
    async with Database().session() as s:
        supplier = await s.get(DigitalSupplier, supplier_id)
        if not supplier:
            return False, "Supplier not found.", {}

    adapter = build_supplier_adapter(supplier)
    now = datetime.now(timezone.utc)
    try:
        bal_dto = await adapter.get_balance()
        products = await adapter.list_products()
        _CATALOG_CACHE[supplier_id] = (time.monotonic(), products)
    except Exception as exc:
        async with Database().session() as s:
            sup = await s.get(DigitalSupplier, supplier_id)
            if sup:
                sup.last_error = str(exc)[:500]
                sup.updated_at = now
                await s.commit()
        return False, str(exc), {}

    prod_by_sid = {p.service_id: p for p in products}
    updated_count = 0

    async with Database().session() as s:
        sup = await s.get(DigitalSupplier, supplier_id)
        if not sup:
            return False, "Supplier not found.", {}
        sup.last_balance = bal_dto.balance
        sup.last_balance_currency = bal_dto.currency
        sup.last_sync_at = now
        sup.last_error = None
        sup.updated_at = now

        mappings = list(
            (
                await s.execute(
                    select(DigitalSupplierProduct).where(DigitalSupplierProduct.supplier_id == supplier_id)
                )
            )
            .scalars()
            .all()
        )
        from bot.misc.pricing import compute_retail_tiers, normalize_price_tiers
        from bot.database.methods.read import invalidate_item_cache
        invalidated_names: list[str] = []

        for m in mappings:
            remote = prod_by_sid.get(m.remote_service_id)
            if remote is None:
                m.remote_stock = 0
                m.remote_orderable = False
                m.last_synced_at = now
                updated_count += 1
                continue

            m.remote_name = remote.name[:255]
            m.remote_unit_price = remote.price
            m.remote_price_tiers = normalize_price_tiers(remote.price_tiers) or None
            m.remote_stock = remote.stock if remote.orderable else 0
            m.remote_orderable = remote.orderable
            m.last_synced_at = now
            updated_count += 1

            if m.auto_price_sync and remote.price is not None and remote.price > 0:
                goods = await s.get(Goods, m.goods_id)
                if goods:
                    changed = False
                    new_retail = compute_retail_price(
                        remote.price,
                        m.markup_mode,
                        Decimal(str(m.markup_value or 0)),
                        current_price=Decimal(str(goods.price or 0)),
                    )
                    if Decimal(str(goods.price or 0)) != new_retail:
                        goods.price = new_retail
                        changed = True
                    if (m.markup_mode or "percent").lower() != "manual":
                        new_tiers = compute_retail_tiers(
                            remote.price_tiers,
                            m.markup_mode,
                            Decimal(str(m.markup_value or 0)),
                            base_wholesale_price=remote.price,
                        )
                        if goods.price_tiers != new_tiers:
                            goods.price_tiers = new_tiers
                            changed = True
                    if changed:
                        invalidated_names.append(goods.name)

        await s.commit()

    for g_name in invalidated_names:
        try:
            await invalidate_item_cache(g_name)
        except Exception:
            pass

    return True, f"Synced balance (${bal_dto.balance:.2f}) & {updated_count} mapped product(s).", {
        "balance": float(bal_dto.balance),
        "catalog_count": len(products),
        "updated_mappings": updated_count,
    }


async def remove_or_disable_supplier_goods(session, goods_id: int) -> str:
    """Hard-delete a supplier-imported Goods row if it has no past orders; otherwise hide it (is_enabled=False)."""
    from bot.database.models.main import (
        BoughtGoods,
        CartItems,
        CheckoutIntakeDraft,
        OrderItem,
        ProductRestockSubscription,
    )
    from sqlalchemy import delete as sa_delete
    from sqlalchemy.exc import IntegrityError

    goods = await session.get(Goods, goods_id)
    if not goods:
        return "missing"

    has_orders = (
        await session.execute(select(OrderItem.id).where(OrderItem.item_id == goods.id).limit(1))
    ).scalar_one_or_none()
    has_bought = (
        await session.execute(select(BoughtGoods.id).where(BoughtGoods.item_name == goods.name).limit(1))
    ).scalar_one_or_none()
    has_draft = (
        await session.execute(select(CheckoutIntakeDraft.id).where(CheckoutIntakeDraft.goods_id == goods.id).limit(1))
    ).scalar_one_or_none()

    if has_orders or has_bought or has_draft:
        goods.is_enabled = False
        return "disabled"

    # Clean up transient cart/restock rows pointing to this product before deleting
    await session.execute(sa_delete(CartItems).where(CartItems.item_name == goods.name))
    await session.execute(sa_delete(ProductRestockSubscription).where(ProductRestockSubscription.item_id == goods.id))
    try:
        async with session.begin_nested():
            await session.delete(goods)
            await session.flush()
        return "deleted"
    except IntegrityError:
        goods.is_enabled = False
        return "disabled"


async def import_supplier_products(
    *,
    supplier_id: int,
    category_id: int | None,
    service_ids: list[str],
    markup_mode: str = "percent",
    markup_value: Decimal = Decimal("25.00"),
    auto_price_sync: bool = True,
) -> tuple[int, int, str]:
    """Import selected supplier products into local Goods + DigitalSupplierProduct mappings (1-click, zero duplicates)."""
    ok, err, catalog = await fetch_supplier_catalog_cached(supplier_id, force_refresh=False)
    if not ok:
        return 0, 0, err

    by_sid = {p.service_id: p for p in catalog}
    now = datetime.now(timezone.utc)
    imported = 0
    skipped = 0

    async with Database().session() as s:
        existing_sids = set(
            (
                await s.execute(
                    select(DigitalSupplierProduct.remote_service_id).where(
                        DigitalSupplierProduct.supplier_id == supplier_id
                    )
                )
            )
            .scalars()
            .all()
        )
        mapped_goods_ids = set(
            (await s.execute(select(DigitalSupplierProduct.goods_id))).scalars().all()
        )
        all_goods = list((await s.execute(select(Goods))).scalars().all())
        goods_by_name = {g.name: g for g in all_goods}

        for sid in service_ids:
            p = by_sid.get(str(sid))
            if not p or p.service_id in existing_sids:
                skipped += 1
                continue

            from bot.misc.pricing import compute_retail_tiers, normalize_price_tiers

            base_name = p.name.strip()[:92]
            retail = compute_retail_price(p.price, markup_mode, markup_value)
            retail_tiers = compute_retail_tiers(
                p.price_tiers,
                markup_mode,
                markup_value,
                base_wholesale_price=p.price,
            )
            desc = (
                p.description
                if p.description
                else (
                    "⚡ Instant Auto-Delivery\n"
                    "🛡️ Verified Digital Product — delivered immediately after payment."
                )
            )

            # Reuse a previously disabled unlinked Goods with the same name instead of creating "(2)" duplicates!
            existing_g = goods_by_name.get(base_name)
            if existing_g and not existing_g.is_enabled and existing_g.id not in mapped_goods_ids:
                existing_g.price = retail
                existing_g.price_tiers = retail_tiers
                existing_g.category_id = category_id
                existing_g.is_enabled = True
                if p.description:
                    existing_g.description = p.description
                    existing_g.description_en = None
                goods = existing_g
            else:
                final_name = base_name
                suffix = 2
                while final_name in goods_by_name:
                    final_name = f"{base_name[:85]} ({suffix})"
                    suffix += 1
                goods = Goods(
                    name=final_name,
                    price=retail,
                    price_tiers=retail_tiers,
                    description=desc,
                    category_id=category_id,
                    fulfillment_mode="instant",
                    is_enabled=True,
                    button_style="auto",
                )
                s.add(goods)
                await s.flush()
                goods_by_name[final_name] = goods

            mapping = DigitalSupplierProduct(
                goods_id=goods.id,
                supplier_id=supplier_id,
                remote_service_id=p.service_id,
                remote_name=p.name[:255],
                remote_unit_price=p.price,
                remote_price_tiers=normalize_price_tiers(p.price_tiers) or None,
                remote_stock=p.stock if p.orderable else 0,
                remote_orderable=p.orderable,
                markup_mode=markup_mode if markup_mode in ("percent", "fixed", "manual") else "percent",
                markup_value=markup_value,
                auto_price_sync=auto_price_sync,
                is_enabled=True,
                last_synced_at=now,
            )
            s.add(mapping)
            mapped_goods_ids.add(goods.id)
            existing_sids.add(p.service_id)
            imported += 1

        await s.commit()

    return imported, skipped, ""


async def notify_supplier_waiting_customers(supplier_id: int) -> tuple[int, int]:
    """Notify customers whose supplier-backed orders were auto-refunded due to temporary supplier stock/balance outage."""
    from bot.misc.services.bot_runtime import bot_runtime
    from aiogram.enums import ButtonStyle
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    bot = getattr(bot_runtime, "bot", None)
    if bot is None:
        return 0, 0

    sent = 0
    failed = 0
    async with Database().session() as s:
        rows = list(
            (
                await s.execute(
                    select(DigitalSupplierOrder).where(
                        DigitalSupplierOrder.supplier_id == supplier_id,
                        DigitalSupplierOrder.status == "refunded",
                        DigitalSupplierOrder.notified_waiting.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        notified_pairs: set[tuple[int, int]] = set()
        for row in rows:
            gid = int(row.goods_id or 0)
            uid = int(row.user_id)
            if (uid, gid) in notified_pairs:
                row.notified_waiting = True
                continue
            notified_pairs.add((uid, gid))
            goods = await s.get(Goods, gid) if gid else None
            prod_name = goods.name if goods else "your requested product"
            try:
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="🛒 Buy Now",
                                callback_data=f"item_{gid}" if gid else "shop",
                                style=ButtonStyle.SUCCESS,
                            )
                        ]
                    ]
                )
                await bot.send_message(
                    chat_id=uid,
                    text=(
                        f"🎉 <b>Back in Stock!</b>\n\n"
                        f"<b>{html.escape(prod_name)}</b> is available again for instant delivery!\n"
                        f"Your refunded wallet balance is ready — tap below to complete your order 👇"
                    ),
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                row.notified_waiting = True
                sent += 1
            except Exception:
                failed += 1
        await s.commit()
    return sent, failed


async def notify_owner_supplier_issue(
    *,
    supplier_name: str,
    product_name: str,
    quantity: int,
    error_text: str,
    user_id: int,
    refunded_amount: Decimal,
) -> None:
    """Private alert to Bot Owner when a dropshipped order fails (customer is safely refunded; supplier name NEVER shown to customer)."""
    from bot.misc.services.bot_runtime import bot_runtime

    bot = getattr(bot_runtime, "bot", None)
    if not bot or not EnvKeys.OWNER_ID:
        return
    try:
        msg = (
            f"⚠️ <b>Digital Supplier Fulfillment Alert</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <b>Supplier:</b> {html.escape(supplier_name)}\n"
            f"📦 <b>Product:</b> {html.escape(product_name)} (x{quantity})\n"
            f"👤 <b>Customer ID:</b> <code>{user_id}</code> (Refunded <b>${refunded_amount:.2f}</b> to wallet)\n\n"
            f"❌ <b>Supplier Error:</b>\n<code>{html.escape(error_text[:400])}</code>\n\n"
            f"💡 Top up your supplier balance or sync stock, then tap <b>🔔 Notify Waiting</b> in <b>🌐 Digital Suppliers</b>."
        )
        await bot.send_message(chat_id=EnvKeys.OWNER_ID, text=msg, parse_mode="HTML")
    except Exception as exc:
        logger.warning("Failed to send owner supplier alert: %s", exc)


async def ensure_restock_subscription_for_user(session, user_id: int, goods_id: int) -> None:
    existing = (
        await session.execute(
            select(ProductRestockSubscription).where(
                ProductRestockSubscription.user_id == user_id,
                ProductRestockSubscription.item_id == goods_id,
                ProductRestockSubscription.status == "active",
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        session.add(ProductRestockSubscription(user_id=user_id, item_id=goods_id, status="active"))
