"""Web Admin: 🌐 Digital Suppliers Hub (Multi-Supplier API Dropshipping, 1-Click Product Import & Profit Ledger)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import secrets
import time
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    Categories,
    DigitalSupplier,
    DigitalSupplierOrder,
    DigitalSupplierProduct,
    Goods,
    Permission,
    User,
)
from bot.misc.services.digital_supplier_service import (
    compute_retail_price,
    encrypt_supplier_api_key,
    fetch_supplier_catalog_cached,
    import_supplier_products,
    normalize_base_url,
    normalize_supplier_markup_tiers,
    notify_supplier_waiting_customers,
    remove_or_disable_supplier_goods,
    resolve_supplier_markup_rule,
    sync_supplier_and_products,
)


def _generate_csrf(request: Request) -> str:
    existing = request.session.get("suppliers_csrf")
    issued_at = request.session.get("suppliers_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["suppliers_csrf"] = token
    request.session["suppliers_csrf_at"] = time.time()
    return token


def _verify_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("suppliers_csrf")
    issued_at = request.session.get("suppliers_csrf_at", 0)
    return bool(
        expected
        and submitted
        and (time.time() - issued_at) <= 3600
        and secrets.compare_digest(expected, submitted)
    )


async def _get_admin_permissions(request: Request) -> tuple[Optional[int], int]:
    user_id = request.session.get("authenticated_user_id")
    if not user_id:
        return None, 0
    async with Database().session() as session:
        user = await session.get(User, int(user_id), options=[selectinload(User.role)])
        if not user or not user.role:
            return int(user_id), 0
        return int(user_id), int(user.role.permissions or 0)


def _has_perm(perms: int, required: int) -> bool:
    return (perms & required) == required


def _parse_dec(raw: Optional[str], default: Decimal) -> Decimal:
    try:
        return Decimal(str(raw or "").strip())
    except (InvalidOperation, ValueError):
        return default


def _safe_return_url(raw: Optional[str], fallback: str = "/admin/suppliers-center") -> str:
    val = str(raw or "").strip()
    if val.startswith("/admin/suppliers-center") or val.startswith("/admin/goods"):
        return val
    return fallback


_KNOWN_BRAND_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("ChatGPT", ("chatgpt", "openai", "gpt plus", "gpt pro", "gpt business", "gpt team")),
    ("Gemini", ("gemini", "google ai", "google one", "veo")),
    ("Claude", ("claude", "anthropic")),
    ("CapCut", ("capcut",)),
    ("Canva", ("canva",)),
    ("Cursor", ("cursor",)),
    ("Perplexity", ("perplexity",)),
    ("Grok", ("grok", "supergrok")),
    ("Midjourney", ("midjourney",)),
    ("Netflix", ("netflix",)),
    ("YouTube", ("youtube",)),
    ("Spotify", ("spotify",)),
    ("Adobe", ("adobe", "photoshop", "lightroom", "premiere", "creative cloud")),
    ("Microsoft", ("microsoft", "office 365", "microsoft 365", "copilot", "windows")),
    ("VPN", ("vpn", "nordvpn", "expressvpn", "surfshark", "hma", "pia", "cyberghost", "mullvad")),
    ("GitHub", ("github",)),
    ("Telegram", ("telegram",)),
    ("Discord", ("discord", "nitro")),
    ("Streaming", ("disney", "prime video", "amazon prime", "hulu", "crunchyroll", "hbomax", "paramount")),
    ("Duolingo", ("duolingo",)),
    ("Grammarly", ("grammarly", "quillbot")),
    ("ElevenLabs", ("elevenlabs", "eleven labs")),
    ("Runway", ("runway", "kling", "hailuo", "suno", "udio", "luma", "heygen")),
    ("Notion", ("notion",)),
    ("Figma", ("figma",)),
    ("Freepik", ("freepik", "envato", "shutterstock")),
    ("LinkedIn", ("linkedin",)),
    ("TradingView", ("tradingview",)),
    ("Apple / iCloud", ("icloud", "apple tv", "apple music", "apple one")),
    ("DeepSeek", ("deepseek",)),
    ("Windsurf", ("windsurf", "bolt", "lovable", "replit")),
    ("Antigravity", ("antigravity",)),
    ("Coursera / Study", ("coursera", "udemy", "skillshare", "chegg", "scribd", "turnitin", "elsa")),
    ("Zoom", ("zoom",)),
    ("Mail / Gmail", ("gmail", "googlemail", "outlook", "hotmail", "proton")),
]


def _extract_catalog_brand_chips(catalog: list) -> list[dict]:
    """Auto-detect top brands/groups from any supplier's product names for 1-click Smart Brand Filtering."""
    import re

    counts: dict[str, dict] = {}
    matched_indices: set[int] = set()

    for idx, p in enumerate(catalog):
        name_l = str(getattr(p, "name", "") or "").lower()
        in_stock = bool(getattr(p, "orderable", False) and int(getattr(p, "stock", 0) or 0) > 0)
        for label, keywords in _KNOWN_BRAND_PATTERNS:
            if any(kw in name_l for kw in keywords):
                entry = counts.setdefault(label, {"label": label, "keywords": "|".join(keywords), "total": 0, "instock": 0})
                entry["total"] += 1
                if in_stock:
                    entry["instock"] += 1
                matched_indices.add(idx)

    # Also auto-discover frequent leading tokens (>= 3 items) not covered by known brands
    stop_words = {
        "the", "pro", "plus", "vip", "new", "hot", "free", "account", "slot", "upgrade",
        "private", "shared", "month", "months", "year", "day", "days", "1m", "3m", "6m", "12m",
        "key", "code", "gift", "card", "plan", "team", "business", "personal", "family",
    }
    extra_tokens: dict[str, dict] = {}
    for idx, p in enumerate(catalog):
        if idx in matched_indices:
            continue
        raw_name = str(getattr(p, "name", "") or "")
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9+.-]{2,20}", raw_name)
        in_stock = bool(getattr(p, "orderable", False) and int(getattr(p, "stock", 0) or 0) > 0)
        for tok in tokens[:2]:
            tl = tok.lower()
            if tl in stop_words:
                continue
            entry = extra_tokens.setdefault(tl, {"label": tok.title(), "keywords": tl, "total": 0, "instock": 0})
            entry["total"] += 1
            if in_stock:
                entry["instock"] += 1
            break

    for entry in extra_tokens.values():
        if entry["total"] >= 3 and entry["label"] not in counts:
            counts[entry["label"]] = entry

    chips = sorted(counts.values(), key=lambda x: (-x["instock"], -x["total"], x["label"]))
    return chips[:22]


