"""AvoKing Live AI + Human Takeover Inbox Service & Safe Media Storage.

Powers two-way WhatsApp-smooth chat between AvoKing storefront customers and the store owner:
- Persists every Customer, AI, and Admin message (text, images, files, voice notes) in PostgreSQL.
- Safe persistent storage in `data/avoking_chat_media/` (mounted Docker volume, strict extension & size validation).
- Automatic Human Takeover: once Admin replies, `mode` switches to `human` so AI pauses cleanly until Admin resumes AI.
- Instant free Web Push alert to the customer when Admin sends a reply/voice/image.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiohttp
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.models.main import (
    WebChatMessage,
    WebChatSession,
    WebOrder,
    WebVisitor,
)
from bot.misc.services.avoking_push import ensure_vapid_keys, send_web_push
from bot.misc.services.avoking_service import ensure_visitor_member_code, get_or_create_web_settings

logger = logging.getLogger(__name__)

CHAT_MEDIA_DIR = Path(__file__).resolve().parents[3] / "data" / "avoking_chat_media"
SAFE_FILENAME_RE = re.compile(r"^[a-f0-9]{24,48}\.[a-z0-9]{2,5}$")

# Live in-memory typing indicator per WebChatSession.id (TTL = 5.5s, auto-cleared on reply)
_ADMIN_TYPING_TS: dict[int, float] = {}


def set_admin_typing(session_id: int, active: bool = True) -> None:
    sid = int(session_id)
    if active:
        _ADMIN_TYPING_TS[sid] = time.monotonic()
    else:
        _ADMIN_TYPING_TS.pop(sid, None)


def is_admin_typing(session_id: int, ttl_seconds: float = 5.5) -> bool:
    sid = int(session_id)
    ts = _ADMIN_TYPING_TS.get(sid)
    if ts is None:
        return False
    if (time.monotonic() - ts) > ttl_seconds:
        _ADMIN_TYPING_TS.pop(sid, None)
        return False
    return True


_NAME_STOPWORDS = {
    "مرحبا", "مرحباً", "اهلا", "أهلا", "اهلين", "أهلين", "هلا", "السلام", "سلام", "كيفك", "كيفكم",
    "تمام", "الحمدلله", "الحمد", "بخير", "ممتاز", "شكرا", "شكراً", "يسلمو", "مشكور", "طيب", "اوك",
    "اوكي", "نعم", "لا", "اي", "اه", "آه", "بدي", "ابي", "اريد", "أريد", "ممكن", "لو", "سمحت",
    "بكم", "كم", "سعر", "عرض", "عروض", "خصم", "دفع", "كليك", "زين", "اورانج", "أورانج", "واتساب",
    "ضمان", "مشكلة", "مشكله", "دفعت", "حولت", "وصل", "طلب", "طلبي", "فيه", "في", "عندكم", "متوفر",
    "hi", "hello", "hey", "ok", "okay", "yes", "no", "thanks", "thank", "chatgpt", "gpt", "gemini",
    "capcut", "canva", "claude", "adobe", "cursor", "netflix", "spotify", "gamma", "grok", "vpn",
    "كاب", "كات", "كت", "شات", "جيمناي", "كانفا", "كلود", "نتفلكس", "اشتراك", "حساب", "المنتج",
    "بدور", "محتاج", "اسال", "أسأل", "استفسار", "دعم", "موظف", "انتم", "انتو", "احنا",
}
_NAME_TOKEN_RE = re.compile(r"^[\u0621-\u064A]{2,18}$|^[A-Za-z]{2,18}$")


def is_generic_customer_label(label: Optional[str]) -> bool:
    clean = str(label or "").strip()
    if not clean:
        return True
    low = clean.lower()
    if low.startswith(("زائر", "عميل id", "visitor", "guest", "id-", "id ")):
        return True
    if re.fullmatch(r"[\d\s+\-()]+", clean):
        return True
    return False


def _validate_candidate_name(raw: str) -> Optional[str]:
    clean = re.sub(r"[^\u0621-\u064AA-Za-z\s]", " ", str(raw or "")).strip()
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        return None
    parts = clean.split()
    if not (1 <= len(parts) <= 2):
        return None
    for p in parts:
        if not _NAME_TOKEN_RE.match(p) or p.lower() in _NAME_STOPWORDS:
            return None
    if len(parts) == 1 and len(parts[0]) < 2:
        return None
    return " ".join(parts)[:60]


def extract_customer_name_from_message(text: str, prev_assistant_text: str = "") -> Optional[str]:
    """Detect customer's real first name when introduced directly or in answer to AI asking their name."""
    raw = str(text or "").strip()
    if not raw or len(raw) > 120 or "?" in raw or "؟" in raw:
        return None

    # 1. Explicit Arabic / English self-introduction patterns
    intro_patterns = (
        r"(?:^|\s)(?:اسمي|إسمي|الاسم)\s+([\u0621-\u064AA-Za-z]{2,18}(?:\s+[\u0621-\u064AA-Za-z]{2,18})?)",
        r"(?:^|\s)(?:معك|معكم|معاك|اخوك|أخوك|اختك|أختك)\s+([\u0621-\u064AA-Za-z]{2,18})",
        r"^([\u0621-\u064AA-Za-z]{2,18})\s+(?:معك|معكم|معاك)(?:\s|$)",
        r"(?:^|\s)(?:أنا|انا)\s+([\u0621-\u064AA-Za-z]{2,18})(?:\s|$|،|,|\.)",
        r"(?:^|\s)(?:my name is|i am|i'm|this is)\s+([A-Za-z]{2,18}(?:\s+[A-Za-z]{2,18})?)",
    )
    for pat in intro_patterns:
        m = re.search(pat, raw, flags=re.IGNORECASE)
        if m:
            cand = _validate_candidate_name(m.group(1))
            if cand:
                return cand

    # 2. Direct short 1-2 word name reply right after Assistant asked for their name!
    prev_low = str(prev_assistant_text or "").lower()
    asked_name = any(k in prev_low for k in ("اسمك", "إسمك", "نتشرف", "مين معي", "your name", "may i know"))
    if asked_name and len(raw) <= 32 and not any(ch.isdigit() for ch in raw):
        cand = _validate_candidate_name(raw)
        if cand:
            return cand

    return None


