"""Admin Custom Emoji Studio: /emojiid, /emojipack, and /setcaticon (instant Telegram Premium icon setup)."""

from __future__ import annotations

import html
import re
from typing import Optional

from aiogram import F, Router
from aiogram.enums import ButtonStyle
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from bot.database import Database
from bot.database.methods.read import invalidate_category_cache
from bot.database.models.main import Categories, Permission
from bot.filters import HasPermissionFilter
from bot.misc.utils import _send_with_emoji_fallback, answer_callback_safe

router = Router()


class EmojiToolsFSM(StatesGroup):
    waiting_emoji = State()
    waiting_caticon = State()


def _utf16_slice(text: str, offset: int, length: int) -> str:
    """Slice a Telegram string using UTF-16 code unit offsets as defined by Telegram Bot API."""
    if not text:
        return ""
    raw = text.encode("utf-16-le")
    chunk = raw[offset * 2 : (offset + length) * 2]
    return chunk.decode("utf-16-le", errors="ignore")


def _utf16_to_py_index(text: str, utf16_offset: int) -> int:
    raw = text.encode("utf-16-le")
    return len(raw[: utf16_offset * 2].decode("utf-16-le", errors="ignore"))


def extract_custom_emojis_from_message(message: Message) -> list[dict]:
    """Extract ordered custom emojis with their IDs, fallback glyphs, and surrounding line text."""
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    if not text or not entities:
        return []

    found: list[dict] = []
    for ent in entities:
        if getattr(ent, "type", None) != "custom_emoji":
            continue
        eid = str(getattr(ent, "custom_emoji_id", "") or "").strip()
        if not eid.isdigit():
            continue
        glyph = _utf16_slice(text, ent.offset, ent.length) or "✨"
        py_start = _utf16_to_py_index(text, ent.offset)
        py_end = _utf16_to_py_index(text, ent.offset + ent.length)
        line_start = text.rfind("\n", 0, py_start) + 1
        line_end = text.find("\n", py_end)
        if line_end == -1:
            line_end = len(text)
        raw_line = text[line_start:line_end]
        # Strip the emoji glyph & command prefix from the line to obtain a clean label
        label = (text[line_start:py_start] + text[py_end:line_end]).strip()
        label = re.sub(r"^/(?:emojiid|setcaticon)(?:@\w+)?\s*", "", label, flags=re.I).strip(" :-|•–—")
        found.append({"id": eid, "glyph": glyph, "label": label, "raw_line": raw_line.strip()})
    return found


def extract_pack_name(raw_text: str) -> Optional[str]:
    txt = (raw_text or "").strip()
    m = re.search(r"(?:https?://)?(?:t\.me|telegram\.me)/(?:addemoji|addstickers)/([A-Za-z0-9_]+)", txt, re.I)
    if m:
        return m.group(1)
    cleaned = re.sub(r"^/(?:emojipack|emojiid)(?:@\w+)?\s*", "", txt, flags=re.I).strip()
    if cleaned and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,63}", cleaned):
        return cleaned
    return None


def _done_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تم / إغلاق",
                    callback_data="emoji_tools:done",
                    style=ButtonStyle.SECONDARY if hasattr(ButtonStyle, "SECONDARY") else ButtonStyle.PRIMARY,
                )
            ]
        ]
    )