class SuppliersCenterView(BaseView):
    """Visible sidebar entry for Digital Suppliers Hub (GET only)."""

    name = "Digital Suppliers"
    icon = "fa-solid fa-boxes-packing"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/suppliers-center", methods=["GET"])
    async def suppliers_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        async with Database().session() as s:
            suppliers = list((await s.execute(select(DigitalSupplier).order_by(DigitalSupplier.id.asc()))).scalars().all())
            mappings = list((await s.execute(select(DigitalSupplierProduct).order_by(DigitalSupplierProduct.id.desc()))).scalars().all())
            goods = list((await s.execute(select(Goods).order_by(Goods.name.asc()))).scalars().all())
            categories = list((await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.name.asc()))).scalars().all())
            orders = list((await s.execute(select(DigitalSupplierOrder).order_by(DigitalSupplierOrder.id.desc()).limit(40))).scalars().all())
            from bot.database.models.main import StoreSettings
            store_cfg = (await s.execute(select(StoreSettings).limit(1))).scalars().first()

            profit_sum = (
                await s.execute(
                    select(func.coalesce(func.sum(DigitalSupplierOrder.net_profit), 0)).where(
                        DigitalSupplierOrder.status == "completed"
                    )
                )
            ).scalar() or Decimal("0.00")
            completed_cnt = int(
                (
                    await s.execute(
                        select(func.count(DigitalSupplierOrder.id)).where(
                            DigitalSupplierOrder.status == "completed"
                        )
                    )
                ).scalar()
                or 0
            )
            waiting_rows = (
                await s.execute(
                    select(DigitalSupplierOrder.supplier_id, DigitalSupplierOrder.user_id).where(
                        DigitalSupplierOrder.status == "refunded",
                        DigitalSupplierOrder.notified_waiting.is_(False),
                    )
                )
            ).all()

        waiting_by_supplier: dict[int, int] = {}
        seen_pairs: set[tuple[int, int]] = set()
        for sid, uid in waiting_rows:
            if sid is not None and (sid, uid) not in seen_pairs:
                seen_pairs.add((sid, uid))
                waiting_by_supplier[sid] = waiting_by_supplier.get(sid, 0) + 1

        goods_map = {g.id: g for g in goods}
        sup_map = {p.id: p for p in suppliers}
        cat_map = {c.id: c for c in categories}

        mapped_rows = []
        sup_mapped_counts: dict[int, int] = {}
        for m in mappings:
            g = goods_map.get(m.goods_id)
            sp = sup_map.get(m.supplier_id)
            cat = cat_map.get(g.category_id) if (g and g.category_id) else None
            if m.supplier_id is not None:
                sup_mapped_counts[m.supplier_id] = sup_mapped_counts.get(m.supplier_id, 0) + 1
            wholesale = Decimal(str(m.remote_unit_price or 0)).quantize(Decimal("0.01"))
            retail = Decimal(str(g.price or 0)).quantize(Decimal("0.01")) if g else Decimal("0.00")
            unit_profit = (retail - wholesale).quantize(Decimal("0.01"))
            is_in_stock = bool(m.remote_orderable and int(m.remote_stock or 0) > 0)
            is_unlim = bool(
                m.remote_orderable
                and isinstance(m.remote_requirements, dict)
                and m.remote_requirements.get("unlimited_stock")
            )
            eff_stock = 999999 if is_unlim else (int(m.remote_stock or 0) if is_in_stock else 0)
            sup_def_pct = (
                Decimal(str(sp.default_markup_percent or 0)).quantize(Decimal("0.01"))
                if sp
                else Decimal("0.00")
            )
            m_val_q = Decimal(str(m.markup_value or 0)).quantize(Decimal("0.01"))
            exp_mode, exp_val, _ = resolve_supplier_markup_rule(sp, wholesale if wholesale > 0 else None)
            is_custom = bool(
                sp and (str(m.markup_mode or "percent").lower() != exp_mode or m_val_q != exp_val)
            )
            mapped_rows.append(
                {
                    "mapping": m,
                    "goods": g,
                    "supplier": sp,
                    "category": cat,
                    "is_in_stock": is_in_stock,
                    "eff_stock": eff_stock,
                    "is_custom": is_custom,
                    "wholesale": wholesale,
                    "retail": retail,
                    "unit_profit": unit_profit,
                }
            )

        return await self.templates.TemplateResponse(
            request,
            "admin/suppliers_center.html",
            {
                "csrf_token": _generate_csrf(request),
                "suppliers": suppliers,
                "categories": categories,
                "sup_mapped_counts": sup_mapped_counts,
                "mapped_rows": mapped_rows,
                "orders": orders,
                "goods_map": goods_map,
                "sup_map": sup_map,
                "waiting_by_supplier": waiting_by_supplier,
                "margin_guard_on": bool(getattr(store_cfg, "supplier_margin_guard_enabled", True)) if store_cfg else True,
                "price_alert_on": bool(getattr(store_cfg, "supplier_price_alert_enabled", True)) if store_cfg else True,
                "sup_tiers_map": {sp.id: normalize_supplier_markup_tiers(getattr(sp, "price_markup_tiers", None)) for sp in suppliers},
                "kpis": {
                    "suppliers": len(suppliers),
                    "mapped": len(mappings),
                    "completed_orders": completed_cnt,
                    "net_profit": Decimal(str(profit_sum)).quantize(Decimal("0.01")),
                },
                "error": request.session.pop("sup_error", None),
                "success": request.session.pop("sup_success", None),
            },
        )