def maybe_update_customer_name(chat_session: WebChatSession, visitor: WebVisitor, detected_name: Optional[str]) -> bool:
    cand = _validate_candidate_name(detected_name or "")
    if not cand:
        return False
    changed = False
    if is_generic_customer_label(chat_session.customer_label):
        chat_session.customer_label = cand[:120]
        changed = True
    if is_generic_customer_label(visitor.customer_name):
        visitor.customer_name = cand[:120]
        changed = True
    return changed

CUSTOMER_IMAGE_MAX_BYTES = 8 * 1024 * 1024   # 8 MB
ADMIN_MEDIA_MAX_BYTES = 14 * 1024 * 1024     # 14 MB

_IMAGE_MIME_TO_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/heic": "heic",
    "image/heif": "heif",
}
_AUDIO_MIME_TO_EXT = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "video/mp4": "m4a",
    "video/webm": "webm",
}
_FILE_MIME_TO_EXT = {
    "application/pdf": "pdf",
    "text/plain": "txt",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
}

EXT_TO_SERVE_MIME = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "heic": "image/heic",
    "heif": "image/heif",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "mp3": "audio/mpeg",
    "webm": "audio/webm",
    "ogg": "audio/ogg",
    "pdf": "application/pdf",
    "txt": "text/plain; charset=utf-8",
    "zip": "application/zip",
}


def ensure_chat_media_dir() -> Path:
    CHAT_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    return CHAT_MEDIA_DIR


