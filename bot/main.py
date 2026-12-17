import asyncio
import logging
import os
import secrets
import sys
import json
from pathlib import Path
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage

from bot.database.methods import check_category_cached
from bot.handlers.admin.shop_management_states import init_stats_cache
from bot.misc import EnvKeys
from bot.handlers import register_all_handlers
from bot.database.models import register_models
from bot.logger_mesh import configure_logging
from bot.middleware import setup_rate_limiting, RateLimitConfig
from bot.middleware.security import SecurityMiddleware, AuthenticationMiddleware
from bot.middleware.i18n import I18nMiddleware
from bot.misc.caching import init_cache_manager, get_cache_manager
from bot.misc.caching import CacheScheduler
from bot.misc.caching import get_redis_storage
from bot.misc.services import RecoveryManager, CleanupManager
from bot.misc.metrics import init_metrics, get_metrics, AnalyticsMiddleware
from bot.database.main import Database as _Database

# Global variables for components
recovery_manager = None
cleanup_manager = None
restock_dispatcher = None
outbox_dispatcher = None
broadcast_dispatcher = None
referral_worker = None
followup_worker = None
smm_worker = None
renewal_worker = None
digital_supplier_worker = None
admin_server = None
admin_server_task = None
cache_scheduler = None
webhook_active = False

# Global middleware instances for access from handlers
security_middleware: SecurityMiddleware = None
auth_middleware: AuthenticationMiddleware = None
rate_limit_middleware = None


