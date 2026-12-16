"""Phase 9: Live Bot Runtime Controller — Connect, Disconnect, or Switch Telegram Bot Token from Web Admin."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import re
from typing import Optional

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.types import BotCommand, MenuButtonCommands

logger = logging.getLogger(__name__)

_PERSISTED_TOKEN_FILE = Path("data/active_bot_token.txt")


def load_persisted_bot_token() -> Optional[str]:
    """Load the last bot token switched via Bot Control (decrypting enc:vN:... or legacy plaintext)."""
    try:
        if _PERSISTED_TOKEN_FILE.exists():
            raw = _PERSISTED_TOKEN_FILE.read_text(encoding="utf-8").strip()
            if not raw:
                return None
            from bot.misc.services.payment_verifiers import decrypt_provider_secret
            tok = decrypt_provider_secret(raw).strip()
            if tok and ":" in tok:
                return tok
    except Exception as exc:
        logger.warning("Could not read persisted bot token: %s", exc)
    return None


def get_live_bot(fallback: Optional[Bot] = None) -> Optional[Bot]:
    """Return the live Bot instance from BotRuntimeController so background workers survive token switches."""
    if bot_runtime.bot is not None:
        if fallback is None or isinstance(fallback, Bot):
            return bot_runtime.bot
    return fallback


async def sync_bot_commands_and_menu(bot: Bot) -> None:
    """Register /start & /wallet commands and ensure the Telegram Menu button is enabled."""
    commands = [
        BotCommand(command="start", description="Open main menu"),
        BotCommand(command="wallet", description="Balance and top up"),
    ]
    try:
        await bot.set_my_commands(commands)
    except Exception as exc:
        logger.warning("Failed to set bot commands: %s", exc)
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as exc:
        logger.warning("Failed to set bot menu button: %s", exc)


class BotRuntimeController:
    """Singleton controller managing live Telegram polling connection while keeping Web Admin always up."""

    def __init__(self) -> None:
        self.dp: Optional[Dispatcher] = None
        self.bot: Optional[Bot] = None
        self.allowed_updates: list[str] = [
            "message",
            "callback_query",
            "pre_checkout_query",
            "successful_payment",
        ]
        self.current_token: str = ""
        self.bot_username: Optional[str] = None
        self.bot_id: Optional[int] = None
        self.connected: bool = False
        self.last_error: Optional[str] = None
        self._manual_disconnect: bool = False
        self._polling_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self.shutdown_event = asyncio.Event()

    def attach(self, dp: Dispatcher, bot: Bot, token: str, bot_username: str, bot_id: int) -> None:
        self.dp = dp
        self.bot = bot
        self.current_token = token
        self.bot_username = bot_username
        self.bot_id = bot_id

    def status_dict(self) -> dict:
        masked = ""
        if self.current_token and ":" in self.current_token:
            left, right = self.current_token.split(":", 1)
            masked = f"{left}:{'*' * max(4, len(right) - 4)}{right[-4:]}"
        return {
            "connected": self.connected,
            "bot_username": self.bot_username,
            "bot_id": self.bot_id,
            "masked_token": masked,
            "last_error": self.last_error,
        }

    async def start_polling_loop(self) -> None:
        """Start Telegram polling in a background task on the currently attached bot."""
        async with self._lock:
            if not self.dp or not self.bot:
                return
            if self._polling_task and not self._polling_task.done():
                self.connected = True
                return
            self.last_error = None
            self._manual_disconnect = False
            self.connected = True
            self._polling_task = asyncio.create_task(self._run_polling(), name="telegram_bot_polling")
            logger.info("BotRuntimeController: polling started for @%s", self.bot_username)

    async def _run_polling(self) -> None:
        retry_delay = 5
        while not self._manual_disconnect:
            try:
                if self.bot and (not self.bot_username or self.bot_username == "bot"):
                    try:
                        me = await self.bot.get_me()
                        if me and me.username:
                            self.bot_username = me.username
                            self.bot_id = me.id
                            await sync_bot_commands_and_menu(self.bot)
                    except Exception:
                        pass
                self.connected = True
                self.last_error = None
                await self.dp.start_polling(
                    self.bot,
                    allowed_updates=self.allowed_updates,
                    handle_signals=False,
                )
                # Exited cleanly (e.g., manual disconnect or shutdown)
                break
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if self._manual_disconnect:
                    break
                self.connected = False
                self.last_error = f"{exc} (auto-retrying every {retry_delay}s...)"
                logger.warning("BotRuntimeController polling interrupted (%s) — retrying in %ss", exc, retry_delay)
                try:
                    await asyncio.sleep(retry_delay)
                except asyncio.CancelledError:
                    break
                # On reconnect, try refreshing bot identity & commands/menu silently
                if self.bot and not self._manual_disconnect:
                    try:
                        me = await self.bot.get_me()
                        self.bot_username = me.username
                        self.bot_id = me.id
                        await sync_bot_commands_and_menu(self.bot)
                        self.last_error = None
                    except Exception:
                        pass
        self.connected = False

    async def disconnect(self) -> tuple[bool, str]:
        """Pause/disconnect Telegram polling while keeping the Web Admin Panel online."""
        async with self._lock:
            self._manual_disconnect = True
            if not self.connected and (not self._polling_task or self._polling_task.done()):
                return True, "Bot is already disconnected."
            try:
                if self.dp:
                    try:
                        await self.dp.stop_polling()
                    except RuntimeError:
                        pass
                if self._polling_task and not self._polling_task.done():
                    self._polling_task.cancel()
                    try:
                        await asyncio.wait_for(self._polling_task, timeout=5)
                    except (asyncio.CancelledError, asyncio.TimeoutError):
                        pass
                self._polling_task = None
                self.connected = False
                logger.info("BotRuntimeController: bot @%s disconnected via Web Admin", self.bot_username)
                return True, f"Disconnected @{self.bot_username or 'bot'} cleanly. Web Dashboard remains active."
            except Exception as exc:
                self.last_error = str(exc)
                return False, f"Failed to disconnect bot: {exc}"

    async def connect(self, new_token: Optional[str] = None) -> tuple[bool, str]:
        """Connect (or switch to a new bot token) and resume Telegram polling live."""
        token_to_use = (new_token or self.current_token or "").strip()
        if not token_to_use or ":" not in token_to_use:
            return False, "Invalid Telegram Bot Token format (must look like 123456:ABC...)."

        # Validate token before touching the running bot
        candidate_bot = Bot(
            token=token_to_use,
            default=DefaultBotProperties(
                parse_mode="HTML",
                link_preview_is_disabled=False,
                protect_content=False,
            ),
        )
        try:
            me = await candidate_bot.get_me()
        except Exception as exc:
            await candidate_bot.session.close()
            return False, f"Could not connect to Telegram with this token: {exc}"

        # Disconnect current polling cleanly first
        if self.connected or (self._polling_task and not self._polling_task.done()):
            await self.disconnect()

        async with self._lock:
            old_bot = self.bot
            self.bot = candidate_bot
            self.current_token = token_to_use
            self.bot_username = me.username
            self.bot_id = me.id
            self.last_error = None
            self._manual_disconnect = False
            self.connected = True

            # Persist updated token to .env if a new token was explicitly provided
            if new_token:
                self._persist_token_to_env(token_to_use)

            if old_bot and old_bot is not candidate_bot:
                try:
                    await old_bot.session.close()
                except Exception:
                    pass

            if self.dp:
                self._polling_task = asyncio.create_task(self._run_polling(), name="telegram_bot_polling")

        await sync_bot_commands_and_menu(candidate_bot)
        logger.info("BotRuntimeController: connected live to @%s (ID: %s)", me.username, me.id)
        return True, f"Connected live to @{me.username} (ID: {me.id})!"

    @staticmethod
    def _persist_token_to_env(new_token: str) -> None:
        # 1. Persist encrypted token in mounted ./data volume so restarts keep the active bot token safely
        try:
            from bot.misc.services.payment_verifiers import encrypt_provider_secret
            _PERSISTED_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
            stored = encrypt_provider_secret(new_token.strip())
            _PERSISTED_TOKEN_FILE.write_text(stored, encoding="utf-8")
            try:
                os.chmod(_PERSISTED_TOKEN_FILE, 0o600)
            except OSError:
                pass
        except Exception as exc:
            logger.warning("Could not persist token to %s: %s", _PERSISTED_TOKEN_FILE, exc)

        # 2. Also update .env if mounted/available locally
        env_path = Path(".env")
        if not env_path.exists():
            return
        try:
            content = env_path.read_text(encoding="utf-8")
            if re.search(r"^TOKEN=", content, flags=re.MULTILINE):
                content = re.sub(r"^TOKEN=.*$", f"TOKEN={new_token}", content, count=1, flags=re.MULTILINE)
            else:
                content = f"{content.rstrip()}\nTOKEN={new_token}\n"
            env_path.write_text(content, encoding="utf-8")
        except Exception as exc:
            logger.warning("Could not persist TOKEN to .env (running in memory): %s", exc)


bot_runtime = BotRuntimeController()