def resolve_chat_media_path(filename: str) -> Optional[tuple[Path, str]]:
    clean = str(filename or "").strip().lower()
    if not SAFE_FILENAME_RE.match(clean):
        return None
    base = ensure_chat_media_dir().resolve()
    target = (base / clean).resolve()
    if target.parent != base or not target.exists() or not target.is_file():
        return None
    ext = clean.rsplit(".", 1)[-1]
    mime = EXT_TO_SERVE_MIME.get(ext, "application/octet-stream")
    return target, mime


def _sniff_image_ext(data: bytes) -> Optional[str]:
    if len(data) < 12:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[4:8] == b"ftyp" and any(tag in data[8:20] for tag in (b"heic", b"heix", b"mif1", b"heif")):
        return "heic"
    return None


def _sniff_audio_ext(data: bytes) -> Optional[str]:
    if len(data) < 12:
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if data.startswith(b"OggS"):
        return "ogg"
    if data[4:8] == b"ftyp":
        return "m4a"
    if data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return "mp3"
    return None


def save_uploaded_chat_media(
    *,
    data: bytes,
    content_type: str,
    original_name: str,
    allow_audio: bool,
    allow_files: bool,
    forced_kind: Optional[str] = None,
) -> tuple[bool, dict[str, Any] | str]:
    """Validate and save uploaded chat media safely to persistent disk."""
    if not data:
        return False, "الملف فارغ"
    max_bytes = ADMIN_MEDIA_MAX_BYTES if (allow_audio or allow_files) else CUSTOMER_IMAGE_MAX_BYTES
    if len(data) > max_bytes:
        mb = max_bytes // (1024 * 1024)
        return False, f"حجم الملف كبير جداً (الحد الأقصى {mb}MB)"

    mime_clean = (content_type or "").split(";")[0].strip().lower()
    orig_clean = os.path.basename(str(original_name or "upload")).strip()[:160] or "upload"
    orig_ext = orig_clean.rsplit(".", 1)[-1].lower() if "." in orig_clean else ""

    media_type = ""
    ext = ""

    # 1. Forced audio or detected audio (admin voice notes)
    if allow_audio and (forced_kind == "audio" or mime_clean in _AUDIO_MIME_TO_EXT or orig_ext in ("wav", "m4a", "mp3", "webm", "ogg", "aac")):
        sniffed = _sniff_audio_ext(data)
        ext = sniffed or _AUDIO_MIME_TO_EXT.get(mime_clean) or (orig_ext if orig_ext in ("wav", "m4a", "mp3", "webm", "ogg", "aac") else "")
        if not ext:
            return False, "صيغة الصوت غير مدعومة"
        media_type = "audio"

    # 2. Image (allowed for both customer & admin)
    if not media_type:
        sniffed_img = _sniff_image_ext(data)
        if sniffed_img or mime_clean in _IMAGE_MIME_TO_EXT or orig_ext in ("jpg", "jpeg", "png", "webp", "gif", "heic", "heif"):
            ext = sniffed_img or _IMAGE_MIME_TO_EXT.get(mime_clean) or ("jpg" if orig_ext == "jpeg" else orig_ext)
            if ext not in ("jpg", "png", "webp", "gif", "heic", "heif"):
                return False, "يرجى رفع صورة صالحة (JPG / PNG / WebP)"
            media_type = "image"

    # 3. General file attachment (admin only: PDF / TXT / ZIP)
    if not media_type and allow_files:
        if mime_clean in _FILE_MIME_TO_EXT or orig_ext in ("pdf", "txt", "zip"):
            ext = _FILE_MIME_TO_EXT.get(mime_clean) or orig_ext
            media_type = "file"

    if not media_type or not ext:
        return False, "نوع الملف غير مدعوم — يُسمح برفع الصور فقط" if not allow_files else "نوع الملف غير مدعوم"

    safe_name = f"{secrets.token_hex(16)}.{ext}"
    out_dir = ensure_chat_media_dir()
    (out_dir / safe_name).write_bytes(data)

    return True, {
        "media_type": media_type,
        "media_filename": safe_name,
        "media_mime": EXT_TO_SERVE_MIME.get(ext, mime_clean or "application/octet-stream"),
        "media_original_name": orig_clean,
    }