async def _send_extracted_emoji_ids(message: Message, items: list[dict], *, keep_listening: bool = False) -> None:
    # Deduplicate by ID preserving order
    unique_items: list[dict] = []
    seen: set[str] = set()
    for it in items:
        if it["id"] not in seen:
            seen.add(it["id"])
            unique_items.append(it)

    pack_names: dict[str, str] = {}
    try:
        stickers = await message.bot.get_custom_emoji_stickers(custom_emoji_ids=[it["id"] for it in unique_items[:50]])
        for st in stickers:
            cid = str(getattr(st, "custom_emoji_id", "") or "")
            sname = str(getattr(st, "set_name", "") or "")
            if cid and sname:
                pack_names[cid] = sname
    except Exception:
        pass

    lines = [f"✨ <b>تم استخراج {len(unique_items)} Custom Emoji:</b>", ""]
    unique_packs: list[str] = []
    for it in unique_items[:25]:
        eid = it["id"]
        glyph = html.escape(it["glyph"] or "✨")
        lbl = f" <b>{html.escape(it['label'])}</b>" if it["label"] else ""
        tg_tag = html.escape(f'<tg-emoji emoji-id="{eid}">{it["glyph"] or "✨"}</tg-emoji>')
        lines.append(f'<tg-emoji emoji-id="{eid}">{glyph}</tg-emoji>{lbl}')
        lines.append(f"• <b>للأزرار:</b> <code>{eid}</code>")
        lines.append("• <b>للوصف والنصوص:</b>")
        lines.append(f"\u200e<code>{tg_tag}</code>")
        lines.append("")
        pn = pack_names.get(eid)
        if pn and pn not in unique_packs:
            unique_packs.append(pn)

    if unique_packs:
        pack_cmds = " · ".join(f"<code>/emojipack {html.escape(p)}</code>" for p in unique_packs[:3])
        lines.append(f"📦 <b>لسحب الحزمة كاملة:</b> {pack_cmds}")

    lines.append("💡 <i>اضغط على أي سطر لنسخه فوراً بضغطة وحدة، أو استخدم <code>/setcaticon</code> لربط كاتجوري مباشرة!</i>")

    # Include a live test inline button using the first extracted custom emoji so owner verifies Premium icons live!
    first = unique_items[0]
    kb_rows = [
        [
            InlineKeyboardButton(
                text=first["label"] or "Live Icon Preview",
                callback_data="noop",
                icon_custom_emoji_id=first["id"],
                style=ButtonStyle.PRIMARY,
            )
        ]
    ]
    if keep_listening:
        kb_rows.append([InlineKeyboardButton(text="✅ إنهاء الوضع التفاعلي", callback_data="emoji_tools:done")])

    await _send_with_emoji_fallback(
        message.bot,
        message.chat.id,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        parse_mode="HTML",
    )


async def _send_emoji_pack_dump(message: Message, pack_name: str) -> None:
    try:
        sset = await message.bot.get_sticker_set(name=pack_name)
    except Exception as exc:
        await message.answer(
            f"❌ تعذّر فتح الحزمة <code>{html.escape(pack_name)}</code>.\n"
            f"تأكد من صحة الرابط (مثل <code>https://t.me/addemoji/PackName</code>).\n"
            f"<i>{html.escape(str(exc)[:180])}</i>",
            parse_mode="HTML",
        )
        return

    custom_stickers = [st for st in (sset.stickers or []) if getattr(st, "custom_emoji_id", None)]
    if not custom_stickers:
        await message.answer(
            f"⚠️ الحزمة <b>{html.escape(sset.title or pack_name)}</b> هي حزمة ملصقات عادية وليست Custom Emoji Pack.",
            parse_mode="HTML",
        )
        return

    chunk_size = 30
    total = len(custom_stickers)
    for start in range(0, total, chunk_size):
        chunk = custom_stickers[start : start + chunk_size]
        lines = [
            f"📦 <b>{html.escape(sset.title or pack_name)}</b> ({start + 1}–{start + len(chunk)} / {total})",
            "",
        ]
        for idx, st in enumerate(chunk, start + 1):
            eid = str(st.custom_emoji_id)
            glyph = html.escape(st.emoji or "✨")
            lines.append(f'{idx}. <tg-emoji emoji-id="{eid}">{glyph}</tg-emoji>  <code>{eid}</code>')
        if start == 0:
            lines.append("")
            lines.append("💡 <i>اضغط على أي رقم لنسخه للداشبورد، أو استخدم <code>/setcaticon</code> لربطه فوراً.</i>")
        await _send_with_emoji_fallback(
            message.bot,
            message.chat.id,
            "\n".join(lines),
            parse_mode="HTML",
        )


def _match_category(cats: list[Categories], query: str) -> Optional[Categories]:
    q = (query or "").strip().lower()
    if not q:
        return None
    # 1. Exact match on name / name_en / name_ar
    for c in cats:
        for attr in ("name", "name_en", "name_ar"):
            val = str(getattr(c, attr, None) or "").strip().lower()
            if val and val == q:
                return c
    # 2. Substring match (prefer shortest matching category name)
    candidates: list[Categories] = []
    for c in cats:
        for attr in ("name", "name_en", "name_ar"):
            val = str(getattr(c, attr, None) or "").strip().lower()
            if val and (q in val or val in q):
                candidates.append(c)
                break
    if candidates:
        candidates.sort(key=lambda x: len(str(x.name or "")))
        return candidates[0]
    return None