class SuppliersActionView(BaseView):
    """Hidden BaseView for Digital Suppliers POST & Import endpoints."""

    name = "Digital Supplier Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/suppliers-center/save-supplier", methods=["POST"])
    async def save_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        raw_id = str(form.get("supplier_id") or "").strip()
        name = str(form.get("name") or "").strip()[:120]
        adapter_type = str(form.get("adapter_type") or "warzone_v1").strip()
        if adapter_type not in ("warzone_v1", "generic_rest_v1", "telegram_buyer_v2", "public_api_v1", "prodseller_v1"):
            adapter_type = "warzone_v1"
        base_url = normalize_base_url(str(form.get("base_url") or ""))
        plain_key = str(form.get("api_key") or "").strip()
        default_hdr = "x-buyer-key" if adapter_type == "telegram_buyer_v2" else "X-API-Key"
        auth_header = str(form.get("auth_header") or default_hdr).strip()[:64] or default_hdr
        markup_pct = max(Decimal("0"), _parse_dec(form.get("default_markup_percent"), Decimal("25.00")))
        fixed_markup = max(Decimal("0"), _parse_dec(form.get("default_fixed_markup"), Decimal("0.00")))
        auto_sync = str(form.get("auto_sync_enabled") or "") in ("1", "true", "on")

        if not name:
            request.session["sup_error"] = "Supplier name is required."
            return RedirectResponse("/admin/suppliers-center", status_code=303)

        from bot.misc.validators import validate_outbound_auth_header, validate_safe_outbound_url

        try:
            validate_safe_outbound_url(base_url, require_dns_resolution=False)
            auth_header = validate_outbound_auth_header(auth_header)
        except ValueError as exc:
            request.session["sup_error"] = f"Invalid supplier configuration: {exc}"
            return RedirectResponse("/admin/suppliers-center", status_code=303)

        async with Database().session() as s:
            if raw_id.isdigit():
                sup = await s.get(DigitalSupplier, int(raw_id))
                if not sup:
                    request.session["sup_error"] = "Supplier not found."
                    return RedirectResponse("/admin/suppliers-center", status_code=303)
                sup.name = name
                sup.adapter_type = adapter_type
                sup.base_url = base_url
                sup.auth_header = auth_header
                sup.default_markup_percent = markup_pct
                sup.default_fixed_markup = fixed_markup
                sup.auto_sync_enabled = auto_sync
                if plain_key:
                    sup.api_key_encrypted = encrypt_supplier_api_key(plain_key)
                await s.commit()
                saved_id = sup.id
            else:
                if not plain_key:
                    request.session["sup_error"] = "API Key is required when connecting a new supplier."
                    return RedirectResponse("/admin/suppliers-center", status_code=303)
                sup = DigitalSupplier(
                    name=name,
                    adapter_type=adapter_type,
                    base_url=base_url,
                    api_key_encrypted=encrypt_supplier_api_key(plain_key),
                    auth_header=auth_header,
                    is_enabled=True,
                    default_markup_percent=markup_pct,
                    default_fixed_markup=fixed_markup,
                    auto_sync_enabled=auto_sync,
                )
                s.add(sup)
                await s.commit()
                saved_id = sup.id

        ok, msg, _ = await sync_supplier_and_products(saved_id)
        await log_audit("digital_supplier_saved", user_id=user_id, resource_id=saved_id, details=f"name={name}, sync_ok={ok}")
        if ok:
            request.session["sup_success"] = f"Supplier '{name}' saved & connected! {msg}"
        else:
            request.session["sup_error"] = f"Supplier '{name}' saved, but connection check failed: {msg}"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/sync", methods=["POST"])
    async def sync_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if not raw_id.isdigit():
            return RedirectResponse("/admin/suppliers-center", status_code=303)
        ok, msg, _ = await sync_supplier_and_products(int(raw_id))
        if ok:
            request.session["sup_success"] = msg
        else:
            request.session["sup_error"] = f"Sync failed: {msg}"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/update-markup", methods=["POST"])
    async def update_supplier_markup_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        new_pct = max(Decimal("0"), _parse_dec(form.get("default_markup_percent"), Decimal("25.00"))).quantize(Decimal("0.01"))
        apply_scope = str(form.get("apply_scope") or "").strip().lower()
        if apply_scope not in ("default_only", "all", "new_only"):
            apply_all = str(form.get("apply_to_all") or "") in ("1", "true", "on")
            apply_scope = "default_only" if apply_all else "new_only"
        ret_url = _safe_return_url(form.get("return_url"), "/admin/suppliers-center")

        if raw_id.isdigit():
            sid = int(raw_id)
            updated_prods = 0
            preserved_custom = 0
            async with Database().session() as s:
                sup = await s.get(DigitalSupplier, sid)
                if sup:
                    old_default_pct = Decimal(str(sup.default_markup_percent or 0)).quantize(Decimal("0.01"))
                    sup.default_markup_percent = new_pct
                    recalc_names: list[str] = []
                    if apply_scope in ("default_only", "all"):
                        mappings = list(
                            (
                                await s.execute(
                                    select(DigitalSupplierProduct).where(DigitalSupplierProduct.supplier_id == sid)
                                )
                            )
                            .scalars()
                            .all()
                        )
                        from bot.misc.pricing import compute_retail_tiers
                        from bot.database.methods.read import invalidate_item_cache
                        for m in mappings:
                            m_mode = str(m.markup_mode or "percent").lower()
                            m_val_q = Decimal(str(m.markup_value or 0)).quantize(Decimal("0.01"))
                            is_custom_row = (m_mode != "percent") or (m_val_q != old_default_pct)
                            if apply_scope == "default_only" and is_custom_row:
                                preserved_custom += 1
                                continue
                            m.markup_mode = "percent"
                            m.markup_value = new_pct
                            m.auto_price_sync = True
                            if m.remote_unit_price is not None and m.remote_unit_price > 0:
                                g = await s.get(Goods, m.goods_id)
                                if g:
                                    g.price = compute_retail_price(
                                        Decimal(str(m.remote_unit_price)),
                                        "percent",
                                        new_pct,
                                    )
                                    if m.remote_price_tiers:
                                        g.price_tiers = compute_retail_tiers(
                                            m.remote_price_tiers,
                                            "percent",
                                            new_pct,
                                            base_wholesale_price=Decimal(str(m.remote_unit_price)),
                                        )
                                    recalc_names.append(g.name)
                            updated_prods += 1
                    await s.commit()
                    if recalc_names:
                        from bot.database.methods.read import invalidate_item_cache
                        for g_name in recalc_names:
                            try:
                                await invalidate_item_cache(g_name)
                            except Exception:
                                pass
                    if apply_scope == "default_only":
                        keep_note = f" (🛡️ kept {preserved_custom} custom-priced product(s) untouched!)" if preserved_custom else "!"
                        request.session["sup_success"] = (
                            f"Default margin for '{sup.name}' updated to +{new_pct}% · recalculated {updated_prods} default-linked product(s){keep_note}"
                        )
                    elif apply_scope == "all":
                        request.session["sup_success"] = (
                            f"Default margin for '{sup.name}' updated to +{new_pct}% · overwritten ALL {updated_prods} product(s)!"
                        )
                    else:
                        request.session["sup_success"] = (
                            f"Default margin for '{sup.name}' set to +{new_pct}% for future imports only (existing products untouched)."
                        )
        return RedirectResponse(ret_url, status_code=303)

    @expose("/suppliers-center/save-price-tiers", methods=["POST"])
    async def save_price_tiers_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        raw_id = str(form.get("supplier_id") or "")
        apply_scope = str(form.get("apply_scope") or "default_only").strip().lower()
        if apply_scope not in ("default_only", "all", "new_only"):
            apply_scope = "default_only"
        ret_url = _safe_return_url(form.get("return_url"), "/admin/suppliers-center")

        raw_tiers_json = str(form.get("price_markup_tiers_json") or "[]").strip()
        tiers = normalize_supplier_markup_tiers(raw_tiers_json)

        if raw_id.isdigit():
            sid = int(raw_id)
            updated_prods = 0
            preserved_custom = 0
            recalc_names: list[str] = []
            async with Database().session() as s:
                sup = await s.get(DigitalSupplier, sid)
                if sup:
                    old_tiers = normalize_supplier_markup_tiers(getattr(sup, "price_markup_tiers", None))
                    old_def_pct = Decimal(str(sup.default_markup_percent or 0)).quantize(Decimal("0.01"))
                    sup.price_markup_tiers = tiers if tiers else None
                    if apply_scope in ("default_only", "all"):
                        mappings = list(
                            (
                                await s.execute(
                                    select(DigitalSupplierProduct).where(DigitalSupplierProduct.supplier_id == sid)
                                )
                            )
                            .scalars()
                            .all()
                        )
                        from bot.misc.pricing import compute_retail_tiers

                        for m in mappings:
                            w_cost = Decimal(str(m.remote_unit_price or 0))
                            if w_cost <= 0:
                                continue
                            m_mode = str(m.markup_mode or "percent").lower()
                            m_val_q = Decimal(str(m.markup_value or 0)).quantize(Decimal("0.01"))
                            # Check whether row matched old default OR old tier
                            matched_old = (m_mode == "percent" and m_val_q == old_def_pct)
                            if not matched_old and old_tiers:
                                for idx_t, ot in enumerate(old_tiers):
                                    lo = Decimal(str(ot["min_cost"]))
                                    hi = Decimal(str(ot["max_cost"])) if ot.get("max_cost") is not None else None
                                    if w_cost >= lo and (hi is None or (w_cost <= hi if idx_t == len(old_tiers) - 1 else w_cost < hi)):
                                        if m_mode == ot["markup_mode"] and m_val_q == Decimal(str(ot["markup_value"])).quantize(Decimal("0.01")):
                                            matched_old = True
                                        break
                            if apply_scope == "default_only" and not matched_old:
                                preserved_custom += 1
                                continue
                            new_mode, new_val, _ = resolve_supplier_markup_rule(sup, w_cost)
                            m.markup_mode = new_mode
                            m.markup_value = new_val
                            m.auto_price_sync = True
                            g = await s.get(Goods, m.goods_id)
                            if g:
                                g.price = compute_retail_price(w_cost, new_mode, new_val)
                                if m.remote_price_tiers:
                                    g.price_tiers = compute_retail_tiers(
                                        m.remote_price_tiers,
                                        new_mode,
                                        new_val,
                                        base_wholesale_price=w_cost,
                                    )
                                recalc_names.append(g.name)
                            updated_prods += 1
                    await s.commit()
                    if recalc_names:
                        from bot.database.methods.read import invalidate_item_cache
                        for gn in recalc_names:
                            try:
                                await invalidate_item_cache(gn)
                            except Exception:
                                pass
                    await log_audit("digital_supplier_tiers_saved", user_id=user_id, resource_id=sid, details=f"tiers={len(tiers)}, updated={updated_prods}")
                    if tiers:
                        keep_txt = f" (🛡️ kept {preserved_custom} custom-priced)" if preserved_custom else ""
                        request.session["sup_success"] = f"📊 Saved {len(tiers)} Smart Price-Tier rule(s) for '{sup.name}' · updated {updated_prods} product(s){keep_txt}!"
                    else:
                        request.session["sup_success"] = f"Cleared price-tier rules for '{sup.name}' (reverted to default +{sup.default_markup_percent}%)."
        return RedirectResponse(ret_url, status_code=303)

    @expose("/suppliers-center/toggle-supplier", methods=["POST"])
    async def toggle_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if raw_id.isdigit():
            sid = int(raw_id)
            async with Database().session() as s:
                sup = await s.get(DigitalSupplier, sid)
                if sup:
                    sup.is_enabled = not bool(sup.is_enabled)
                    # Automatically hide/show all products mapped to this supplier!
                    mapped_gids = list(
                        (
                            await s.execute(
                                select(DigitalSupplierProduct.goods_id).where(DigitalSupplierProduct.supplier_id == sid)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    if mapped_gids:
                        g_rows = list((await s.execute(select(Goods).where(Goods.id.in_(mapped_gids)))).scalars().all())
                        for g in g_rows:
                            g.is_enabled = sup.is_enabled
                    await s.commit()
                    action_word = "enabled (products visible)" if sup.is_enabled else "paused (products hidden from bot)"
                    request.session["sup_success"] = f"Supplier '{sup.name}' {action_word}."
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/delete-supplier", methods=["POST"])
    async def delete_supplier_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if raw_id.isdigit():
            sid = int(raw_id)
            async with Database().session() as s:
                sup = await s.get(DigitalSupplier, sid)
                if sup:
                    name = sup.name
                    mappings = list(
                        (
                            await s.execute(
                                select(DigitalSupplierProduct).where(DigitalSupplierProduct.supplier_id == sid)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    removed_cnt = 0
                    for m in mappings:
                        gid = m.goods_id
                        await s.delete(m)
                        await s.flush()
                        await remove_or_disable_supplier_goods(s, gid)
                        removed_cnt += 1
                    await s.delete(sup)
                    await s.commit()
                    request.session["sup_success"] = f"Supplier '{name}' disconnected & {removed_cnt} imported product(s) removed from store!"
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/update-mapping", methods=["POST"])
    async def update_mapping_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        is_ajax = (
            request.headers.get("x-requested-with") == "fetch"
            or "application/json" in (request.headers.get("accept") or "")
        )
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403) if is_ajax else PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return JSONResponse({"ok": False, "error": "Invalid CSRF"}, status_code=403) if is_ajax else PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_mid = str(form.get("mapping_id") or "")
        mode = str(form.get("markup_mode") or "percent").strip().lower()
        if mode not in ("percent", "fixed", "manual"):
            mode = "percent"
        mval = max(Decimal("0"), _parse_dec(form.get("markup_value"), Decimal("25.00"))).quantize(Decimal("0.01"))
        auto_price = mode != "manual"
        ret_url = _safe_return_url(form.get("return_url"), "/admin/suppliers-center")

        resp_payload = {"ok": False, "error": "Mapping not found"}
        if raw_mid.isdigit():
            async with Database().session() as s:
                m = await s.get(DigitalSupplierProduct, int(raw_mid))
                if m:
                    sp = await s.get(DigitalSupplier, m.supplier_id) if m.supplier_id else None
                    m.markup_mode = mode
                    m.markup_value = mval
                    m.auto_price_sync = auto_price
                    updated_g_name = None
                    g = await s.get(Goods, m.goods_id)
                    wholesale = Decimal(str(m.remote_unit_price or 0)).quantize(Decimal("0.01"))
                    if g:
                        from bot.misc.pricing import compute_retail_tiers
                        if mode == "manual":
                            if mval > Decimal("0.00"):
                                g.price = mval
                        elif m.remote_unit_price is not None and m.remote_unit_price > 0:
                            g.price = compute_retail_price(
                                Decimal(str(m.remote_unit_price)),
                                mode,
                                mval,
                                current_price=Decimal(str(g.price or 0)),
                            )
                            if m.remote_price_tiers:
                                g.price_tiers = compute_retail_tiers(
                                    m.remote_price_tiers,
                                    mode,
                                    mval,
                                    base_wholesale_price=Decimal(str(m.remote_unit_price)),
                                )
                        updated_g_name = g.name
                        retail = Decimal(str(g.price or 0)).quantize(Decimal("0.01"))
                    else:
                        retail = Decimal("0.00")
                    await s.commit()
                    if updated_g_name:
                        from bot.database.methods.read import invalidate_item_cache
                        try:
                            await invalidate_item_cache(updated_g_name)
                        except Exception:
                            pass
                    unit_profit = (retail - wholesale).quantize(Decimal("0.01"))
                    sup_def = Decimal(str(sp.default_markup_percent or 0)).quantize(Decimal("0.01")) if sp else Decimal("0.00")
                    is_custom = bool(sp and (mode != "percent" or mval != sup_def))
                    resp_payload = {
                        "ok": True,
                        "retail": f"{retail:.2f}",
                        "unit_profit": f"{unit_profit:.2f}",
                        "profit_positive": unit_profit > Decimal("0.00"),
                        "markup_mode": mode,
                        "markup_value": f"{mval:.2f}",
                        "is_custom": is_custom,
                    }
                    if not is_ajax:
                        request.session["sup_success"] = f"Updated '{updated_g_name or 'product'}' -> ${retail:.2f}!"
        if is_ajax:
            return JSONResponse(resp_payload, status_code=200 if resp_payload.get("ok") else 404)
        return RedirectResponse(ret_url, status_code=303)

    @expose("/suppliers-center/bulk-update-mappings", methods=["POST"])
    async def bulk_update_mappings_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        ret_url = _safe_return_url(form.get("return_url"), "/admin/suppliers-center")

        raw_ids = [int(v) for v in form.getlist("mapping_ids") if str(v).strip().isdigit()]
        if not raw_ids:
            request.session["sup_error"] = "Select at least one product first."
            return RedirectResponse(ret_url, status_code=303)

        action = str(form.get("bulk_action") or "markup").strip().lower()
        mode = str(form.get("markup_mode") or "percent").strip().lower()
        if mode not in ("percent", "fixed", "manual"):
            mode = "percent"
        mval = max(Decimal("0"), _parse_dec(form.get("markup_value"), Decimal("25.00"))).quantize(Decimal("0.01"))
        raw_cat = str(form.get("category_id") or "").strip()

        from bot.misc.pricing import compute_retail_tiers
        from bot.database.methods.read import invalidate_item_cache
        touched_names: list[str] = []
        updated_cnt = 0

        async with Database().session() as s:
            mappings = list(
                (await s.execute(select(DigitalSupplierProduct).where(DigitalSupplierProduct.id.in_(raw_ids))))
                .scalars()
                .all()
            )
            for m in mappings:
                if action == "remove":
                    gid = m.goods_id
                    await s.delete(m)
                    await s.flush()
                    await remove_or_disable_supplier_goods(s, gid)
                    updated_cnt += 1
                    continue

                g = await s.get(Goods, m.goods_id)
                if not g:
                    continue

                if action == "category":
                    if raw_cat == "none":
                        g.category_id = None
                    elif raw_cat.isdigit():
                        g.category_id = int(raw_cat)
                    touched_names.append(g.name)
                    updated_cnt += 1
                else:
                    m.markup_mode = mode
                    m.markup_value = mval
                    m.auto_price_sync = mode != "manual"
                    if mode == "manual":
                        if mval > Decimal("0.00"):
                            g.price = mval
                    elif m.remote_unit_price is not None and m.remote_unit_price > 0:
                        g.price = compute_retail_price(
                            Decimal(str(m.remote_unit_price)),
                            mode,
                            mval,
                            current_price=Decimal(str(g.price or 0)),
                        )
                        if m.remote_price_tiers:
                            g.price_tiers = compute_retail_tiers(
                                m.remote_price_tiers,
                                mode,
                                mval,
                                base_wholesale_price=Decimal(str(m.remote_unit_price)),
                            )
                    touched_names.append(g.name)
                    updated_cnt += 1
            await s.commit()

        for g_name in touched_names:
            try:
                await invalidate_item_cache(g_name)
            except Exception:
                pass

        await log_audit("digital_supplier_bulk_update", user_id=user_id, details=f"action={action}, count={updated_cnt}, mode={mode}, val={mval}")
        if action == "remove":
            request.session["sup_success"] = f"Removed & unlinked {updated_cnt} selected product(s)!"
        elif action == "category":
            request.session["sup_success"] = f"Moved {updated_cnt} selected product(s) to the chosen category!"
        else:
            lbl = f"+{mval}%" if mode == "percent" else (f"+${mval}" if mode == "fixed" else f"Manual ${mval}")
            request.session["sup_success"] = f"Updated profit rule ({lbl}) for {updated_cnt} selected product(s)!"
        return RedirectResponse(ret_url, status_code=303)

    @expose("/suppliers-center/goods-bulk-update", methods=["POST"])
    async def goods_bulk_update_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        ret_url = _safe_return_url(form.get("return_url"), "/admin/goods/list")

        raw_ids = [int(v) for v in form.getlist("goods_ids") if str(v).strip().isdigit()]
        if not raw_ids:
            request.session["goods_bulk_error"] = "Select at least one product first."
            return RedirectResponse(ret_url, status_code=303)

        action = str(form.get("bulk_action") or "").strip().lower()
        mode = str(form.get("markup_mode") or "percent").strip().lower()
        if mode not in ("percent", "fixed", "manual"):
            mode = "percent"
        mval = max(Decimal("0"), _parse_dec(form.get("markup_value"), Decimal("25.00"))).quantize(Decimal("0.01"))
        raw_cat = str(form.get("category_id") or "").strip()

        from bot.misc.pricing import compute_retail_tiers
        from bot.database.methods.read import invalidate_item_cache
        touched_names: list[str] = []
        updated_cnt = 0

        async with Database().session() as s:
            g_rows = list((await s.execute(select(Goods).where(Goods.id.in_(raw_ids)))).scalars().all())
            m_rows = list(
                (await s.execute(select(DigitalSupplierProduct).where(DigitalSupplierProduct.goods_id.in_(raw_ids))))
                .scalars()
                .all()
            )
            m_by_gid = {int(m.goods_id): m for m in m_rows}

            for g in g_rows:
                if action == "enable":
                    g.is_enabled = True
                    touched_names.append(g.name)
                    updated_cnt += 1
                elif action == "disable":
                    g.is_enabled = False
                    touched_names.append(g.name)
                    updated_cnt += 1
                elif action == "category":
                    if raw_cat == "none":
                        g.category_id = None
                    elif raw_cat.isdigit():
                        g.category_id = int(raw_cat)
                    touched_names.append(g.name)
                    updated_cnt += 1
                elif action == "markup":
                    m = m_by_gid.get(int(g.id))
                    if m:
                        m.markup_mode = mode
                        m.markup_value = mval
                        m.auto_price_sync = mode != "manual"
                        if mode == "manual":
                            if mval > Decimal("0.00"):
                                g.price = mval
                        elif m.remote_unit_price is not None and m.remote_unit_price > 0:
                            g.price = compute_retail_price(
                                Decimal(str(m.remote_unit_price)),
                                mode,
                                mval,
                                current_price=Decimal(str(g.price or 0)),
                            )
                            if m.remote_price_tiers:
                                g.price_tiers = compute_retail_tiers(
                                    m.remote_price_tiers,
                                    mode,
                                    mval,
                                    base_wholesale_price=Decimal(str(m.remote_unit_price)),
                                )
                        touched_names.append(g.name)
                        updated_cnt += 1
                    elif mode == "manual" and mval > Decimal("0.00"):
                        g.price = mval
                        touched_names.append(g.name)
                        updated_cnt += 1
            await s.commit()

        for g_name in touched_names:
            try:
                await invalidate_item_cache(g_name)
            except Exception:
                pass

        await log_audit("goods_bulk_update", user_id=user_id, details=f"action={action}, count={updated_cnt}")
        if action == "enable":
            request.session["goods_bulk_success"] = f"Enabled {updated_cnt} product(s)!"
        elif action == "disable":
            request.session["goods_bulk_success"] = f"Hidden {updated_cnt} product(s)!"
        elif action == "category":
            request.session["goods_bulk_success"] = f"Moved {updated_cnt} product(s) to the selected category!"
        elif action == "markup":
            lbl = f"+{mval}%" if mode == "percent" else (f"+${mval}" if mode == "fixed" else f"${mval}")
            request.session["goods_bulk_success"] = f"Updated pricing ({lbl}) for {updated_cnt} product(s)!"
        return RedirectResponse(ret_url, status_code=303)

    @expose("/suppliers-center/delete-mapping", methods=["POST"])
    async def delete_mapping_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_mid = str(form.get("mapping_id") or "")
        ret_url = _safe_return_url(form.get("return_url"), "/admin/suppliers-center")
        if raw_mid.isdigit():
            async with Database().session() as s:
                m = await s.get(DigitalSupplierProduct, int(raw_mid))
                if m:
                    gid = m.goods_id
                    await s.delete(m)
                    await s.flush()
                    res = await remove_or_disable_supplier_goods(s, gid)
                    await s.commit()
                    msg = (
                        "Product removed from store & unlinked from supplier!"
                        if res == "deleted"
                        else "Product hidden from store (kept in archive for past order history) & unlinked!"
                    )
                    request.session["sup_success"] = msg
        return RedirectResponse(ret_url, status_code=303)

    @expose("/suppliers-center/notify-waiting", methods=["POST"])
    async def notify_waiting_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)
        raw_id = str(form.get("supplier_id") or "")
        if raw_id.isdigit():
            sent, failed = await notify_supplier_waiting_customers(int(raw_id))
            request.session["sup_success"] = f"Notified {sent} waiting customer(s)!" + (f" ({failed} failed)" if failed else "")
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/auto-match-icons", methods=["POST"])
    async def auto_match_icons_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        overwrite = str(form.get("overwrite") or "") in ("1", "true", "on")
        from bot.misc.brand_icons import auto_apply_brand_icons_to_store

        res = await auto_apply_brand_icons_to_store(overwrite_existing=overwrite)
        await log_audit(
            "auto_match_brand_icons",
            user_id=user_id,
            details=f"cats={res['cats_updated']}/{res['cats_total']}, goods={res['goods_updated']}/{res['goods_total']}, overwrite={overwrite}",
        )
        request.session["sup_success"] = (
            f"✨ Auto-Matched Brand Icons ({res['pack']} · {res['supported_brands']} brands): "
            f"updated {res['cats_updated']} category(ies) & {res['goods_updated']} product(s)!"
        )
        return RedirectResponse("/admin/suppliers-center", status_code=303)

    @expose("/suppliers-center/import/{supplier_id:int}", methods=["GET"])
    async def import_browser_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        supplier_id = int(request.path_params["supplier_id"])
        force = request.query_params.get("refresh") == "1"

        async with Database().session() as s:
            supplier = await s.get(DigitalSupplier, supplier_id)
            if not supplier:
                request.session["sup_error"] = "Supplier not found."
                return RedirectResponse("/admin/suppliers-center", status_code=303)
            categories = list((await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.name.asc()))).scalars().all())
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

        ok, err, catalog = await fetch_supplier_catalog_cached(supplier_id, force_refresh=force)
        if not ok:
            request.session["sup_error"] = f"Could not load catalog from '{supplier.name}': {err}"
            return RedirectResponse("/admin/suppliers-center", status_code=303)

        brand_chips = _extract_catalog_brand_chips(catalog)
        type_counts = {"account": 0, "slot": 0, "upgrade_account": 0}
        in_stock_total = 0
        for p in catalog:
            pt = str(getattr(p, "product_type", "account") or "account").lower()
            type_counts[pt] = type_counts.get(pt, 0) + 1
            if getattr(p, "orderable", False) and int(getattr(p, "stock", 0) or 0) > 0:
                in_stock_total += 1

        import json as _json
        sup_tiers = normalize_supplier_markup_tiers(getattr(supplier, "price_markup_tiers", None))
        return await self.templates.TemplateResponse(
            request,
            "admin/supplier_import.html",
            {
                "csrf_token": _generate_csrf(request),
                "supplier": supplier,
                "sup_tiers": sup_tiers,
                "sup_tiers_json": _json.dumps(sup_tiers),
                "categories": categories,
                "catalog": catalog,
                "existing_sids": existing_sids,
                "brand_chips": brand_chips,
                "type_counts": type_counts,
                "in_stock_total": in_stock_total,
                "error": request.session.pop("sup_error", None),
                "success": request.session.pop("sup_success", None),
            },
        )

    @expose("/suppliers-center/import/{supplier_id:int}", methods=["POST"])
    async def import_browser_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden", status_code=403)

        supplier_id = int(request.path_params["supplier_id"])
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        raw_cat = str(form.get("category_id") or "").strip()
        new_cat_name = str(form.get("new_category_name") or "").strip()[:100]
        category_id = int(raw_cat) if raw_cat.isdigit() else None
        created_cat_label = None

        if new_cat_name:
            from bot.misc.brand_icons import match_brand_icon

            auto_cat_icon = match_brand_icon(new_cat_name)
            async with Database().session() as s:
                existing_cat = (
                    await s.execute(
                        select(Categories).where(func.lower(Categories.name) == new_cat_name.lower()).limit(1)
                    )
                ).scalar_one_or_none()
                if existing_cat:
                    if not str(existing_cat.icon_custom_emoji_id or "").strip().isdigit() and auto_cat_icon:
                        existing_cat.icon_custom_emoji_id = auto_cat_icon
                        await s.commit()
                    category_id = existing_cat.id
                    created_cat_label = existing_cat.name
                else:
                    new_cat = Categories(name=new_cat_name, icon_custom_emoji_id=auto_cat_icon)
                    s.add(new_cat)
                    await s.commit()
                    await s.refresh(new_cat)
                    category_id = new_cat.id
                    created_cat_label = new_cat.name
            try:
                from bot.database.methods.read import invalidate_category_cache
                await invalidate_category_cache(new_cat_name)
            except Exception:
                pass

        return_query = str(form.get("return_query") or "").strip().lstrip("?")
        target_redirect = f"/admin/suppliers-center/import/{supplier_id}" + (f"?{return_query}" if return_query else "")

        service_ids = [str(v) for v in form.getlist("service_ids") if str(v).strip()]
        if not service_ids:
            request.session["sup_error"] = "Select at least one product to import."
            return RedirectResponse(target_redirect, status_code=303)

        markup_mode = str(form.get("markup_mode") or "percent").strip().lower()
        use_tiered = markup_mode == "tiered"
        eff_mode = "percent" if use_tiered else markup_mode
        markup_value = max(Decimal("0"), _parse_dec(form.get("markup_value"), Decimal("25.00")))
        auto_price = str(form.get("auto_price_sync") or "") in ("1", "true", "on")
        publish_avoking = str(form.get("publish_to_avoking") or "") in ("1", "true", "on")

        imported, skipped, err = await import_supplier_products(
            supplier_id=supplier_id,
            category_id=category_id,
            service_ids=service_ids,
            markup_mode=eff_mode,
            markup_value=markup_value,
            auto_price_sync=auto_price,
            use_tiered_rules=use_tiered,
            publish_to_avoking=publish_avoking,
        )
        if err:
            request.session["sup_error"] = f"Import error: {err}"
        else:
            await log_audit("digital_supplier_import", user_id=user_id, resource_id=supplier_id, details=f"imported={imported}, skipped={skipped}, cat={category_id}, avoking={publish_avoking}")
            cat_note = f" into category '{created_cat_label}'" if created_cat_label else ""
            avk_note = " · 🥑 live on AvoKing" if publish_avoking else " · 🔒 hidden on AvoKing (review in AvoKing Catalog when ready)"
            request.session["sup_success"] = f"✅ Imported {imported} product(s){cat_note}{avk_note}" + (f" ({skipped} already imported)" if skipped else "")
        return RedirectResponse(target_redirect, status_code=303)
