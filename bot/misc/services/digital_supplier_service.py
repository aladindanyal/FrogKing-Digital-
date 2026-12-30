"""Multi-Supplier Digital Dropshipping Engine: Pluggable Adapters (Wholesale v1, Telegram Buyer API v2, Generic REST v1), Auto-Sync & 1-Click Importer."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import html
import logging
import time
from typing import Any, Optional
from uuid import uuid4

import aiohttp
from sqlalchemy import select

from bot.database import Database
from bot.database.models.main import (
    BoughtGoods,
    DigitalSupplier,
    DigitalSupplierOrder,
    DigitalSupplierProduct,
    Goods,
    ManualFulfillmentJob,
    Operations,
    Order,
    OrderItem,
    ProductCustomerField,
    ProductRestockSubscription,
    ReferralEarnings,
    User,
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
    product_type: str = "account"  # account | slot | upgrade_account
    purchase_requirements: dict[str, Any] = field(default_factory=dict)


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
    remote_status: str = "completed"  # completed | processing
    fulfillment_status: str = ""


@dataclass
class SupplierOrderStatusDTO:
    ok: bool
    status: str = ""
    delivered_at: Optional[str] = None
    delivered_items: list[str] = field(default_factory=list)
    error: str = ""


class DigitalSupplierError(RuntimeError):
    pass


def normalize_base_url(url: str) -> str:
    clean = (url or "").strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    for suffix in (
        "/api-docs",
        "/api/swagger",
        "/api/v2/telegram-buyer/products",
        "/api/v2/telegram-buyer/balance",
        "/api/v2/telegram-buyer/purchase",
        "/api/v2/telegram-buyer/orders",
        "/api/v2/telegram-buyer",
        "/api/v2",
        "/api/v1",
        "/v1/products",
        "/v1/balance",
        "/v1/orders",
        "/v1",
    ):
        if clean.lower().endswith(suffix):
            clean = clean[: -len(suffix)].rstrip("/")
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


def normalize_supplier_markup_tiers(raw_tiers: Any) -> list[dict[str, Any]]:
    """Normalize & sort wholesale price-bracket auto-markup rules for a DigitalSupplier."""
    if not raw_tiers:
        return []
    if isinstance(raw_tiers, str):
        import json as _json
        try:
            raw_tiers = _json.loads(raw_tiers)
        except Exception:
            return []
    if not isinstance(raw_tiers, list):
        return []

    cleaned: list[dict[str, Any]] = []
    for row in raw_tiers:
        if not isinstance(row, dict):
            continue
        try:
            min_c = max(Decimal("0"), Decimal(str(row.get("min_cost", 0) or 0))).quantize(Decimal("0.01"))
        except Exception:
            continue
        raw_max = row.get("max_cost")
        max_c: Optional[Decimal] = None
        if raw_max is not None and str(raw_max).strip() != "":
            try:
                max_c = Decimal(str(raw_max)).quantize(Decimal("0.01"))
                if max_c <= min_c:
                    continue
            except Exception:
                max_c = None
        mode = str(row.get("markup_mode") or "percent").strip().lower()
        if mode not in ("percent", "fixed"):
            mode = "percent"
        try:
            val = max(Decimal("0"), Decimal(str(row.get("markup_value", 0) or 0))).quantize(Decimal("0.01"))
        except Exception:
            continue
        cleaned.append(
            {
                "min_cost": float(min_c),
                "max_cost": float(max_c) if max_c is not None else None,
                "markup_mode": mode,
                "markup_value": float(val),
            }
        )
    cleaned.sort(key=lambda r: (r["min_cost"], r["max_cost"] if r["max_cost"] is not None else 1e12))
    return cleaned[:12]


def resolve_supplier_markup_rule(
    supplier: Optional[DigitalSupplier],
    wholesale_price: Optional[Decimal],
) -> tuple[str, Decimal, bool]:
    """Return (markup_mode, markup_value, used_tier) using supplier price_markup_tiers or default_markup_percent."""
    fallback_pct = (
        Decimal(str(getattr(supplier, "default_markup_percent", 25) or 25)).quantize(Decimal("0.01"))
        if supplier
        else Decimal("25.00")
    )
    if supplier is None or wholesale_price is None or wholesale_price <= 0:
        return "percent", fallback_pct, False

    tiers = normalize_supplier_markup_tiers(getattr(supplier, "price_markup_tiers", None))
    if not tiers:
        return "percent", fallback_pct, False

    cost = Decimal(str(wholesale_price))
    for idx, t in enumerate(tiers):
        lo = Decimal(str(t["min_cost"]))
        hi = Decimal(str(t["max_cost"])) if t.get("max_cost") is not None else None
        is_last = idx == len(tiers) - 1
        if cost >= lo and (hi is None or (cost <= hi if is_last else cost < hi)):
            return (
                str(t.get("markup_mode") or "percent"),
                Decimal(str(t.get("markup_value") or 0)).quantize(Decimal("0.01")),
                True,
            )
    return "percent", fallback_pct, False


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

    async def place_order(
        self,
        service_id: str,
        quantity: int,
        *,
        customer_email: Optional[str] = None,
        customer_accounts: Optional[list[str]] = None,
        idempotency_key: Optional[str] = None,
        product_type: str = "account",
        requirements: Optional[dict[str, Any]] = None,
    ) -> SupplierOrderResultDTO:
        raise NotImplementedError

    async def get_order_status(self, remote_order_id: str) -> Optional[SupplierOrderStatusDTO]:
        return None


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

    async def place_order(
        self,
        service_id: str,
        quantity: int,
        *,
        customer_email: Optional[str] = None,
        customer_accounts: Optional[list[str]] = None,
        idempotency_key: Optional[str] = None,
        product_type: str = "account",
        requirements: Optional[dict[str, Any]] = None,
    ) -> SupplierOrderResultDTO:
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


def _format_v2_account(acc: dict[str, Any]) -> str:
    """Format a Buyer API v2 delivered account dict into a clean copyable credential block."""
    user = str(acc.get("user") or acc.get("email") or acc.get("username") or "").strip()
    pwd = str(acc.get("password") or acc.get("pass") or "").strip()
    verify = str(acc.get("verifyEmail") or "").strip()
    expiry = str(acc.get("expiryText") or "").strip()
    other = str(acc.get("otherInfo") or "").strip()
    if user and pwd and not (verify or expiry or other):
        return f"{user}:{pwd}"
    lines: list[str] = []
    if user:
        lines.append(f"Account: {user}")
    if pwd:
        lines.append(f"Password: {pwd}")
    if verify:
        lines.append(f"Verify Email: {verify}")
    if expiry:
        lines.append(f"Expiry: {expiry}")
    if other:
        lines.append(f"Info: {other}")
    return "\n".join(lines).strip()


def _parse_v2_promotions_to_tiers(base_price: Decimal, promotions: Any, currency: str) -> list[dict[str, Any]]:
    """Convert Buyer API v2 bulk promotions into normalized FrogKing price_tiers."""
    if not isinstance(promotions, list) or not promotions or base_price <= 0:
        return []
    tiers_by_qty: dict[int, Decimal] = {}
    for pr in promotions:
        if not isinstance(pr, dict):
            continue
        try:
            min_qty = int(pr.get("minQty") or 0)
        except Exception:
            continue
        if min_qty < 2:
            continue
        unit_p: Optional[Decimal] = None
        raw_unit = pr.get("unitUsdPrice") if currency == "USD" else pr.get("unitPrice")
        if raw_unit is not None and str(raw_unit).strip() != "":
            try:
                cand = Decimal(str(raw_unit))
                if Decimal("0") < cand < base_price:
                    unit_p = cand.quantize(Decimal("0.0001"))
            except Exception:
                unit_p = None
        if unit_p is None and pr.get("percent") is not None:
            try:
                pct = Decimal(str(pr.get("percent")))
                if Decimal("0") < pct < Decimal("100"):
                    cand = (base_price * (Decimal("100") - pct) / Decimal("100")).quantize(Decimal("0.0001"))
                    if Decimal("0") < cand < base_price:
                        unit_p = cand
            except Exception:
                unit_p = None
        if unit_p is not None:
            prev = tiers_by_qty.get(min_qty)
            if prev is None or unit_p < prev:
                tiers_by_qty[min_qty] = unit_p

    if not tiers_by_qty:
        return []
    out: list[dict[str, Any]] = [{"min_qty": 1, "unit_price": float(base_price)}]
    for mq in sorted(tiers_by_qty.keys()):
        out.append({"min_qty": mq, "unit_price": float(tiers_by_qty[mq])})
    return out


class TelegramBuyerV2Adapter(BaseSupplierAdapter):
    """Adapter for Telegram Buyer API v2 (/api/v2/telegram-buyer/*) supporting account, slot, and upgrade_account."""

    def __init__(self, base_url: str, api_key: str, auth_header: str = "x-buyer-key"):
        super().__init__(base_url, api_key, auth_header or "x-buyer-key")

    def _scrub_secret(self, text: str) -> str:
        if self.api_key and self.api_key in text:
            return text.replace(self.api_key, "***")
        return text

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
        allow_retry_503: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        from bot.misc.validators import validate_safe_outbound_url

        try:
            validate_safe_outbound_url(url, require_dns_resolution=True)
        except ValueError as exc:
            raise DigitalSupplierError(f"Blocked unsafe supplier URL: {exc}") from exc

        headers = self._headers()
        if extra_headers:
            headers.update(extra_headers)

        attempts = 2 if allow_retry_503 else 1
        last_err = ""
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(attempts):
                try:
                    async with session.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        json=json_body,
                        allow_redirects=False,
                    ) as resp:
                        # Respect Buyer API v2 escalating 429 penalties: NEVER tight-loop retry on 429!
                        if resp.status == 503 and attempt + 1 < attempts:
                            await asyncio.sleep(1.5)
                            continue
                        try:
                            data = await resp.json(content_type=None)
                        except Exception:
                            txt = await resp.text()
                            data = {"message": self._scrub_secret(txt[:300]) or f"HTTP {resp.status}"}
                        return resp.status, data if isinstance(data, dict) else {"data": data}
                except Exception as exc:
                    last_err = self._scrub_secret(str(exc))
                    if attempt + 1 < attempts and method == "GET":
                        await asyncio.sleep(0.8)
                        continue
                    raise DigitalSupplierError(f"Connection failed: {last_err}") from exc
        raise DigitalSupplierError(last_err or "Supplier request failed")

    async def get_balance(self) -> SupplierBalanceDTO:
        status, data = await self._request(
            "GET",
            "/api/v2/telegram-buyer/balance",
            params={"key": self.api_key},
            allow_retry_503=True,
        )
        if status != 200 or data.get("success") is False:
            err = str(data.get("message") or data.get("error") or f"HTTP {status}")
            raise DigitalSupplierError(self._scrub_secret(err))

        currency = str(data.get("currency") or "USD").upper()
        if currency != "USD":
            raise DigitalSupplierError(
                f"Supplier wallet currency is {currency}, but this store sells in USD. "
                "Please use a USD buyer API key."
            )

        bal_raw = data.get("balance", 0)
        return SupplierBalanceDTO(
            balance=Decimal(str(bal_raw or 0)).quantize(Decimal("0.0001")),
            currency=currency,
            account_name="",
        )

    async def list_products(self) -> list[SupplierProductDTO]:
        status, data = await self._request(
            "GET",
            "/api/v2/telegram-buyer/products",
            params={"key": self.api_key},
            allow_retry_503=True,
        )
        if status != 200 or data.get("success") is False:
            err = str(data.get("message") or data.get("error") or f"HTTP {status}")
            raise DigitalSupplierError(self._scrub_secret(err))

        wallet_currency = str(data.get("walletCurrency") or "USD").upper()
        if wallet_currency != "USD":
            raise DigitalSupplierError(
                f"Supplier catalog currency is {wallet_currency}, but this store sells in USD. "
                "Please use a USD buyer API key."
            )

        raw_list = data.get("products") or []
        results: list[SupplierProductDTO] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("productId") or item.get("id") or "").strip()
            if not pid:
                continue

            base_name = str(item.get("name") or pid).strip()
            ptype = str(item.get("productType") or "account").strip().lower()
            if ptype not in ("account", "slot", "upgrade_account"):
                ptype = "account"

            price_obj = item.get("price") or {}
            if not isinstance(price_obj, dict):
                price_obj = {}
            p_cur = str(price_obj.get("currency") or wallet_currency or "USD").upper()
            raw_amt = price_obj.get("amount")
            price: Optional[Decimal] = None
            if p_cur == "USD" and raw_amt is not None and str(raw_amt).strip() != "":
                try:
                    price = Decimal(str(raw_amt)).quantize(Decimal("0.0001"))
                except Exception:
                    price = None

            avail_obj = item.get("availability") or {}
            if not isinstance(avail_obj, dict):
                avail_obj = {}
            raw_avail = avail_obj.get("available")
            if raw_avail is None:
                # Unlimited / on-demand slot or upgrade service
                stock = 999
                in_stock = True
            else:
                try:
                    stock = max(0, int(raw_avail))
                except Exception:
                    stock = 0
                in_stock = stock > 0

            orderable = bool(in_stock and price is not None and price > 0)
            req_raw = item.get("purchaseRequirements") or {}
            if not isinstance(req_raw, dict):
                req_raw = {}
            desc = _extract_remote_description(item)

            # Expand duration-based slots (e.g. slot_chatgpt_business with allowedMonths=[1, 3, 6, 12])
            # into margin-safe individual duration products so each duration has its exact retail price!
            allowed_months: list[int] = []
            if req_raw.get("slotMonths") and isinstance(req_raw.get("allowedMonths"), list):
                for m_raw in req_raw["allowedMonths"]:
                    try:
                        m_int = int(m_raw)
                        if m_int > 0 and m_int not in allowed_months:
                            allowed_months.append(m_int)
                    except Exception:
                        continue

            if allowed_months:
                for m_int in allowed_months:
                    m_lbl = "1 Month" if m_int == 1 else f"{m_int} Months"
                    scaled_price = (price * Decimal(m_int)).quantize(Decimal("0.0001")) if price is not None else None
                    results.append(
                        SupplierProductDTO(
                            service_id=f"{pid}::{m_int}m",
                            name=f"{base_name} ({m_lbl})",
                            price=scaled_price,
                            stock=stock,
                            in_stock=in_stock,
                            orderable=bool(in_stock and scaled_price is not None and scaled_price > 0),
                            pricing="slot_months",
                            price_tiers=[],
                            description=desc,
                            product_type="slot",
                            purchase_requirements={
                                "customer_email": True,
                                "customer_accounts": False,
                                "slot_months": m_int,
                                "quantity_fixed": 1,
                                "unlimited_stock": raw_avail is None,
                            },
                        )
                    )
                continue

            reqs: dict[str, Any] = {}
            if ptype == "slot" or req_raw.get("customerEmail"):
                ptype = "slot"
                try:
                    q_fix = int(req_raw.get("quantityFixed") or 1)
                except Exception:
                    q_fix = 1
                reqs = {
                    "customer_email": True,
                    "customer_accounts": False,
                    "slot_months": None,
                    "quantity_fixed": max(1, q_fix),
                    "unlimited_stock": raw_avail is None,
                }
            elif ptype == "upgrade_account" or req_raw.get("customerAccounts"):
                ptype = "upgrade_account"
                q_fix_raw = req_raw.get("quantityFixed")
                q_fix_val = int(q_fix_raw) if (q_fix_raw is not None and str(q_fix_raw).isdigit() and int(q_fix_raw) > 0) else None
                reqs = {
                    "customer_email": False,
                    "customer_accounts": True,
                    "slot_months": None,
                    "quantity_fixed": q_fix_val,
                    "unlimited_stock": raw_avail is None,
                }
            else:
                reqs = {"unlimited_stock": raw_avail is None} if raw_avail is None else {}

            tiers: list[dict[str, Any]] = []
            if price is not None and reqs.get("quantity_fixed") != 1:
                tiers = _parse_v2_promotions_to_tiers(price, item.get("promotions"), p_cur)

            results.append(
                SupplierProductDTO(
                    service_id=pid,
                    name=base_name,
                    price=price,
                    stock=stock,
                    in_stock=in_stock,
                    orderable=orderable,
                    pricing="bulk" if tiers else "fixed",
                    price_tiers=tiers,
                    description=desc,
                    product_type=ptype,
                    purchase_requirements=reqs,
                )
            )
        return results

    async def place_order(
        self,
        service_id: str,
        quantity: int,
        *,
        customer_email: Optional[str] = None,
        customer_accounts: Optional[list[str]] = None,
        idempotency_key: Optional[str] = None,
        product_type: str = "account",
        requirements: Optional[dict[str, Any]] = None,
    ) -> SupplierOrderResultDTO:
        reqs = requirements or {}
        real_pid = str(service_id).strip()
        parsed_slot_months: Optional[int] = None
        if "::" in real_pid:
            base_pid, suffix = real_pid.split("::", 1)
            real_pid = base_pid.strip()
            s_clean = suffix.strip().lower().rstrip("m")
            if s_clean.isdigit() and int(s_clean) > 0:
                parsed_slot_months = int(s_clean)

        slot_months = parsed_slot_months or (int(reqs["slot_months"]) if reqs.get("slot_months") else None)
        eff_type = (product_type or "account").strip().lower()
        if slot_months or reqs.get("customer_email"):
            eff_type = "slot"
        elif reqs.get("customer_accounts"):
            eff_type = "upgrade_account"

        body: dict[str, Any] = {
            "key": self.api_key,
            "product_id": real_pid,
        }

        if eff_type == "slot":
            email_clean = (customer_email or "").strip()
            if not email_clean:
                return SupplierOrderResultDTO(ok=False, error="Missing required customer_email for slot order")
            body["quantity"] = 1
            body["customer_email"] = email_clean
            if slot_months:
                body["slot_months"] = int(slot_months)
        elif eff_type == "upgrade_account":
            cleaned_accounts = [str(a).strip() for a in (customer_accounts or []) if str(a or "").strip()]
            if not cleaned_accounts and customer_email and customer_email.strip():
                cleaned_accounts = [customer_email.strip()]
            if len(cleaned_accounts) != int(quantity):
                return SupplierOrderResultDTO(
                    ok=False,
                    error=f"Upgrade order requires {quantity} account identifier(s), got {len(cleaned_accounts)}",
                )
            if len({a.lower() for a in cleaned_accounts}) != len(cleaned_accounts):
                return SupplierOrderResultDTO(
                    ok=False,
                    error="Account identifiers must be unique per unit",
                )
            body["quantity"] = int(quantity)
            body["customer_accounts"] = cleaned_accounts
        else:
            body["quantity"] = int(quantity)

        idem = (idempotency_key or f"fgk-buy-{uuid4().hex}")[:128]
        if len(idem) < 8:
            idem = f"fgk-{idem}-{uuid4().hex[:8]}"

        status, data = await self._request(
            "POST",
            "/api/v2/telegram-buyer/purchase",
            json_body=body,
            extra_headers={"Idempotency-Key": idem},
            allow_retry_503=True,
        )
        if status != 200 or data.get("success") is not True:
            err = str(data.get("message") or data.get("error") or f"HTTP {status}")
            return SupplierOrderResultDTO(
                ok=False,
                error=self._scrub_secret(err),
                retryable=status == 503,
            )

        order_obj = data.get("order") if isinstance(data.get("order"), dict) else {}
        pay_obj = data.get("payment") if isinstance(data.get("payment"), dict) else {}
        deliv_obj = data.get("delivery") if isinstance(data.get("delivery"), dict) else {}

        remote_order_id = str(order_obj.get("orderCode") or "") or None
        total_cost = Decimal(str(pay_obj.get("amount") or 0)).quantize(Decimal("0.0001"))
        unit_price = (total_cost / Decimal(max(1, int(quantity)))).quantize(Decimal("0.0001"))
        new_bal = Decimal(str(pay_obj["balance"])).quantize(Decimal("0.0001")) if pay_obj.get("balance") is not None else None

        remote_status_raw = str(order_obj.get("status") or "").strip().lower()
        fulfillment_raw = str(order_obj.get("fulfillmentStatus") or "").strip().lower()
        auto_completed = order_obj.get("autoCompleted")

        # 1. Instant account credentials delivery
        raw_accounts = deliv_obj.get("accounts") or []
        formatted_items: list[str] = []
        if isinstance(raw_accounts, list):
            for acc in raw_accounts:
                if isinstance(acc, dict):
                    txt = _format_v2_account(acc)
                    if txt:
                        formatted_items.append(txt)
                elif str(acc or "").strip():
                    formatted_items.append(str(acc).strip())

        if formatted_items:
            return SupplierOrderResultDTO(
                ok=True,
                remote_order_id=remote_order_id,
                items=formatted_items,
                unit_price=unit_price,
                total_cost=total_cost,
                new_balance=new_bal,
                remote_status="completed",
                fulfillment_status=fulfillment_raw or "delivered",
            )

        # 2. Instant auto-invited slot (e.g., ChatGPT Business Slot)
        if (
            remote_status_raw == "completed"
            or fulfillment_raw == "invited"
            or auto_completed is True
        ):
            confirm_lines = ["✅ Activation / Invite Sent!"]
            target_email = str(order_obj.get("customerEmail") or customer_email or "").strip()
            if target_email:
                confirm_lines.append(f"📧 Email: {target_email}")
            m_val = order_obj.get("slotMonths") or slot_months
            if m_val:
                m_int = int(m_val)
                confirm_lines.append(f"🗓️ Duration: {m_int} Month{'s' if m_int != 1 else ''}")
            confirm_lines.append("📬 Please check your inbox & spam folder to accept your workspace invite.")
            return SupplierOrderResultDTO(
                ok=True,
                remote_order_id=remote_order_id,
                items=["\n".join(confirm_lines)],
                unit_price=unit_price,
                total_cost=total_cost,
                new_balance=new_bal,
                remote_status="completed",
                fulfillment_status=fulfillment_raw or "invited",
            )

        # 3. Accepted by supplier for asynchronous processing (catalog manual slot / upgrade_account)
        if eff_type in ("slot", "upgrade_account") or remote_status_raw in ("paid", "processing", "pending") or fulfillment_raw == "waiting_seller":
            return SupplierOrderResultDTO(
                ok=True,
                remote_order_id=remote_order_id,
                items=[],
                unit_price=unit_price,
                total_cost=total_cost,
                new_balance=new_bal,
                remote_status="processing",
                fulfillment_status=fulfillment_raw or "waiting_seller",
            )

        return SupplierOrderResultDTO(ok=False, error="Supplier returned empty delivery payload")

    async def get_order_status(self, remote_order_id: str) -> Optional[SupplierOrderStatusDTO]:
        code = (remote_order_id or "").strip()
        if not code:
            return None
        status, data = await self._request(
            "GET",
            "/api/v2/telegram-buyer/orders",
            params={"key": self.api_key, "orderCode": code},
            allow_retry_503=False,
        )
        if status != 200 or data.get("success") is not True:
            return SupplierOrderStatusDTO(
                ok=False,
                error=self._scrub_secret(str(data.get("message") or data.get("code") or f"HTTP {status}")),
            )
        orders = data.get("orders") or []
        if not isinstance(orders, list) or not orders:
            return SupplierOrderStatusDTO(ok=False, error="Order not found")
        first = orders[0] if isinstance(orders[0], dict) else {}
        return SupplierOrderStatusDTO(
            ok=True,
            status=str(first.get("status") or "").strip().lower(),
            delivered_at=first.get("deliveredAt"),
        )


class ProdSellerV1Adapter(BaseSupplierAdapter):
    """Official adapter for ProdSeller Public API v1 (https://prodseller.com/v1, X-API-Key)."""

    def __init__(self, base_url: str, api_key: str, auth_header: str = "X-API-Key"):
        super().__init__(base_url, api_key, auth_header or "X-API-Key")

    def _scrub_secret(self, text: str) -> str:
        if self.api_key and self.api_key in text:
            return text.replace(self.api_key, "***")
        return text

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
        allow_retry_transient: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        from bot.misc.validators import validate_safe_outbound_url

        try:
            validate_safe_outbound_url(url, require_dns_resolution=True)
        except ValueError as exc:
            raise DigitalSupplierError(f"Blocked unsafe supplier URL: {exc}") from exc

        headers = self._headers()
        if extra_headers:
            headers.update(extra_headers)

        attempts = 2 if allow_retry_transient else 1
        last_err = ""
        timeout = aiohttp.ClientTimeout(total=22)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(attempts):
                try:
                    async with session.request(
                        method,
                        url,
                        headers=headers,
                        json=json_body,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status in (429, 503) and attempt + 1 < attempts:
                            retry_after = float(resp.headers.get("Retry-After", "1") or "1")
                            await asyncio.sleep(min(max(retry_after, 0.6), 3.0))
                            continue
                        try:
                            data = await resp.json(content_type=None)
                        except Exception:
                            txt = await resp.text()
                            data = {"error": self._scrub_secret(txt[:300]) or f"HTTP {resp.status}"}
                        return resp.status, data if isinstance(data, dict) else {"products": data}
                except Exception as exc:
                    last_err = self._scrub_secret(str(exc))
                    if attempt + 1 < attempts and method == "GET":
                        await asyncio.sleep(0.7)
                        continue
                    raise DigitalSupplierError(f"Connection failed: {last_err}") from exc
        raise DigitalSupplierError(last_err or "Supplier request failed")

    async def get_balance(self) -> SupplierBalanceDTO:
        status, data = await self._request("GET", "/v1/balance", allow_retry_transient=True)
        if status != 200:
            err = str(data.get("error") or data.get("message") or f"HTTP {status}")
            raise DigitalSupplierError(self._scrub_secret(err))
        bal_raw = data.get("balance", 0)
        return SupplierBalanceDTO(
            balance=Decimal(str(bal_raw or 0)).quantize(Decimal("0.0001")),
            currency=str(data.get("currency") or "USD").upper(),
            account_name=str(data.get("username") or data.get("membership") or ""),
        )

    async def list_products(self) -> list[SupplierProductDTO]:
        status, data = await self._request("GET", "/v1/products", allow_retry_transient=True)
        if status != 200:
            err = str(data.get("error") or data.get("message") or f"HTTP {status}")
            raise DigitalSupplierError(self._scrub_secret(err))

        raw_list = data.get("products") or data.get("data") or []
        if not isinstance(raw_list, list):
            return []

        results: list[SupplierProductDTO] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id") or item.get("_id") or item.get("productId") or "").strip()
            if not sid:
                continue

            raw_price = item.get("finalPrice")
            if raw_price is None or str(raw_price).strip() == "":
                raw_price = item.get("price")
            if raw_price is None or str(raw_price).strip() == "":
                raw_price = item.get("publicPrice")
            price: Optional[Decimal] = None
            if raw_price is not None and str(raw_price).strip() != "":
                try:
                    price = Decimal(str(raw_price)).quantize(Decimal("0.0001"))
                except Exception:
                    price = None

            in_stock = bool(item.get("inStock", item.get("in_stock", False)))
            raw_stock = item.get("stock")
            if raw_stock is not None and str(raw_stock).strip() != "":
                try:
                    stock = max(0, int(raw_stock))
                    in_stock = in_stock and stock > 0
                except Exception:
                    stock = 99 if in_stock else 0
            else:
                stock = 99 if in_stock else 0

            req_email = bool(item.get("requiresEmailActivation") or item.get("requires_email_activation"))
            ptype = "slot" if req_email else "account"
            reqs: dict[str, Any] = {}
            if req_email:
                reqs = {
                    "customer_email": True,
                    "customer_accounts": False,
                    "requires_email": True,
                    "quantity_fixed": 1,
                    "unlimited_stock": raw_stock is None,
                }
            elif raw_stock is None:
                reqs = {"unlimited_stock": True}

            orderable = bool(in_stock and price is not None and price > 0)
            results.append(
                SupplierProductDTO(
                    service_id=sid,
                    name=str(item.get("name") or sid).strip(),
                    price=price,
                    stock=stock,
                    in_stock=in_stock,
                    orderable=orderable,
                    pricing="fixed",
                    price_tiers=[],
                    description=_extract_remote_description(item),
                    product_type=ptype,
                    purchase_requirements=reqs,
                )
            )
        return results

    async def enrich_mapped_products(
        self,
        products: list[SupplierProductDTO],
        mapped_sids: set[str],
    ) -> None:
        """Fetch exact per-product live stock & finalPrice via GET /v1/products/{id} for mapped products."""
        targets = [p for p in products if p.service_id in mapped_sids]
        if not targets:
            return

        from bot.misc.validators import validate_safe_outbound_url

        try:
            validate_safe_outbound_url(f"{self.base_url}/v1/products", require_dns_resolution=True)
        except ValueError:
            return

        headers = self._headers()
        sem = asyncio.Semaphore(5)
        timeout = aiohttp.ClientTimeout(total=18)

        async def _fetch_one(http: aiohttp.ClientSession, dto: SupplierProductDTO) -> None:
            url = f"{self.base_url}/v1/products/{dto.service_id}"
            async with sem:
                for attempt in range(2):
                    try:
                        async with http.get(url, headers=headers, allow_redirects=False) as resp:
                            if resp.status in (429, 503) and attempt == 0:
                                await asyncio.sleep(0.8)
                                continue
                            if resp.status != 200:
                                return
                            data = await resp.json(content_type=None)
                            if not isinstance(data, dict):
                                return
                            # Exact live wholesale price (reseller finalPrice -> price -> publicPrice)
                            rp = data.get("finalPrice")
                            if rp is None or str(rp).strip() == "":
                                rp = data.get("price")
                            if rp is None or str(rp).strip() == "":
                                rp = data.get("publicPrice")
                            if rp is not None and str(rp).strip() != "":
                                try:
                                    dto.price = Decimal(str(rp)).quantize(Decimal("0.0001"))
                                except Exception:
                                    pass
                            # Exact live stock count (replaces ∞ fallback with exact number e.g. 54!)
                            r_stock = data.get("stock")
                            if r_stock is not None and str(r_stock).strip() != "":
                                try:
                                    exact_stock = max(0, int(r_stock))
                                    dto.stock = exact_stock
                                    dto.in_stock = exact_stock > 0
                                    dto.orderable = bool(dto.in_stock and dto.price is not None and dto.price > 0)
                                    if isinstance(dto.purchase_requirements, dict):
                                        dto.purchase_requirements.pop("unlimited_stock", None)
                                except Exception:
                                    pass
                            return
                    except Exception:
                        return

        try:
            async with aiohttp.ClientSession(timeout=timeout) as http:
                await asyncio.gather(*(_fetch_one(http, p) for p in targets), return_exceptions=True)
        except Exception as exc:
            logger.debug("ProdSellerV1Adapter detail stock enrichment error: %s", exc)

    async def place_order(
        self,
        service_id: str,
        quantity: int,
        *,
        customer_email: Optional[str] = None,
        customer_accounts: Optional[list[str]] = None,
        idempotency_key: Optional[str] = None,
        product_type: str = "account",
        requirements: Optional[dict[str, Any]] = None,
    ) -> SupplierOrderResultDTO:
        qty = max(1, int(quantity or 1))
        reqs = requirements or {}
        needs_email = bool(
            (product_type or "").lower() in ("slot", "upgrade_account")
            or reqs.get("customer_email")
            or reqs.get("requires_email")
        )

        body: dict[str, Any] = {
            "productId": str(service_id).strip(),
            "quantity": qty,
        }
        if needs_email:
            emails = [str(e).strip() for e in (customer_accounts or []) if str(e or "").strip()]
            if not emails and customer_email and customer_email.strip():
                emails = [customer_email.strip()]
            if not emails:
                return SupplierOrderResultDTO(ok=False, error="Missing required customer email for activation product")
            if qty == 1:
                body["email"] = emails[0]
            else:
                if len(emails) != qty:
                    return SupplierOrderResultDTO(
                        ok=False,
                        error=f"Supplier requires {qty} activation email(s), got {len(emails)}",
                    )
                body["emails"] = emails

        idem = (idempotency_key or f"fgk-ps-{uuid4().hex}")[:100]
        status, data = await self._request(
            "POST",
            "/v1/orders",
            json_body=body,
            extra_headers={"Idempotency-Key": idem},
            allow_retry_transient=True,
        )
        if status not in (200, 201):
            err = str(data.get("error") or data.get("message") or f"HTTP {status}")
            return SupplierOrderResultDTO(
                ok=False,
                error=self._scrub_secret(err),
                retryable=status in (429, 503),
            )

        remote_order_id = str(data.get("orderId") or data.get("id") or "") or None
        total_cost = Decimal(str(data.get("amount") or data.get("total") or 0)).quantize(Decimal("0.0001"))
        unit_price = (total_cost / Decimal(qty)).quantize(Decimal("0.0001"))
        status_raw = str(data.get("status") or "").strip().lower()

        keys: list[str] = []
        raw_keys = data.get("deliveredKeys")
        if isinstance(raw_keys, list):
            keys = [str(k).strip() for k in raw_keys if str(k or "").strip()]
        if not keys and data.get("deliveredKey"):
            dk = str(data.get("deliveredKey")).strip()
            if dk:
                keys = [dk]

        if keys:
            return SupplierOrderResultDTO(
                ok=True,
                remote_order_id=remote_order_id,
                items=keys,
                unit_price=unit_price,
                total_cost=total_cost,
                remote_status="completed",
                fulfillment_status="delivered",
            )

        if status_raw in ("delivered", "completed"):
            confirm_lines = ["✅ Activation / Order Delivered!"]
            if customer_email:
                confirm_lines.append(f"📧 Email: {customer_email.strip()}")
            confirm_lines.append("📬 Please check your email inbox & spam folder.")
            return SupplierOrderResultDTO(
                ok=True,
                remote_order_id=remote_order_id,
                items=["\n".join(confirm_lines)],
                unit_price=unit_price,
                total_cost=total_cost,
                remote_status="completed",
                fulfillment_status="delivered",
            )

        if status_raw in ("paid", "pending", "processing") or data.get("activation"):
            return SupplierOrderResultDTO(
                ok=True,
                remote_order_id=remote_order_id,
                items=[],
                unit_price=unit_price,
                total_cost=total_cost,
                remote_status="processing",
                fulfillment_status="waiting_seller",
            )

        return SupplierOrderResultDTO(ok=False, error="Supplier returned empty delivery payload")

    async def get_order_status(self, remote_order_id: str) -> Optional[SupplierOrderStatusDTO]:
        oid = (remote_order_id or "").strip()
        if not oid:
            return None
        status, data = await self._request("GET", f"/v1/orders/{oid}", allow_retry_transient=False)
        if status != 200:
            return SupplierOrderStatusDTO(
                ok=False,
                error=self._scrub_secret(str(data.get("error") or data.get("message") or f"HTTP {status}")),
            )
        keys: list[str] = []
        if isinstance(data.get("deliveredKeys"), list):
            keys = [str(k).strip() for k in data["deliveredKeys"] if str(k or "").strip()]
        if not keys and data.get("deliveredKey"):
            dk = str(data.get("deliveredKey")).strip()
            if dk:
                keys = [dk]
        return SupplierOrderStatusDTO(
            ok=True,
            status=str(data.get("status") or "").strip().lower(),
            delivered_at=data.get("deliveredAt"),
            delivered_items=keys,
        )


def build_supplier_adapter(supplier: DigitalSupplier) -> BaseSupplierAdapter:
    api_key = decrypt_supplier_api_key(supplier)
    atype = str(supplier.adapter_type or "warzone_v1").lower()
    if atype in ("public_api_v1", "prodseller_v1"):
        return ProdSellerV1Adapter(supplier.base_url, api_key, supplier.auth_header or "X-API-Key")
    if atype == "telegram_buyer_v2":
        return TelegramBuyerV2Adapter(supplier.base_url, api_key, supplier.auth_header or "x-buyer-key")
    if atype == "generic_rest_v1":
        return GenericRestV1Adapter(supplier.base_url, api_key, supplier.auth_header)
    return WarzoneV1Adapter(supplier.base_url, api_key, supplier.auth_header)


async def ensure_supplier_product_customer_fields(
    session,
    goods_id: int,
    product_type: str,
) -> None:
    """Automatically provision required customer intake fields for supplier slot / upgrade_account products."""
    ptype = (product_type or "account").strip().lower()
    if ptype not in ("slot", "upgrade_account"):
        return

    existing_fields = list(
        (
            await session.execute(
                select(ProductCustomerField).where(ProductCustomerField.goods_id == goods_id)
            )
        )
        .scalars()
        .all()
    )
    by_key = {f.field_key: f for f in existing_fields}

    if ptype == "slot":
        target_key = "customer_email"
        if target_key not in by_key:
            session.add(
                ProductCustomerField(
                    goods_id=goods_id,
                    field_key=target_key,
                    field_type="email",
                    label_i18n={
                        "en": "Email Address (for Invite / Activation)",
                        "ar": "البريد الإلكتروني (لاستلام الدعوة / التفعيل)",
                    },
                    placeholder_i18n={
                        "en": "example@gmail.com",
                        "ar": "example@gmail.com",
                    },
                    help_text_i18n={
                        "en": "Enter the exact email address where you want to receive the activation invite.",
                        "ar": "أدخل البريد الإلكتروني الصحيح الذي تريد استلام الدعوة عليه.",
                    },
                    required=True,
                    is_sensitive=False,
                    scope="per_order",
                    sort_order=0,
                    is_active=True,
                    min_length=5,
                    max_length=254,
                )
            )
        else:
            by_key[target_key].is_active = True
            by_key[target_key].required = True
            by_key[target_key].scope = "per_order"
    elif ptype == "upgrade_account":
        target_key = "customer_account"
        if target_key not in by_key:
            session.add(
                ProductCustomerField(
                    goods_id=goods_id,
                    field_key=target_key,
                    field_type="text",
                    label_i18n={
                        "en": "Account Email / Username to Upgrade",
                        "ar": "إيميل أو يوزر الحساب المراد ترقيته",
                    },
                    placeholder_i18n={
                        "en": "your.account@gmail.com",
                        "ar": "your.account@gmail.com",
                    },
                    help_text_i18n={
                        "en": "Enter the exact account email or username to upgrade (must be unique per unit).",
                        "ar": "أدخل إيميل أو اسم المستخدم للحساب المراد ترقيته (يجب أن يكون مختلفاً لكل وحدة).",
                    },
                    required=True,
                    is_sensitive=False,
                    scope="per_unit",
                    sort_order=0,
                    is_active=True,
                    min_length=3,
                    max_length=250,
                )
            )
        else:
            by_key[target_key].is_active = True
            by_key[target_key].required = True
            by_key[target_key].scope = "per_unit"


async def get_supplier_product_constraints(goods_id: int) -> dict[str, Any]:
    """Return lightweight ordering constraints (e.g. quantity_fixed=1 for email slots) for a Goods item."""
    if not goods_id:
        return {"is_supplier": False, "product_type": "account", "quantity_fixed": None}
    async with Database().session() as s:
        row = (
            await s.execute(
                select(
                    DigitalSupplierProduct.remote_product_type,
                    DigitalSupplierProduct.remote_requirements,
                )
                .join(DigitalSupplier, DigitalSupplier.id == DigitalSupplierProduct.supplier_id)
                .where(
                    DigitalSupplierProduct.goods_id == int(goods_id),
                    DigitalSupplierProduct.is_enabled.is_(True),
                    DigitalSupplier.is_enabled.is_(True),
                )
            )
        ).first()
    if not row:
        return {"is_supplier": False, "product_type": "account", "quantity_fixed": None}
    ptype, reqs = row
    reqs_dict = reqs if isinstance(reqs, dict) else {}
    q_fix = reqs_dict.get("quantity_fixed")
    if q_fix is None and str(ptype or "").lower() == "slot":
        q_fix = 1
    return {
        "is_supplier": True,
        "product_type": str(ptype or "account").lower(),
        "quantity_fixed": int(q_fix) if q_fix else None,
        "unlimited_stock": bool(reqs_dict.get("unlimited_stock", False)),
    }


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
        # Fetch exact live stock & finalPrice via detail endpoint for mapped Public API v1 products
        if hasattr(adapter, "enrich_mapped_products"):
            async with Database().session() as s_map:
                mapped_sids = {
                    str(sid)
                    for sid in (
                        await s_map.execute(
                            select(DigitalSupplierProduct.remote_service_id).where(
                                DigitalSupplierProduct.supplier_id == supplier_id
                            )
                        )
                    )
                    .scalars()
                    .all()
                    if sid
                }
            if mapped_sids:
                await adapter.enrich_mapped_products(products, mapped_sids)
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
        from bot.misc.brand_icons import match_brand_icon
        from bot.database.methods.read import invalidate_item_cache
        from bot.database.models.main import StoreSettings, WebProductConfig, WebStoreSettings
        from bot.misc.services.avoking_service import apply_rounding

        st_cfg = (await s.execute(select(StoreSettings).limit(1))).scalars().first()
        price_alert_on = bool(getattr(st_cfg, "supplier_price_alert_enabled", True)) if st_cfg else True
        margin_guard_on = bool(getattr(st_cfg, "supplier_margin_guard_enabled", True)) if st_cfg else True
        sup_name_snap = sup.name
        sup_has_tiers = bool(normalize_supplier_markup_tiers(getattr(sup, "price_markup_tiers", None)))

        # Preload AvoKing web settings & per-product fixed JOD configs so cost rises auto-protect AvoKing too!
        web_settings = (await s.execute(select(WebStoreSettings).where(WebStoreSettings.id == 1))).scalar_one_or_none()
        web_fx = Decimal(str(getattr(web_settings, "exchange_rate", None) or Decimal("0.7200")))
        web_round = Decimal(str(getattr(web_settings, "rounding_step", None) or Decimal("0.05")))
        mapped_gids = [int(m.goods_id) for m in mappings if m.goods_id is not None]
        wcfg_map = (
            {
                int(w.goods_id): w
                for w in (
                    await s.execute(select(WebProductConfig).where(WebProductConfig.goods_id.in_(mapped_gids)))
                )
                .scalars()
                .all()
            }
            if mapped_gids
            else {}
        )

        invalidated_names: list[str] = []
        price_alerts: list[dict[str, Any]] = []
        restocked_goods_ids: list[int] = []
        for m in mappings:
            was_in_stock = bool(m.remote_orderable and int(m.remote_stock or 0) > 0)
            remote = prod_by_sid.get(m.remote_service_id)
            if remote is None:
                m.remote_stock = 0
                m.remote_orderable = False
                m.last_synced_at = now
                updated_count += 1
                continue

            old_cost = Decimal(str(m.remote_unit_price)).quantize(Decimal("0.0001")) if m.remote_unit_price is not None else None
            m.remote_name = remote.name[:255]
            m.remote_product_type = (remote.product_type or "account")[:32]
            m.remote_requirements = remote.purchase_requirements or None
            m.remote_unit_price = remote.price
            m.remote_price_tiers = normalize_price_tiers(remote.price_tiers) or None
            m.remote_stock = remote.stock if remote.orderable else 0
            m.remote_orderable = remote.orderable
            m.last_synced_at = now
            updated_count += 1
            if not was_in_stock and bool(m.remote_orderable and int(m.remote_stock or 0) > 0):
                restocked_goods_ids.append(int(m.goods_id))

            goods = await s.get(Goods, m.goods_id)
            if goods:
                changed = False
                old_retail = Decimal(str(goods.price or 0)).quantize(Decimal("0.01"))
                if not str(goods.icon_custom_emoji_id or "").strip().isdigit():
                    auto_eid = match_brand_icon(goods.name, goods.name_en, goods.name_ar)
                    if auto_eid:
                        goods.icon_custom_emoji_id = auto_eid
                        changed = True

                guarded = False
                avk_adjusted_note = ""
                if remote.price is not None and remote.price > 0:
                    cost_increase = (remote.price - old_cost) if (old_cost is not None and old_cost > 0 and remote.price > old_cost) else Decimal("0")

                    # 1. Telegram Retail Price Sync (Auto-Markup + Automatic Cost-Increase Pass-Through on Manual Prices!)
                    if m.auto_price_sync and (m.markup_mode or "percent").lower() != "manual":
                        if sup_has_tiers and old_cost is not None and old_cost > 0:
                            old_t_mode, old_t_val, _ = resolve_supplier_markup_rule(sup, old_cost)
                            cur_m_val = Decimal(str(m.markup_value or 0)).quantize(Decimal("0.01"))
                            if (m.markup_mode or "percent").lower() == old_t_mode and cur_m_val == old_t_val:
                                new_t_mode, new_t_val, _ = resolve_supplier_markup_rule(sup, remote.price)
                                m.markup_mode = new_t_mode
                                m.markup_value = new_t_val
                        new_retail = compute_retail_price(
                            remote.price,
                            m.markup_mode,
                            Decimal(str(m.markup_value or 0)),
                            current_price=old_retail,
                        )
                        if old_retail != new_retail:
                            goods.price = new_retail
                            changed = True
                        new_tiers = compute_retail_tiers(
                            remote.price_tiers,
                            m.markup_mode,
                            Decimal(str(m.markup_value or 0)),
                            base_wholesale_price=remote.price,
                        )
                        if goods.price_tiers != new_tiers:
                            goods.price_tiers = new_tiers
                            changed = True
                    elif cost_increase > 0:
                        # 🛡️ Auto Cost-Rise Pass-Through: EVEN manual/fixed Telegram prices rise with supplier cost!
                        bumped_retail = (old_retail + cost_increase).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                        if margin_guard_on and bumped_retail <= remote.price:
                            g_mode, g_val, _ = resolve_supplier_markup_rule(sup, remote.price)
                            bumped_retail = compute_retail_price(remote.price, g_mode, g_val)
                        if bumped_retail != old_retail:
                            goods.price = bumped_retail
                            if (m.markup_mode or "").lower() == "manual":
                                m.markup_value = bumped_retail
                            guarded = True
                            changed = True
                    elif margin_guard_on and old_retail <= remote.price:
                        # 🛡️ Margin Guard: manual-priced product would now sell at a LOSS — auto-protect margin!
                        g_mode, g_val, _ = resolve_supplier_markup_rule(sup, remote.price)
                        protected_price = compute_retail_price(remote.price, g_mode, g_val)
                        goods.price = protected_price
                        m.markup_value = protected_price if (m.markup_mode or "").lower() == "manual" else g_val
                        guarded = True
                        changed = True

                    # 2. AvoKing Fixed-JOD Price Protection: auto-raise manual fixed JOD prices when supplier cost rises!
                    # (Auto & Custom-% AvoKing products already pull live updated cost/Telegram price automatically!)
                    wcfg = wcfg_map.get(int(goods.id))
                    if wcfg is not None and wcfg.pricing_mode == "fixed_jod" and wcfg.manual_price_jod is not None:
                        old_jod = Decimal(str(wcfg.manual_price_jod)).quantize(Decimal("0.01"))
                        min_safe_jod = apply_rounding(remote.price * web_fx * Decimal("1.10"), web_round)
                        target_jod = old_jod
                        if cost_increase > 0:
                            delta_jod = cost_increase * web_fx
                            cand_jod = apply_rounding(old_jod + delta_jod, web_round)
                            if cand_jod <= old_jod:
                                step_bump = web_round if web_round > 0 else Decimal("0.05")
                                cand_jod = (old_jod + max(delta_jod, step_bump)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                            target_jod = max(cand_jod, min_safe_jod)
                        elif margin_guard_on and old_jod <= (remote.price * web_fx):
                            target_jod = min_safe_jod
                        if target_jod > old_jod:
                            wcfg.manual_price_jod = target_jod
                            avk_adjusted_note = f"{old_jod:.2f} ➜ {target_jod:.2f} JOD"
                            guarded = True

                    # Check for meaningful wholesale price change to notify Admin
                    if old_cost is not None and old_cost > 0 and old_cost != remote.price:
                        diff = remote.price - old_cost
                        pct_delta = (abs(diff) / old_cost) * Decimal("100")
                        if guarded or abs(diff) >= Decimal("0.10") or pct_delta >= Decimal("3.0"):
                            price_alerts.append(
                                {
                                    "name": goods.name,
                                    "old_cost": old_cost.quantize(Decimal("0.01")),
                                    "new_cost": remote.price.quantize(Decimal("0.01")),
                                    "diff": diff,
                                    "pct": pct_delta.quantize(Decimal("0.1")),
                                    "old_retail": old_retail,
                                    "new_retail": Decimal(str(goods.price or 0)).quantize(Decimal("0.01")),
                                    "avk_note": avk_adjusted_note,
                                    "guarded": guarded,
                                    "is_manual": (m.markup_mode or "").lower() == "manual",
                                }
                            )

                if changed:
                    invalidated_names.append(goods.name)

        await s.commit()

    for g_name in invalidated_names:
        try:
            await invalidate_item_cache(g_name)
        except Exception:
            pass

    # Dispatch non-blocking AvoKing Web Push Restock alerts for products that returned in stock
    if restocked_goods_ids:
        try:
            from bot.misc.services.avoking_push import dispatch_avoking_restock_pushes
            await dispatch_avoking_restock_pushes(restocked_goods_ids)
        except Exception as exc:
            logger.warning("AvoKing restock push hook error: %s", exc)

    # Dispatch non-blocking Telegram Admin Alert when supplier wholesale prices change or Margin Guard triggers
    if price_alerts and (price_alert_on or any(a["guarded"] for a in price_alerts)):
        await _send_supplier_price_change_alert(sup_name_snap, price_alerts)

    return True, f"Synced balance (${bal_dto.balance:.2f}) & {updated_count} mapped product(s).", {
        "balance": float(bal_dto.balance),
        "catalog_count": len(products),
        "updated_mappings": updated_count,
        "price_alerts": len(price_alerts),
    }


async def _send_supplier_price_change_alert(supplier_name: str, alerts: list[dict[str, Any]]) -> None:
    """Notify Admin via Telegram when supplier wholesale costs jump/drop or Margin Guard prevents a loss."""
    try:
        from bot.misc.services.bot_runtime import bot_runtime
        from bot.misc.services.growth_service import get_growth_settings

        bot = getattr(bot_runtime, "bot", None)
        if bot is None:
            return

        g_cfg = await get_growth_settings()
        target_chat: int | str | None = None
        if g_cfg and getattr(g_cfg, "admin_alerts_chat_id", None):
            raw_cid = str(g_cfg.admin_alerts_chat_id).strip()
            if raw_cid.lstrip("-").isdigit():
                target_chat = int(raw_cid)
        if target_chat is None and EnvKeys.OWNER_ID:
            target_chat = int(EnvKeys.OWNER_ID)
        if not target_chat:
            return

        has_guard = any(a.get("guarded") for a in alerts)
        hdr = (
            f"🛡️ <b>Margin Guard + تغيّر أسعار المورّد</b> ({html.escape(supplier_name)})"
            if has_guard
            else f"📊 <b>تنبيه تغيّر أسعار الجملة</b> ({html.escape(supplier_name)})"
        )
        lines = [hdr, ""]
        for a in alerts[:12]:
            arrow = "📈" if a["diff"] > 0 else "📉"
            sign = "+" if a["diff"] > 0 else "-"
            guard_tag = "  🛡️ <b>Margin Guard</b>" if a["guarded"] else ""
            avk_suffix = f"  ·  🥑 AvoKing: <b>{html.escape(a['avk_note'])}</b>" if a.get("avk_note") else ""
            lines.append(
                f"{arrow} <b>{html.escape(str(a['name'])[:48])}</b>{guard_tag}\n"
                f"   جملة: <code>${a['old_cost']:.2f}</code> ➜ <code>${a['new_cost']:.2f}</code> ({sign}{a['pct']}%)  ·  "
                f"بيعك: <b>${a['new_retail']:.2f}</b>{avk_suffix}"
            )
        if len(alerts) > 12:
            lines.append(f"\n<i>+ {len(alerts) - 12} منتجات أخرى تغيّر سعرها...</i>")
        await bot.send_message(chat_id=target_chat, text="\n".join(lines)[:4096], parse_mode="HTML")
    except Exception as exc:
        logger.warning("Failed to send supplier price change alert: %s", exc)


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
    use_tiered_rules: bool = False,
    publish_to_avoking: bool = False,
) -> tuple[int, int, str]:
    """Import selected supplier products into local Goods + DigitalSupplierProduct mappings (1-click, zero duplicates)."""
    ok, err, catalog = await fetch_supplier_catalog_cached(supplier_id, force_refresh=False)
    if not ok:
        return 0, 0, err

    # Enrich exact per-item stock & finalPrice on import for detail-based suppliers (e.g. Public API v1)
    target_sids = {str(x) for x in service_ids if str(x).strip()}
    if target_sids:
        async with Database().session() as s_ad:
            sup_ad_obj = await s_ad.get(DigitalSupplier, supplier_id)
            if sup_ad_obj is not None:
                ad_inst = build_supplier_adapter(sup_ad_obj)
                if hasattr(ad_inst, "enrich_mapped_products"):
                    await ad_inst.enrich_mapped_products(catalog, target_sids)

    by_sid = {p.service_id: p for p in catalog}
    now = datetime.now(timezone.utc)
    imported = 0
    skipped = 0

    async with Database().session() as s:
        sup_obj = await s.get(DigitalSupplier, supplier_id)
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
            from bot.misc.brand_icons import match_brand_icon

            eff_mode = markup_mode
            eff_val = markup_value
            if use_tiered_rules and sup_obj is not None:
                eff_mode, eff_val, _ = resolve_supplier_markup_rule(sup_obj, p.price)

            base_name = p.name.strip()[:92]
            auto_icon = match_brand_icon(base_name)
            retail = compute_retail_price(p.price, eff_mode, eff_val)
            retail_tiers = compute_retail_tiers(
                p.price_tiers,
                eff_mode,
                eff_val,
                base_wholesale_price=p.price,
            )
            is_intake_product = p.product_type in ("slot", "upgrade_account")
            target_fulfillment = "manual" if is_intake_product else "instant"
            default_desc = (
                (
                    "📧 Automated Email Invite / Activation\n"
                    "🛡️ Enter your email at checkout — your workspace invite or upgrade is dispatched automatically!"
                )
                if p.product_type == "slot"
                else (
                    "⬆️ Automated Account Upgrade\n"
                    "🛡️ Enter your account details at checkout — processed swiftly with full wallet protection."
                )
                if p.product_type == "upgrade_account"
                else (
                    "⚡ Instant Auto-Delivery\n"
                    "🛡️ Verified Digital Product — delivered immediately after payment."
                )
            )
            desc = p.description if p.description else default_desc

            # Reuse a previously disabled unlinked Goods with the same name instead of creating "(2)" duplicates!
            existing_g = goods_by_name.get(base_name)
            if existing_g and not existing_g.is_enabled and existing_g.id not in mapped_goods_ids:
                existing_g.price = retail
                existing_g.price_tiers = retail_tiers
                existing_g.category_id = category_id
                existing_g.fulfillment_mode = target_fulfillment
                if is_intake_product and not existing_g.fulfillment_eta_minutes:
                    existing_g.fulfillment_eta_minutes = 15 if p.product_type == "slot" else 30
                existing_g.is_enabled = True
                if not str(existing_g.icon_custom_emoji_id or "").strip().isdigit() and auto_icon:
                    existing_g.icon_custom_emoji_id = auto_icon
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
                    fulfillment_mode=target_fulfillment,
                    fulfillment_eta_minutes=(15 if p.product_type == "slot" else 30) if is_intake_product else None,
                    is_enabled=True,
                    button_style="auto",
                    icon_custom_emoji_id=auto_icon,
                )
                s.add(goods)
                await s.flush()
                goods_by_name[final_name] = goods

            if is_intake_product:
                await ensure_supplier_product_customer_fields(s, goods.id, p.product_type)

            mapping = DigitalSupplierProduct(
                goods_id=goods.id,
                supplier_id=supplier_id,
                remote_service_id=p.service_id,
                remote_name=p.name[:255],
                remote_product_type=(p.product_type or "account")[:32],
                remote_requirements=p.purchase_requirements or None,
                remote_unit_price=p.price,
                remote_price_tiers=normalize_price_tiers(p.price_tiers) or None,
                remote_stock=p.stock if p.orderable else 0,
                remote_orderable=p.orderable,
                markup_mode=eff_mode if eff_mode in ("percent", "fixed", "manual") else "percent",
                markup_value=eff_val,
                auto_price_sync=auto_price_sync,
                is_enabled=True,
                last_synced_at=now,
            )
            s.add(mapping)
            # Explicitly control whether newly imported API items appear on AvoKing Storefront immediately
            from bot.database.models.main import WebProductConfig

            wcfg_existing = (
                await s.execute(select(WebProductConfig).where(WebProductConfig.goods_id == goods.id))
            ).scalar_one_or_none()
            if wcfg_existing is None:
                s.add(WebProductConfig(goods_id=goods.id, is_visible=bool(publish_to_avoking)))
            else:
                wcfg_existing.is_visible = bool(publish_to_avoking)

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


async def poll_processing_supplier_orders() -> tuple[int, int]:
    """Poll asynchronous supplier orders (catalog slots & account upgrades) and auto-complete or auto-refund."""
    from bot.misc.services.bot_runtime import bot_runtime
    from bot.database.methods.read import invalidate_user_cache

    async with Database().session() as s:
        pending_rows = (
            await s.execute(
                select(DigitalSupplierOrder, DigitalSupplier)
                .join(DigitalSupplier, DigitalSupplier.id == DigitalSupplierOrder.supplier_id)
                .where(
                    DigitalSupplierOrder.status == "processing",
                    DigitalSupplierOrder.remote_order_id.isnot(None),
                    DigitalSupplier.is_enabled.is_(True),
                )
                .order_by(DigitalSupplierOrder.id.asc())
                .limit(12)
            )
        ).all()

    if not pending_rows:
        return 0, 0

    completed_cnt = 0
    refunded_cnt = 0
    bot = getattr(bot_runtime, "bot", None)

    for dso, sup in pending_rows:
        adapter = build_supplier_adapter(sup)
        try:
            st = await adapter.get_order_status(str(dso.remote_order_id or ""))
        except Exception as exc:
            logger.warning("poll_processing_supplier_orders error for DSO #%s: %s", dso.id, exc)
            st = None
        if st is None or not st.ok:
            await asyncio.sleep(0.4)
            continue

        remote_st = (st.status or "").lower()
        now = datetime.now(timezone.utc)

        if remote_st in ("completed", "delivered", "done", "invited"):
            order_public_id = ""
            prod_name = "Digital Product"
            order_total = Decimal("0.00")
            order_currency = "USD"
            buyer_id = int(dso.user_id)
            order_id_val = dso.order_id
            goods_id_val = dso.goods_id
            qty_val = int(dso.quantity or 1)
            buyer_locale = "en"
            buyer_fname = None
            buyer_uname = None

            async with Database().session() as s2:
                row_locked = (
                    await s2.execute(
                        select(DigitalSupplierOrder)
                        .where(DigitalSupplierOrder.id == dso.id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if not row_locked or row_locked.status != "processing":
                    continue

                row_locked.status = "completed"
                order = await s2.get(Order, row_locked.order_id) if row_locked.order_id else None
                u = await s2.get(User, buyer_id)
                if u:
                    buyer_locale = (u.language_code or "en").lower()
                    buyer_fname = u.first_name
                    buyer_uname = u.telegram_username

                if order:
                    order_public_id = order.public_id
                    order_total = Decimal(str(order.total or 0))
                    order_currency = order.currency or "USD"
                    order.status = "completed"
                    order.completed_at = now

                    oi = (
                        await s2.execute(select(OrderItem).where(OrderItem.order_id == order.id).limit(1))
                    ).scalar_one_or_none()
                    if oi:
                        prod_name = oi.product_name_snapshot or prod_name
                        oi.fulfillment_status = "delivered"
                        oi.completed_at = now
                        job = (
                            await s2.execute(
                                select(ManualFulfillmentJob).where(ManualFulfillmentJob.order_item_id == oi.id).limit(1)
                            )
                        ).scalar_one_or_none()
                        if job and job.status not in ("completed", "cancelled", "refunded"):
                            job.status = "completed"
                            job.completed_at = now

                        # Release referral earning hold clock now that order is completed
                        ref_rows = list(
                            (
                                await s2.execute(
                                    select(ReferralEarnings).where(
                                        ReferralEarnings.order_item_id == oi.id,
                                        ReferralEarnings.status == "pending",
                                        ReferralEarnings.ready_at.is_(None),
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        hold_ready = now + timedelta(hours=EnvKeys.REFERRAL_HOLD_HOURS)
                        for r_e in ref_rows:
                            r_e.ready_at = hold_ready

                        existing_bg = (
                            await s2.execute(select(BoughtGoods.id).where(BoughtGoods.order_id == order.id).limit(1))
                        ).scalar_one_or_none()
                        if not existing_bg:
                            delivered_val = (
                                "\n".join(st.delivered_items)
                                if st.delivered_items
                                else (
                                    f"✅ Order Completed & Activated!\n"
                                    f"Product: {prod_name}\n"
                                    f"Please check your email / account."
                                )
                            )
                            s2.add(
                                BoughtGoods(
                                    name=prod_name[:100],
                                    value=delivered_val,
                                    price=(order_total / Decimal(max(1, qty_val))).quantize(Decimal("0.01")),
                                    buyer_id=buyer_id,
                                    bought_datetime=now,
                                    unique_id=uuid4().int >> 65,
                                    order_id=order.id,
                                    order_item_id=oi.id,
                                )
                            )
                await s2.commit()

            completed_cnt += 1
            if bot is not None:
                is_ar = buyer_locale == "ar"
                from aiogram.enums import ButtonStyle
                from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="📄 عرض الطلب" if is_ar else "📄 View Order",
                                callback_data=f"orders:view:{order_id_val}" if order_id_val else "orders:list:0",
                                style=ButtonStyle.PRIMARY,
                            ),
                            InlineKeyboardButton(
                                text="🆘 الدعم" if is_ar else "🆘 Support",
                                callback_data=f"support_order:{order_public_id}" if order_public_id else "support_center",
                            ),
                        ]
                    ]
                )
                dm_text = (
                    f"🎉 <b>تم تنفيذ وتفعيل طلبك بنجاح!</b>\n\n"
                    f"🧾 <b>رقم الطلب:</b> <code>{html.escape(order_public_id)}</code>\n"
                    f"📦 <b>المنتج:</b> {html.escape(prod_name)}\n\n"
                    f"📬 يرجى تفقد بريدك الإلكتروني أو حسابك (بما في ذلك مجلد الرسائل غير المرغوب فيها Spam)!"
                    if is_ar
                    else f"🎉 <b>Your Order Has Been Activated!</b>\n\n"
                    f"🧾 <b>Order ID:</b> <code>{html.escape(order_public_id)}</code>\n"
                    f"📦 <b>Product:</b> {html.escape(prod_name)}\n\n"
                    f"📬 Please check your email inbox (including Spam) or your upgraded account!"
                )
                try:
                    await bot.send_message(chat_id=buyer_id, text=dm_text, reply_markup=kb, parse_mode="HTML")
                except Exception as exc:
                    logger.warning("Failed to notify buyer %s on async supplier completion: %s", buyer_id, exc)

                try:
                    from bot.misc.services.growth_service import process_completed_order_growth
                    await process_completed_order_growth(
                        bot,
                        user_id=buyer_id,
                        order_id=order_id_val,
                        paid_amount=order_total,
                        item_id=goods_id_val,
                        product_name=prod_name,
                        quantity=qty_val,
                        currency=order_currency,
                        payment_label="Automated Activation",
                        buyer_first_name=buyer_fname,
                        buyer_username=buyer_uname,
                    )
                except Exception as exc:
                    logger.warning("Growth processing failed on async supplier completion: %s", exc)

        elif remote_st in ("cancelled", "canceled", "failed", "refunded", "rejected"):
            order_public_id = ""
            prod_name = "Digital Product"
            refund_amt = Decimal("0.00")
            buyer_id = int(dso.user_id)
            buyer_locale = "en"

            async with Database().session() as s2:
                row_locked = (
                    await s2.execute(
                        select(DigitalSupplierOrder)
                        .where(DigitalSupplierOrder.id == dso.id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if not row_locked or row_locked.status != "processing":
                    continue

                row_locked.status = "refunded"
                row_locked.error_message = f"Supplier order status: {remote_st}"
                row_locked.supplier_cost = Decimal("0.0000")
                row_locked.net_profit = Decimal("0.0000")

                order = await s2.get(Order, row_locked.order_id) if row_locked.order_id else None
                u = (
                    await s2.execute(select(User).where(User.telegram_id == buyer_id).with_for_update())
                ).scalar_one_or_none()
                if u:
                    buyer_locale = (u.language_code or "en").lower()

                if order and order.status != "refunded":
                    order_public_id = order.public_id
                    refund_amt = Decimal(str(order.total or row_locked.retail_total or 0)).quantize(Decimal("0.01"))
                    order.status = "refunded"
                    oi = (
                        await s2.execute(select(OrderItem).where(OrderItem.order_id == order.id).limit(1))
                    ).scalar_one_or_none()
                    if oi:
                        prod_name = oi.product_name_snapshot or prod_name
                        oi.fulfillment_status = "refunded"
                        job = (
                            await s2.execute(
                                select(ManualFulfillmentJob).where(ManualFulfillmentJob.order_item_id == oi.id).limit(1)
                            )
                        ).scalar_one_or_none()
                        if job:
                            job.status = "cancelled"
                    if u and refund_amt > 0:
                        u.balance += refund_amt
                        s2.add(
                            Operations(
                                user_id=buyer_id,
                                operation_value=float(refund_amt),
                                operation_time=now,
                            )
                        )
                await s2.commit()

            refunded_cnt += 1
            try:
                await invalidate_user_cache(buyer_id)
            except Exception:
                pass

            if bot is not None and refund_amt > 0:
                is_ar = buyer_locale == "ar"
                dm_ref = (
                    f"↩️ <b>تم استرداد مبلغ طلبك بالكامل لمحفظتك</b>\n\n"
                    f"🧾 <b>رقم الطلب:</b> <code>{html.escape(order_public_id)}</code>\n"
                    f"📦 <b>المنتج:</b> {html.escape(prod_name)}\n"
                    f"💰 <b>المبلغ المسترد:</b> <code>${refund_amt:.2f}</code>\n\n"
                    f"نعتذر عن تعذر إتمام التفعيل حالياً؛ رصيدك محفوظ بالكامل بمحفظتك."
                    if is_ar
                    else f"↩️ <b>Your Order Was Automatically Refunded</b>\n\n"
                    f"🧾 <b>Order ID:</b> <code>{html.escape(order_public_id)}</code>\n"
                    f"📦 <b>Product:</b> {html.escape(prod_name)}\n"
                    f"💰 <b>Refunded to Wallet:</b> <code>${refund_amt:.2f}</code>\n\n"
                    f"We're sorry this activation couldn't be completed right now — your full balance has been safely returned."
                )
                try:
                    await bot.send_message(chat_id=buyer_id, text=dm_ref, parse_mode="HTML")
                except Exception:
                    pass

            await notify_owner_supplier_issue(
                supplier_name=sup.name,
                product_name=prod_name,
                quantity=int(dso.quantity or 1),
                error_text=f"Async remote order {dso.remote_order_id} ended with status '{remote_st}'",
                user_id=buyer_id,
                refunded_amount=refund_amt,
            )

        await asyncio.sleep(0.5)

    return completed_cnt, refunded_cnt
