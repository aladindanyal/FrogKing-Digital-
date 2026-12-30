"""Web Admin: Flash Sales & Price Discount Campaigns Center + 1-Click Channel & Broadcast Announcer."""

from __future__ import annotations

import json
import secrets
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import Categories, DiscountCampaign, Goods, GrowthSettings, Permission, User
from bot.misc import EnvKeys
from bot.misc.services.bot_runtime import bot_runtime
from bot.misc.services.broadcast_service import create_draft, validate_payload
from bot.misc.services.growth_service import _normalize_channel_target, get_growth_settings
from bot.misc.services.sale_service import (
    _campaign_is_live_now,
    _serialize_campaign,
    build_sale_announcement_text,
    compute_sale_for_item,
    get_campaign_status,
    invalidate_sales_cache,
)


def _generate_csrf(request: Request) -> str:
    existing = request.session.get("sales_csrf")
    issued_at = request.session.get("sales_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["sales_csrf"] = token
    request.session["sales_csrf_at"] = time.time()
    return token


def _verify_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("sales_csrf")
    issued_at = request.session.get("sales_csrf_at", 0)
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


def _can_manage_sales(perms: int) -> bool:
    return (perms & Permission.SETTINGS_MANAGE) == Permission.SETTINGS_MANAGE


def _can_broadcast(perms: int) -> bool:
    return (perms & Permission.BROADCAST) == Permission.BROADCAST


def _parse_datetime_local(raw: Optional[str]) -> Optional[datetime]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(txt, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _parse_optional_price(raw: Optional[str]) -> Optional[Decimal]:
    txt = str(raw or "").strip().replace("$", "").replace(",", "")
    if not txt:
        return None
    try:
        val = Decimal(txt).quantize(Decimal("0.01"))
        return val if val >= Decimal("0.00") else None
    except Exception:
        return None


def _format_price_range_badge(min_p: Optional[Decimal], max_p: Optional[Decimal]) -> str:
    if min_p is not None and max_p is not None:
        return f"${min_p:.2f} – ${max_p:.2f}"
    if min_p is not None:
        return f"${min_p:.2f}+"
    if max_p is not None:
        return f"≤ ${max_p:.2f}"
    return ""


class SalesCenterView(BaseView):
    """Visible sidebar entry for Flash Sales & Price Discount Campaigns (GET only)."""

    name = "Flash Sales"
    icon = "fa-solid fa-fire"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/sales-center", methods=["GET"])
    async def sales_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _can_manage_sales(perms):
            return PlainTextResponse("Forbidden: SHOP_MANAGE or SETTINGS_MANAGE required", status_code=403)

        # Single fast DB session for all page data (strictly Telegram Bot campaigns — AvoKing Web sales live in /admin/avoking!)
        async with Database().session() as s:
            growth_cfg = await s.get(GrowthSettings, 1)
            campaigns = (
                await s.execute(
                    select(DiscountCampaign)
                    .where(DiscountCampaign.target_channel != "avoking")
                    .order_by(DiscountCampaign.id.desc())
                    .limit(50)
                )
            ).scalars().all()
            categories = (
                await s.execute(select(Categories).order_by(Categories.name.asc()))
            ).scalars().all()
            products = (
                await s.execute(select(Goods).where(Goods.is_enabled.is_(True)).order_by(Goods.name.asc()))
            ).scalars().all()

        now_dt = datetime.now(timezone.utc)
        cat_name_map = {c.id: c.name for c in categories}
        cat_parents = {int(c.id): (int(c.parent_id) if c.parent_id is not None else None) for c in categories}
        prod_name_map = {p.id: p.name for p in products}
        active_sales = [
            _serialize_campaign(c)
            for c in campaigns
            if _campaign_is_live_now(_serialize_campaign(c), now_dt)
        ]

        # Count how many enabled products currently have an active Flash Sale
        discounted_prod_count = 0
        for p in products:
            if compute_sale_for_item(p.id, p.category_id, p.price, active_sales, cat_parents)["has_sale"]:
                discounted_prod_count += 1

        max_active_pct = max((c["discount_percent"] for c in active_sales), default=Decimal("0"))

        campaign_rows = []
        announce_id_param = str(request.query_params.get("announce") or "").strip()
        selected_announce = None

        for camp in campaigns:
            status = get_campaign_status(camp, now_dt)
            cids = [int(x) for x in (camp.category_ids or []) if str(x).isdigit()]
            pids = [int(x) for x in (camp.product_ids or []) if str(x).isdigit()]
            if camp.scope_type == "all":
                scope_summary = f"All Products ({len(products)})"
            elif camp.scope_type == "categories":
                names = [cat_name_map.get(cid, f"#{cid}") for cid in cids]
                scope_summary = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
            else:
                names = [prod_name_map.get(pid, f"#{pid}") for pid in pids]
                scope_summary = ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "")

            row_ctx = {
                "camp": camp,
                "status": status,
                "pct_str": str(int(camp.discount_percent)) if camp.discount_percent == int(camp.discount_percent) else f"{camp.discount_percent:.2f}".rstrip("0").rstrip("."),
                "scope_summary": scope_summary or "—",
                "price_range_str": _format_price_range_badge(getattr(camp, "min_price", None), getattr(camp, "max_price", None)),
                "ends_str": camp.ends_at.strftime("%Y-%m-%d %H:%M UTC") if camp.ends_at else "No expiry",
            }
            campaign_rows.append(row_ctx)

            if announce_id_param.isdigit() and camp.id == int(announce_id_param):
                selected_announce = camp

        if selected_announce is None and campaigns:
            for r in campaign_rows:
                if r["status"] == "active":
                    selected_announce = r["camp"]
                    break

        announce_templates_json = "{}"
        announce_affected_count = 0
        if selected_announce is not None:
            # Build preview in-memory from already-fetched categories & products (0 extra DB queries!)
            sel_dict = _serialize_campaign(selected_announce)
            sel_dict["is_active"] = True
            sel_dict["starts_at"] = None
            sel_dict["ends_at"] = None
            cat_names = [cat_name_map[cid] for cid in (selected_announce.category_ids or []) if cid in cat_name_map]
            previews = []
            for g in products:
                res = compute_sale_for_item(g.id, g.category_id, g.price, [sel_dict], cat_parents)
                if res["has_sale"]:
                    previews.append(
                        {
                            "id": g.id,
                            "name": g.name,
                            "base_price": res["base_price"],
                            "effective_price": res["effective_price"],
                        }
                    )
            announce_affected_count = len(previews)
            cur = EnvKeys.PAY_CURRENCY or "USD"
            announce_templates_json = json.dumps(
                {
                    "ar": build_sale_announcement_text(
                        selected_announce, category_names=cat_names, product_previews=previews, lang="ar", currency=cur
                    ),
                    "en": build_sale_announcement_text(
                        selected_announce, category_names=cat_names, product_previews=previews, lang="en", currency=cur
                    ),
                    "both": build_sale_announcement_text(
                        selected_announce, category_names=cat_names, product_previews=previews, lang="both", currency=cur
                    ),
                },
                ensure_ascii=False,
            )

        csrf_token = _generate_csrf(request)
        success_msg = request.session.pop("sales_success", None)
        error_msg = request.session.pop("sales_error", None)

        return await self.templates.TemplateResponse(
            request,
            "admin/sales_center.html",
            {
                "title": "Telegram Flash Sales & Discounts",
                "subtitle": "Telegram Bot automatic discounts across All Products, Categories, or Specific Items.",
                "csrf_token": csrf_token,
                "success_msg": success_msg,
                "error_msg": error_msg,
                "campaigns": campaign_rows,
                "categories": categories,
                "products": products,
                "active_count": len(active_sales),
                "discounted_prod_count": discounted_prod_count,
                "total_prod_count": len(products),
                "max_active_pct": int(max_active_pct) if max_active_pct == int(max_active_pct) else float(max_active_pct),
                "channel_target": (growth_cfg.sales_feed_channel or "").strip() if growth_cfg else "",
                "bot_connected": bool(bot_runtime.bot),
                "selected_announce": selected_announce,
                "announce_affected_count": announce_affected_count,
                "announce_templates_json": announce_templates_json,
                "currency": EnvKeys.PAY_CURRENCY or "USD",
            },
        )


class SalesActionView(BaseView):
    """Hidden POST handlers for Flash Sales CRUD and 1-click Channel/Broadcast announcements."""

    name = "Flash Sales Actions"
    icon = "fa-solid fa-fire"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/sales-center/save-sale", methods=["POST"])
    async def create_sale_campaign(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _can_manage_sales(perms):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Invalid CSRF token", status_code=403)

        name = str(form.get("name") or "").strip()[:140]
        if not name:
            name = "Flash Sale"
        try:
            pct = Decimal(str(form.get("discount_percent") or "10").strip()).quantize(Decimal("0.01"))
        except Exception:
            pct = Decimal("10.00")
        if pct <= Decimal("0") or pct > Decimal("95"):
            request.session["sales_error"] = "Discount percentage must be between 1% and 95%."
            return RedirectResponse(url="/admin/sales-center", status_code=303)

        scope_type = str(form.get("scope_type") or "all").strip().lower()
        if scope_type not in ("all", "categories", "products"):
            scope_type = "all"

        # Strictly locked to Telegram Bot — AvoKing Web Store Flash Sales live exclusively inside /admin/avoking!
        target_channel = "telegram"

        cat_ids = [int(x) for x in form.getlist("category_ids") if str(x).isdigit()]
        prod_ids = [int(x) for x in form.getlist("product_ids") if str(x).isdigit()]

        if scope_type == "categories" and not cat_ids:
            request.session["sales_error"] = "Please select at least one category for a Category-scoped sale."
            return RedirectResponse(url="/admin/sales-center", status_code=303)
        if scope_type == "products" and not prod_ids:
            request.session["sales_error"] = "Please select at least one product for a Product-scoped sale."
            return RedirectResponse(url="/admin/sales-center", status_code=303)

        ends_at = _parse_datetime_local(form.get("ends_at"))
        allow_stack = form.get("allow_promo_stacking") == "1"
        min_price = _parse_optional_price(form.get("min_price"))
        max_price = _parse_optional_price(form.get("max_price"))
        if min_price is not None and max_price is not None and min_price > max_price:
            request.session["sales_error"] = "Min Price cannot be greater than Max Price."
            return RedirectResponse(url="/admin/sales-center", status_code=303)

        async with Database().session() as s:
            camp = DiscountCampaign(
                name=name,
                discount_percent=pct,
                scope_type=scope_type,
                category_ids=cat_ids if scope_type == "categories" else None,
                product_ids=prod_ids if scope_type == "products" else None,
                min_price=min_price,
                max_price=max_price,
                target_channel=target_channel,
                allow_promo_stacking=allow_stack,
                is_active=True,
                ends_at=ends_at,
            )
            s.add(camp)
            await s.commit()
            await s.refresh(camp)
            new_id = camp.id

        invalidate_sales_cache()
        await log_audit(
            "flash_sale_created",
            user_id=user_id,
            resource_type="DiscountCampaign",
            resource_id=str(new_id),
            details=f"name={name} pct={pct}% scope={scope_type} price_range={min_price}-{max_price}",
        )
        request.session["sales_success"] = f"🔥 Sale '{name}' (-{pct}%) is LIVE now! Review the ready announcement below to post to your Channel or All Users."
        return RedirectResponse(url=f"/admin/sales-center?announce={new_id}", status_code=303)

    @expose("/sales-center/change-channel", methods=["POST"])
    async def change_sale_channel(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _can_manage_sales(perms):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Invalid CSRF token", status_code=403)
        cid_raw = str(form.get("campaign_id") or "").strip()
        target_ch = str(form.get("target_channel") or "all").strip().lower()
        if target_ch not in ("all", "telegram", "avoking"):
            target_ch = "all"
        if cid_raw.isdigit():
            async with Database().session() as s:
                camp = await s.get(DiscountCampaign, int(cid_raw))
                if camp:
                    camp.target_channel = target_ch
                    await s.commit()
                    invalidate_sales_cache()
                    request.session["sales_success"] = f"Updated channel for '{camp.name}' → {target_ch.upper()}"
        return RedirectResponse(url="/admin/sales-center", status_code=303)

    @expose("/sales-center/toggle-sale", methods=["POST"])
    async def toggle_sale_campaign(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _can_manage_sales(perms):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Invalid CSRF token", status_code=403)

        cid_raw = str(form.get("campaign_id") or "").strip()
        if not cid_raw.isdigit():
            return RedirectResponse(url="/admin/sales-center", status_code=303)

        async with Database().session() as s:
            camp = await s.get(DiscountCampaign, int(cid_raw))
            if camp:
                camp.is_active = not bool(camp.is_active)
                state_txt = "activated" if camp.is_active else "paused"
                await s.commit()
                invalidate_sales_cache()
                await log_audit("flash_sale_toggled", user_id=user_id, resource_type="DiscountCampaign", resource_id=str(camp.id), details=state_txt)
                request.session["sales_success"] = f"Campaign '{camp.name}' {state_txt}."

        return RedirectResponse(url="/admin/sales-center", status_code=303)

    @expose("/sales-center/remove-sale", methods=["POST"])
    async def delete_sale_campaign(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _can_manage_sales(perms):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Invalid CSRF token", status_code=403)

        cid_raw = str(form.get("campaign_id") or "").strip()
        if not cid_raw.isdigit():
            return RedirectResponse(url="/admin/sales-center", status_code=303)

        async with Database().session() as s:
            camp = await s.get(DiscountCampaign, int(cid_raw))
            if camp:
                cname = camp.name
                await s.delete(camp)
                await s.commit()
                invalidate_sales_cache()
                await log_audit("flash_sale_deleted", user_id=user_id, resource_type="DiscountCampaign", resource_id=cid_raw, details=cname)
                request.session["sales_success"] = f"Deleted campaign '{cname}' and restored regular prices."

        return RedirectResponse(url="/admin/sales-center", status_code=303)

    @expose("/sales-center/announce-channel", methods=["POST"])
    async def announce_sale_channel(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _can_manage_sales(perms):
            return PlainTextResponse("Forbidden", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Invalid CSRF token", status_code=403)

        cid_raw = str(form.get("campaign_id") or "").strip()
        msg_text = str(form.get("message_text") or "").strip()
        announce_lang = str(form.get("announce_lang") or "ar").strip().lower()
        if not msg_text:
            request.session["sales_error"] = "Announcement text cannot be empty."
            return RedirectResponse(url=f"/admin/sales-center?announce={cid_raw}", status_code=303)

        if not bot_runtime.bot:
            request.session["sales_error"] = "Bot is currently disconnected. Connect the bot first."
            return RedirectResponse(url=f"/admin/sales-center?announce={cid_raw}", status_code=303)

        growth_cfg = await get_growth_settings(force_refresh=True)
        if not growth_cfg or not (growth_cfg.sales_feed_channel or "").strip():
            request.session["sales_error"] = "No Channel configured yet. Set your Channel in Growth & Loyalty Center first."
            return RedirectResponse(url=f"/admin/sales-center?announce={cid_raw}", status_code=303)

        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        target = _normalize_channel_target(growth_cfg.sales_feed_channel)
        uname = bot_runtime.bot_username
        if not uname or uname == "bot":
            try:
                me = await bot_runtime.bot.get_me()
                if me and me.username:
                    uname = me.username
                    bot_runtime.bot_username = uname
            except Exception:
                pass
        reply_markup = None
        if uname and uname != "bot":
            if announce_lang == "en":
                btn_label = "🔥 Browse Deals"
            elif announce_lang == "ar":
                btn_label = "🔥 تصفّح العروض"
            else:
                btn_label = "🔥 Browse Deals · تصفّح العروض"
            reply_markup = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=btn_label, url=f"https://t.me/{uname}?start=shop")]]
            )

        try:
            await bot_runtime.bot.send_message(
                chat_id=target,
                text=msg_text[:4096],
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
            if cid_raw.isdigit():
                async with Database().session() as s:
                    camp = await s.get(DiscountCampaign, int(cid_raw))
                    if camp:
                        camp.announced_channel_at = datetime.now(timezone.utc)
                        await s.commit()
            await log_audit("flash_sale_channel_post", user_id=user_id, resource_type="DiscountCampaign", resource_id=cid_raw, details=f"target={target}")
            request.session["sales_success"] = f"📢 Flash Sale announcement published to {target}!"
        except Exception as exc:
            request.session["sales_error"] = f"Failed to post to {target}: {exc}"

        return RedirectResponse(url=f"/admin/sales-center?announce={cid_raw}", status_code=303)

    @expose("/sales-center/announce-broadcast", methods=["POST"])
    async def announce_sale_broadcast(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _can_broadcast(perms):
            return PlainTextResponse("Forbidden: BROADCAST permission required", status_code=403)
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Invalid CSRF token", status_code=403)

        cid_raw = str(form.get("campaign_id") or "").strip()
        msg_text = str(form.get("message_text") or "").strip()
        raw_locale = str(form.get("target_locale") or "").strip().lower()
        target_locale = None if (not raw_locale or raw_locale == "all") else raw_locale

        is_valid, err_msg, safe_text = await validate_payload(msg_text, None, target_locale)
        if not is_valid:
            request.session["sales_error"] = err_msg or "Invalid broadcast message."
            return RedirectResponse(url=f"/admin/sales-center?announce={cid_raw}", status_code=303)

        b_camp = await create_draft(user_id, target_locale, safe_text, None)
        if cid_raw.isdigit():
            async with Database().session() as s:
                camp = await s.get(DiscountCampaign, int(cid_raw))
                if camp:
                    camp.announced_broadcast_id = b_camp.id
                    await s.commit()

        await log_audit(
            "flash_sale_broadcast_draft",
            user_id=user_id,
            resource_type="DiscountCampaign",
            resource_id=cid_raw,
            details=f"broadcast_id={b_camp.id}",
        )
        return RedirectResponse(url=f"/admin/broadcasts/preview?id={b_camp.id}", status_code=303)
