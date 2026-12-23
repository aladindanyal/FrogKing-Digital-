import html as _html_mod
import re
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, InaccessibleMessage, LinkPreviewOptions
from aiogram.exceptions import TelegramBadRequest
from datetime import datetime, timezone


_TG_EMOJI_RE = re.compile(r"<tg-emoji\b[^>]*>(.*?)</tg-emoji>", re.DOTALL | re.IGNORECASE)
_ESCAPED_TG_EMOJI_RE = re.compile(
    r"&lt;tg-emoji\s+emoji-id=(?:&quot;|&#x27;|&#39;)(\d{10,25})(?:&quot;|&#x27;|&#39;)&gt;([^&lt;&gt;]{1,16})&lt;/tg-emoji&gt;",
    re.IGNORECASE,
)


def strip_tg_emoji_tags(text: str | None) -> str:
    """Replace `<tg-emoji emoji-id="...">fallback</tg-emoji>` with plain fallback text."""
    if not text:
        return text or ""
    return _TG_EMOJI_RE.sub(r"\1", text)


def escape_preserving_tg_emoji(text: str | None, *, allow_custom_emojis: bool = True) -> str:
    """HTML-escape user/admin text safely while preserving valid `<tg-emoji emoji-id="digits">glyph</tg-emoji>` tags."""
    if not text:
        return ""
    escaped = _html_mod.escape(str(text))
    if allow_custom_emojis:
        return _ESCAPED_TG_EMOJI_RE.sub(r'<tg-emoji emoji-id="\1">\2</tg-emoji>', escaped)
    return _ESCAPED_TG_EMOJI_RE.sub(r"\2", escaped)


def strip_custom_emojis_from_markup(reply_markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    """Return a copy of reply_markup with icon_custom_emoji_id stripped, or None if no custom emojis were present."""
    if not isinstance(reply_markup, InlineKeyboardMarkup):
        return None
    has_custom = False
    new_rows = []
    for row in reply_markup.inline_keyboard:
        new_row = []
        for btn in row:
            if getattr(btn, "icon_custom_emoji_id", None):
                has_custom = True
                data = btn.model_dump(exclude={"icon_custom_emoji_id"}, exclude_none=True)
                new_row.append(InlineKeyboardButton(**data))
            else:
                new_row.append(btn)
        new_rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=new_rows) if has_custom else None


def ensure_utc(value: datetime) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _send_with_emoji_fallback(
    bot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup = None,
    parse_mode: str = 'HTML',
    disable_web_page_preview: bool = True,
    link_preview_options: LinkPreviewOptions | None = None,
):
    lpo = link_preview_options if link_preview_options is not None else LinkPreviewOptions(is_disabled=disable_web_page_preview)
    if parse_mode == 'HTML' and text:
        from bot.misc.ui_theme import apply_global_text_theme
        text = await apply_global_text_theme(text)
    if isinstance(reply_markup, InlineKeyboardMarkup):
        from bot.misc.ui_theme import apply_global_button_theme
        reply_markup = await apply_global_button_theme(reply_markup)
    try:
        return await bot.send_message(
            chat_id,
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            link_preview_options=lpo,
        )
    except TelegramBadRequest as exc:
        logger.warning("send_message TelegramBadRequest (trying emoji fallback): %s", exc)
        clean_text = strip_tg_emoji_tags(text)
        # First retry stripping ONLY text <tg-emoji> tags so valid button brand icons stay intact!
        if clean_text != text:
            try:
                return await bot.send_message(
                    chat_id,
                    clean_text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    link_preview_options=lpo,
                )
            except TelegramBadRequest:
                pass
        stripped = strip_custom_emojis_from_markup(reply_markup)
        if stripped is not None or clean_text != text:
            return await bot.send_message(
                chat_id,
                clean_text,
                reply_markup=stripped if stripped is not None else reply_markup,
                parse_mode=parse_mode,
                link_preview_options=lpo,
            )
        raise