def delete_chat_media_files(filenames: list[str]) -> None:
    for fn in filenames:
        res = resolve_chat_media_path(fn)
        if res:
            try:
                res[0].unlink(missing_ok=True)
            except Exception:
                pass


def _strip_preview(text: Optional[str], media_type: Optional[str] = None, duration_sec: Optional[int] = None) -> str:
    plain = re.sub(r"<[^>]+>", " ", str(text or "")).strip()
    plain = re.sub(r"\s+", " ", plain)
    if plain:
        prefix = ""
        if media_type == "image":
            prefix = "📷 "
        elif media_type == "audio":
            prefix = "🎤 "
        elif media_type == "file":
            prefix = "📎 "
        return (prefix + plain)[:220]
    if media_type == "image":
        return "📷 صورة مرفقة"
    if media_type == "audio":
        dur = f" ({int(duration_sec)}s)" if duration_sec else ""
        return f"🎤 رسالة صوتية{dur}"
    if media_type == "file":
        return "📎 ملف مرفق"
    return ""


def _display_customer_label(cs: WebChatSession, vis: WebVisitor) -> str:
    if cs.customer_label and not is_generic_customer_label(cs.customer_label):
        return cs.customer_label
    if vis.customer_name and not is_generic_customer_label(vis.customer_name):
        return vis.customer_name
    if vis.member_code:
        return vis.member_code
    if vis.phone:
        return vis.phone
    return f"ID-{vis.visitor_uid[:4].upper()}"


async def get_or_create_chat_session(session: AsyncSession, visitor: WebVisitor) -> WebChatSession:
    mcode = await ensure_visitor_member_code(session, visitor)
    row = (
        await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == visitor.id))
    ).scalar_one_or_none()
    if row is not None:
        if is_generic_customer_label(row.customer_label):
            if visitor.customer_name and not is_generic_customer_label(visitor.customer_name):
                row.customer_label = visitor.customer_name[:120]
            elif row.customer_label != mcode:
                row.customer_label = mcode
        return row

    label = (
        visitor.customer_name
        if (visitor.customer_name and not is_generic_customer_label(visitor.customer_name))
        else mcode
    )[:120]
    row = WebChatSession(
        visitor_id=visitor.id,
        customer_label=label,
        mode="ai",
        needs_attention=False,
        is_closed=False,
        unread_admin_count=0,
        unread_customer_count=0,
        last_message_at=datetime.now(timezone.utc),
    )
    session.add(row)
    await session.flush()
    return row


