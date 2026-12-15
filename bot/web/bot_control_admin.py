"""Phase 9 Web Admin: One-Click Bot Connect / Disconnect / Switch Bot Token."""

from __future__ import annotations

import secrets
import time
from typing import Optional

from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import Permission, User
from bot.misc.services.bot_runtime import bot_runtime


def _generate_csrf(request: Request) -> str:
    existing = request.session.get("bot_control_csrf")
    issued_at = request.session.get("bot_control_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["bot_control_csrf"] = token
    request.session["bot_control_csrf_at"] = time.time()
    return token


def _verify_csrf(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("bot_control_csrf")
    issued_at = request.session.get("bot_control_csrf_at", 0)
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


class BotControlView(BaseView):
    """Visible sidebar entry for Bot Connection Control (GET only)."""

    name = "Bot Control"
    icon = "fa-solid fa-robot"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/bot-control", methods=["GET"])
    async def bot_control_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        if bot_runtime.bot and (not bot_runtime.bot_username or bot_runtime.bot_username == "bot"):
            try:
                me = await bot_runtime.bot.get_me()
                if me and me.username:
                    bot_runtime.bot_username = me.username
                    bot_runtime.bot_id = me.id
            except Exception:
                pass

        return await self.templates.TemplateResponse(
            request,
            "admin/bot_control.html",
            {
                "csrf_token": _generate_csrf(request),
                "status": bot_runtime.status_dict(),
                "error": request.session.pop("bot_ctrl_error", None),
                "success": request.session.pop("bot_ctrl_success", None),
            },
        )


class BotControlActionView(BaseView):
    """Hidden BaseView for Bot Control POST actions."""

    name = "Bot Control Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/bot-control/disconnect", methods=["POST"])
    async def disconnect_bot_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        ok, msg = await bot_runtime.disconnect()
        request.session["bot_ctrl_success" if ok else "bot_ctrl_error"] = msg
        await log_audit("bot_disconnected", user_id=user_id, resource_type="Bot", details=msg)
        return RedirectResponse(request.url_for("admin:bot_control_get"), status_code=303)

    @expose("/bot-control/connect", methods=["POST"])
    async def connect_bot_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        ok, msg = await bot_runtime.connect()
        request.session["bot_ctrl_success" if ok else "bot_ctrl_error"] = msg
        await log_audit("bot_connected", user_id=user_id, resource_type="Bot", details=msg)
        return RedirectResponse(request.url_for("admin:bot_control_get"), status_code=303)

    @expose("/bot-control/switch-token", methods=["POST"])
    async def switch_bot_token_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        new_token = str(form.get("new_token", "") or "").strip()
        ok, msg = await bot_runtime.connect(new_token=new_token)
        request.session["bot_ctrl_success" if ok else "bot_ctrl_error"] = msg
        await log_audit("bot_token_switched", user_id=user_id, resource_type="Bot", details=msg)
        return RedirectResponse(request.url_for("admin:bot_control_get"), status_code=303)