async def safe_edit_or_send(
    call: CallbackQuery | Message,
    text: str,
    reply_markup: InlineKeyboardMarkup = None,
    parse_mode: str = 'HTML',
    link_preview_options: LinkPreviewOptions | None = None,
):
    """
    Safely edit a message or send a new one if editing fails (e.g. if the original message was a photo,
    is inaccessible, or if `call` is a plain user `Message` rather than a `CallbackQuery`).
    """
    lpo = link_preview_options if link_preview_options is not None else LinkPreviewOptions(is_disabled=True)
    if parse_mode == 'HTML' and text:
        from bot.misc.ui_theme import apply_global_text_theme
        text = await apply_global_text_theme(text)
    if isinstance(reply_markup, InlineKeyboardMarkup):
        from bot.misc.ui_theme import apply_global_button_theme
        reply_markup = await apply_global_button_theme(reply_markup)
    if isinstance(call, Message):
        return await _send_with_emoji_fallback(
            call.bot,
            call.chat.id,
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            link_preview_options=lpo,
        )
    if call.message and type(call.message).__name__ != 'InaccessibleMessage':
        if getattr(call.message, 'photo', None) or getattr(call.message, 'video', None) or getattr(call.message, 'document', None):
            try:
                await call.message.delete()
            except Exception:
                pass
            await _send_with_emoji_fallback(
                call.bot,
                call.from_user.id,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                link_preview_options=lpo,
            )
        else:
            try:
                await call.message.edit_text(
                    text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    link_preview_options=lpo,
                )
                return call.message
            except TelegramBadRequest as e:
                if "message is not modified" in str(e):
                    return call.message
                logger.warning("edit_text TelegramBadRequest (trying emoji fallback): %s", e)
                clean_text = strip_tg_emoji_tags(text)
                if clean_text != text:
                    try:
                        await call.message.edit_text(
                            clean_text,
                            reply_markup=reply_markup,
                            parse_mode=parse_mode,
                            link_preview_options=lpo,
                        )
                        return call.message
                    except TelegramBadRequest as e_txt:
                        if "message is not modified" in str(e_txt):
                            return call.message
                stripped = strip_custom_emojis_from_markup(reply_markup)
                if stripped is not None or clean_text != text:
                    try:
                        await call.message.edit_text(
                            clean_text,
                            reply_markup=stripped if stripped is not None else reply_markup,
                            parse_mode=parse_mode,
                            link_preview_options=lpo,
                        )
                        return call.message
                    except TelegramBadRequest as e2:
                        if "message is not modified" in str(e2):
                            return call.message
                try:
                    await call.message.delete()
                except Exception:
                    pass
                await _send_with_emoji_fallback(
                    call.bot,
                    call.from_user.id,
                    clean_text,
                    reply_markup=stripped or reply_markup,
                    parse_mode=parse_mode,
                    link_preview_options=lpo,
                )
            except Exception:
                await _send_with_emoji_fallback(
                    call.bot,
                    call.from_user.id,
                    text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    link_preview_options=lpo,
                )
    else:
        # call.message is InaccessibleMessage or None
        await _send_with_emoji_fallback(
            call.bot,
            call.from_user.id,
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            link_preview_options=lpo,
        )

async def answer_callback_safe(
    call: CallbackQuery,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    try:
        await call.answer(text=text, show_alert=show_alert)
    except Exception:
        pass

def get_quick_quantities(stock: int, is_infinity: bool) -> list[tuple[str, int]]:
    """
    Generate quick quantity labels and values.
    Returns a list of (label, value) tuples.
    """
    bases = [1, 2, 3, 5, 10, 20, 50]
    result = []

    if is_infinity:
        for b in bases:
            result.append((f"📦 {b}", b))
        return result

    # Finite stock
    seen = set()
    for b in bases:
        if b <= stock:
            result.append((f"📦 {b}", b))
            seen.add(b)

    if stock not in seen and stock > 0:
        result.append((f"📦 All {stock}", stock))

    return result

def resolve_product_image_path(stored_path: str | None) -> str | None:
    """
    Safely resolves a stored relative image path into an absolute file path.
    Rejects invalid, unsafe, or non-existent files.
    """
    if not stored_path or not stored_path.startswith("product_images/"):
        return None

    relative_path = stored_path[len("product_images/"):]
    if ".." in relative_path or "\\" in relative_path or "/" in relative_path:
        return None

    import os
    from bot.misc.env import EnvKeys
    root_dir = os.path.abspath(EnvKeys.PRODUCT_IMAGES_ROOT)
    final_path = os.path.abspath(os.path.join(root_dir, relative_path))

    if not final_path.startswith(root_dir):
        return None

    if not os.path.isfile(final_path):
        return None

    return final_path

def resolve_category_image_path(stored_path: str | None) -> str | None:
    """
    Safely resolves a stored relative category image path into an absolute file path.
    Rejects invalid, unsafe, or non-existent files.
    """
    if not stored_path or not stored_path.startswith("category_images/"):
        return None

    relative_path = stored_path[len("category_images/"):]
    if ".." in relative_path or "\\" in relative_path or "/" in relative_path:
        return None

    import os
    from bot.misc.env import EnvKeys
    root_dir = os.path.abspath(EnvKeys.CATEGORY_IMAGES_ROOT)
    final_path = os.path.abspath(os.path.join(root_dir, relative_path))

    if not final_path.startswith(root_dir):
        return None

    if not os.path.isfile(final_path):
        return None

    return final_path