async def _apply_setcaticon_message(message: Message) -> bool:
    """Parse one or more '<CategoryName> <CustomEmoji>' lines and update Categories.icon_custom_emoji_id."""
    text = message.text or ""
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # Strip pure /setcaticon header line
    if raw_lines and re.fullmatch(r"/setcaticon(?:@\w+)?", raw_lines[0], flags=re.I):
        raw_lines = raw_lines[1:]

    extracted = extract_custom_emojis_from_message(message)
    emoji_by_line: dict[str, str] = {}
    for item in extracted:
        emoji_by_line[item["raw_line"]] = item["id"]

    # Also support clear/off/none lines AND raw 19-digit IDs
    assignments: list[tuple[str, Optional[str]]] = []
    for item in extracted:
        if item["label"]:
            assignments.append((item["label"], item["id"]))

    for ln in raw_lines:
        clean_ln = re.sub(r"^/setcaticon(?:@\w+)?\s*", "", ln, flags=re.I).strip()
        if not clean_ln or ln in emoji_by_line:
            continue
        m_clear = re.match(r"^(.+?)\s+(clear|off|none|remove|-)$", clean_ln, flags=re.I)
        if m_clear:
            assignments.append((m_clear.group(1).strip(), None))
            continue
        m_id = re.match(r"^(.+?)\s+(\d{15,25})$", clean_ln)
        if m_id:
            assignments.append((m_id.group(1).strip(), m_id.group(2).strip()))

    if not assignments:
        return False

    updated: list[tuple[str, Optional[str]]] = []
    not_found: list[str] = []

    async with Database().session() as s:
        cats = list(
            (await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc())))
            .scalars()
            .all()
        )
        for cat_query, new_eid in assignments:
            match = _match_category(cats, cat_query)
            if not match:
                not_found.append(cat_query)
                continue
            match.icon_custom_emoji_id = new_eid
            updated.append((match.name, new_eid))
        if updated:
            await s.commit()

    for cname, _ in updated:
        try:
            await invalidate_category_cache(cname)
        except Exception:
            pass

    lines = []
    preview_rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []

    if updated:
        lines.append(f"✅ <b>تم تحديث أيقونات {len(updated)} كاتجوري بنجاح!</b>")
        lines.append("<i>(كل المنتجات داخل هذه الكاتجوريات سترث نفس الأيقونة تلقائياً!)</i>\n")
        for cname, eid in updated:
            if eid:
                lines.append(f'• <tg-emoji emoji-id="{eid}">✨</tg-emoji> <b>{html.escape(cname)}</b> → <code>{eid}</code>')
                cur_row.append(
                    InlineKeyboardButton(
                        text=cname[:18],
                        callback_data="noop",
                        icon_custom_emoji_id=eid,
                        style=ButtonStyle.SUCCESS,
                    )
                )
            else:
                lines.append(f"• <b>{html.escape(cname)}</b> → تم مسح الأيقونة")
                cur_row.append(InlineKeyboardButton(text=cname[:18], callback_data="noop"))
            if len(cur_row) == 3:
                preview_rows.append(cur_row)
                cur_row = []
        if cur_row:
            preview_rows.append(cur_row)

    if not_found:
        lines.append("")
        lines.append("⚠️ <b>لم يتم العثور على كاتجوري بهذه الأسماء:</b> " + ", ".join(f"<code>{html.escape(x)}</code>" for x in not_found))

    preview_rows.append([InlineKeyboardButton(text="🛍️ افتح المتجر للمعاينة", callback_data="shop", style=ButtonStyle.PRIMARY)])

    await _send_with_emoji_fallback(
        message.bot,
        message.chat.id,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=preview_rows),
        parse_mode="HTML",
    )
    return True