async def append_chat_message(
    session: AsyncSession,
    chat_session: WebChatSession,
    *,
    sender_role: str,
    body: Optional[str] = None,
    media_type: Optional[str] = None,
    media_filename: Optional[str] = None,
    media_mime: Optional[str] = None,
    media_original_name: Optional[str] = None,
    media_duration_sec: Optional[int] = None,
    products: Optional[list[dict[str, Any]]] = None,
    handoff_whatsapp: bool = False,
    mark_attention: Optional[bool] = None,
) -> WebChatMessage:
    now = datetime.now(timezone.utc)
    msg = WebChatMessage(
        session_id=chat_session.id,
        sender_role=sender_role,
        body=body,
        media_type=media_type,
        media_filename=media_filename,
        media_mime=media_mime,
        media_original_name=media_original_name,
        media_duration_sec=media_duration_sec,
        products_json=products if products else None,
        handoff_whatsapp=bool(handoff_whatsapp),
        created_at=now,
    )
    session.add(msg)
    await session.flush()

    chat_session.last_message_preview = _strip_preview(body, media_type, media_duration_sec)
    chat_session.last_sender = sender_role
    chat_session.last_message_at = now
    chat_session.updated_at = now

    if sender_role == "customer":
        # Auto-reopen closed conversation immediately if customer writes back!
        if getattr(chat_session, "is_closed", False):
            chat_session.is_closed = False
            chat_session.closed_at = None
        chat_session.unread_admin_count = int(chat_session.unread_admin_count or 0) + 1
        if mark_attention is True or media_type == "image" or chat_session.mode == "human":
            chat_session.needs_attention = True
    elif sender_role == "ai":
        if mark_attention is True or handoff_whatsapp:
            chat_session.needs_attention = True
    elif sender_role == "admin":
        chat_session.mode = "human"
        chat_session.is_closed = False
        chat_session.closed_at = None
        chat_session.needs_attention = False
        chat_session.unread_admin_count = 0
        chat_session.unread_customer_count = int(chat_session.unread_customer_count or 0) + 1

    await session.flush()
    return msg


def serialize_chat_message(m: WebChatMessage) -> dict[str, Any]:
    media_url = f"/api/avoking/chat/media/{m.media_filename}" if m.media_filename else None
    return {
        "id": int(m.id),
        "session_id": int(m.session_id),
        "sender_role": m.sender_role,
        "body": m.body or "",
        "media_type": m.media_type,
        "media_url": media_url,
        "media_mime": m.media_mime,
        "media_original_name": m.media_original_name or "",
        "media_duration_sec": int(m.media_duration_sec) if m.media_duration_sec is not None else None,
        "products": m.products_json or [],
        "handoff_whatsapp": bool(m.handoff_whatsapp),
        "created_at": m.created_at.isoformat() if m.created_at else "",
    }


async def load_ai_history_from_db(
    session: AsyncSession,
    chat_session_id: int,
    limit: int = 16,
    after_id: int = 0,
) -> list[dict[str, str]]:
    q = select(WebChatMessage).where(WebChatMessage.session_id == chat_session_id)
    if after_id > 0:
        q = q.where(WebChatMessage.id > after_id)
    rows = (
        await session.execute(
            q.order_by(desc(WebChatMessage.id)).limit(limit)
        )
    ).scalars().all()
    rows.reverse()
    out: list[dict[str, str]] = []
    for m in rows:
        role = "user" if m.sender_role == "customer" else "assistant"
        txt = _strip_preview(m.body, m.media_type, m.media_duration_sec)
        if txt:
            out.append({"role": role, "text": txt})
    return out


async def notify_visitor_admin_reply_push(
    session: AsyncSession,
    visitor: WebVisitor,
    preview_text: str,
) -> bool:
    """Send a free instant Web Push notification to the customer when Admin replies in Live Inbox."""
    sub = visitor.push_subscription
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        return False
    try:
        settings = await get_or_create_web_settings(session)
        pub_b64, priv_key = await ensure_vapid_keys(session)
        domain = (settings.domain or "avoking.shop").strip()
        title = f"💬 رد جديد من فريق {settings.store_name or 'AvoKing'}"
        body = (preview_text or "لديك رسالة جديدة في المحادثة المباشرة — اضغط للعرض")[:180]
        async with aiohttp.ClientSession() as http:
            ok, status_code, _ = await send_web_push(
                http,
                sub,
                title=title,
                body=body,
                url="/?open=ai",
                pub_b64=pub_b64,
                priv_key=priv_key,
                subject=f"mailto:support@{domain}",
            )
            if status_code in (404, 410):
                visitor.push_subscription = None
            return ok
    except Exception as exc:
        logger.debug("Admin chat reply Web Push skipped/failed: %s", exc)
        return False


