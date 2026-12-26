"""Web Admin: Promo Post Studio — 1-click Animated Group/Channel Ad Builder & Luxury Price Table PNG Generator."""

from __future__ import annotations

import html as _html
import json
import re
import secrets
import time
from decimal import Decimal
from typing import Any, Optional


def _visible_tg_len(html_text: str) -> int:
    """Approximate Telegram visible character count (ignoring HTML tags)."""
    return len(_html.unescape(re.sub(r"<[^>]+>", "", html_text or "")))

from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    Categories,
    Goods,
    GrowthSettings,
    Permission,
    StoreSettings,
    TrafficCampaign,
    User,
)
from bot.misc import EnvKeys
from bot.misc.brand_icons import match_brand_icon
from bot.misc.services.bot_runtime import bot_runtime
from bot.misc.services.growth_service import _normalize_channel_target
from bot.misc.services.promo_studio import (
    ANIMATED_WORD_PRESETS,
    build_promo_html,
    render_price_table_png,
)
from bot.misc.services.sale_service import compute_sale_for_item, get_active_sales_context
from bot.misc.utils import strip_tg_emoji_tags


def _generate_csrf(request: Request) -> str:
    existing = request.session.get("promo_studio_csrf")
    issued_at = request.session.get("promo_studio_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 7200:
        return existing
    token = secrets.token_hex(32)
    request.session["promo_studio_csrf"] = token
    request.session["promo_studio_csrf_at"] = time.time()
    return token


def _verify_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("promo_studio_csrf")
    issued_at = request.session.get("promo_studio_csrf_at", 0)
    return bool(
        expected
        and submitted
        and (time.time() - issued_at) <= 7200
        and secrets.compare_digest(expected, submitted)
    )


async def _get_admin_perms(request: Request) -> tuple[Optional[int], int]:
    user_id = request.session.get("authenticated_user_id")
    if not user_id:
        return None, 0
    async with Database().session() as s:
        user = await s.get(User, int(user_id), options=[selectinload(User.role)])
        if not user or not user.role:
            return int(user_id), 0
        return int(user_id), int(user.role.permissions or 0)


async def _load_studio_catalog(
    selected_ids: Optional[list[int]] = None,
    *,
    png_group_by_category: bool = False,
    selected_cat_ids: Optional[list[int]] = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch enabled goods + categories with live Flash Sale pricing for Promo Studio."""
    async with Database().session() as s:
        cats = list(
            (await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc())))
            .scalars()
            .all()
        )
        goods = list(
            (await s.execute(select(Goods).where(Goods.is_enabled.is_(True)).order_by(Goods.category_id.asc(), Goods.price.asc(), Goods.name.asc())))
            .scalars()
            .all()
        )
        store_cfg = (await s.execute(select(StoreSettings).limit(1))).scalars().first()
        growth_cfg = await s.get(GrowthSettings, 1)
        active_sales, cat_parents = await get_active_sales_context(session=s)

    cat_map = {int(c.id): c for c in cats}
    cat_order_idx = {int(c.id): idx for idx, c in enumerate(cats)}

    # Build normalized product list with live sale calculation
    enriched_goods: list[dict[str, Any]] = []
    for g in goods:
        c_obj = cat_map.get(int(g.category_id)) if g.category_id is not None else None
        s_info = compute_sale_for_item(g.id, g.category_id, g.price, active_sales, cat_parents)
        g_eid = str(getattr(g, "icon_custom_emoji_id", "") or "").strip()
        c_eid = str(getattr(c_obj, "icon_custom_emoji_id", "") or "").strip() if c_obj else ""
        if not g_eid.isdigit():
            g_eid = match_brand_icon(g.name, getattr(g, "name_en", None)) or (c_eid if c_eid.isdigit() else "")
        if not c_eid.isdigit() and c_obj:
            c_eid = match_brand_icon(c_obj.name, getattr(c_obj, "name_en", None)) or ""
        enriched_goods.append(
            {
                "id": int(g.id),
                "name": g.name,
                "category_id": int(g.category_id) if g.category_id is not None else None,
                "category_name": c_obj.name if c_obj else "Featured",
                "category_order": cat_order_idx.get(int(g.category_id), 9999) if g.category_id is not None else 9999,
                "icon_id": g_eid if g_eid.isdigit() else "",
                "category_icon_id": c_eid if c_eid.isdigit() else "",
                "base_price": s_info["base_price"],
                "effective_price": s_info["effective_price"],
                "has_sale": bool(s_info["has_sale"]),
                "percent_str": s_info.get("percent_str", ""),
            }
        )

    enriched_goods.sort(key=lambda x: (x["category_order"], x["effective_price"], x["name"].lower()))

    meta = {
        "bot_username": str(getattr(bot_runtime, "bot_username", "") or "").lstrip("@").strip(),
        "support_username": str(getattr(store_cfg, "support_username", "") or "").strip() if store_cfg else "",
        "sales_channel": str(getattr(growth_cfg, "sales_feed_channel", "") or "").strip() if growth_cfg else "",
        "currency": EnvKeys.PAY_CURRENCY or "USD",
    }

    if png_group_by_category:
        # One clean row per category showing the lowest starting price (like Screenshot 2!)
        allowed_cats = {int(x) for x in selected_cat_ids} if selected_cat_ids else None
        cat_rows: list[dict[str, Any]] = []
        by_cat: dict[int, list[dict[str, Any]]] = {}
        for g in enriched_goods:
            cid = g["category_id"]
            if cid is None:
                continue
            if allowed_cats is not None and cid not in allowed_cats:
                continue
            by_cat.setdefault(cid, []).append(g)

        for c in cats:
            c_items = by_cat.get(int(c.id))
            if not c_items:
                continue
            cheapest = min(c_items, key=lambda x: x["effective_price"])
            best_sale = max((x for x in c_items if x["has_sale"]), key=lambda x: Decimal(x["percent_str"] or "0"), default=None)
            c_eid = str(getattr(c, "icon_custom_emoji_id", "") or "").strip()
            if not c_eid.isdigit():
                c_eid = match_brand_icon(c.name, getattr(c, "name_en", None)) or cheapest["icon_id"]
            cat_rows.append(
                {
                    "id": int(c.id),
                    "name": c.name,
                    "category_name": c.name,
                    "icon_id": c_eid if c_eid.isdigit() else "",
                    "effective_price": cheapest["effective_price"],
                    "base_price": cheapest["base_price"],
                    "has_sale": bool(best_sale),
                    "percent_str": best_sale["percent_str"] if best_sale else "",
                    "is_starting_price": len(c_items) > 1,
                }
            )
        return cat_rows, meta

    if selected_ids:
        sel_set = {int(x) for x in selected_ids}
        id_rank = {int(x): i for i, x in enumerate(selected_ids)}
        chosen = [g for g in enriched_goods if g["id"] in sel_set]
        # Keep category grouping order if store_catalog, else preserve selection order nicely
        chosen.sort(key=lambda x: (x["category_order"], id_rank.get(x["id"], 9999)))
        return chosen, meta

    # Default smart selection: cheapest 1 item from each top category (up to 12 items)
    seen_c: set[Any] = set()
    defaults: list[dict[str, Any]] = []
    for g in enriched_goods:
        ck = g["category_id"]
        if ck not in seen_c:
            seen_c.add(ck)
            defaults.append(g)
        if len(defaults) >= 12:
            break
    return defaults, meta


class PromoStudioView(BaseView):
    """Visible sidebar entry for Promo Post Studio (Group Ads, Animated Words & Price Table PNG)."""

    name = "Promo Studio"
    icon = "fa-solid fa-wand-magic-sparkles"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/promo-studio", methods=["GET"])
    async def promo_studio_get(self, request: Request):
        user_id, perms = await _get_admin_perms(request)
        if not user_id or not (
            (perms & Permission.SETTINGS_MANAGE) == Permission.SETTINGS_MANAGE
            or (perms & Permission.BROADCAST) == Permission.BROADCAST
            or (perms & Permission.CATALOG_MANAGE) == Permission.CATALOG_MANAGE
        ):
            return PlainTextResponse("Forbidden: Admin permission required", status_code=403)

        async with Database().session() as s:
            cats = list(
                (await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc())))
                .scalars()
                .all()
            )
            goods = list(
                (await s.execute(select(Goods).where(Goods.is_enabled.is_(True)).order_by(Goods.category_id.asc(), Goods.price.asc(), Goods.name.asc())))
                .scalars()
                .all()
            )
            campaigns = list(
                (await s.execute(select(TrafficCampaign).order_by(TrafficCampaign.created_at.desc())))
                .scalars()
                .all()
            )
            store_cfg = (await s.execute(select(StoreSettings).limit(1))).scalars().first()
            growth_cfg = await s.get(GrowthSettings, 1)
            active_sales, cat_parents = await get_active_sales_context(session=s)

        cat_map = {int(c.id): c.name for c in cats}
        cat_order = {int(c.id): idx for idx, c in enumerate(cats)}
        products_list = []
        default_selected: list[int] = []
        seen_cats: set[Any] = set()

        for g in goods:
            s_info = compute_sale_for_item(g.id, g.category_id, g.price, active_sales, cat_parents)
            p_item = {
                "id": int(g.id),
                "name": g.name,
                "category_id": int(g.category_id) if g.category_id is not None else 0,
                "category_name": cat_map.get(int(g.category_id), "Direct") if g.category_id is not None else "Direct",
                "category_order": cat_order.get(int(g.category_id), 9999) if g.category_id is not None else 9999,
                "price": float(s_info["effective_price"]),
                "base_price": float(s_info["base_price"]),
                "has_sale": bool(s_info["has_sale"]),
                "percent_str": s_info.get("percent_str", ""),
            }
            products_list.append(p_item)

        products_list.sort(key=lambda x: (x["category_order"], x["price"], x["name"].lower()))
        for p in products_list:
            if p["category_id"] not in seen_cats and len(default_selected) < 10:
                seen_cats.add(p["category_id"])
                default_selected.append(p["id"])

        bot_username = str(getattr(bot_runtime, "bot_username", "") or "").lstrip("@").strip()
        sales_channel = str(getattr(growth_cfg, "sales_feed_channel", "") or "").strip() if growth_cfg else ""
        support_username = str(getattr(store_cfg, "support_username", "") or "").strip() if store_cfg else ""

        return await self.templates.TemplateResponse(
            request,
            "admin/promo_studio.html",
            context={
                "request": request,
                "csrf_token": _generate_csrf(request),
                "categories": [{"id": int(c.id), "name": c.name} for c in cats],
                "products": products_list,
                "default_selected_ids": default_selected,
                "campaigns": [{"id": int(c.id), "code": c.code, "name": c.name, "clicks": int(c.total_clicks or 0)} for c in campaigns],
                "word_presets": ANIMATED_WORD_PRESETS,
                "bot_username": bot_username,
                "sales_channel": sales_channel,
                "support_username": support_username,
                "currency": EnvKeys.PAY_CURRENCY or "USD",
                "has_active_sale": bool(active_sales),
                "admin_user_id": user_id,
            },
        )


class PromoStudioActionView(BaseView):
    """Hidden POST/API endpoints for Promo Studio live preview, PNG generation & 1-click Telegram delivery."""

    name = "Promo Studio Actions"
    icon = "fa-solid fa-wand-magic-sparkles"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    async def _parse_and_auth(self, request: Request) -> tuple[Optional[int], Optional[dict[str, Any]], Optional[JSONResponse]]:
        user_id, perms = await _get_admin_perms(request)
        if not user_id:
            return None, None, JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
        if not (
            (perms & Permission.SETTINGS_MANAGE) == Permission.SETTINGS_MANAGE
            or (perms & Permission.BROADCAST) == Permission.BROADCAST
            or (perms & Permission.CATALOG_MANAGE) == Permission.CATALOG_MANAGE
        ):
            return None, None, JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)
        provided_csrf = (request.headers.get("X-CSRF-Token") or "").strip()
        if not _verify_csrf(request, provided_csrf):
            return None, None, JSONResponse({"ok": False, "error": "Invalid CSRF token — refresh the page."}, status_code=403)
        try:
            payload = await request.json()
        except Exception:
            return None, None, JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)
        return user_id, payload, None

    @expose("/promo-studio/build", methods=["POST"])
    async def build_preview_endpoint(self, request: Request):
        user_id, payload, err = await self._parse_and_auth(request)
        if err:
            return err

        sel_ids = [int(x) for x in (payload.get("product_ids") or []) if str(x).isdigit()][:40]
        items, meta = await _load_studio_catalog(selected_ids=sel_ids)

        html_out = build_promo_html(
            style=str(payload.get("style") or "hot_deals"),
            headline_word=str(payload.get("headline_word") or "FROGKING"),
            subtitle=str(payload.get("subtitle") or ""),
            items=items,
            bot_username=meta["bot_username"],
            campaign_code=str(payload.get("campaign_code") or ""),
            support_username=str(payload.get("support_username") if payload.get("support_username") is not None else meta["support_username"]),
            lang=str(payload.get("lang") or "en"),
            currency=meta["currency"],
            freeform_text=str(payload.get("freeform_text") or ""),
            wrap_freeform_quote=bool(payload.get("wrap_freeform_quote", True)),
            custom_footer=str(payload.get("custom_footer") or ""),
            allow_custom_emojis=True,
        )
        return JSONResponse({"ok": True, "html": html_out, "item_count": len(items), "char_len": _visible_tg_len(html_out)})

    @expose("/promo-studio/price-table.png", methods=["POST"])
    async def render_png_endpoint(self, request: Request):
        user_id, payload, err = await self._parse_and_auth(request)
        if err:
            return err

        png_mode = str(payload.get("png_mode") or "categories").strip().lower()
        sel_ids = [int(x) for x in (payload.get("product_ids") or []) if str(x).isdigit()][:18]
        sel_cats = [int(x) for x in (payload.get("category_ids") or []) if str(x).isdigit()][:18]

        rows, meta = await _load_studio_catalog(
            selected_ids=sel_ids if png_mode == "products" else None,
            png_group_by_category=(png_mode != "products"),
            selected_cat_ids=sel_cats if (png_mode != "products" and sel_cats) else None,
        )

        png_bytes = await render_price_table_png(
            rows=rows,
            title=str(payload.get("headline_word") or "FROGKING"),
            badge_text=str(payload.get("png_badge") or "24/7 INSTANT DELIVERY"),
            bot_username=meta["bot_username"] or "FrogKing_AiBot",
            support_username=str(payload.get("support_username") if payload.get("support_username") is not None else meta["support_username"]),
            currency=meta["currency"],
            bot=bot_runtime.bot if bot_runtime.connected else None,
        )
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Content-Disposition": 'inline; filename="frogking_pricelist.png"'},
        )

    @expose("/promo-studio/send", methods=["POST"])
    async def send_promo_endpoint(self, request: Request):
        user_id, payload, err = await self._parse_and_auth(request)
        if err:
            return err

        if not bot_runtime.connected or bot_runtime.bot is None:
            return JSONResponse({"ok": False, "error": "Bot is offline — reconnect in Bot Control first."}, status_code=400)

        target = str(payload.get("target") or "dm").strip().lower()  # "dm" | "channel"
        channel_animated = bool(payload.get("channel_animated", True))
        style = str(payload.get("style") or "hot_deals").strip().lower()
        png_mode = str(payload.get("png_mode") or "categories").strip().lower()
        sel_ids = [int(x) for x in (payload.get("product_ids") or []) if str(x).isdigit()][:40]
        sel_cats = [int(x) for x in (payload.get("category_ids") or []) if str(x).isdigit()][:18]
        camp_code = str(payload.get("campaign_code") or "").strip().lower()
        lang = str(payload.get("lang") or "en").strip().lower()
        include_cta_btn = bool(payload.get("include_cta_btn", target == "channel"))

        items, meta = await _load_studio_catalog(selected_ids=sel_ids)
        chat_id: Any = int(user_id)
        if target == "channel":
            raw_ch = meta["sales_channel"]
            if not raw_ch:
                return JSONResponse({"ok": False, "error": "No Official Channel configured yet (set it in Growth & Loyalty → Live Sales Feed Channel)."}, status_code=400)
            chat_id = _normalize_channel_target(raw_ch)

        # Telegram Bot API strips custom_emoji entities on direct channel sendMessage/copyMessage,
        # BUT preserves 100% of custom_emoji entities when forwarding a DM message into the channel!
        # In "Clean Direct" mode (channel_animated=False), we render crisp bold text titles (no broken ✨ stars)
        # and attach the "Open Store Now" inline button directly on the channel post.
        use_channel_relay = (target == "channel" and channel_animated)
        use_custom_emojis = (target == "dm") or use_channel_relay

        reply_markup = None
        if include_cta_btn and meta["bot_username"]:
            clean_c = "".join(ch for ch in camp_code if ch.isalnum() or ch in "_-")[:48]
            btn_url = f"https://t.me/{meta['bot_username']}?start=ad_{clean_c}" if clean_c else f"https://t.me/{meta['bot_username']}"
            btn_lbl = "🛒 افتح المتجر الآن" if lang == "ar" else "🛒 Open Store Now"
            reply_markup = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=btn_lbl, url=btn_url)]]
            )

        bot = bot_runtime.bot
        delivered_via_relay = False
        try:
            if style == "price_table_png":
                rows, _ = await _load_studio_catalog(
                    selected_ids=sel_ids[:18] if png_mode == "products" else None,
                    png_group_by_category=(png_mode != "products"),
                    selected_cat_ids=sel_cats if (png_mode != "products" and sel_cats) else None,
                )
                png_bytes = await render_price_table_png(
                    rows=rows,
                    title=str(payload.get("headline_word") or "FROGKING"),
                    badge_text=str(payload.get("png_badge") or "24/7 INSTANT DELIVERY"),
                    bot_username=meta["bot_username"] or "FrogKing_AiBot",
                    support_username=str(payload.get("support_username") if payload.get("support_username") is not None else meta["support_username"]),
                    currency=meta["currency"],
                    bot=bot,
                )
                raw_cap_text = str(payload.get("png_caption") or "")

                def _build_cap(allow_ce: bool) -> str:
                    cap = build_promo_html(
                        style="freeform",
                        headline_word=str(payload.get("headline_word") or "FROGKING"),
                        subtitle=str(payload.get("subtitle") or ""),
                        items=[],
                        bot_username=meta["bot_username"],
                        campaign_code=camp_code,
                        support_username=str(payload.get("support_username") if payload.get("support_username") is not None else meta["support_username"]),
                        lang=lang,
                        currency=meta["currency"],
                        freeform_text=raw_cap_text,
                        wrap_freeform_quote=False,
                        custom_footer=str(payload.get("custom_footer") or ""),
                        allow_custom_emojis=allow_ce,
                    )
                    if _visible_tg_len(cap) > 1000:
                        excess = _visible_tg_len(cap) - 960
                        trimmed_cap = raw_cap_text[: max(0, len(raw_cap_text) - excess)].rstrip()
                        cap = build_promo_html(
                            style="freeform",
                            headline_word=str(payload.get("headline_word") or "FROGKING"),
                            subtitle=str(payload.get("subtitle") or "")[:120],
                            items=[],
                            bot_username=meta["bot_username"],
                            campaign_code=camp_code,
                            support_username=str(payload.get("support_username") if payload.get("support_username") is not None else meta["support_username"]),
                            lang=lang,
                            currency=meta["currency"],
                            freeform_text=trimmed_cap,
                            wrap_freeform_quote=False,
                            custom_footer=str(payload.get("custom_footer") or "")[:120],
                            allow_custom_emojis=allow_ce,
                        )
                    return cap

                caption_html = _build_cap(use_custom_emojis)
                if use_channel_relay:
                    try:
                        staged = await bot.send_photo(
                            chat_id=int(user_id),
                            photo=BufferedInputFile(png_bytes, filename="frogking_pricelist.png"),
                            caption=caption_html or None,
                            parse_mode="HTML",
                            disable_notification=True,
                        )
                        try:
                            await bot.forward_message(chat_id=chat_id, from_chat_id=int(user_id), message_id=staged.message_id)
                            delivered_via_relay = True
                        finally:
                            try:
                                await bot.delete_message(chat_id=int(user_id), message_id=staged.message_id)
                            except Exception:
                                pass
                    except Exception:
                        # Clean direct fallback if admin hasn't started DM with bot
                        clean_cap = _build_cap(False)
                        await bot.send_photo(
                            chat_id=chat_id,
                            photo=BufferedInputFile(png_bytes, filename="frogking_pricelist.png"),
                            caption=clean_cap or None,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                        )
                else:
                    try:
                        await bot.send_photo(
                            chat_id=chat_id,
                            photo=BufferedInputFile(png_bytes, filename="frogking_pricelist.png"),
                            caption=caption_html or None,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                        )
                    except Exception:
                        clean_cap = _build_cap(False)
                        await bot.send_photo(
                            chat_id=chat_id,
                            photo=BufferedInputFile(png_bytes, filename="frogking_pricelist.png"),
                            caption=strip_tg_emoji_tags(clean_cap) or None,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                        )
            else:
                def _build_txt(allow_ce: bool) -> str:
                    return build_promo_html(
                        style=style,
                        headline_word=str(payload.get("headline_word") or "FROGKING"),
                        subtitle=str(payload.get("subtitle") or ""),
                        items=items,
                        bot_username=meta["bot_username"],
                        campaign_code=camp_code,
                        support_username=str(payload.get("support_username") if payload.get("support_username") is not None else meta["support_username"]),
                        lang=lang,
                        currency=meta["currency"],
                        freeform_text=str(payload.get("freeform_text") or ""),
                        wrap_freeform_quote=bool(payload.get("wrap_freeform_quote", True)),
                        custom_footer=str(payload.get("custom_footer") or ""),
                        allow_custom_emojis=allow_ce,
                    )

                html_msg = _build_txt(use_custom_emojis)
                if not html_msg.strip():
                    return JSONResponse({"ok": False, "error": "Message is empty — select at least 1 product or type some text."}, status_code=400)
                vis_len = _visible_tg_len(html_msg)
                if vis_len > 4096:
                    return JSONResponse({"ok": False, "error": f"Message is too long for Telegram ({vis_len}/4096 visible chars). Select fewer products."}, status_code=400)

                if use_channel_relay:
                    try:
                        staged = await bot.send_message(
                            chat_id=int(user_id),
                            text=html_msg,
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                            disable_notification=True,
                        )
                        try:
                            await bot.forward_message(chat_id=chat_id, from_chat_id=int(user_id), message_id=staged.message_id)
                            delivered_via_relay = True
                        finally:
                            try:
                                await bot.delete_message(chat_id=int(user_id), message_id=staged.message_id)
                            except Exception:
                                pass
                    except Exception:
                        # Fallback to clean bold direct post (no broken ✨ stars)
                        clean_msg = _build_txt(False)
                        await bot.send_message(
                            chat_id=chat_id,
                            text=clean_msg,
                            parse_mode="HTML",
                            reply_markup=reply_markup,
                            disable_web_page_preview=True,
                        )
                else:
                    try:
                        await bot.send_message(chat_id=chat_id, text=html_msg, parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=True)
                    except Exception:
                        clean_msg = _build_txt(False)
                        await bot.send_message(chat_id=chat_id, text=strip_tg_emoji_tags(clean_msg), parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=True)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"Telegram send failed: {exc}"}, status_code=500)

        await log_audit(
            "promo_studio_send",
            user_id=int(user_id),
            resource_type="PromoStudio",
            details=f"target={target}, style={style}, campaign={camp_code}, items={len(items)}, relay={delivered_via_relay}",
        )
        if target == "dm":
            msg_ok = "Sent to your Telegram DM! Just Copy & Paste or Forward (Hide Sender) into any group."
        elif delivered_via_relay:
            msg_ok = f"Published to {meta['sales_channel']} with 100% LIVE Animated Emojis & Brand Logos!"
        else:
            msg_ok = f"Published directly to {meta['sales_channel']} (clean bold format + store button)!"
        return JSONResponse({"ok": True, "message": msg_ok})