@router.message(Command("emojiid"), HasPermissionFilter(permission=Permission.SETTINGS_MANAGE))
async def cmd_emojiid(message: Message, state: FSMContext):
    """Extract custom_emoji_id from message, reply, or interactive session."""
    items = extract_custom_emojis_from_message(message)
    if not items and message.reply_to_message:
        items = extract_custom_emojis_from_message(message.reply_to_message)

    if items:
        await _send_extracted_emoji_ids(message, items, keep_listening=False)
        return

    pack = extract_pack_name(message.text or "")
    if pack:
        await _send_emoji_pack_dump(message, pack)
        return

    await state.set_state(EmojiToolsFSM.waiting_emoji)
    await message.answer(
        "🎨 <b>مستخرج أرقام Custom Emoji</b>\n\n"
        "أرسل الآن:\n"
        "• أي <b>إيموجي مخصص (أو عدة إيموجيات برسالة واحدة)</b> وسأعطيك أرقامهم فوراً للنسخ.\n"
        "• أو أرسل <b>رابط حزمة إيموجي</b> (مثل <code>https://t.me/addemoji/...</code>) لسحب أرقام الحزمة كاملة!\n\n"
        "💡 <i>ولربط الأيقونات بالكاتجوريات مباشرة بدون نسخ ولصق، استخدم الأمر <code>/setcaticon</code>!</i>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ إغلاق", callback_data="emoji_tools:done")]]
        ),
        parse_mode="HTML",
    )


@router.message(Command("emojipack"), HasPermissionFilter(permission=Permission.SETTINGS_MANAGE))
async def cmd_emojipack(message: Message):
    """Dump all custom emoji IDs from a Telegram Custom Emoji pack link or short name."""
    pack = extract_pack_name(message.text or "")
    if not pack:
        await message.answer(
            "📦 <b>سحب حزمة Custom Emoji كاملة</b>\n\n"
            "أرسل الأمر متبوعاً برابط الحزمة أو اسمها، مثال:\n"
            "<code>/emojipack https://t.me/addemoji/PackName</code>",
            parse_mode="HTML",
        )
        return
    await _send_emoji_pack_dump(message, pack)


@router.message(Command("setcaticon"), HasPermissionFilter(permission=Permission.SETTINGS_MANAGE))
async def cmd_setcaticon(message: Message, state: FSMContext):
    """Assign custom emoji icons to one or multiple Categories directly from Telegram."""
    applied = await _apply_setcaticon_message(message)
    if applied:
        await state.clear()
        return

    async with Database().session() as s:
        cats = list(
            (await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc())))
            .scalars()
            .all()
        )

    cat_lines = []
    for c in cats[:35]:
        eid = str(c.icon_custom_emoji_id or "").strip()
        if eid.isdigit():
            cat_lines.append(f'• <tg-emoji emoji-id="{eid}">✅</tg-emoji> <code>{html.escape(c.name)}</code>')
        else:
            cat_lines.append(f"• ▫️ <code>{html.escape(c.name)}</code>")
    if len(cats) > 35:
        cat_lines.append(f"<i>... و {len(cats) - 35} كاتجوري آخر</i>")

    await state.set_state(EmojiToolsFSM.waiting_caticon)
    prompt = (
        "🎨 <b>ربط أيقونات الكاتجوريات مباشرة (بدون نسخ أرقام!)</b>\n\n"
        "أرسل رسالة فيها اسم الكاتجوري وبجنبه الـ Custom Emoji (تقدر تبعت أكثر من سطر برسالة وحدة!):\n\n"
        "<b>مثال:</b>\n"
        "<code>ChatGPT</code> [ضع الإيموجي هنا]\n"
        "<code>Gemini</code> [ضع الإيموجي هنا]\n"
        "<code>Canva</code> [ضع الإيموجي هنا]\n\n"
        "<i>ولمسح أيقونة كاتجوري اكتب:</i> <code>ChatGPT clear</code>\n\n"
        "📂 <b>الكاتجوريات الحالية عندك:</b>\n"
        + ("\n".join(cat_lines) if cat_lines else "<i>لا توجد كاتجوريات بعد.</i>")
    )
    await _send_with_emoji_fallback(
        message.bot,
        message.chat.id,
        prompt,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="✅ إنهاء", callback_data="emoji_tools:done")]]
        ),
        parse_mode="HTML",
    )