async def build_admin_inbox_list(
    session: AsyncSession,
    *,
    filter_mode: str = "all",
    search: str = "",
) -> dict[str, Any]:
    rows = (
        await session.execute(
            select(WebChatSession, WebVisitor)
            .join(WebVisitor, WebVisitor.id == WebChatSession.visitor_id)
            .order_by(desc(WebChatSession.needs_attention), desc(WebChatSession.last_message_at))
            .limit(200)
        )
    ).all()

    msg_counts_rows = (
        await session.execute(
            select(WebChatMessage.session_id, func.count(WebChatMessage.id)).group_by(WebChatMessage.session_id)
        )
    ).all()
    msg_counts = {int(sid): int(cnt) for sid, cnt in msg_counts_rows}

    q = (search or "").strip().lower()
    unread_total = 0
    attention_total = 0
    closed_total = 0
    items: list[dict[str, Any]] = []

    for cs, vis in rows:
        cnt = msg_counts.get(int(cs.id), 0)
        if cnt == 0:
            continue
        is_closed = bool(getattr(cs, "is_closed", False))
        if is_closed:
            closed_total += 1
        else:
            unread_total += int(cs.unread_admin_count or 0)
            if cs.needs_attention:
                attention_total += 1

        if filter_mode == "closed":
            if not is_closed:
                continue
        else:
            if is_closed:
                continue
            if filter_mode == "attention" and not cs.needs_attention:
                continue
            if filter_mode == "unread" and int(cs.unread_admin_count or 0) <= 0:
                continue
            if filter_mode == "human" and cs.mode != "human":
                continue

        mcode = await ensure_visitor_member_code(session, vis)
        label = _display_customer_label(cs, vis)
        hay = f"{label} {mcode} {vis.phone or ''} {vis.visitor_uid} {cs.last_message_preview or ''} {vis.acquisition_source or ''}".lower()
        if q and q not in hay:
            continue

        items.append(
            {
                "id": int(cs.id),
                "visitor_id": int(vis.id),
                "visitor_uid": vis.visitor_uid,
                "member_code": mcode,
                "customer_label": label,
                "phone": vis.phone or "",
                "source": vis.acquisition_source or "direct",
                "device": vis.device_type or "mobile",
                "total_orders": int(vis.total_orders or 0),
                "total_spent_jod": float(vis.total_spent_jod or 0),
                "has_push": bool(isinstance(vis.push_subscription, dict) and vis.push_subscription.get("endpoint")),
                "mode": cs.mode,
                "is_closed": is_closed,
                "closed_at": cs.closed_at.isoformat() if getattr(cs, "closed_at", None) else "",
                "needs_attention": bool(cs.needs_attention),
                "unread_admin_count": int(cs.unread_admin_count or 0),
                "message_count": cnt,
                "last_sender": cs.last_sender or "",
                "last_message_preview": cs.last_message_preview or "",
                "last_message_at": cs.last_message_at.isoformat() if cs.last_message_at else "",
            }
        )

    return {
        "ok": True,
        "unread_total": unread_total,
        "attention_total": attention_total,
        "closed_total": closed_total,
        "total_threads": len(items),
        "threads": items,
    }