async def __on_start_up(dp: Dispatcher, bot: Bot) -> None:
    """Initialize bot on startup"""
    global recovery_manager, admin_server

    # Registration of handlers and models
    register_all_handlers(dp)
    await register_models()

    # Add security middleware (using global instances for handler access)
    global security_middleware, auth_middleware
    security_middleware = SecurityMiddleware()
    auth_middleware = AuthenticationMiddleware()
    await auth_middleware.load_blocked_users()

    # Setting Rate Limiting (shares auth_middleware's role cache)
    rate_config = RateLimitConfig(
        global_limit=30,
        global_window=60,
        ban_duration=300,
        admin_bypass=True,
        action_limits={
            'payment': (10, 60),  # 10 times per minute
            'shop_view': (60, 60),  # 60 times per minute
            'buy_item': (5, 60),  # 5 purchases per minute
            'top_up': (5, 300),  # 5 top-ups in 5 minutes
            'refresh': (1, 2),  # 1 time per 2 seconds
        }
    )
    global rate_limit_middleware
    rate_limit_middleware = setup_rate_limiting(dp, rate_config, auth_middleware=auth_middleware)

    # Initializing metrics
    metrics = init_metrics()
    analytics_middleware = AnalyticsMiddleware(metrics)

    # Middleware execution order (last registered executes first):
    # SecurityMiddleware -> AuthenticationMiddleware -> AnalyticsMiddleware -> RateLimitMiddleware -> Handler
    dp.message.middleware(analytics_middleware)
    dp.callback_query.middleware(analytics_middleware)

    i18n_middleware = I18nMiddleware()
    dp.message.middleware(i18n_middleware)
    dp.callback_query.middleware(i18n_middleware)
    dp.message.middleware(auth_middleware)
    dp.callback_query.middleware(auth_middleware)
    if hasattr(dp, "pre_checkout_query"):
        dp.pre_checkout_query.middleware(auth_middleware)

    dp.message.middleware(security_middleware)
    dp.callback_query.middleware(security_middleware)

    logging.info("Security middleware initialized")

    storage = get_redis_storage()
    if isinstance(storage, RedisStorage):
        # Use the same Redis for caching
        await init_cache_manager(storage.redis)

        # Initialize the statistics cache
        init_stats_cache()

        # Warm up critical caches at startup
        await warm_up_critical_caches()

        logging.info("Cache system initialized and warmed up")

        # Start cache scheduler only when Redis is available
        global cache_scheduler
        cache_scheduler = CacheScheduler()
        await cache_scheduler.start()
    else:
        logging.warning("Redis not available - caching disabled")

    # Start the recovery system
    recovery_manager = RecoveryManager(bot)
    await recovery_manager.start()

    # Start the cleanup manager
    cleanup_manager = CleanupManager()
    await cleanup_manager.start()

    # Start the restock dispatcher
    from bot.misc.services.restock_dispatcher import restock_dispatcher as rd
    global restock_dispatcher
    restock_dispatcher = rd
    await restock_dispatcher.start(bot)

    # Start outbox dispatcher
    from bot.misc.services.outbox_dispatcher import outbox_dispatcher as od
    global outbox_dispatcher
    outbox_dispatcher = od
    await outbox_dispatcher.start(bot)

    # Start broadcast dispatcher
    from bot.misc.services.broadcast_dispatcher import broadcast_dispatcher as bd
    global broadcast_dispatcher
    broadcast_dispatcher = bd
    await broadcast_dispatcher.start(bot)

    # Mature held referral earnings. This worker never changes store balances.
    from bot.misc.services.referral_worker import referral_availability_worker
    global referral_worker
    referral_worker = referral_availability_worker
    await referral_worker.start()

    # Start Phase 6D-2/6D-3 post-purchase follow-up & abandoned intent recovery worker
    from bot.misc.services.followup_worker import followup_worker as fw
    global followup_worker
    followup_worker = fw
    await followup_worker.start(bot)

    # Register Phase 7B/7C automatic payment verifiers (Binance Pay, Bybit, USDT BEP20, USDT TRC20)
    from bot.misc.services.payment_verifiers import register_all_payment_verifiers
    register_all_payment_verifiers()

    # Start Phase 8C SMM order status polling & auto-refund worker
    from bot.misc.services.smm_worker import smm_worker as sw
    global smm_worker
    smm_worker = sw
    await smm_worker.start(bot)

    # Start Group 2 Subscription Renewal Reminder worker
    from bot.misc.services.renewal_worker import SubscriptionRenewalWorker
    global renewal_worker
    renewal_worker = SubscriptionRenewalWorker(bot, interval_seconds=1800)
    await renewal_worker.start()

    # Start Digital Suppliers auto-sync worker (balance, live stock & auto-prices every 5 mins)
    from bot.misc.services.digital_supplier_worker import DigitalSupplierSyncWorker
    global digital_supplier_worker
    digital_supplier_worker = DigitalSupplierSyncWorker(interval_seconds=300)
    digital_supplier_worker.start()

    # Phase 9: Production security posture checks
    if EnvKeys.ADMIN_PASSWORD in ("", "admin", "password", "123456"):
        logging.warning(
            "SECURITY WARNING: ADMIN_PASSWORD is using a weak/default value. Change it in .env before public launch!"
        )
    secret_key = (getattr(EnvKeys, "SECRET_KEY", "") or "").strip()
    if secret_key in ("", "change-me-in-production") or len(secret_key) < 32:
        if EnvKeys.WEBHOOK_ENABLED == "1":
            raise RuntimeError(
                "SECRET_KEY must be set to a strong random value of at least 32 characters when WEBHOOK_ENABLED=1."
            )
        logging.warning(
            "SECURITY WARNING: SECRET_KEY is short or using the default value. Set a strong random 32+ char SECRET_KEY in .env!"
        )

    # Start the admin web server
    import uvicorn
    from bot.web import create_admin_app

    admin_app = create_admin_app()
    config = uvicorn.Config(
        admin_app,
        host=EnvKeys.ADMIN_HOST,
        port=EnvKeys.ADMIN_PORT,
        log_level="warning",
        proxy_headers=True,
        forwarded_allow_ips=EnvKeys.FORWARDED_ALLOW_IPS,
    )
    admin_server = uvicorn.Server(config)

    async def run_admin_server():
        try:
            await admin_server.serve()
        except asyncio.CancelledError:
            pass

    admin_server_task = asyncio.create_task(run_admin_server())

    if os.getenv("DISABLE_TELEGRAM_POLLING", "0") not in ("1", "true", "True"):
        from bot.misc.services.bot_runtime import sync_bot_commands_and_menu
        await sync_bot_commands_and_menu(bot)

    logging.info(f"Recovery and admin panel initialized on {EnvKeys.ADMIN_HOST}:{EnvKeys.ADMIN_PORT}")


