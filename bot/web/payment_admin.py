"""Protected SQLAdmin views for Phase 7A Payment Provider Settings and Payment Intents."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import secrets
import time
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from bot.database.main import Database
from bot.database.methods.audit import log_audit
from bot.database.models.main import (
    PaymentIntent,
    PaymentProviderSettings,
    Permission,
    User,
)
from bot.misc.services.payment_core import (
    PROVIDER_VERIFIERS,
    VALID_PROVIDER_KEYS,
    ensure_default_providers,
)
from bot.misc.services.payment_verifiers import register_all_payment_verifiers

register_all_payment_verifiers()


def _generate_csrf_token(request: Request) -> str:
    existing = request.session.get("payment_center_csrf")
    issued_at = request.session.get("payment_center_csrf_at", 0)
    if existing and (time.time() - issued_at) <= 3600:
        return existing
    token = secrets.token_hex(32)
    request.session["payment_center_csrf"] = token
    request.session["payment_center_csrf_at"] = time.time()
    return token


def _verify_csrf_token(request: Request, submitted: Optional[str]) -> bool:
    expected = request.session.get("payment_center_csrf")
    issued_at = request.session.get("payment_center_csrf_at", 0)
    return bool(
        expected
        and submitted
        and time.time() - issued_at <= 3600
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


class PaymentCenterView(BaseView):
    """Visible sidebar entry for Payment Settings & Intents (GET only)."""

    name = "Payment Center"
    icon = "fa-solid fa-credit-card"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    @expose("/payment-center", methods=["GET"])
    async def payment_center_get(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        async with Database().session() as session:
            providers = await ensure_default_providers(session)
            await session.commit()
            intents = (
                await session.execute(select(PaymentIntent).order_by(PaymentIntent.id.desc()).limit(30))
            ).scalars().all()

        csrf_token = _generate_csrf_token(request)
        from bot.misc.env import EnvKeys
        from bot.misc.services.growth_service import get_growth_settings
        from bot.misc.services.payment_verifiers import resolve_cryptobot_token, resolve_provider_api_credentials

        g_cfg = await get_growth_settings(force_refresh=True)
        bep20_min_withdraw = Decimal(str(getattr(g_cfg, "binance_bep20_min_withdraw", "5.00") or "5.00")).quantize(Decimal("0.01"))

        provider_api_ready = {}
        for p in providers:
            if p.provider_key == "bybit_uid":
                k, s_val = resolve_provider_api_credentials(p, EnvKeys.BYBIT_API_KEY, EnvKeys.BYBIT_API_SECRET)
                provider_api_ready[p.provider_key] = bool(k and s_val)
            elif p.provider_key == "binance_pay":
                k, s_val = resolve_provider_api_credentials(p, EnvKeys.BINANCE_API_KEY, EnvKeys.BINANCE_API_SECRET)
                provider_api_ready[p.provider_key] = bool(k and s_val)
            elif p.provider_key == "cryptobot":
                provider_api_ready[p.provider_key] = bool(resolve_cryptobot_token(p))
            else:
                provider_api_ready[p.provider_key] = True

        return await self.templates.TemplateResponse(
            request,
            "admin/payment_center.html",
            {
                "csrf_token": csrf_token,
                "providers": providers,
                "active_verifiers": set(PROVIDER_VERIFIERS.keys()),
                "provider_api_ready": provider_api_ready,
                "bep20_min_withdraw": bep20_min_withdraw,
                "intents": intents,
                "error": request.session.pop("payment_error", None),
                "success": request.session.pop("payment_success", None),
            },
        )


class PaymentActionView(BaseView):
    """Hidden BaseView for Payment Center POST actions."""

    name = "Payment Actions"

    def is_accessible(self, request: Request) -> bool:
        return bool(request.session.get("authenticated"))

    def is_visible(self, request: Request) -> bool:
        return False

    @expose("/payment-center/save-provider", methods=["POST"])
    async def save_provider_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        provider_key = str(form.get("provider_key", "")).strip()
        if provider_key not in VALID_PROVIDER_KEYS:
            request.session["payment_error"] = "Invalid payment provider key."
            return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)

        is_enabled = form.get("is_enabled") in ("1", "on", "true", "yes")
        destination = str(form.get("destination", "") or "").strip()
        instructions = str(form.get("instructions", "") or "").strip() or None
        raw_api_key = str(form.get("api_key", "") or "").strip()
        raw_api_secret = str(form.get("api_secret", "") or "").strip()
        clear_api_creds = form.get("clear_api_creds") in ("1", "on", "true", "yes")

        if is_enabled and not destination and provider_key != "cryptobot":
            request.session["payment_error"] = f"Cannot enable '{provider_key}' without a destination wallet address or UID."
            return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)

        # Basic destination format guardrails
        if destination:
            if provider_key in ("usdt_bep20", "usdt_polygon") and not (destination.startswith("0x") and len(destination) == 42):
                net_label = "USDT BEP20" if provider_key == "usdt_bep20" else "USDT Polygon"
                request.session["payment_error"] = f"{net_label} address must start with '0x' and be 42 characters long."
                return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)
            if provider_key == "usdt_ton":
                from bot.misc.services.payment_verifiers import ton_address_to_raw
                if not ton_address_to_raw(destination):
                    request.session["payment_error"] = "Invalid TON address. Copy your USDT (TON) receiving address from Trust Wallet (starts with UQ... or EQ...)."
                    return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)
            if provider_key == "cryptobot":
                if destination.upper() != "ENV" and (":" not in destination or len(destination) < 16):
                    request.session["payment_error"] = "Invalid CryptoBot API Token. Open @CryptoBot → Crypto Pay → Your App → API Token and paste the full token."
                    return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)
            if provider_key == "usdt_trc20" and not (destination.startswith("T") and 30 <= len(destination) <= 40):
                request.session["payment_error"] = "USDT TRC20 address must start with 'T' (34 chars standard TRON address)."
                return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)
            if provider_key == "telegram_stars":
                try:
                    stars_rate = Decimal(destination)
                    if stars_rate <= 0 or stars_rate > Decimal("10000"):
                        raise ValueError
                except (ValueError, InvalidOperation):
                    request.session["payment_error"] = "Telegram Stars rate must be a positive number (e.g. 80 Stars per $1)."
                    return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)

        try:
            min_amount = Decimal(str(form.get("min_amount", "0.10")).strip()).quantize(Decimal("0.01"))
            max_amount = Decimal(str(form.get("max_amount", "10000.00")).strip()).quantize(Decimal("0.01"))
            expiry_minutes = int(str(form.get("expiry_minutes", "30")).strip())
            required_confirmations = int(str(form.get("required_confirmations", "3")).strip())
            if min_amount < 0 or max_amount < min_amount or expiry_minutes < 5 or required_confirmations < 0:
                raise ValueError
        except (ValueError, InvalidOperation):
            request.session["payment_error"] = "Invalid limits, expiry (>= 5 min), or confirmations."
            return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)

        async with Database().session() as session:
            await ensure_default_providers(session)
            prov = (
                await session.execute(
                    select(PaymentProviderSettings).where(PaymentProviderSettings.provider_key == provider_key)
                )
            ).scalar_one()
            if provider_key == "cryptobot":
                from bot.misc.services.payment_verifiers import encrypt_provider_secret, resolve_cryptobot_token
                if destination:
                    if destination.upper() == "ENV":
                        prov.destination = "ENV"
                        prov.api_secret_encrypted = None
                    else:
                        prov.api_secret_encrypted = encrypt_provider_secret(destination)
                        prov.destination = "CONFIGURED"
                elif is_enabled and not resolve_cryptobot_token(prov):
                    request.session["payment_error"] = "Cannot enable 'cryptobot' without an API token."
                    return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)
            else:
                prov.destination = destination or None
            prov.is_enabled = is_enabled
            prov.min_amount = min_amount
            prov.max_amount = max_amount
            prov.expiry_minutes = expiry_minutes
            prov.required_confirmations = required_confirmations
            prov.instructions = instructions
            if provider_key in ("bybit_uid", "binance_pay"):
                from bot.misc.services.payment_verifiers import encrypt_provider_secret
                if clear_api_creds:
                    prov.api_key_encrypted = None
                    prov.api_secret_encrypted = None
                else:
                    if raw_api_key:
                        prov.api_key_encrypted = encrypt_provider_secret(raw_api_key)
                    if raw_api_secret:
                        prov.api_secret_encrypted = encrypt_provider_secret(raw_api_secret)
            await session.commit()

        await log_audit(
            "payment_provider_updated",
            user_id=user_id,
            resource_type="PaymentProviderSettings",
            resource_id=provider_key,
            details=f"enabled={is_enabled}, min={min_amount}, max={max_amount}, exp={expiry_minutes}m",
            ip_address=request.client.host if request.client else None,
        )
        request.session["payment_success"] = f"Saved settings for {prov.display_name}."
        return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)

    @expose("/payment-center/save-bep20-min", methods=["POST"])
    async def save_bep20_min_post(self, request: Request):
        user_id, perms = await _get_admin_permissions(request)
        if not user_id or not _has_perm(perms, Permission.SETTINGS_MANAGE):
            return PlainTextResponse("Forbidden: SETTINGS_MANAGE permission required", status_code=403)

        form = await request.form()
        if not _verify_csrf_token(request, form.get("csrf_token")):
            return PlainTextResponse("Forbidden: Invalid CSRF token", status_code=403)

        try:
            new_min = Decimal(str(form.get("binance_bep20_min_withdraw", "5")).strip()).quantize(Decimal("0.01"))
            if new_min <= Decimal("0.00") or new_min > Decimal("1000.00"):
                raise ValueError
        except (ValueError, InvalidOperation):
            request.session["payment_error"] = "Binance BEP20 minimum withdrawal must be between $0.01 and $1000."
            return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)

        from bot.database.models.main import GrowthSettings
        from bot.misc.services.growth_service import invalidate_growth_settings_cache

        async with Database().session() as session:
            row = await session.get(GrowthSettings, 1)
            if row is None:
                row = GrowthSettings(id=1)
                session.add(row)
            row.binance_bep20_min_withdraw = new_min
            await session.commit()

        invalidate_growth_settings_cache()
        await log_audit(
            "binance_bep20_min_updated",
            user_id=user_id,
            resource_type="GrowthSettings",
            resource_id="1",
            details=f"binance_bep20_min_withdraw={new_min}",
            ip_address=request.client.host if request.client else None,
        )
        compact = str(int(new_min)) if new_min == new_min.to_integral_value() else f"{new_min.normalize():f}"
        request.session["payment_success"] = f"Updated Binance BEP20 minimum withdrawal note to ${compact} across all checkout & invoice screens!"
        return RedirectResponse(request.url_for("admin:payment_center_get"), status_code=303)