async def build_admin_thread_detail(
    session: AsyncSession,
    chat_session_id: int,
    *,
    after_id: int = 0,
    mark_read: bool = True,
) -> Optional[dict[str, Any]]:
    row = (
        await session.execute(
            select(WebChatSession, WebVisitor)
            .join(WebVisitor, WebVisitor.id == WebChatSession.visitor_id)
            .where(WebChatSession.id == chat_session_id)
        )
    ).first()
    if not row:
        return None
    cs, vis = row

    if mark_read and int(cs.unread_admin_count or 0) > 0:
        cs.unread_admin_count = 0

    mq = select(WebChatMessage).where(WebChatMessage.session_id == cs.id).order_by(WebChatMessage.id.asc())
    if after_id > 0:
        mq = mq.where(WebChatMessage.id > after_id)
    msgs = (await session.execute(mq.limit(200))).scalars().all()

    recent_orders = []
    if after_id == 0:
        o_rows = (
            await session.execute(
                select(WebOrder)
                .where(WebOrder.visitor_id == vis.id)
                .order_by(desc(WebOrder.created_at))
                .limit(5)
            )
        ).scalars().all()
        recent_orders = [
            {
                "public_id": o.public_id,
                "product_name": o.product_name_snapshot,
                "total_jod": float(o.total_jod),
                "status": o.status,
                "created_at": o.created_at.isoformat() if o.created_at else "",
            }
            for o in o_rows
        ]

    mcode = await ensure_visitor_member_code(session, vis)
    settings_row = await get_or_create_web_settings(session)
    domain = (settings_row.domain or "avoking.shop").strip().replace("https://", "").replace("http://", "").split("/")[0]
    label = _display_customer_label(cs, vis)
    return {
        "ok": True,
        "session": {
            "id": int(cs.id),
            "visitor_id": int(vis.id),
            "visitor_uid": vis.visitor_uid,
            "member_code": mcode,
            "restore_url": f"https://{domain}/?id={mcode}",
            "customer_label": label,
            "phone": vis.phone or "",
            "source": vis.acquisition_source or "direct",
            "device": vis.device_type or "mobile",
            "total_orders": int(vis.total_orders or 0),
            "total_spent_jod": float(vis.total_spent_jod or 0),
            "has_push": bool(isinstance(vis.push_subscription, dict) and vis.push_subscription.get("endpoint")),
            "mode": cs.mode,
            "is_closed": bool(getattr(cs, "is_closed", False)),
            "closed_at": cs.closed_at.isoformat() if getattr(cs, "closed_at", None) else "",
            "needs_attention": bool(cs.needs_attention),
            "unread_admin_count": int(cs.unread_admin_count or 0),
            "customer_cleared_before_id": int(getattr(cs, "customer_cleared_before_id", 0) or 0),
            "ai_summary": cs.ai_summary or "",
            "recent_orders": recent_orders,
        },
        "messages": [serialize_chat_message(m) for m in msgs],
    }


async def refresh_session_ai_summary(session: AsyncSession, chat_session_id: int) -> Optional[str]:
    """Generate & persist an AI customer summary brief for a Live Inbox conversation."""
    from bot.misc.services.avoking_ai import summarize_avoking_chat

    row = (
        await session.execute(
            select(WebChatSession, WebVisitor)
            .join(WebVisitor, WebVisitor.id == WebChatSession.visitor_id)
            .where(WebChatSession.id == chat_session_id)
        )
    ).first()
    if not row:
        return None
    cs, vis = row

    msgs = (
        await session.execute(
            select(WebChatMessage)
            .where(WebChatMessage.session_id == cs.id)
            .order_by(WebChatMessage.id.asc())
            .limit(40)
        )
    ).scalars().all()
    o_rows = (
        await session.execute(
            select(WebOrder)
            .where(WebOrder.visitor_id == vis.id)
            .order_by(desc(WebOrder.created_at))
            .limit(5)
        )
    ).scalars().all()
    settings_row = await get_or_create_web_settings(session)

    label = _display_customer_label(cs, vis)
    msg_dicts = [
        {"sender_role": m.sender_role, "text": m.body or "", "media_type": m.media_type}
        for m in msgs
    ]
    orders_info = [
        {
            "public_id": o.public_id,
            "product_name": o.product_name_snapshot,
            "total_jod": float(o.total_jod),
            "status": o.status,
        }
        for o in o_rows
    ]
    summary = await summarize_avoking_chat(
        messages=msg_dicts,
        customer_label=label,
        orders_info=orders_info,
        settings_row=settings_row,
    )
    cs.ai_summary = summary[:2000]
    await session.flush()
    return cs.ai_summary