@router.message(EmojiToolsFSM.waiting_emoji, HasPermissionFilter(permission=Permission.SETTINGS_MANAGE))
async def handle_waiting_emoji(message: Message, state: FSMContext):
    if (message.text or "").startswith("/"):
        await state.clear()
        return
    items = extract_custom_emojis_from_message(message)
    if items:
        await _send_extracted_emoji_ids(message, items, keep_listening=True)
        return
    pack = extract_pack_name(message.text or "")
    if pack:
        await _send_emoji_pack_dump(message, pack)
        return
    await message.answer(
        "⚠️ ما لقيت Custom Emoji بهذه الرسالة (الإيموجي العادي ما إله رقم).\n"
        "اختر إيموجي من <b>حزم Telegram Premium Custom Emoji</b> أو ابعت رابط <code>t.me/addemoji/...</code>!",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ إغلاق", callback_data="emoji_tools:done")]]
        ),
        parse_mode="HTML",
    )


@router.message(EmojiToolsFSM.waiting_caticon, HasPermissionFilter(permission=Permission.SETTINGS_MANAGE))
async def handle_waiting_caticon(message: Message, state: FSMContext):
    if (message.text or "").startswith("/"):
        await state.clear()
        return
    applied = await _apply_setcaticon_message(message)
    if not applied:
        await message.answer(
            "⚠️ اكتب اسم الكاتجوري وبجنبه الـ Custom Emoji في نفس السطر (مثال: <code>ChatGPT</code> + الإيموجي).",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="✅ إنهاء", callback_data="emoji_tools:done")]]
            ),
            parse_mode="HTML",
        )


@router.message(Command("automatchicons"), HasPermissionFilter(permission=Permission.SETTINGS_MANAGE))
async def cmd_automatchicons(message: Message):
    """Automatically assign brand Custom Emoji IDs from namlc1Emoji to all Categories & Products."""
    from bot.misc.brand_icons import DEFAULT_BRAND_ICON_RULES, auto_apply_brand_icons_to_store

    args = (message.text or "").lower()
    overwrite = "force" in args or "overwrite" in args or "all" in args
    res = await auto_apply_brand_icons_to_store(overwrite_existing=overwrite)

    brand_to_eid = {label: eid for label, eid, _, _ in DEFAULT_BRAND_ICON_RULES}
    lines = [
        f"✨ <b>تم الربط التلقائي لأيقونات البراندات ({html.escape(res['pack'])})!</b>",
        "",
        f"📂 <b>الكاتجوريات المُحدّثة:</b> <code>{res['cats_updated']}</code> / {res['cats_total']}",
        f"📦 <b>المنتجات المُحدّثة:</b> <code>{res['goods_updated']}</code> / {res['goods_total']}",
        f"🎨 <b>عدد البراندات المدعومة تلقائياً:</b> <code>{res['supported_brands']}</code> براند",
    ]
    matched_brands = res.get("matched_brands") or {}
    preview_rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    if matched_brands:
        lines.append("")
        lines.append("🏷️ <b>أبرز البراندات التي تم ربطها:</b>")
        for brand, cnt in sorted(matched_brands.items(), key=lambda x: (-x[1], x[0]))[:18]:
            eid = brand_to_eid.get(brand)
            if eid:
                lines.append(f'• <tg-emoji emoji-id="{eid}">✨</tg-emoji> <b>{html.escape(brand)}</b> ({cnt})')
                if len(preview_rows) < 3:
                    cur_row.append(
                        InlineKeyboardButton(
                            text=brand.split("/")[0].strip()[:14],
                            callback_data="noop",
                            icon_custom_emoji_id=eid,
                            style=ButtonStyle.SUCCESS,
                        )
                    )
                    if len(cur_row) == 3:
                        preview_rows.append(cur_row)
                        cur_row = []
        if cur_row and len(preview_rows) < 3:
            preview_rows.append(cur_row)

    lines.append("")
    lines.append("⚡ <i>أي منتج أو كاتجوري جديد تستورده من الـ API سيأخذ أيقونته تلقائياً فوراً!</i>")
    preview_rows.append([InlineKeyboardButton(text="🛍️ افتح المتجر للمعاينة", callback_data="shop", style=ButtonStyle.PRIMARY)])

    await _send_with_emoji_fallback(
        message.bot,
        message.chat.id,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=preview_rows),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "emoji_tools:done")
async def cb_emoji_tools_done(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await answer_callback_safe(call, "✅ تم الإغلاق")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
