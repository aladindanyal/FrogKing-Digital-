"""Hybrid Support System Web Admin: 🎧 Support Inbox (2-pane ticket chat + Direct Telegram contact config)."""

from __future__ import annotations

import datetime
import html
import os
from pathlib import Path
import re
import secrets
import time
from typing import Optional
from urllib.parse import quote_plus

from aiogram.enums import ButtonStyle
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.methods.read import get_store_settings
from bot.database.models.main import Permission, StoreSettings, SupportMessage, SupportTicket, User
from bot.misc.services.bot_runtime import bot_runtime


_PRIVATE_SUPPORT_ATTACHMENTS_DIR = Path("data/private/support_attachments").resolve()
_LEGACY_SUPPORT_ATTACHMENTS_DIR = Path("data/uploads/support_attachments").resolve()
_ATTACHMENT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(png|jpg|jpeg|webp|gif)$", re.IGNORECASE)


def resolve_support_attachment_file(filename: str) -> Optional[Path]:
    """Safely resolve a support attachment filename from private storage (or legacy uploads dir)."""
    name = (filename or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or not _ATTACHMENT_NAME_RE.fullmatch(name):
        return None
    for root in (_PRIVATE_SUPPORT_ATTACHMENTS_DIR, _LEGACY_SUPPORT_ATTACHMENTS_DIR):
        try:
            candidate = (root / name).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                return candidate
        except Exception:
            continue
    return None


def support_attachment_url_for(attachment_path: Optional[str]) -> Optional[str]:
    """Return authenticated admin URL for a stored support attachment path (never public /webapp/media)."""
    if not attachment_path:
        return None
    name = Path(str(attachment_path)).name
    if resolve_support_attachment_file(name) is None:
        return None
    return f"/admin/support-inbox/attachment/{name}"


def _generate_csrf(request: Request) -> str:
    existing = request.session.get("support_csrf")
    issued_at = request.session.get("support_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["support_csrf"] = token
    request.session["support_csrf_at"] = time.time()
    return token


def _verify_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("support_csrf")
    issued_at = request.session.get("support_csrf_at", 0)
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


class SupportInboxView(BaseView):
    """Visible sidebar entry for Support Inbox (GET only)."""

    name = "Support Inbox"
    icon = "fa-solid fa-headset"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/support-inbox", methods=["GET"])
    async def support_inbox_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not Permission.has_any_admin_perm(perms):
            return PlainTextResponse("Forbidden: admin permission required", status_code=403)

        status_filter = (request.query_params.get("status") or "all").strip().lower()
        if status_filter not in ("all", "open", "answered", "closed"):
            status_filter = "all"

        raw_tid = (request.query_params.get("ticket_id") or "").strip()
        selected_tid = int(raw_tid) if raw_tid.isdigit() else None

        settings = await get_store_settings()
        support_username = getattr(settings, "support_username", "") or "" if settings else ""

        async with Database().session() as s:
            count_rows = (
                await s.execute(select(SupportTicket.status, func.count(SupportTicket.id)).group_by(SupportTicket.status))
            ).all()
            counts = {"open": 0, "answered": 0, "closed": 0}
            for st, cnt in count_rows:
                if st in counts:
                    counts[st] = int(cnt or 0)
            counts["total"] = sum(counts.values())

            q = select(SupportTicket).order_by(SupportTicket.last_message_at.desc()).limit(60)
            if status_filter != "all":
                q = q.where(SupportTicket.status == status_filter)
            tickets = list((await s.execute(q)).scalars().all())

            user_ids = list({t.user_id for t in tickets})
            user_map: dict[int, User] = {}
            if user_ids:
                u_rows = list((await s.execute(select(User).where(User.telegram_id.in_(user_ids)))).scalars().all())
                user_map = {int(u.telegram_id): u for u in u_rows}

            selected_ticket = None
            selected_user = None
            selected_messages: list[SupportMessage] = []

            if selected_tid is not None:
                selected_ticket = await s.get(SupportTicket, selected_tid)
            elif tickets:
                selected_ticket = tickets[0]

            if selected_ticket is not None:
                selected_user = user_map.get(int(selected_ticket.user_id)) or await s.get(User, int(selected_ticket.user_id))
                selected_messages = list(
                    (
                        await s.execute(
                            select(SupportMessage)
                            .where(SupportMessage.ticket_id == selected_ticket.id)
                            .order_by(SupportMessage.created_at.asc())
                        )
                    )
                    .scalars()
                    .all()
                )

        ticket_cards = []
        for t in tickets:
            u = user_map.get(int(t.user_id))
            cname = (
                (u.first_name if u and u.first_name else None)
                or (f"@{u.telegram_username}" if u and u.telegram_username else None)
                or f"User {t.user_id}"
            )
            ticket_cards.append(
                {
                    "id": t.id,
                    "code": t.ticket_code,
                    "user_id": t.user_id,
                    "customer_name": cname,
                    "customer_username": u.telegram_username if u else None,
                    "order_public_id": t.order_public_id,
                    "subject": t.subject,
                    "status": t.status,
                    "last_time": t.last_message_at.strftime("%d %b · %H:%M") if t.last_message_at else "",
                }
            )

        attachment_urls = {
            m.id: support_attachment_url_for(getattr(m, "attachment_path", None))
            for m in selected_messages
            if getattr(m, "attachment_path", None)
        }

        return await self.templates.TemplateResponse(
            request,
            "admin/support_inbox.html",
            context={
                "request": request,
                "csrf_token": _generate_csrf(request),
                "counts": counts,
                "status_filter": status_filter,
                "tickets": ticket_cards,
                "selected_ticket": selected_ticket,
                "selected_user": selected_user,
                "selected_messages": selected_messages,
                "attachment_urls": attachment_urls,
                "support_username": support_username,
                "notice": request.query_params.get("notice"),
                "error": request.query_params.get("error"),
            },
        )


class SupportActionView(BaseView):
    """Hidden POST endpoints for Support Inbox actions."""

    name = "Support Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/support-inbox/attachment/{filename:str}", methods=["GET"])
    async def support_attachment_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not (
            (perms & Permission.USERS_MANAGE) == Permission.USERS_MANAGE
            or (perms & Permission.SETTINGS_MANAGE) == Permission.SETTINGS_MANAGE
        ):
            return PlainTextResponse("Forbidden", status_code=403)
        filename = str(request.path_params.get("filename") or "")
        target = resolve_support_attachment_file(filename)
        if target is None:
            return Response(status_code=404)
        return FileResponse(
            target,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-store",
            },
        )

    @expose("/support-inbox/reply", methods=["POST"])
    async def support_reply_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not Permission.has_any_admin_perm(perms):
            return PlainTextResponse("Forbidden", status_code=403)

        is_ajax = (request.headers.get("x-requested-with") or "").lower() == "fetch"
        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            if is_ajax:
                return JSONResponse({"ok": False, "error": "Invalid CSRF token"}, status_code=403)
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        raw_tid = str(form.get("ticket_id") or "").strip()
        status_filter = str(form.get("status_filter") or "all").strip()
        body = str(form.get("reply_body") or "").strip()
        upload = form.get("attachment")
        has_upload = bool(upload and getattr(upload, "filename", ""))

        if not raw_tid.isdigit() or (not body and not has_upload):
            if is_ajax:
                return JSONResponse({"ok": False, "error": "Please write a reply or attach an image."}, status_code=400)
            return RedirectResponse(
                f"/admin/support-inbox?status={quote_plus(status_filter)}&error={quote_plus('Please write a reply or attach an image.')}",
                status_code=303,
            )

        attachment_path = None
        if has_upload:
            from bot.web.admin import handle_managed_image_upload
            try:
                rel_path, _ = await handle_managed_image_upload(
                    upload,
                    os.path.join("data", "private", "support_attachments"),
                    "data/private/support_attachments",
                )
                attachment_path = rel_path
            except Exception as exc:
                err_msg = getattr(exc, "detail", None) or "Invalid image file."
                if is_ajax:
                    return JSONResponse({"ok": False, "error": str(err_msg)}, status_code=400)
                return RedirectResponse(
                    f"/admin/support-inbox?status={quote_plus(status_filter)}&error={quote_plus(str(err_msg))}",
                    status_code=303,
                )

        tid = int(raw_tid)
        now = datetime.datetime.now(datetime.timezone.utc)
        body_to_store = body[:3500] if body else ""
        async with Database().session() as s:
            ticket = await s.get(SupportTicket, tid)
            if not ticket:
                if is_ajax:
                    return JSONResponse({"ok": False, "error": "Ticket not found."}, status_code=404)
                return RedirectResponse(
                    f"/admin/support-inbox?error={quote_plus('Ticket not found.')}",
                    status_code=303,
                )

            ticket.status = "answered"
            ticket.updated_at = now
            ticket.last_message_at = now
            msg_row = SupportMessage(
                ticket_id=ticket.id,
                sender_role="admin",
                sender_telegram_id=user_id,
                body=body_to_store,
                attachment_path=attachment_path,
                created_at=now,
            )
            s.add(msg_row)
            await s.commit()
            target_uid = int(ticket.user_id)
            tcode = ticket.ticket_code
            msg_id = msg_row.id

        # Deliver reply (photo or text) directly to customer inside Telegram
        delivered = False
        bot = getattr(bot_runtime, "bot", None)
        if bot is not None:
            try:
                header = f"🛡️ <b>Support Reply · <code>{html.escape(tcode)}</code></b>"
                caption_or_text = f"{header}\n\n{html.escape(body_to_store)}" if body_to_store else header
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="✍️ Reply to Ticket",
                                callback_data=f"support:reply:{tid}",
                                style=ButtonStyle.PRIMARY,
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="📂 View Full Ticket",
                                callback_data=f"support:view:{tid}",
                            )
                        ],
                    ]
                )
                if attachment_path and os.path.isfile(attachment_path):
                    await bot.send_photo(
                        chat_id=target_uid,
                        photo=FSInputFile(attachment_path),
                        caption=caption_or_text[:1024],
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                else:
                    await bot.send_message(chat_id=target_uid, text=caption_or_text, reply_markup=kb, parse_mode="HTML")
                delivered = True
            except Exception:
                delivered = False

        attachment_url = support_attachment_url_for(attachment_path) if attachment_path else None

        await log_audit("support_ticket_replied", user_id=user_id, resource_id=tid, details=f"delivered={delivered}")
        msg = "Reply sent to customer in Telegram!" if delivered else "Reply saved (customer could not be reached on Telegram)."
        if is_ajax:
            return JSONResponse(
                {
                    "ok": True,
                    "delivered": delivered,
                    "notice": msg,
                    "message": {
                        "id": msg_id,
                        "sender_role": "admin",
                        "body": body_to_store,
                        "attachment_url": attachment_url,
                        "created_at": now.strftime("%d %b %H:%M"),
                    },
                }
            )
        return RedirectResponse(
            f"/admin/support-inbox?status={quote_plus(status_filter)}&ticket_id={tid}&notice={quote_plus(msg)}",
            status_code=303,
        )

    @expose("/support-inbox/status", methods=["POST"])
    async def support_status_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not Permission.has_any_admin_perm(perms):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        raw_tid = str(form.get("ticket_id") or "").strip()
        new_status = str(form.get("new_status") or "").strip().lower()
        status_filter = str(form.get("status_filter") or "all").strip()

        if not raw_tid.isdigit() or new_status not in ("open", "answered", "closed"):
            return RedirectResponse("/admin/support-inbox?error=Invalid+status+update", status_code=303)

        tid = int(raw_tid)
        target_uid = None
        tcode = None
        target_lang = "en"
        async with Database().session() as s:
            ticket = await s.get(SupportTicket, tid)
            if ticket:
                ticket.status = new_status
                ticket.updated_at = datetime.datetime.now(datetime.timezone.utc)
                target_uid = int(ticket.user_id)
                tcode = ticket.ticket_code
                u_obj = await s.get(User, target_uid)
                if u_obj and getattr(u_obj, "language_code", None):
                    target_lang = str(u_obj.language_code).lower()[:2]
                await s.commit()

        # Notify customer in Telegram asynchronously so Close Ticket returns instantly
        if new_status == "closed" and target_uid and tcode and os.getenv("DISABLE_TELEGRAM_POLLING", "0") not in ("1", "true", "True"):
            bot = getattr(bot_runtime, "bot", None)
            if bot is not None:
                is_ar = target_lang == "ar"
                closed_text = (
                    f"🔒 <b>تم إغلاق تذكرة الدعم · <code>{html.escape(tcode)}</code></b>\n\n"
                    "تم إغلاق هذه التذكرة من قِبل فريق الدعم الفني ولا يمكن الرد عليها مجدداً.\n"
                    "إذا احتجت أي مساعدة أخرى يمكنك فتح تذكرة جديدة في أي وقت 👇"
                    if is_ar
                    else f"🔒 <b>Support Ticket Closed · <code>{html.escape(tcode)}</code></b>\n\n"
                    "This ticket has been closed by our support team and no longer accepts replies.\n"
                    "If you need any further help, you can open a new ticket anytime 👇"
                )
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="🎫 فتح تذكرة جديدة" if is_ar else "🎫 Open New Ticket",
                                callback_data="support:new",
                                style=ButtonStyle.PRIMARY,
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="🏠 القائمة الرئيسية" if is_ar else "🏠 Back to Menu",
                                callback_data="back_to_menu",
                            )
                        ],
                    ]
                )

                async def _send_closed_notice():
                    try:
                        import asyncio
                        await asyncio.wait_for(
                            bot.send_message(chat_id=target_uid, text=closed_text, reply_markup=kb, parse_mode="HTML"),
                            timeout=10.0,
                        )
                    except Exception:
                        pass

                import asyncio
                asyncio.create_task(_send_closed_notice())

        await log_audit("support_ticket_status", user_id=user_id, resource_id=tid, details=f"status={new_status}")
        return RedirectResponse(
            f"/admin/support-inbox?status={quote_plus(status_filter)}&ticket_id={tid}&notice={quote_plus(f'Ticket marked as {new_status}!')}",
            status_code=303,
        )

    @expose("/support-inbox/direct-contact", methods=["POST"])
    async def support_direct_contact_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not Permission.has_any_admin_perm(perms):
            return PlainTextResponse("Forbidden", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        val = str(form.get("support_username") or "").strip()[:128]
        async with Database().session() as s:
            settings = (await s.execute(select(StoreSettings).limit(1))).scalar_one_or_none()
            if settings:
                settings.support_username = val or None
                await s.commit()

        await log_audit("support_direct_contact_updated", user_id=user_id, details=f"support_username={val or 'cleared'}")
        return RedirectResponse(
            f"/admin/support-inbox?notice={quote_plus('Direct Telegram support contact saved!')}",
            status_code=303,
        )