async def __on_shutdown(dp: Dispatcher, bot: Bot) -> None:
    """Initialize bot shutdown"""
    global recovery_manager, cleanup_manager, admin_server, webhook_active, admin_server_task

    logging.info("Starting shutdown...")

    # Create a data directory if it does not exist
    Path("data").mkdir(exist_ok=True)

    # Saving metrics
    metrics = get_metrics()
    if metrics:
        summary = metrics.get_metrics_summary()
        with open("data/final_metrics.json", "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)

    # Recovery Manager Stop
    if recovery_manager:
        await recovery_manager.stop()

    # Cleanup Manager Stop
    if cleanup_manager:
        await cleanup_manager.stop()

    # Restock Dispatcher Stop
    if restock_dispatcher:
        await restock_dispatcher.stop()

    # Outbox Dispatcher Stop
    if outbox_dispatcher:
        await outbox_dispatcher.stop()

    # Broadcast Dispatcher Stop
    if broadcast_dispatcher:
        await broadcast_dispatcher.stop()

    if referral_worker:
        await referral_worker.stop()

    if followup_worker:
        await followup_worker.stop()

    if smm_worker:
        await smm_worker.stop()

    if renewal_worker:
        await renewal_worker.stop()
    if digital_supplier_worker:
        await digital_supplier_worker.stop()

    # Delete webhook if it was active
    if webhook_active:
        try:
            await bot.delete_webhook()
        except Exception as e:
            logging.error(f"Failed to delete webhook: {e}")

    # Admin server stop
    if admin_server:
        admin_server.should_exit = True
        admin_server.force_exit = True
        if admin_server_task:
            try:
                import asyncio
                await asyncio.wait_for(admin_server_task, timeout=2.0)
            except Exception:
                pass

    # Close CryptoPay shared HTTP session
    from bot.misc.services.payment import CryptoPayAPI
    await CryptoPayAPI.close_session()

    # Close database engine
    await _Database().dispose()

    logging.info("Shutdown completed")


async def warm_up_critical_caches():
    """Warming of critical caches at startup"""
    from bot.database.methods.read import (
        get_user_count_cached,
        select_admins_cached
    )

    cache_manager = get_cache_manager()
    if not cache_manager:
        return

    try:
        # Warming up the base stats
        await get_user_count_cached()
        await select_admins_cached()

        # Warming up popular categories and products
        from bot.database.methods import query_categories
        categories = await query_categories(limit=5)
        for category in categories:
            await check_category_cached(category)

        logging.info("Critical caches warmed up successfully")
    except Exception as e:
        logging.error(f"Failed to warm up caches: {e}")


def validate_webhook_secret(secret: str) -> str:
    """Validate Telegram webhook secret token (must be >= 32 chars in webhook mode)."""
    cleaned = (secret or "").strip()
    if len(cleaned) < 32:
        raise RuntimeError(
            "WEBHOOK_SECRET must be configured and at least 32 characters long when WEBHOOK_ENABLED=1."
        )
    return cleaned


def build_telegram_webhook_handler(dp: Dispatcher, bot: Bot, webhook_secret: str):
    """Build an authenticated Starlette POST handler for Telegram webhook updates."""
    expected_secret = validate_webhook_secret(webhook_secret)
    from aiogram.types import Update
    from starlette.requests import Request
    from starlette.responses import Response

    async def webhook_handler(request: Request) -> Response:
        """Process incoming Telegram webhook updates after constant-time secret verification."""
        provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not provided or not secrets.compare_digest(provided, expected_secret):
            return Response(status_code=403)

        body = await request.body()
        try:
            update = Update.model_validate_json(body)
        except Exception as exc:
            logging.warning("Invalid Telegram webhook JSON payload: %s", exc)
            return Response(status_code=400)
        await dp.feed_update(bot=bot, update=update)
        return Response(status_code=200)

    return webhook_handler


async def start_bot() -> None:
    """Start the bot with enhanced security and monitoring"""

    # Logging Configuration
    configure_logging(
        console=EnvKeys.LOG_TO_STDOUT == "1",
        debug=EnvKeys.DEBUG == "1"
    )

    # Logging level setting
    log_level = logging.DEBUG if EnvKeys.DEBUG == "1" else logging.INFO
    logging.basicConfig(
        level=log_level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    # Disconnect unnecessary logs from aiogram
    logging.getLogger("aiogram.dispatcher").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiogram.middlewares").setLevel(logging.WARNING)
    logging.getLogger("uvicorn").setLevel(logging.WARNING)

    # Checking critical environment variables
    from bot.misc.services.bot_runtime import load_persisted_bot_token
    active_token = load_persisted_bot_token() or EnvKeys.TOKEN
    if not active_token:
        logging.critical("Bot token not set! Please set TOKEN environment variable.")
        sys.exit(1)

    if not EnvKeys.OWNER_ID:
        logging.critical("Owner ID not set! Please set OWNER_ID environment variable.")
        sys.exit(1)

    # Retrieve storage (Redis or Memory)
    storage = get_redis_storage() or MemoryStorage()
    if isinstance(storage, MemoryStorage):
        logging.warning(
            "Using MemoryStorage - FSM states will be lost on restart! "
            "Consider setting up Redis for production."
        )

    # Creating a dispatcher
    dp = Dispatcher(storage=storage)

    # Create and run the bot
    async with Bot(
            token=active_token,
            default=DefaultBotProperties(
                parse_mode="HTML",
                link_preview_is_disabled=False,
                protect_content=False,
            ),
    ) as bot:
        # Getting information about the bot (non-fatal if Telegram/VPN is briefly unreachable at boot)
        bot_username = "bot"
        bot_id = int(active_token.split(":", 1)[0]) if active_token.split(":", 1)[0].isdigit() else 0
        if os.getenv("DISABLE_TELEGRAM_POLLING", "0") in ("1", "true", "True"):
            logging.info("DISABLE_TELEGRAM_POLLING=1 — skipping Telegram get_me at boot for instant local preview.")
        else:
            try:
                bot_info = await bot.get_me()
                bot_username = bot_info.username or "bot"
                bot_id = bot_info.id
                logging.info(f"Starting bot: @{bot_username} (ID: {bot_id})")
            except Exception as e:
                logging.warning(
                    f"Telegram unreachable at boot ({e}) — Web Admin & Mini App will still start; "
                    "BotRuntimeController will auto-connect when network/VPN returns."
                )

        # Initialization at startup
        await __on_start_up(dp, bot)

        allowed_updates = [
            "message",
            "callback_query",
            "pre_checkout_query",
            "successful_payment"
        ]

        try:
            global webhook_active
            if EnvKeys.WEBHOOK_ENABLED == "1":
                if not EnvKeys.WEBHOOK_URL:
                    raise RuntimeError("WEBHOOK_URL must be configured when WEBHOOK_ENABLED=1.")
                validated_secret = validate_webhook_secret(EnvKeys.WEBHOOK_SECRET)

                # Webhook mode
                webhook_path = EnvKeys.WEBHOOK_PATH or "/webhook"
                webhook_url = f"{EnvKeys.WEBHOOK_URL}{webhook_path}"

                webhook_handler = build_telegram_webhook_handler(dp, bot, validated_secret)
                from starlette.routing import Route
                admin_server.config.app.routes.append(
                    Route(webhook_path, webhook_handler, methods=["POST"])
                )

                await bot.set_webhook(
                    url=webhook_url,
                    secret_token=validated_secret,
                    allowed_updates=allowed_updates,
                )
                webhook_active = True
                logging.info(f"Webhook set: {webhook_url}")

                # Keep the process running
                await asyncio.Event().wait()
            else:
                # Polling mode managed by Phase 9 BotRuntimeController (allows live connect/disconnect from Web Admin)
                from bot.misc.services.bot_runtime import bot_runtime
                bot_runtime.attach(dp, bot, active_token, bot_username, bot_id)
                if os.getenv("DISABLE_TELEGRAM_POLLING", "0") in ("1", "true", "True"):
                    logging.warning("DISABLE_TELEGRAM_POLLING=1 — running Web Admin in safe local preview mode (Telegram polling skipped).")
                else:
                    await bot_runtime.start_polling_loop()
                await bot_runtime.shutdown_event.wait()
                await bot_runtime.disconnect()
        except Exception as e:
            logging.error(f"Bot error: {e}")
            raise
        finally:
            # Correctly closing connections (called once, whether normal or abnormal exit)
            await __on_shutdown(dp, bot)

            if cache_scheduler:
                await cache_scheduler.stop()

            if isinstance(storage, RedisStorage):
                await storage.close()
                logging.info("Redis connection closed")
