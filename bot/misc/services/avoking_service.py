"""Core service layer for AvoKing Jordan Web Storefront.

Handles:
- Singleton WebStoreSettings initialization & updates (0.72 JOD rate, Cost vs Telegram Price base)
- Live JOD pricing engine with Flash Sale integration, per-product protected manual overrides, & rounding
- Live catalog serialization (categories, products, stock from local ItemValues + Digital Suppliers)
- Web Promo Code validation & JOD discount math
- First-party Visitor attribution (?ref= / UTM), Abandoned Intent tracking & On-site Recovery offers
- Order creation (#AVK-...) with prefilled WhatsApp link builder (+962781665534)
- Full Web Store Intelligence analytics, campaign attribution & actionable customer segments
"""

from __future__ import annotations

import logging
import re
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.models.main import (
    Categories,
    DigitalSupplier,
    DigitalSupplierProduct,
    Goods,
    ItemValues,
    ProductCustomerField,
    PromoCodes,
    WebAbandonedIntent,
    WebCategoryConfig,
    WebChatMessage,
    WebChatSession,
    WebOrder,
    WebProductConfig,
    WebRestockAlert,
    WebReview,
    WebStoreSettings,
    WebTrafficCampaign,
    WebVisitor,
)
from bot.misc.services.avoking_localizer import extract_warranty_label, smart_split_product_name
from bot.misc.services.sale_service import (
    _category_lineage,
    get_active_sales_context,
)

logger = logging.getLogger(__name__)

DEFAULT_PAYMENT_METHODS: list[dict[str, Any]] = [
    {"key": "cliq", "label": "كليك CliQ", "icon": "🏦", "alias_hint": "", "enabled": True},
    {"key": "zaincash", "label": "زين كاش", "icon": "📱", "alias_hint": "", "enabled": True},
    {"key": "orange", "label": "أورانج موني", "icon": "🟠", "alias_hint": "", "enabled": True},
]

_BRAND_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("gpt", ("chatgpt", "sora")),
    ("codex", ("codex",)),
    ("gpt", ("gpt", "openai")),
    ("gemini", ("gemini", "google one", "google ai", "veo", "notebooklm", "antigravity")),
    ("claude", ("claude", "anthropic")),
    ("capcut", ("capcut",)),
    ("canva", ("canva",)),
    ("adobe", ("adobe", "photoshop", "premiere", "illustrator", "creative cloud", "acrobat")),
    ("autodesk", ("autodesk", "autocad", "revit", "maya", "3ds max")),
    ("gamma", ("gamma",)),
    ("muse", ("muse ai", "muse token", "muse")),
    ("higgsfield", ("higgsfield",)),
    ("kling", ("kling",)),
    ("grammarly", ("grammarly",)),
    ("zoom", ("zoom",)),
    ("ilovepdf", ("ilovepdf", "i love pdf")),
    ("pdf2go", ("pdf2go",)),
    ("pdf", ("pdf",)),
    ("scribd", ("scribd",)),
    ("udemy", ("udemy",)),
    ("coursera", ("coursera", "study")),
    ("shahid", ("shahid",)),
    ("prime", ("prime video", "amazon prime", "prime")),
    ("applemusic", ("apple music",)),
    ("icloud", ("icloud", "apple id", "apple", "ios")),
    ("cursor", ("cursor", "windsurf", "lovable", "bolt")),
    ("github", ("github", "copilot")),
    ("grok", ("grok", "xai")),
    ("deepseek", ("deepseek", "kimi")),
    ("perplexity", ("perplexity",)),
    ("midjourney", ("midjourney",)),
    ("elevenlabs", ("elevenlabs", "eleven")),
    ("suno", ("suno", "udio", "music", "audio")),
    ("runway", ("runway", "hailuo", "luma", "pika", "heygen", "synthesia")),
    ("figma", ("figma",)),
    ("notion", ("notion",)),
    ("freepik", ("freepik",)),
    ("envato", ("envato",)),
    ("netflix", ("netflix",)),
    ("spotify", ("spotify",)),
    ("youtube", ("youtube",)),
    ("expressvpn", ("expressvpn", "express vpn")),
    ("surfshark", ("surfshark",)),
    ("proton", ("proton vpn", "protonvpn", "proton")),
    ("hma", ("hma vpn", "hma")),
    ("nordvpn", ("nordvpn", "nord vpn", "nord")),
    ("vpn", ("vpn", "proxy")),
    ("outlook", ("outlook", "hotmail")),
    ("gmail", ("gmail", "mail /", "googlemail", "emails")),
    ("meta", ("meta", "ميتا", "business manager", "bm ", "ads manager")),
    ("instagram", ("instagram", "insta", "إنستغرام", "انستغرام", "انستقرام", "انستا")),
    ("tiktok", ("tiktok", "tik tok", "تيك توك", "تيكتوك")),
    ("facebook", ("facebook", "فيسبوك", "فيس بوك")),
    ("snapchat", ("snapchat", "snap+", "سناب")),
    ("whatsapp", ("whatsapp", "واتساب", "واتس اب")),
    ("x", ("twitter", "x premium", "x blue", "تويتر")),
    ("social", ("social media", "social", "سوشيال", "سوشل", "تواصل اجتماعي", "smm")),
    ("linkedin", ("linkedin",)),
    ("duolingo", ("duolingo",)),
    ("discord", ("discord", "nitro")),
    ("telegram", ("telegram",)),
    ("microsoft", ("microsoft", "office 365", "windows")),
    ("image", ("leonardo", "ideogram", "flux", "design", "image")),
    ("streaming", ("osn", "disney", "iptv")),
    ("gaming", ("steam", "playstation", "xbox", "pubg", "roblox", "valorant", "game")),
]


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _q2(val: Decimal | float | str | int) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


_ARABIC_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def _to_ascii_digits(raw: Optional[str]) -> str:
    return str(raw or "").translate(_ARABIC_DIGITS_MAP)


def normalize_jordan_phone(raw: Optional[str]) -> str:
    """Normalize local Jordanian phone (07XXXXXXXX / +9627XXXXXXXX, Arabic or Latin digits) to 9627XXXXXXXX."""
    digits = re.sub(r"\D+", "", _to_ascii_digits(raw).strip())
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("07") and len(digits) == 10:
        return "962" + digits[1:]
    if digits.startswith("7") and len(digits) == 9:
        return "962" + digits
    return digits[:20]


def is_valid_jordan_mobile(norm_phone: Optional[str]) -> bool:
    p = normalize_jordan_phone(norm_phone)
    return bool(re.fullmatch(r"9627[789]\d{7}", p))


def format_jordan_local_phone(norm_phone: Optional[str]) -> str:
    p = normalize_jordan_phone(norm_phone)
    if p.startswith("9627") and len(p) == 12:
        return "0" + p[3:]
    return p


def extract_jordan_phone_from_text(text: Optional[str]) -> str:
    """Detect a Jordanian mobile number written naturally inside a chat message (077/078/079 or +9627...)."""
    s = _to_ascii_digits(text)
    if not s:
        return ""
    m = re.search(r"(?:\+?962|00962|0)?[\s\-]*(7[789])[\s\-]*(\d{3})[\s\-]*(\d{4})\b", s)
    if not m:
        return ""
    return f"962{m.group(1)}{m.group(2)}{m.group(3)}"


def normalize_member_code(raw: Optional[str]) -> str:
    """Normalize user-entered Member ID (e.g. 'ID-7429', 'id 7429', 'ID7429') to canonical 'ID-7429'."""
    s = _to_ascii_digits(raw).strip().upper()
    m = re.fullmatch(r"#?\s*ID[\s\-_]*(\d{4,7})", s)
    if not m:
        return ""
    return f"ID-{m.group(1)}"


def _is_generic_visitor_name(name: Optional[str]) -> bool:
    clean = str(name or "").strip()
    if not clean:
        return True
    low = clean.lower()
    if low.startswith(("زائر", "عميل id", "visitor", "guest", "id-", "id ")):
        return True
    if re.fullmatch(r"[\d\s+\-()]+", clean):
        return True
    return False


async def generate_unique_member_code(session: AsyncSession) -> str:
    """Generate a unique human-friendly AvoKing Member ID starting with ID- (e.g. ID-7429)."""
    for _ in range(32):
        cand = f"ID-{secrets.randbelow(9000) + 1000}"
        exists = (
            await session.execute(select(WebVisitor.id).where(WebVisitor.member_code == cand))
        ).scalar_one_or_none()
        if exists is None:
            return cand
    for _ in range(32):
        cand = f"ID-{secrets.randbelow(90000) + 10000}"
        exists = (
            await session.execute(select(WebVisitor.id).where(WebVisitor.member_code == cand))
        ).scalar_one_or_none()
        if exists is None:
            return cand
    return f"ID-{secrets.randbelow(900000) + 100000}"


async def ensure_visitor_member_code(session: AsyncSession, visitor: WebVisitor) -> str:
    if visitor.member_code:
        return visitor.member_code
    code = await generate_unique_member_code(session)
    visitor.member_code = code
    await session.flush()
    return code


async def merge_web_visitors(
    session: AsyncSession,
    primary: WebVisitor,
    secondary: WebVisitor,
) -> WebVisitor:
    """Atomically merge secondary WebVisitor into primary (orders, chat threads, alerts, intents, push & counters)."""
    if primary.id == secondary.id:
        await ensure_visitor_member_code(session, primary)
        return primary

    pri_id = int(primary.id)
    sec_id = int(secondary.id)
    await ensure_visitor_member_code(session, primary)

    # 1. Re-assign Orders, Abandoned Intents, and Restock Alerts via atomic SQL updates
    await session.execute(
        update(WebOrder).where(WebOrder.visitor_id == sec_id).values(visitor_id=pri_id)
    )
    await session.execute(
        update(WebAbandonedIntent).where(WebAbandonedIntent.visitor_id == sec_id).values(visitor_id=pri_id)
    )
    await session.execute(
        update(WebRestockAlert).where(WebRestockAlert.visitor_id == sec_id).values(visitor_id=pri_id)
    )
    await session.execute(
        update(WebReview).where(WebReview.visitor_id == sec_id).values(visitor_id=pri_id)
    )
    from bot.database.models.main import WebSpinHistory
    await session.execute(
        update(WebSpinHistory).where(WebSpinHistory.visitor_id == sec_id).values(visitor_id=pri_id)
    )
    await session.execute(
        update(WebVisitor).where(WebVisitor.referred_by_visitor_id == sec_id).values(referred_by_visitor_id=pri_id)
    )

    # 2. Merge Chat Sessions cleanly (respecting unique visitor_id on web_chat_sessions!)
    pri_sess = (
        await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == pri_id))
    ).scalar_one_or_none()
    sec_sess = (
        await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == sec_id))
    ).scalar_one_or_none()

    if sec_sess is not None and pri_sess is not None:
        sec_sid = int(sec_sess.id)
        pri_sid = int(pri_sess.id)
        await session.execute(
            update(WebChatMessage).where(WebChatMessage.session_id == sec_sid).values(session_id=pri_sid)
        )
        pri_sess.unread_admin_count = int(pri_sess.unread_admin_count or 0) + int(sec_sess.unread_admin_count or 0)
        pri_sess.unread_customer_count = int(pri_sess.unread_customer_count or 0) + int(sec_sess.unread_customer_count or 0)
        pri_sess.needs_attention = bool(pri_sess.needs_attention or sec_sess.needs_attention)
        if not bool(sec_sess.is_closed):
            pri_sess.is_closed = False
            pri_sess.closed_at = None
        if sec_sess.mode == "human":
            pri_sess.mode = "human"
        if _is_generic_visitor_name(pri_sess.customer_label) and not _is_generic_visitor_name(sec_sess.customer_label):
            pri_sess.customer_label = sec_sess.customer_label
        pri_ts = _utc(pri_sess.last_message_at)
        sec_ts = _utc(sec_sess.last_message_at)
        if sec_ts and (not pri_ts or sec_ts >= pri_ts):
            if sec_sess.last_message_preview:
                pri_sess.last_message_preview = sec_sess.last_message_preview
            if sec_sess.last_sender:
                pri_sess.last_sender = sec_sess.last_sender
            pri_sess.last_message_at = sec_sess.last_message_at
        if not pri_sess.ai_summary and sec_sess.ai_summary:
            pri_sess.ai_summary = sec_sess.ai_summary
        await session.flush()
        await session.delete(sec_sess)
        await session.flush()
    elif sec_sess is not None and pri_sess is None:
        sec_sess.visitor_id = pri_id
        if _is_generic_visitor_name(sec_sess.customer_label):
            if not _is_generic_visitor_name(primary.customer_name):
                sec_sess.customer_label = primary.customer_name[:120]
            else:
                sec_sess.customer_label = primary.member_code
        await session.flush()

    # 3. Merge profile attributes & push subscription onto primary
    if not primary.phone and secondary.phone:
        primary.phone = secondary.phone
    if _is_generic_visitor_name(primary.customer_name) and not _is_generic_visitor_name(secondary.customer_name):
        primary.customer_name = secondary.customer_name
    if isinstance(secondary.push_subscription, dict) and secondary.push_subscription.get("endpoint"):
        sec_seen = _utc(secondary.last_seen_at)
        pri_seen = _utc(primary.last_seen_at)
        if not primary.push_subscription or (sec_seen and pri_seen and sec_seen >= pri_seen):
            primary.push_subscription = secondary.push_subscription
    if (not primary.acquisition_source or primary.acquisition_source == "organic") and secondary.acquisition_source:
        primary.acquisition_source = secondary.acquisition_source
    primary.page_views = int(primary.page_views or 0) + int(secondary.page_views or 0)
    primary.product_views = int(primary.product_views or 0) + int(secondary.product_views or 0)
    primary.checkout_opens = int(primary.checkout_opens or 0) + int(secondary.checkout_opens or 0)
    primary.cashback_balance_jod = _q2(
        Decimal(str(primary.cashback_balance_jod or 0)) + Decimal(str(secondary.cashback_balance_jod or 0))
    )
    if primary.referred_by_visitor_id is None and secondary.referred_by_visitor_id is not None and int(secondary.referred_by_visitor_id) != pri_id:
        primary.referred_by_visitor_id = secondary.referred_by_visitor_id
    primary.referral_rewarded = bool(primary.referral_rewarded or secondary.referral_rewarded)
    primary.bonus_spins = int(getattr(primary, "bonus_spins", 0) or 0) + int(getattr(secondary, "bonus_spins", 0) or 0)
    primary.spin_referral_rewarded = bool(getattr(primary, "spin_referral_rewarded", False) or getattr(secondary, "spin_referral_rewarded", False))
    if secondary.first_seen_at and (not primary.first_seen_at or _utc(secondary.first_seen_at) < _utc(primary.first_seen_at)):
        primary.first_seen_at = secondary.first_seen_at
    if secondary.last_seen_at and (not primary.last_seen_at or _utc(secondary.last_seen_at) > _utc(primary.last_seen_at)):
        primary.last_seen_at = secondary.last_seen_at

    # 4. Recalculate exact completed/paid orders & spend for primary
    agg_row = (
        await session.execute(
            select(func.count(WebOrder.id), func.coalesce(func.sum(WebOrder.total_jod), 0))
            .where(WebOrder.visitor_id == pri_id, WebOrder.status.in_(("paid", "completed")))
        )
    ).first()
    if agg_row:
        primary.total_orders = int(agg_row[0] or 0)
        primary.total_spent_jod = _q2(agg_row[1] or 0)

    # 5. Remove merged secondary stub cleanly
    await session.flush()
    await session.delete(secondary)
    await session.flush()
    logger.info("Merged AvoKing WebVisitor #%s into canonical #%s (%s)", sec_id, pri_id, primary.member_code)
    return primary


async def link_and_merge_visitor_by_phone(
    session: AsyncSession,
    visitor: WebVisitor,
    raw_phone: Optional[str],
    customer_name: Optional[str] = None,
) -> tuple[WebVisitor, bool]:
    """Bind a Jordanian phone to visitor and auto-merge ALL matching browser/PWA sessions into ONE profile."""
    norm = normalize_jordan_phone(raw_phone)
    await ensure_visitor_member_code(session, visitor)
    clean_name = (customer_name or "").strip()[:120]
    if not norm or len(norm) < 9:
        if clean_name and _is_generic_visitor_name(visitor.customer_name):
            visitor.customer_name = clean_name
        return visitor, False

    matches = (
        await session.execute(
            select(WebVisitor)
            .where(WebVisitor.phone == norm)
            .order_by(WebVisitor.total_orders.desc(), WebVisitor.first_seen_at.asc(), WebVisitor.id.asc())
        )
    ).scalars().all()

    canonical = visitor
    merged = False
    if matches:
        canonical = matches[0]
        await ensure_visitor_member_code(session, canonical)
        for dup in matches[1:]:
            if dup.id != canonical.id:
                canonical = await merge_web_visitors(session, canonical, dup)
                merged = True
        if visitor.id != canonical.id:
            canonical = await merge_web_visitors(session, canonical, visitor)
            merged = True

    canonical.phone = norm
    if clean_name and not _is_generic_visitor_name(clean_name):
        canonical.customer_name = clean_name
        cs = (
            await session.execute(select(WebChatSession).where(WebChatSession.visitor_id == canonical.id))
        ).scalar_one_or_none()
        if cs is not None and _is_generic_visitor_name(cs.customer_label):
            cs.customer_label = clean_name
    await session.flush()
    return canonical, merged


async def restore_visitor_by_identifier(
    session: AsyncSession,
    current_visitor: WebVisitor,
    identifier: Optional[str],
    customer_name: Optional[str] = None,
) -> tuple[bool, WebVisitor, bool, str]:
    """Link phone OR restore existing ID-XXXX profile without passwords or SMS fees."""
    raw = str(identifier or "").strip()
    if not raw:
        return False, current_visitor, False, "يرجى إدخال رقم موبايلك الأردني أو رقم العضوية (مثل ID-7429)"

    # Case 1: Member Code (ID-XXXX)
    mcode = normalize_member_code(raw)
    if mcode:
        target = (
            await session.execute(select(WebVisitor).where(func.upper(WebVisitor.member_code) == mcode))
        ).scalar_one_or_none()
        if target is None:
            return False, current_visitor, False, f"لم نجد عضوية مسجّلة برقم {mcode} — تأكد من الرقم أو استخدم رقم موبايلك"
        if target.id == current_visitor.id:
            clean_name = (customer_name or "").strip()[:120]
            if clean_name and not _is_generic_visitor_name(clean_name):
                target.customer_name = clean_name
            return True, target, False, f"✅ أنت متصل بالفعل بعضويتك {target.member_code}"

        # Safe merge only if current session does NOT belong to a different verified phone
        can_merge = not (current_visitor.phone and target.phone and current_visitor.phone != target.phone)
        if can_merge:
            target = await merge_web_visitors(session, target, current_visitor)
            clean_name = (customer_name or "").strip()[:120]
            if clean_name and not _is_generic_visitor_name(clean_name):
                target.customer_name = clean_name
            await session.flush()
            return True, target, True, f"✅ تم توحيد واستعادة عضويتك {target.member_code} وكل طلباتك بنجاح!"

        return True, target, True, f"✅ تم التحويل إلى عضويتك {target.member_code} بنجاح!"

    # Case 2: Jordan Mobile Number (07XXXXXXXX / +9627XXXXXXXX)
    norm_phone = normalize_jordan_phone(raw)
    if not is_valid_jordan_mobile(norm_phone):
        return False, current_visitor, False, "يرجى إدخال رقم أردني صحيح (مثل 078xxxxxxx) أو رقم عضوية يبدأ بـ ID-"

    canonical, merged = await link_and_merge_visitor_by_phone(
        session, current_visitor, norm_phone, customer_name=customer_name
    )
    local_p = format_jordan_local_phone(norm_phone)
    if merged:
        msg = f"✅ تم ربط رقمك {local_p} وتوحيد كل طلباتك ومحادثاتك تحت عضويتك {canonical.member_code}!"
    else:
        msg = f"✅ تم حفظ رقمك {local_p} وربطه بعضويتك {canonical.member_code} بنجاح!"
    return True, canonical, merged, msg


def infer_brand_icon_key(text_val: Optional[str]) -> str:
    low = (text_val or "").lower()
    for key, words in _BRAND_PATTERNS:
        if any(w in low for w in words):
            return key
    return "ai"


def strip_html_tags(raw: Optional[str]) -> str:
    if not raw:
        return ""
    txt = re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", raw, flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"</p>|</div>|</li>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = txt.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    lines = [ln.strip() for ln in txt.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    return cleaned.strip()


def apply_rounding(amount: Decimal, step: Decimal) -> Decimal:
    amt = _q2(amount)
    if amt <= Decimal("0.00"):
        return Decimal("0.05")
    if step is None or step <= Decimal("0.00"):
        return amt
    rounded = (amt / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step
    rounded = _q2(rounded)
    if rounded <= Decimal("0.00"):
        rounded = _q2(step)
    return rounded


async def get_or_create_web_settings(session: AsyncSession) -> WebStoreSettings:
    settings = (
        await session.execute(select(WebStoreSettings).where(WebStoreSettings.id == 1))
    ).scalar_one_or_none()
    if settings is None:
        settings = WebStoreSettings(
            id=1,
            store_name="AvoKing",
            tagline="الأردن · تسليم رقمي فوري",
            domain="avoking.shop",
            is_live=True,
            whatsapp_number="962781665534",
            currency_code="JOD",
            currency_symbol="د.أ",
            exchange_rate=Decimal("0.7200"),
            pricing_base="telegram_price",
            default_markup_percent=Decimal("0.00"),
            default_fixed_markup_jod=Decimal("0.00"),
            rounding_step=Decimal("0.05"),
            default_theme="avo",
            default_product_layout="grid",
            icon_motion_enabled=True,
            hero_badge_text="🔥 عروض الأردن · تسليم فوري",
            hero_title="اشتراكات الذكاء الاصطناعي بأفضل سعر بالأردن",
            hero_subtitle="كليك CliQ · زين كاش · أورانج موني",
            payment_methods=list(DEFAULT_PAYMENT_METHODS),
            show_out_of_stock=True,
            default_show_products=True,
            recovery_enabled=True,
            recovery_delay_minutes=3,
            recovery_offer_mode="direct_price",
            recovery_discount_type="percent",
            recovery_discount_value=Decimal("10.00"),
            recovery_cooldown_hours=12,
            recovery_expiry_minutes=30,
        )
        session.add(settings)
        await session.flush()
    elif not settings.payment_methods:
        settings.payment_methods = list(DEFAULT_PAYMENT_METHODS)
        await session.flush()
    return settings


def serialize_settings(s: WebStoreSettings) -> dict[str, Any]:
    methods = s.payment_methods if isinstance(s.payment_methods, list) and s.payment_methods else DEFAULT_PAYMENT_METHODS
    return {
        "store_name": s.store_name or "AvoKing",
        "tagline": s.tagline or "الأردن · تسليم رقمي فوري",
        "domain": s.domain or "avoking.shop",
        "is_live": bool(s.is_live),
        "whatsapp_number": normalize_jordan_phone(s.whatsapp_number) or "962781665534",
        "currency_code": s.currency_code or "JOD",
        "currency_symbol": s.currency_symbol or "د.أ",
        "exchange_rate": float(s.exchange_rate or Decimal("0.72")),
        "pricing_base": s.pricing_base or "telegram_price",
        "default_markup_percent": float(s.default_markup_percent or 0),
        "default_fixed_markup_jod": float(s.default_fixed_markup_jod or 0),
        "rounding_step": float(s.rounding_step or Decimal("0.05")),
        "default_theme": s.default_theme or "avo",
        "default_product_layout": getattr(s, "default_product_layout", None) or "grid",
        "icon_motion_enabled": bool(s.icon_motion_enabled),
        "hero_badge_text": s.hero_badge_text or "🔥 عروض الأردن · تسليم فوري",
        "hero_title": s.hero_title or "اشتراكات الذكاء الاصطناعي بأفضل سعر بالأردن",
        "hero_subtitle": s.hero_subtitle or "كليك CliQ · زين كاش · أورانج موني",
        "payment_methods": methods,
        "show_out_of_stock": bool(s.show_out_of_stock),
        "default_show_products": bool(s.default_show_products),
        "pending_order_expire_minutes": int(getattr(s, "pending_order_expire_minutes", 60) if getattr(s, "pending_order_expire_minutes", None) is not None else 60),
        "reviews_enabled": bool(getattr(s, "reviews_enabled", True)),
        "trust_ticker_enabled": bool(getattr(s, "trust_ticker_enabled", True)),
        "trust_ticker_texts": getattr(s, "trust_ticker_texts", None) or "",
        "live_purchase_popups_enabled": bool(getattr(s, "live_purchase_popups_enabled", True)),
        "cashback_enabled": bool(getattr(s, "cashback_enabled", True)),
        "cashback_percent": float(getattr(s, "cashback_percent", Decimal("5.00")) or 0),
        "referral_enabled": bool(getattr(s, "referral_enabled", True)),
        "referral_referrer_reward_jod": float(getattr(s, "referral_referrer_reward_jod", Decimal("0.50")) or 0),
        "referral_friend_discount_percent": float(getattr(s, "referral_friend_discount_percent", Decimal("5.00")) or 0),
        "referral_min_friend_spend_jod": float(getattr(s, "referral_min_friend_spend_jod", Decimal("5.00")) or 0),
        "renewal_reminders_enabled": bool(getattr(s, "renewal_reminders_enabled", True)),
        "renewal_remind_days_before": int(getattr(s, "renewal_remind_days_before", 3) or 3),
        "post_followup_enabled": bool(getattr(s, "post_followup_enabled", False)),
        "post_followup_delay_hours": int(getattr(s, "post_followup_delay_hours", 24) or 24),
        "post_followup_mode": getattr(s, "post_followup_mode", None) or "none",
        "post_followup_reward_type": getattr(s, "post_followup_reward_type", None) or "percent",
        "post_followup_reward_value": float(getattr(s, "post_followup_reward_value", Decimal("10.00")) or 0),
        "post_followup_coupon_days": int(getattr(s, "post_followup_coupon_days", 7) or 7),
        "post_followup_message": getattr(s, "post_followup_message", None) or "",
        "spin_enabled": bool(getattr(s, "spin_enabled", False)),
        "spin_title": getattr(s, "spin_title", None) or "",
        "spin_subtitle": getattr(s, "spin_subtitle", None) or "",
        "spin_show_floating_btn": bool(getattr(s, "spin_show_floating_btn", True)),
        "spin_require_phone": bool(getattr(s, "spin_require_phone", False)),
        "spin_cooldown_hours": int(getattr(s, "spin_cooldown_hours", 24) if getattr(s, "spin_cooldown_hours", None) is not None else 24),
        "spin_max_bonus_spins_per_day": int(getattr(s, "spin_max_bonus_spins_per_day", 3) if getattr(s, "spin_max_bonus_spins_per_day", None) is not None else 3),
        "cliq_instant_enabled": bool(getattr(s, "cliq_instant_enabled", False)),
        "cliq_auto_fulfill": bool(getattr(s, "cliq_auto_fulfill", True)),
        "cliq_unique_fils_enabled": bool(getattr(s, "cliq_unique_fils_enabled", True)),
        "recovery_enabled": bool(s.recovery_enabled),
        "recovery_delay_minutes": int(s.recovery_delay_minutes or 3),
        "recovery_offer_mode": s.recovery_offer_mode or "direct_price",
        "recovery_discount_type": s.recovery_discount_type or "percent",
        "recovery_discount_value": float(s.recovery_discount_value or 10),
        "recovery_cooldown_hours": int(s.recovery_cooldown_hours or 12),
        "recovery_expiry_minutes": int(s.recovery_expiry_minutes or 30),
        "meta_pixel_id": s.meta_pixel_id or "",
        "tiktok_pixel_id": s.tiktok_pixel_id or "",
        "snap_pixel_id": s.snap_pixel_id or "",
        "vapid_public_key": s.vapid_public_key or "",
        "ai_provider": getattr(s, "ai_provider", None) or "builtin",
        "ai_model": getattr(s, "ai_model", None) or "",
        "ai_api_key_set": bool(getattr(s, "ai_api_key_encrypted", None)),
        "ai_system_prompt": getattr(s, "ai_system_prompt", None) or "",
        "promo_popup_enabled": bool(getattr(s, "promo_popup_enabled", False)),
        "promo_popup_badge": getattr(s, "promo_popup_badge", None) or "",
        "promo_popup_title": getattr(s, "promo_popup_title", None) or "",
        "promo_popup_body": getattr(s, "promo_popup_body", None) or "",
        "promo_popup_image_url": getattr(s, "promo_popup_image_url", None) or "",
        "promo_popup_cta_text": getattr(s, "promo_popup_cta_text", None) or "",
        "promo_popup_cta_url": getattr(s, "promo_popup_cta_url", None) or "",
        "promo_popup_frequency": getattr(s, "promo_popup_frequency", None) or "once_day",
        "promo_popup_version": int(getattr(s, "promo_popup_version", 1) or 1),
        "invite_auto_complete_minutes": int(getattr(s, "invite_auto_complete_minutes", 60) or 60),
    }


def _match_flash_sale_for_goods(
    goods: Goods,
    active_sales: list[dict[str, Any]],
    cat_parents: dict[int, Optional[int]],
) -> Optional[dict[str, Any]]:
    if not active_sales:
        return None
    base_usd = _q2(goods.price or 0)
    lineage = _category_lineage(goods.category_id, cat_parents)
    best: Optional[dict[str, Any]] = None
    best_pct = Decimal("0")
    for camp in active_sales:
        scope = camp.get("scope_type") or "all"
        matched = False
        if scope == "all":
            matched = True
        elif scope == "products" and goods.id in (camp.get("product_ids") or set()):
            matched = True
        elif scope == "categories" and (lineage & (camp.get("category_ids") or set())):
            matched = True
        if not matched:
            continue
        min_p = camp.get("min_price")
        max_p = camp.get("max_price")
        if min_p is not None and base_usd < min_p:
            continue
        if max_p is not None and base_usd > max_p:
            continue
        pct = Decimal(str(camp.get("discount_percent") or 0))
        if pct > best_pct:
            best_pct = pct
            best = camp
    return best


def compute_product_jod_pricing(
    goods: Goods,
    supplier_prod: Optional[DigitalSupplierProduct],
    web_cfg: Optional[WebProductConfig],
    settings: WebStoreSettings,
    active_sales: list[dict[str, Any]],
    cat_parents: dict[int, Optional[int]],
) -> dict[str, Any]:
    """Compute transparent Jordan JOD price, active Flash Sale discount, and estimated net profit."""
    tg_usd = _q2(goods.price or 0)
    cost_usd: Optional[Decimal] = None
    if supplier_prod is not None and supplier_prod.remote_unit_price is not None:
        raw_cost = Decimal(str(supplier_prod.remote_unit_price))
        if raw_cost > 0:
            cost_usd = raw_cost

    pricing_base = (settings.pricing_base or "telegram_price").strip().lower()
    if pricing_base == "cost" and cost_usd is not None:
        base_usd = cost_usd
        used_base = "cost"
    else:
        base_usd = tg_usd
        used_base = "telegram_price"

    fx = Decimal(str(settings.exchange_rate or Decimal("0.7200")))
    if fx <= 0:
        fx = Decimal("0.7200")
    rounding_step = Decimal(str(settings.rounding_step if settings.rounding_step is not None else Decimal("0.05")))
    default_pct = Decimal(str(settings.default_markup_percent or 0))
    fixed_jod = Decimal(str(settings.default_fixed_markup_jod or 0))

    mode = (web_cfg.pricing_mode if web_cfg and web_cfg.pricing_mode else "auto").strip().lower()
    if mode == "fixed_jod" and web_cfg and web_cfg.manual_price_jod is not None and Decimal(str(web_cfg.manual_price_jod)) > 0:
        original_jod = _q2(web_cfg.manual_price_jod)
        applied_markup_pct: Optional[float] = None
        formula_label = "Fixed JOD"
    else:
        pct = (
            Decimal(str(web_cfg.custom_markup_percent))
            if (mode == "markup_pct" and web_cfg and web_cfg.custom_markup_percent is not None)
            else default_pct
        )
        applied_markup_pct = float(pct)
        raw_jod = (base_usd * (Decimal("1") + (pct / Decimal("100"))) * fx) + fixed_jod
        original_jod = apply_rounding(raw_jod, rounding_step)
        base_lbl = "Cost" if used_base == "cost" else "TG"
        formula_label = f"{'Custom' if mode == 'markup_pct' else 'Auto'} +{pct.normalize():f}% on {base_lbl}"

    # Apply live Flash Sale if any campaign matches this product
    sale = _match_flash_sale_for_goods(goods, active_sales, cat_parents)
    sale_percent = Decimal("0")
    sale_campaign_id: Optional[int] = None
    sale_campaign_name: Optional[str] = None
    sale_ends_at: Optional[str] = None
    allow_promo_stacking = True

    if sale is not None:
        sale_percent = Decimal(str(sale.get("discount_percent") or 0))
        sale_campaign_id = int(sale["id"])
        sale_campaign_name = str(sale.get("name") or "")
        if sale.get("ends_at"):
            sale_ends_at = _utc(sale["ends_at"]).isoformat()
        allow_promo_stacking = bool(sale.get("allow_promo_stacking"))
        discounted_raw = original_jod * (Decimal("1") - (sale_percent / Decimal("100")))
        final_jod = _q2(max(Decimal("0.05"), discounted_raw))
    else:
        final_jod = original_jod

    est_cost_jod = _q2((cost_usd if cost_usd is not None else tg_usd) * fx)
    est_profit_jod = _q2(final_jod - est_cost_jod)

    return {
        "pricing_mode": mode,
        "used_base": used_base,
        "formula_label": formula_label,
        "cost_usd": float(cost_usd.quantize(Decimal("0.0001"))) if cost_usd is not None else None,
        "telegram_usd": float(tg_usd),
        "applied_markup_pct": applied_markup_pct,
        "manual_price_jod": float(_q2(web_cfg.manual_price_jod)) if (web_cfg and web_cfg.manual_price_jod is not None) else None,
        "original_jod": float(original_jod),
        "final_jod": float(final_jod),
        "sale_percent": float(sale_percent),
        "sale_campaign_id": sale_campaign_id,
        "sale_campaign_name": sale_campaign_name,
        "sale_ends_at": sale_ends_at,
        "allow_promo_stacking": allow_promo_stacking,
        "est_profit_jod": float(est_profit_jod),
    }


async def load_stock_map(session: AsyncSession) -> tuple[dict[int, int], dict[int, bool], dict[int, DigitalSupplierProduct]]:
    """Return (local_counts_by_goods_id, is_infinite_by_goods_id, supplier_map_by_goods_id)."""
    stock_rows = (
        await session.execute(
            select(
                ItemValues.item_id,
                func.count(ItemValues.id),
                func.max(func.cast(ItemValues.is_infinity, sa_int_type())),
            ).group_by(ItemValues.item_id)
        )
    ).all()
    local_counts: dict[int, int] = {}
    local_inf: dict[int, bool] = {}
    for iid, cnt, inf_flag in stock_rows:
        if iid is not None:
            local_counts[int(iid)] = int(cnt or 0)
            local_inf[int(iid)] = bool(inf_flag)

    dsp_rows = (await session.execute(select(DigitalSupplierProduct))).scalars().all()
    dsp_map = {int(r.goods_id): r for r in dsp_rows}
    return local_counts, local_inf, dsp_map


def sa_int_type():
    from sqlalchemy import Integer
    return Integer


_EMAIL_SIMPLE_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


def resolve_product_email_requirement(
    goods: Optional[Goods],
    dsp: Optional[DigitalSupplierProduct],
    wcfg: Optional[WebProductConfig],
    active_email_field_gids: Optional[set[int]] = None,
) -> dict[str, Any]:
    """Determine manual activation & customer intake requirements (email, email+password, or custom info)."""
    sup_needs_email = False
    sup_needs_accounts = False
    qty_fixed: Optional[int] = None

    if dsp is not None and dsp.is_enabled:
        ptype = str(dsp.remote_product_type or "account").strip().lower()
        reqs = dsp.remote_requirements if isinstance(dsp.remote_requirements, dict) else {}
        sup_needs_email = (ptype == "slot") or bool(reqs.get("customer_email") or reqs.get("requires_email"))
        sup_needs_accounts = (ptype == "upgrade_account") or bool(reqs.get("customer_accounts"))
        if ptype == "slot":
            qty_fixed = 1

    explicit_mode = (getattr(wcfg, "customer_input_mode", None) or "auto").strip().lower() if wcfg is not None else "auto"
    local_toggle = bool(getattr(wcfg, "requires_customer_email", False)) if wcfg is not None else False
    field_toggle = bool(goods is not None and active_email_field_gids and int(goods.id) in active_email_field_gids)
    is_manual_goods = bool(goods is not None and (goods.fulfillment_mode or "instant").strip().lower() == "manual")

    # Resolve final input_mode: none | email | email_password | custom
    if sup_needs_email or sup_needs_accounts:
        input_mode = "email"
    elif explicit_mode in ("none", "email", "email_password", "custom"):
        input_mode = explicit_mode
    elif local_toggle or field_toggle or is_manual_goods:
        # Auto-infer whether manual product asks for email+password vs email invite from title/description
        hay_m = " ".join(
            str(x or "")
            for x in (
                goods.name if goods else "",
                goods.name_ar if goods else "",
                (wcfg.custom_description if wcfg else ""),
                (goods.description_ar if goods else ""),
                (goods.description if goods else ""),
            )
        ).lower()
        wants_pass = any(k in hay_m for k in ("password", "pass", "كلمة المرور", "كلمة السر", "باسورد", "باسوورد", "حسابك الشخصي", "تفعيل على حسابك"))
        input_mode = "email_password" if wants_pass else "email"
    else:
        input_mode = "none"

    requires_input = input_mode != "none"
    custom_lbl = (getattr(wcfg, "customer_input_label", None) or "").strip() if wcfg is not None else ""
    if custom_lbl:
        lbl = custom_lbl
    elif input_mode == "email_password":
        lbl = "بيانات الحساب المطلوب تفعيله (الإيميل + كلمة المرور)"
    elif input_mode == "custom":
        lbl = "بيانات الحساب المطلوبة للتفعيل (اسم المستخدم / الرابط / الإيميل)"
    elif sup_needs_accounts:
        lbl = "البريد الإلكتروني للحساب المطلوب ترقيته"
    else:
        lbl = "البريد الإلكتروني المطلوب إرسال الدعوة عليه"

    return {
        "requires_email": requires_input,
        "input_mode": input_mode,
        "is_manual": bool(is_manual_goods or requires_input),
        "supplier_enforced": sup_needs_email or sup_needs_accounts,
        "input_kind": "accounts" if sup_needs_accounts else (input_mode if requires_input else ""),
        "input_label": lbl if requires_input else "",
        "quantity_fixed": qty_fixed,
    }


async def load_active_email_field_gids(session: AsyncSession) -> set[int]:
    rows = (
        await session.execute(
            select(ProductCustomerField.goods_id).where(
                ProductCustomerField.is_active.is_(True),
                ProductCustomerField.field_type == "email",
            )
        )
    ).scalars().all()
    return {int(g) for g in rows if g is not None}


def resolve_stock_info(
    goods: Goods,
    local_counts: dict[int, int],
    local_inf: dict[int, bool],
    dsp: Optional[DigitalSupplierProduct],
    wcfg: Optional[WebProductConfig] = None,
) -> tuple[bool, int, str]:
    """Return (in_stock, stock_count, source_type)."""
    if dsp is not None and dsp.is_enabled:
        cnt = int(dsp.remote_stock or 0)
        orderable = bool(dsp.remote_orderable) and cnt > 0
        return orderable, cnt, "supplier"
    if local_inf.get(goods.id, False):
        return True, 999, "infinite"
    cnt = int(local_counts.get(goods.id, 0))
    if cnt == 0 and (
        goods.fulfillment_mode == "manual"
        or (wcfg is not None and (
            bool(getattr(wcfg, "requires_customer_email", False))
            or (getattr(wcfg, "customer_input_mode", "auto") in ("email", "email_password", "custom"))
        ))
    ):
        # Manual / Email-invite products (e.g. Canva Team) are orderable even without preloaded text keys
        return True, 99, "manual"
    return cnt > 0, cnt, "local"


def _root_category_id(cat_id: Optional[int], cat_parents: dict[int, Optional[int]]) -> Optional[int]:
    if cat_id is None:
        return None
    cur = int(cat_id)
    seen = set()
    while cur in cat_parents and cat_parents[cur] is not None and cur not in seen:
        seen.add(cur)
        cur = int(cat_parents[cur])
    return cur


async def build_public_storefront_catalog(session: AsyncSession) -> dict[str, Any]:
    """Build the full public JSON payload for AvoKing storefront (categories, products, active flash sale)."""
    settings = await get_or_create_web_settings(session)
    active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
    local_counts, local_inf, dsp_map = await load_stock_map(session)

    categories = (
        await session.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc()))
    ).scalars().all()
    cat_cfgs = {
        int(c.category_id): c
        for c in (await session.execute(select(WebCategoryConfig))).scalars().all()
    }
    prod_cfgs = {
        int(p.goods_id): p
        for p in (await session.execute(select(WebProductConfig))).scalars().all()
    }
    email_field_gids = await load_active_email_field_gids(session)
    goods_rows = (
        await session.execute(
            select(Goods)
            .where(Goods.is_enabled.is_(True))
            .order_by(Goods.is_popular_deal.desc(), Goods.id.asc())
        )
    ).scalars().all()

    cat_by_id = {int(c.id): c for c in categories}
    hidden_cat_ids = {cid for cid, cfg in cat_cfgs.items() if not cfg.is_visible}

    products_out: list[dict[str, Any]] = []
    cats_with_products: dict[int, dict[str, Any]] = {}
    top_sale_banner: Optional[dict[str, Any]] = None

    for g in goods_rows:
        wcfg = prod_cfgs.get(int(g.id))
        visible = bool(wcfg.is_visible) if wcfg is not None else bool(settings.default_show_products)
        if not visible:
            continue

        # Hide product if its category (or root category) is explicitly hidden on AvoKing
        lineage = _category_lineage(g.category_id, cat_parents)
        if lineage & hidden_cat_ids:
            continue

        dsp = dsp_map.get(int(g.id))
        in_stock, stock_count, stock_source = resolve_stock_info(g, local_counts, local_inf, dsp, wcfg)
        if not in_stock and not settings.show_out_of_stock:
            continue

        pricing = compute_product_jod_pricing(g, dsp, wcfg, settings, active_sales, cat_parents)
        root_cid = _root_category_id(g.category_id, cat_parents)
        cat_obj = cat_by_id.get(root_cid) if root_cid is not None else None
        sub_obj = cat_by_id.get(int(g.category_id)) if g.category_id is not None else None

        smart_title, smart_sub = smart_split_product_name(g.name)
        title = (wcfg.custom_title if (wcfg and wcfg.custom_title) else None) or g.name_ar or smart_title
        raw_desc = (
            (wcfg.custom_description if (wcfg and wcfg.custom_description) else None)
            or g.description_ar
            or g.description_en
            or g.description
            or ""
        )
        clean_desc = strip_html_tags(raw_desc)
        subtitle = (
            wcfg.custom_subtitle
            if (wcfg is not None and wcfg.custom_subtitle is not None)
            else smart_sub
        )

        inferred_prod_icon = infer_brand_icon_key(f"{title} {g.name}")
        inferred_cat_icon = infer_brand_icon_key(cat_obj.name) if cat_obj else "ai"
        icon_key = (
            (wcfg.brand_icon_key if (wcfg and wcfg.brand_icon_key) else None)
            or (inferred_prod_icon if inferred_prod_icon != "ai" else None)
            or (cat_cfgs[root_cid].brand_icon_key if (root_cid in cat_cfgs and cat_cfgs[root_cid].brand_icon_key) else None)
            or inferred_cat_icon
        )

        # Track highest flash sale for hero countdown & clean Offers alert summary
        if pricing["sale_percent"] > 0:
            if top_sale_banner is None or pricing["sale_percent"] > top_sale_banner["discount_percent"]:
                matched_camp = next((sc for sc in active_sales if sc.get("id") == pricing["sale_campaign_id"]), None)
                sc_scope = (matched_camp.get("scope_type") if matched_camp else "all") or "all"
                sc_label = "على كافة اشتراكات المتجر"
                if sc_scope == "categories" and matched_camp and matched_camp.get("category_ids"):
                    cnames = []
                    for cid_k in matched_camp["category_ids"]:
                        co = cat_by_id.get(int(cid_k))
                        if co:
                            cc = cat_cfgs.get(int(cid_k))
                            cnames.append((cc.custom_name if (cc and cc.custom_name) else None) or co.name_ar or co.name)
                    if cnames:
                        sc_label = "على أقسام: " + "، ".join(cnames[:3]) + (f" (+{len(cnames) - 3})" if len(cnames) > 3 else "")
                elif sc_scope == "products" and matched_camp and matched_camp.get("product_ids"):
                    sc_label = "على منتجات مختارة بعناية"
                top_sale_banner = {
                    "id": pricing["sale_campaign_id"],
                    "name": pricing["sale_campaign_name"],
                    "discount_percent": pricing["sale_percent"],
                    "ends_at": pricing["sale_ends_at"],
                    "scope_type": sc_scope,
                    "scope_label": sc_label,
                }

        custom_w = (wcfg.custom_warranty or "").strip() if wcfg is not None else ""
        warranty_label = custom_w if custom_w else extract_warranty_label(g.name, subtitle, clean_desc)
        email_req = resolve_product_email_requirement(g, dsp, wcfg, email_field_gids)
        custom_steps = (getattr(wcfg, "activation_steps", None) or "").strip() if wcfg is not None else ""
        if not custom_steps and email_req["requires_email"]:
            if email_req["input_mode"] == "email_password":
                custom_steps = (
                    "1. أدخل بريدك الإلكتروني وكلمة مرور الحساب بالأسفل بدقة.\n"
                    "2. أكمل الدفع عبر كليك CliQ أو المحفظة.\n"
                    "3. يقوم فريقنا بتفعيل الاشتراك على حسابك خلال دقائق ويصلك إشعار فوري.\n"
                    "4. تأكّد من التفعيل ثم اضغط «تم التفعيل» في طلباتي!"
                )
            elif email_req["input_mode"] == "custom":
                custom_steps = (
                    "1. أدخل بيانات الحساب المطلوبة للتفعيل بالأسفل.\n"
                    "2. أكمل الدفع عبر كليك CliQ أو المحفظة.\n"
                    "3. يقوم فريقنا بإتمام التفعيل خلال دقائق ويصلك إشعار فوري.\n"
                    "4. اضغط «تم التفعيل» في طلباتي واستمتع باشتراكك!"
                )
            else:
                custom_steps = (
                    "1. أدخل بريدك الإلكتروني بالأسفل بدقة.\n"
                    "2. أكمل الدفع عبر كليك CliQ أو المحفظة.\n"
                    "3. نرسل لك دعوة التفعيل على إيميلك خلال دقائق ويصلك إشعار فوري.\n"
                    "4. افتح إيميلك واقبل الدعوة ثم اضغط «تم التفعيل» في طلباتي!"
                )
        prod_entry = {
            "id": int(g.id),
            "category_id": root_cid,
            "subcategory_name": (sub_obj.name_ar or sub_obj.name) if (sub_obj and sub_obj.id != root_cid) else None,
            "name": title,
            "subtitle": subtitle,
            "warranty_label": warranty_label,
            "description": clean_desc,
            "icon_key": icon_key,
            "in_stock": in_stock,
            "stock_count": stock_count,
            "stock_source": stock_source,
            "requires_email": email_req["requires_email"],
            "input_mode": email_req["input_mode"],
            "input_kind": email_req["input_kind"],
            "input_label": email_req["input_label"],
            "activation_steps": custom_steps,
            "quantity_fixed": email_req["quantity_fixed"],
            "fulfillment_mode": g.fulfillment_mode or "instant",
            "is_featured": bool(wcfg.is_featured) if wcfg else bool(g.is_popular_deal),
            "original_jod": pricing["original_jod"],
            "price_jod": pricing["final_jod"],
            "sale_percent": pricing["sale_percent"],
            "sale_campaign_id": pricing["sale_campaign_id"],
            "sale_ends_at": pricing["sale_ends_at"],
            "allow_promo_stacking": pricing["allow_promo_stacking"],
        }
        products_out.append(prod_entry)

        if root_cid is not None:
            meta = cats_with_products.setdefault(root_cid, {"count": 0, "in_stock_count": 0, "has_sale": False, "sale_percent": 0})
            meta["count"] += 1
            if in_stock:
                meta["in_stock_count"] += 1
            if pricing["sale_percent"] > 0:
                meta["has_sale"] = True
                if int(round(pricing["sale_percent"])) > int(meta["sale_percent"]):
                    meta["sale_percent"] = int(round(pricing["sale_percent"]))

    # Sort products: in-stock first, then featured, then active sale, then lowest price / id
    products_out.sort(
        key=lambda p: (
            0 if p["in_stock"] else 1,
            0 if p["is_featured"] else 1,
            0 if p["sale_percent"] > 0 else 1,
            p["id"],
        )
    )

    # Build top-level category tiles
    cats_out: list[dict[str, Any]] = []
    for cid, meta in cats_with_products.items():
        c = cat_by_id.get(cid)
        if not c:
            continue
        ccfg = cat_cfgs.get(cid)
        cname = (ccfg.custom_name if (ccfg and ccfg.custom_name) else None) or c.name_ar or c.name
        cicon = (ccfg.brand_icon_key if (ccfg and ccfg.brand_icon_key) else None) or infer_brand_icon_key(c.name)
        csort = ccfg.sort_order if (ccfg and ccfg.sort_order is not None) else int(c.display_order or 10)
        cats_out.append({
            "id": cid,
            "name": cname,
            "icon_key": cicon,
            "custom_icon_url": ccfg.custom_icon_url if ccfg else None,
            "count": meta["count"],
            "in_stock_count": meta["in_stock_count"],
            "has_sale": meta["has_sale"],
            "sale_percent": int(meta.get("sale_percent") or 0),
            "sort_order": csort,
        })

    # In-stock categories first, then configured sort order
    cats_out.sort(key=lambda c: (0 if c["in_stock_count"] > 0 else 1, c["sort_order"], c["id"]))

    return {
        "settings": serialize_settings(settings),
        "flash_sale": top_sale_banner,
        "categories": cats_out,
        "products": products_out,
    }


async def validate_web_coupon(
    session: AsyncSession,
    *,
    code_raw: str,
    goods_id: int,
    quantity: int,
    unit_price_jod: Decimal,
    has_active_sale: bool,
    allow_promo_stacking: bool,
    settings: WebStoreSettings,
) -> dict[str, Any]:
    """Validate an existing PromoCodes coupon for AvoKing JOD checkout."""
    code = (code_raw or "").strip().upper()
    if not code:
        return {"ok": False, "error": "يرجى إدخال كود الخصم"}

    promo = (
        await session.execute(select(PromoCodes).where(func.upper(PromoCodes.code) == code))
    ).scalar_one_or_none()
    if promo is None or not promo.is_active:
        return {"ok": False, "error": "كود الخصم غير صالح أو غير مفعّل"}

    now = datetime.now(timezone.utc)
    exp = _utc(promo.expires_at)
    if exp is not None and exp < now:
        return {"ok": False, "error": "انتهت صلاحية كود الخصم"}

    if promo.max_uses > 0 and promo.current_uses >= promo.max_uses:
        return {"ok": False, "error": "تم استنفاد عدد استخدامات هذا الكود"}

    if promo.discount_type == "balance":
        return {"ok": False, "error": "هذا الكود مخصص لشحن الرصيد فقط"}

    if has_active_sale and not allow_promo_stacking:
        return {"ok": False, "error": "هذا المنتج عليه خصم فلاش سيل ولا يقبل كود إضافي"}

    goods = (await session.execute(select(Goods).where(Goods.id == goods_id))).scalar_one_or_none()
    if not goods:
        return {"ok": False, "error": "المنتج غير موجود"}

    if promo.item_id is not None and int(promo.item_id) != int(goods_id):
        return {"ok": False, "error": "كود الخصم مخصص لمنتج آخر"}

    if promo.category_id is not None:
        _, cat_parents = await get_active_sales_context(session=session, channel="avoking")
        lineage = _category_lineage(goods.category_id, cat_parents)
        if int(promo.category_id) not in lineage:
            return {"ok": False, "error": "كود الخصم مخصص لقسم آخر"}

    subtotal = _q2(unit_price_jod * Decimal(max(1, quantity)))
    disc_val = Decimal(str(promo.discount_value or 0))
    if promo.discount_type == "percent":
        discount_jod = _q2(subtotal * (disc_val / Decimal("100")))
        label = f"خصم {disc_val.normalize():f}%"
    else:
        fx = Decimal(str(settings.exchange_rate or Decimal("0.7200")))
        discount_jod = _q2(disc_val * fx)
        label = f"خصم {discount_jod:.2f} {settings.currency_symbol or 'د.أ'}"

    # Never reduce below 0.05 JOD
    max_disc = max(Decimal("0.00"), subtotal - Decimal("0.05"))
    discount_jod = min(discount_jod, max_disc)
    final_total = _q2(subtotal - discount_jod)

    return {
        "ok": True,
        "code": promo.code,
        "promo_id": int(promo.id),
        "discount_type": promo.discount_type,
        "discount_value": float(disc_val),
        "discount_jod": float(discount_jod),
        "final_total_jod": float(final_total),
        "label": label,
    }


async def upsert_web_visitor(
    session: AsyncSession,
    *,
    visitor_uid: str,
    ref_code: Optional[str] = None,
    utm_source: Optional[str] = None,
    utm_medium: Optional[str] = None,
    utm_campaign: Optional[str] = None,
    referrer: Optional[str] = None,
    device_type: str = "mobile",
    event_type: str = "pageview",
) -> WebVisitor:
    uid = re.sub(r"[^a-zA-Z0-9_-]", "", (visitor_uid or "").strip())[:64]
    if not uid:
        uid = secrets.token_hex(16)

    clean_ref = re.sub(r"[^a-zA-Z0-9_-]", "", (ref_code or utm_campaign or "").strip().lower())[:48] or None
    now = datetime.now(timezone.utc)

    visitor = (
        await session.execute(select(WebVisitor).where(WebVisitor.visitor_uid == uid))
    ).scalar_one_or_none()

    if visitor is None:
        source_val = clean_ref or (utm_source[:48].lower() if utm_source else "organic")
        mcode = await generate_unique_member_code(session)
        visitor = WebVisitor(
            visitor_uid=uid,
            member_code=mcode,
            acquisition_source=source_val,
            utm_source=(utm_source or "")[:64] or None,
            utm_medium=(utm_medium or "")[:64] or None,
            utm_campaign=(utm_campaign or "")[:64] or None,
            referrer=(referrer or "")[:255] or None,
            device_type=(device_type or "mobile")[:24],
            page_views=1 if event_type == "pageview" else 0,
            product_views=1 if event_type == "product_view" else 0,
            checkout_opens=1 if event_type == "checkout_open" else 0,
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(visitor)
        await session.flush()
    else:
        if not visitor.member_code:
            await ensure_visitor_member_code(session, visitor)
        visitor.last_seen_at = now
        if event_type == "pageview":
            visitor.page_views = int(visitor.page_views or 0) + 1
        elif event_type == "product_view":
            visitor.product_views = int(visitor.product_views or 0) + 1
        elif event_type == "checkout_open":
            visitor.checkout_opens = int(visitor.checkout_opens or 0) + 1
        if clean_ref and (not visitor.acquisition_source or visitor.acquisition_source == "organic"):
            visitor.acquisition_source = clean_ref

    # Increment campaign clicks on pageview with ref_code
    if clean_ref and event_type == "pageview":
        camp = (
            await session.execute(select(WebTrafficCampaign).where(WebTrafficCampaign.code == clean_ref))
        ).scalar_one_or_none()
        if camp is not None and camp.is_active:
            camp.total_clicks = int(camp.total_clicks or 0) + 1

    return visitor


async def record_checkout_intent(
    session: AsyncSession,
    *,
    visitor: WebVisitor,
    goods_id: int,
    quantity: int,
    unit_price_jod: Decimal,
) -> WebAbandonedIntent:
    now = datetime.now(timezone.utc)
    existing = (
        await session.execute(
            select(WebAbandonedIntent)
            .where(
                WebAbandonedIntent.visitor_id == visitor.id,
                WebAbandonedIntent.goods_id == goods_id,
                WebAbandonedIntent.status.in_(("open", "offered")),
            )
            .order_by(WebAbandonedIntent.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    if existing is not None:
        existing.quantity = max(1, int(quantity or 1))
        existing.unit_price_jod = _q2(unit_price_jod)
        existing.updated_at = now
        return existing

    intent = WebAbandonedIntent(
        visitor_id=visitor.id,
        goods_id=goods_id,
        quantity=max(1, int(quantity or 1)),
        unit_price_jod=_q2(unit_price_jod),
        status="open",
        created_at=now,
        updated_at=now,
    )
    session.add(intent)
    await session.flush()
    return intent


async def get_eligible_recovery_offer(
    session: AsyncSession,
    visitor: WebVisitor,
    settings: WebStoreSettings,
) -> Optional[dict[str, Any]]:
    """Return an active on-site Liquid Glass recovery offer ONLY if the product is still visible & in stock."""
    if not settings.recovery_enabled:
        return None

    now = datetime.now(timezone.utc)
    active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
    local_counts, local_inf, dsp_map = await load_stock_map(session)
    cat_cfgs = {int(c.category_id): c for c in (await session.execute(select(WebCategoryConfig))).scalars().all()}
    hidden_cat_ids = {cid for cid, cfg in cat_cfgs.items() if not cfg.is_visible}

    async def _resolve_live_product(gid: int) -> tuple[Optional[Goods], Optional[WebProductConfig]]:
        g = (await session.execute(select(Goods).where(Goods.id == gid, Goods.is_enabled.is_(True)))).scalar_one_or_none()
        if g is None:
            return None, None
        wcfg = (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id == g.id))).scalar_one_or_none()
        visible = bool(wcfg.is_visible) if wcfg is not None else bool(settings.default_show_products)
        if not visible:
            return None, None
        lineage = _category_lineage(g.category_id, cat_parents)
        if lineage & hidden_cat_ids:
            return None, None
        in_stock, _, _ = resolve_stock_info(g, local_counts, local_inf, dsp_map.get(int(g.id)))
        if not in_stock:
            return None, None
        return g, wcfg

    # 1. Check if an already-offered intent is still valid AND product is still live on AvoKing
    offered_rows = (
        await session.execute(
            select(WebAbandonedIntent)
            .where(
                WebAbandonedIntent.visitor_id == visitor.id,
                WebAbandonedIntent.status == "offered",
                WebAbandonedIntent.offer_expires_at > now,
            )
            .order_by(WebAbandonedIntent.id.desc())
            .limit(5)
        )
    ).scalars().all()

    target_intent: Optional[WebAbandonedIntent] = None
    goods: Optional[Goods] = None
    wcfg: Optional[WebProductConfig] = None

    for it in offered_rows:
        g_live, wc_live = await _resolve_live_product(int(it.goods_id))
        if g_live is not None:
            target_intent = it
            goods = g_live
            wcfg = wc_live
            break
        # Expire stale offer for hidden/deleted/out-of-stock product so it never ghosts the storefront
        it.status = "expired"

    if target_intent is None:
        # Enforce cooldown between distinct new recovery offers
        cooldown_h = max(0, int(settings.recovery_cooldown_hours or 0))
        if visitor.last_recovery_shown_at and cooldown_h > 0:
            last_shown = _utc(visitor.last_recovery_shown_at)
            if last_shown and (now - last_shown) < timedelta(hours=cooldown_h):
                return None

        delay_min = max(1, int(settings.recovery_delay_minutes or 3))
        cutoff = now - timedelta(minutes=delay_min)
        candidates = (
            await session.execute(
                select(WebAbandonedIntent)
                .where(
                    WebAbandonedIntent.visitor_id == visitor.id,
                    WebAbandonedIntent.status == "open",
                    WebAbandonedIntent.updated_at <= cutoff,
                )
                .order_by(WebAbandonedIntent.updated_at.desc())
                .limit(10)
            )
        ).scalars().all()

        candidate: Optional[WebAbandonedIntent] = None
        for cand in candidates:
            g_live, wc_live = await _resolve_live_product(int(cand.goods_id))
            if g_live is not None:
                candidate = cand
                goods = g_live
                wcfg = wc_live
                break
            cand.status = "expired"

        if candidate is None or goods is None:
            return None

        # Compute offer discount from current live JOD price
        live_pricing = compute_product_jod_pricing(goods, dsp_map.get(int(goods.id)), wcfg, settings, active_sales, cat_parents)
        base_unit = _q2(live_pricing["final_jod"] or candidate.unit_price_jod or 0)
        if base_unit <= Decimal("0.10"):
            return None
        candidate.unit_price_jod = base_unit
        dval = Decimal(str(settings.recovery_discount_value or 10))
        if settings.recovery_discount_type == "fixed":
            offer_unit = _q2(max(Decimal("0.05"), base_unit - dval))
        else:
            offer_unit = _q2(max(Decimal("0.05"), base_unit * (Decimal("1") - dval / Decimal("100"))))

        expiry_min = max(5, int(settings.recovery_expiry_minutes or 30))
        candidate.status = "offered"
        candidate.offer_price_jod = offer_unit
        candidate.offer_expires_at = now + timedelta(minutes=expiry_min)
        if settings.recovery_offer_mode == "promo_code":
            candidate.offer_promo_code = f"AVK-{secrets.token_hex(3).upper()}"
        visitor.last_recovery_shown_at = now
        target_intent = candidate

    if goods is None or target_intent is None:
        return None

    smart_title, _ = smart_split_product_name(goods.name)
    title = (wcfg.custom_title if (wcfg and wcfg.custom_title) else None) or goods.name_ar or smart_title
    orig_u = _q2(target_intent.unit_price_jod)
    offer_u = _q2(target_intent.offer_price_jod or orig_u)
    savings_u = _q2(max(Decimal("0.00"), orig_u - offer_u))
    disc_pct = int(round(float((savings_u / orig_u) * Decimal("100")))) if orig_u > 0 and savings_u > 0 else 0
    exp_iso = _utc(target_intent.offer_expires_at).isoformat() if target_intent.offer_expires_at else None

    return {
        "intent_id": int(target_intent.id),
        "goods_id": int(goods.id),
        "product_name": title,
        "quantity": int(target_intent.quantity or 1),
        "original_unit_jod": float(orig_u),
        "offer_unit_jod": float(offer_u),
        "savings_jod": float(savings_u),
        "discount_percent": disc_pct,
        "mode": settings.recovery_offer_mode or "direct_price",
        "promo_code": target_intent.offer_promo_code,
        "expires_at": exp_iso,
    }


def build_whatsapp_order_url(
    *,
    whatsapp_number: str,
    store_name: str,
    public_id: str,
    product_name: str,
    quantity: int,
    total_jod: Decimal,
    currency_symbol: str,
    payment_label: str,
    warranty_label: Optional[str] = None,
    promo_code: Optional[str] = None,
    cashback_used_jod: Optional[Decimal] = None,
    referral_discount_jod: Optional[Decimal] = None,
    customer_email: Optional[str] = None,
    customer_note: Optional[str] = None,
    member_code: Optional[str] = None,
    rich_emoji: bool = True,
) -> tuple[str, str]:
    """Return (api_whatsapp_url, plain_message_text).

    - Mobile (iOS/Android): rich emojis (🥑👑🪪🧾📦🛡️💰💳) render beautifully.
    - Desktop (Windows/Mac): BMP-safe symbols (✨▪) prevent Windows WhatsApp '?' diamonds.
    """
    if rich_emoji:
        lines = [
            f"مرحباً *{store_name}* 🥑👑، أرغب بتأكيد طلبي:",
        ]
        if member_code:
            lines.append(f"🪪 *رقم العضوية:* {member_code}")
        lines.extend([
            f"🧾 *رقم الطلب:* #{public_id}",
            f"📦 *المنتج:* {product_name} × {quantity}",
        ])
        if customer_email:
            lines.append(f"📧 *إيميل التفعيل / الدعوة:* {customer_email}")
        if warranty_label:
            lines.append(f"🛡️ *الضمان:* {warranty_label}")
        lines.extend([
            f"💰 *الإجمالي:* {total_jod:.2f} {currency_symbol}",
            f"💳 *طريقة الدفع:* {payment_label}",
        ])
        if promo_code:
            lines.append(f"🎟️ *كود الخصم:* {promo_code}")
        if referral_discount_jod and referral_discount_jod > 0:
            lines.append(f"🎁 *خصم الدعوة:* -{referral_discount_jod:.2f} {currency_symbol}")
        if cashback_used_jod and cashback_used_jod > 0:
            lines.append(f"🪙 *رصيد كاش باك مستخدم:* -{cashback_used_jod:.2f} {currency_symbol}")
        if customer_note:
            lines.append(f"📝 *ملاحظة:* {customer_note}")
    else:
        lines = [
            f"مرحباً *{store_name}* ✨، أرغب بتأكيد طلبي:",
        ]
        if member_code:
            lines.append(f"▪ *رقم العضوية:* {member_code}")
        lines.extend([
            f"▪ *رقم الطلب:* #{public_id}",
            f"▪ *المنتج:* {product_name} × {quantity}",
        ])
        if customer_email:
            lines.append(f"▪ *إيميل التفعيل / الدعوة:* {customer_email}")
        if warranty_label:
            lines.append(f"▪ *الضمان:* {warranty_label}")
        lines.extend([
            f"▪ *الإجمالي:* {total_jod:.2f} {currency_symbol}",
            f"▪ *طريقة الدفع:* {payment_label}",
        ])
        if promo_code:
            lines.append(f"▪ *كود الخصم:* {promo_code}")
        if referral_discount_jod and referral_discount_jod > 0:
            lines.append(f"▪ *خصم الدعوة:* -{referral_discount_jod:.2f} {currency_symbol}")
        if cashback_used_jod and cashback_used_jod > 0:
            lines.append(f"▪ *كاش باك مستخدم:* -{cashback_used_jod:.2f} {currency_symbol}")
        if customer_note:
            lines.append(f"▪ *ملاحظة:* {customer_note}")
    msg = "\n".join(lines)
    num = normalize_jordan_phone(whatsapp_number) or "962781665534"
    url = f"https://api.whatsapp.com/send?phone={num}&text={urllib.parse.quote(msg)}"
    return url, msg


def build_whatsapp_delivery_url(
    *,
    customer_phone: Optional[str],
    store_name: str,
    public_id: str,
    product_name: str,
    quantity: int,
    credentials_text: str,
    warranty_label: Optional[str] = None,
) -> tuple[str, str]:
    """Build 1-click admin-to-customer WhatsApp delivery message (BMP-safe for Admin Desktop & Mobile!)."""
    lines = [
        f"أهلاً بك من *{store_name}* ✨",
        f"✅ تم تجهيز وتفعيل طلبك بنجاح!",
        f"▪ *رقم الطلب:* #{public_id}",
        f"▪ *المنتج:* {product_name} × {quantity}",
    ]
    if warranty_label:
        lines.append(f"▪ *الضمان:* {warranty_label}")
    lines.extend([
        "",
        "*بيانات التفعيل / الحساب:*",
        credentials_text.strip(),
        "",
        "شكراً لثقتك بنا — أي استفسار نحن معك دائماً ✨",
    ])
    msg = "\n".join(lines)
    norm = normalize_jordan_phone(customer_phone)
    url = f"https://api.whatsapp.com/send?phone={norm}&text={urllib.parse.quote(msg)}" if norm else ""
    return url, msg


async def fulfill_web_order_from_stock_or_supplier(
    session: AsyncSession,
    *,
    order_id: int,
    customer_email: Optional[str] = None,
    customer_accounts: Optional[list[str]] = None,
) -> dict[str, Any]:
    """1-Click Fulfill an AvoKing WebOrder from its linked Digital Supplier or Local ItemValues stock."""
    order = (await session.execute(select(WebOrder).where(WebOrder.id == int(order_id)))).scalar_one_or_none()
    if order is None:
        return {"ok": False, "error": "الطلب غير موجود"}

    settings = await get_or_create_web_settings(session)
    goods = (await session.execute(select(Goods).where(Goods.id == order.goods_id))).scalar_one_or_none() if order.goods_id else None
    wcfg = (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id == order.goods_id))).scalar_one_or_none() if order.goods_id else None
    warranty_label = extract_warranty_label(
        goods.name if goods else order.product_name_snapshot,
        (wcfg.custom_subtitle if wcfg and wcfg.custom_subtitle else ""),
        strip_html_tags((wcfg.custom_description if wcfg and wcfg.custom_description else "") or (goods.description_ar or goods.description if goods else "")),
    )

    # Idempotency guard: NEVER double-purchase from supplier if already fulfilled!
    if order.fulfillment_status == "delivered" and order.delivered_credentials:
        wa_url, wa_msg = build_whatsapp_delivery_url(
            customer_phone=order.customer_phone,
            store_name=settings.store_name,
            public_id=order.public_id,
            product_name=order.product_name_snapshot,
            quantity=int(order.quantity or 1),
            credentials_text=order.delivered_credentials,
            warranty_label=warranty_label,
        )
        return {
            "ok": True,
            "already_fulfilled": True,
            "fulfillment_status": order.fulfillment_status,
            "credentials": order.delivered_credentials,
            "remote_order_id": order.supplier_remote_order_id or "",
            "delivery_whatsapp_url": wa_url,
            "delivery_message": wa_msg,
        }

    qty = max(1, int(order.quantity or 1))
    dsp = (
        await session.execute(select(DigitalSupplierProduct).where(DigitalSupplierProduct.goods_id == order.goods_id))
    ).scalar_one_or_none() if order.goods_id else None

    delivered_lines: list[str] = []
    remote_oid: Optional[str] = None
    new_sup_balance: Optional[float] = None
    final_fstatus = "delivered"

    # Case A: Linked Digital Supplier (HitMeow Shop / War Zone / Generic REST)
    if dsp is not None and dsp.is_enabled:
        supplier = (await session.execute(select(DigitalSupplier).where(DigitalSupplier.id == dsp.supplier_id))).scalar_one_or_none()
        if supplier is None or not supplier.is_enabled:
            return {"ok": False, "error": "المورّد المرتبط بهذا المنتج موقوف أو غير موجود"}

        ptype = str(dsp.remote_product_type or "account").strip().lower()
        reqs = dsp.remote_requirements if isinstance(dsp.remote_requirements, dict) else {}
        needs_email = ptype == "slot" or bool(reqs.get("customer_email") or reqs.get("requires_email"))
        needs_accounts = ptype == "upgrade_account" or bool(reqs.get("customer_accounts"))

        saved_order_email = (getattr(order, "customer_email", None) or "").strip()
        clean_email = (customer_email or saved_order_email or "").strip()
        clean_accs = [a.strip() for a in (customer_accounts or []) if str(a or "").strip()]
        if not clean_accs and clean_email:
            clean_accs = [e.strip() for e in re.split(r"[\n,;]+", clean_email) if e.strip()]
        if needs_email and not clean_email:
            return {
                "ok": False,
                "needs_input": True,
                "input_kind": "email",
                "product_type": ptype,
                "supplier_name": supplier.name,
                "error": "هذا المنتج يتطلب إيميل الزبون لإرسال الدعوة (Slot)",
            }
        if needs_accounts and len(clean_accs) < qty:
            return {
                "ok": False,
                "needs_input": True,
                "input_kind": "accounts",
                "required_count": qty,
                "product_type": ptype,
                "supplier_name": supplier.name,
                "error": f"هذا المنتج يتطلب {qty} حساب/إيميل للترقية",
            }
        if clean_email and not getattr(order, "customer_email", None):
            order.customer_email = clean_email[:200]

        from bot.misc.services.digital_supplier_service import build_supplier_adapter

        adapter = build_supplier_adapter(supplier)
        res = await adapter.place_order(
            service_id=dsp.remote_service_id,
            quantity=qty,
            customer_email=clean_email or None,
            customer_accounts=clean_accs or None,
            idempotency_key=f"avk-web-{order.id}-{order.public_id}",
            product_type=ptype,
            requirements=reqs,
        )
        if not res.ok:
            order.fulfillment_status = "failed"
            order.admin_notes = f"Supplier fulfill failed: {res.error}"[:480]
            await session.flush()
            return {"ok": False, "error": f"فشل السحب من {supplier.name}: {res.error}"}

        remote_oid = res.remote_order_id
        order.supplier_id = supplier.id
        order.supplier_remote_order_id = remote_oid
        if res.new_balance is not None:
            supplier.last_balance = res.new_balance
            new_sup_balance = float(res.new_balance)
        if res.items:
            delivered_lines = list(res.items)
            final_fstatus = "delivered"
        else:
            delivered_lines = [
                f"تم إرسال طلب التفعيل للمورّد بنجاح (رقم المرجع: {remote_oid or order.public_id})"
                + (f"\nالإيميل المستهدف: {clean_email}" if clean_email else "")
            ]
            final_fstatus = "processing" if res.remote_status == "processing" else "delivered"

    # Case B: Local Store Stock (ItemValues) OR Local Manual Activation / Invite (e.g. Canva / Account Upgrade)
    elif order.goods_id is not None:
        is_local_email_invite = bool(
            (wcfg is not None and (
                getattr(wcfg, "requires_customer_email", False)
                or (getattr(wcfg, "customer_input_mode", "auto") in ("email", "email_password", "custom"))
            ))
            or (goods is not None and (goods.fulfillment_mode or "instant") == "manual")
        )
        stock_rows = (
            await session.execute(
                select(ItemValues).where(ItemValues.item_id == order.goods_id).order_by(ItemValues.id.asc()).limit(qty)
            )
        ).scalars().all()
        if is_local_email_invite:
            # Local manual email invitation (e.g. Canva Pro Team): decrement finite seat stock if present,
            # then keep paid + awaiting_invite so Admin sends the invite & clicks ✉️ Invite Sent inside AvoKing!
            if stock_rows:
                inf_row = next((r for r in stock_rows if r.is_infinity), None)
                if inf_row is None and len(stock_rows) >= qty:
                    for r in stock_rows[:qty]:
                        await session.delete(r)
            saved_em = (customer_email or getattr(order, "customer_email", None) or "").strip()
            if saved_em:
                order.customer_email = saved_em[:200]
            order.fulfillment_status = "awaiting_invite"
            if order.status == "pending_whatsapp":
                order.status = "paid"
            await session.flush()
            return {
                "ok": False,
                "awaiting_invite": True,
                "customer_email": saved_em,
                "error": f"بانتظار إرسال الدعوة يدوياً إلى {saved_em or 'إيميل الزبون'} من لوحة طلبات AvoKing",
            }
        if not stock_rows:
            return {"ok": False, "error": "لا يوجد مخزون محلي متاح للسحب التلقائي لهذا المنتج"}
        inf_row = next((r for r in stock_rows if r.is_infinity), None)
        if inf_row is not None:
            delivered_lines = [str(inf_row.value)] * qty
        else:
            if len(stock_rows) < qty:
                return {"ok": False, "error": f"المخزون المحلي المتاح ({len(stock_rows)}) أقل من الكمية المطلوبة ({qty})"}
            for r in stock_rows[:qty]:
                delivered_lines.append(str(r.value))
                await session.delete(r)
        final_fstatus = "delivered"
    else:
        return {"ok": False, "error": "المنتج غير مرتبط بمورد أو مخزون محلي"}

    creds_text = "\n\n".join(ln.strip() for ln in delivered_lines if ln and ln.strip())
    was_done = order.status in ("paid", "completed")
    order.delivered_credentials = creds_text
    order.fulfillment_status = final_fstatus
    order.status = "completed"
    now = datetime.now(timezone.utc)
    if not order.completed_at:
        order.completed_at = now

    vis_for_push = None
    if order.visitor_id:
        vis_for_push = (await session.execute(select(WebVisitor).where(WebVisitor.id == order.visitor_id))).scalar_one_or_none()
        if vis_for_push and not was_done:
            vis_for_push.total_orders = int(vis_for_push.total_orders or 0) + 1
            vis_for_push.total_spent_jod = Decimal(str(vis_for_push.total_spent_jod or 0)) + Decimal(str(order.total_jod or 0))

    from bot.misc.services.avoking_growth import (
        award_loyalty_and_renewal_on_order_complete,
        send_visitor_web_push,
    )

    loyalty_res = await award_loyalty_and_renewal_on_order_complete(session, order, settings)
    await session.flush()

    # Instant FREE Web Push to Customer when Admin hits ⚡ Fulfill!
    if vis_for_push is not None:
        cb_note = (
            f" (+{float(loyalty_res['cashback_earned_jod']):.2f} {settings.currency_symbol or 'د.أ'} كاش باك 🪙)"
            if loyalty_res.get("cashback_earned_jod", 0) > 0
            else ""
        )
        await send_visitor_web_push(
            session,
            vis_for_push,
            title=f"✅ تم تفعيل طلبك #{order.public_id}!",
            body=f"بيانات {order.product_name_snapshot} جاهزة الآن داخل «طلباتي» في {settings.store_name}{cb_note}",
            url="/?open=orders",
            settings=settings,
        )
    # Free Web Push celebration to Referrer if their friend completed their first order!
    if loyalty_res.get("referrer_visitor_id"):
        ref_vis = await session.get(WebVisitor, int(loyalty_res["referrer_visitor_id"]))
        if ref_vis is not None:
            await send_visitor_web_push(
                session,
                ref_vis,
                title=f"🎁 مبروك! صديقك اشترى من {settings.store_name}",
                body=f"تمت إضافة +{float(loyalty_res['referrer_reward_jod']):.2f} {settings.currency_symbol or 'د.أ'} إلى رصيد الكاش باك الخاص بك!",
                url="/?open=orders",
                settings=settings,
            )

    wa_url, wa_msg = build_whatsapp_delivery_url(
        customer_phone=order.customer_phone,
        store_name=settings.store_name,
        public_id=order.public_id,
        product_name=order.product_name_snapshot,
        quantity=qty,
        credentials_text=creds_text,
        warranty_label=warranty_label,
    )
    return {
        "ok": True,
        "already_fulfilled": False,
        "fulfillment_status": final_fstatus,
        "credentials": creds_text,
        "remote_order_id": remote_oid or "",
        "new_supplier_balance": new_sup_balance,
        "delivery_whatsapp_url": wa_url,
        "delivery_message": wa_msg,
    }


async def mark_web_order_invite_delivered(
    session: AsyncSession,
    *,
    order_id: int,
    custom_message: Optional[str] = None,
    immediate_complete: bool = False,
) -> dict[str, Any]:
    """1-click Admin action when manual invite/activation is dispatched -> notifies buyer & starts auto-complete timer!"""
    order = (await session.execute(select(WebOrder).where(WebOrder.id == int(order_id)))).scalar_one_or_none()
    if order is None:
        return {"ok": False, "error": "الطلب غير موجود"}

    settings = await get_or_create_web_settings(session)
    email_str = (getattr(order, "customer_email", None) or "").strip()
    auto_mins = max(10, int(getattr(settings, "invite_auto_complete_minutes", 60) or 60))
    note_msg = (custom_message or "").strip()
    if not note_msg:
        if email_str:
            note_msg = (
                f"📧 تم إرسال الدعوة / التفعيل بنجاح إلى بريدك الإلكتروني:\n{email_str}\n\n"
                f"📬 افتح بريدك (وتفقّد مجلد Spam) واقبل الدعوة، ثم اضغط زر «✅ تم الاستلام والتفعيل» بالأسفل!"
            )
        else:
            note_msg = "✅ تم إرسال الدعوة وتفعيل اشتراكك بنجاح! تفقد بريدك الإلكتروني واضغط «تم الاستلام والتفعيل»."

    now = datetime.now(timezone.utc)
    order.delivered_credentials = note_msg
    order.invite_sent_at = now

    if immediate_complete:
        res = await confirm_web_order_invite_by_customer(session, order=order, settings=settings, notify_push=True)
        return res

    # Stage 2: Mark paid + invite_sent so customer confirms in 1 tap (or auto-completes after 60 mins!)
    order.status = "paid"
    order.fulfillment_status = "invite_sent"
    await session.flush()

    if order.visitor_id:
        vis = await session.get(WebVisitor, int(order.visitor_id))
        if vis is not None:
            from bot.misc.services.avoking_growth import send_visitor_web_push

            await send_visitor_web_push(
                session,
                vis,
                title=f"📧 تم إرسال دعوتك لطلب #{order.public_id}!",
                body=f"تفقد بريدك" + (f" ({email_str})" if email_str else "") + f" واقبل دعوة {order.product_name_snapshot} ثم اضغط تأكيد في «طلباتي»!",
                url="/?open=orders",
                settings=settings,
            )

    return {
        "ok": True,
        "order_id": int(order.id),
        "status": "paid",
        "fulfillment_status": "invite_sent",
        "invite_sent_at": now.isoformat(),
        "auto_complete_minutes": auto_mins,
        "credentials": note_msg,
    }


async def confirm_web_order_invite_by_customer(
    session: AsyncSession,
    *,
    order: WebOrder,
    settings: Optional[WebStoreSettings] = None,
    notify_push: bool = False,
) -> dict[str, Any]:
    """Finalize an `invite_sent` manual activation order (called by customer 1-tap OR 60-min auto-complete worker)."""
    s = settings or await get_or_create_web_settings(session)
    if order.status == "completed" and order.fulfillment_status == "delivered":
        return {"ok": True, "already_completed": True, "status": "completed", "fulfillment_status": "delivered"}

    was_counted = order.status == "completed"
    now = datetime.now(timezone.utc)
    order.status = "completed"
    order.fulfillment_status = "delivered"
    if not order.completed_at:
        order.completed_at = now

    vis_for_push = None
    if order.visitor_id:
        vis_for_push = (await session.execute(select(WebVisitor).where(WebVisitor.id == order.visitor_id))).scalar_one_or_none()
        if vis_for_push and not was_counted:
            # Recalculate cleanly to avoid double counting when order transitioned paid -> completed
            agg = (
                await session.execute(
                    select(func.count(WebOrder.id), func.coalesce(func.sum(WebOrder.total_jod), 0))
                    .where(WebOrder.visitor_id == vis_for_push.id, WebOrder.status.in_(("paid", "completed")))
                )
            ).first()
            if agg:
                vis_for_push.total_orders = int(agg[0] or 0)
                vis_for_push.total_spent_jod = _q2(agg[1] or 0)

    from bot.misc.services.avoking_growth import (
        award_loyalty_and_renewal_on_order_complete,
        send_visitor_web_push,
    )

    loyalty_res = await award_loyalty_and_renewal_on_order_complete(session, order, s)
    await session.flush()

    if notify_push and vis_for_push is not None:
        await send_visitor_web_push(
            session,
            vis_for_push,
            title=f"✅ تم اكتمال طلبك #{order.public_id}!",
            body=f"تم تفعيل {order.product_name_snapshot} بنجاح — استمتع باشتراكك 🥑👑",
            url="/?open=orders",
            settings=s,
        )
    if loyalty_res.get("referrer_visitor_id"):
        ref_vis = await session.get(WebVisitor, int(loyalty_res["referrer_visitor_id"]))
        if ref_vis is not None:
            await send_visitor_web_push(
                session,
                ref_vis,
                title=f"🎁 مبروك! صديقك اشترى من {s.store_name}",
                body=f"تمت إضافة +{float(loyalty_res['referrer_reward_jod']):.2f} {s.currency_symbol or 'د.أ'} إلى رصيد الكاش باك الخاص بك!",
                url="/?open=orders",
                settings=s,
            )

    return {
        "ok": True,
        "order_id": int(order.id),
        "status": "completed",
        "fulfillment_status": "delivered",
        "cashback_earned_jod": float(loyalty_res.get("cashback_earned_jod") or 0),
    }


async def auto_complete_stale_sent_invites(session: AsyncSession) -> int:
    """Auto-complete `invite_sent` manual activation orders after configured minutes (default 60 min) so team never waits!"""
    settings = await get_or_create_web_settings(session)
    mins = max(10, int(getattr(settings, "invite_auto_complete_minutes", 60) or 60))
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=mins)
    rows = (
        await session.execute(
            select(WebOrder)
            .where(
                WebOrder.status == "paid",
                WebOrder.fulfillment_status == "invite_sent",
                WebOrder.invite_sent_at.isnot(None),
                WebOrder.invite_sent_at <= cutoff,
            )
            .limit(40)
        )
    ).scalars().all()
    done = 0
    for o in rows:
        await confirm_web_order_invite_by_customer(session, order=o, settings=settings, notify_push=False)
        done += 1
    return done


async def create_web_order(
    session: AsyncSession,
    *,
    visitor: Optional[WebVisitor],
    goods_id: int,
    quantity: int,
    payment_method: str,
    promo_code_raw: Optional[str] = None,
    recovery_intent_id: Optional[int] = None,
    customer_phone: Optional[str] = None,
    customer_name: Optional[str] = None,
    customer_email: Optional[str] = None,
    customer_note: Optional[str] = None,
    use_cashback: bool = False,
    client_platform: str = "mobile",
) -> dict[str, Any]:
    """Create a durable WebOrder (#AVK-...) with exact server-verified JOD pricing, strict stock cap & optional email intake."""
    settings = await get_or_create_web_settings(session)
    goods = (await session.execute(select(Goods).where(Goods.id == goods_id, Goods.is_enabled.is_(True)))).scalar_one_or_none()
    if goods is None:
        return {"ok": False, "error": "المنتج غير متاح حالياً"}

    qty = max(1, min(50, int(quantity or 1)))
    active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
    local_counts, local_inf, dsp_map = await load_stock_map(session)
    dsp = dsp_map.get(int(goods.id))
    wcfg = (
        await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id == goods.id))
    ).scalar_one_or_none()

    # Strict live stock validation — nobody can order more than actual available stock!
    in_stock, stock_count, stock_source = resolve_stock_info(goods, local_counts, local_inf, dsp, wcfg)
    if not in_stock or stock_count <= 0:
        return {"ok": False, "error": "عذراً، هذا المنتج غير متوفر في المخزون حالياً"}
    if stock_source not in ("infinite", "manual") and qty > stock_count:
        return {"ok": False, "error": f"الكمية المتوفرة حالياً في المخزون هي {stock_count} فقط"}

    # Validate customer email when required (Local Canva invite toggle OR Supplier API slot/upgrade OR ProductCustomerField)
    email_field_gids = await load_active_email_field_gids(session)
    email_req = resolve_product_email_requirement(goods, dsp, wcfg, email_field_gids)
    if email_req["quantity_fixed"] == 1 and qty > 1:
        qty = 1
    clean_email = (customer_email or "").strip()[:200] or None
    if email_req["requires_email"]:
        if email_req["input_mode"] in ("email", "email_password"):
            if not clean_email or not _EMAIL_SIMPLE_RE.match(clean_email.split(",")[0].strip()):
                return {"ok": False, "error": "يرجى إدخال بريد إلكتروني صحيح لإتمام التفعيل"}
            if email_req["input_mode"] == "email_password" and not (customer_note or "").strip():
                return {"ok": False, "error": "يرجى إدخال كلمة المرور المطلوبة لتفعيل الاشتراك على حسابك"}
        elif email_req["input_mode"] == "custom":
            if not clean_email or len(clean_email) < 3:
                return {"ok": False, "error": "يرجى إدخال بيانات الحساب المطلوبة لإتمام التفعيل"}

    pricing = compute_product_jod_pricing(goods, dsp, wcfg, settings, active_sales, cat_parents)
    orig_unit = _q2(pricing["original_jod"])
    unit_after_sale = _q2(pricing["final_jod"])
    subtotal = _q2(unit_after_sale * qty)
    sale_disc = _q2((orig_unit - unit_after_sale) * qty) if orig_unit > unit_after_sale else Decimal("0.00")

    promo_disc = Decimal("0.00")
    applied_promo_code: Optional[str] = None
    recovery_disc = Decimal("0.00")

    # Apply recovery direct price if valid & belongs to this visitor
    now = datetime.now(timezone.utc)
    if recovery_intent_id and visitor is not None:
        rec_intent = (
            await session.execute(
                select(WebAbandonedIntent).where(
                    WebAbandonedIntent.id == int(recovery_intent_id),
                    WebAbandonedIntent.visitor_id == visitor.id,
                    WebAbandonedIntent.goods_id == goods.id,
                    WebAbandonedIntent.status == "offered",
                )
            )
        ).scalar_one_or_none()
        if rec_intent and rec_intent.offer_price_jod and (_utc(rec_intent.offer_expires_at) or now) >= now:
            rec_unit = _q2(rec_intent.offer_price_jod)
            if rec_unit < unit_after_sale:
                recovery_disc = _q2((unit_after_sale - rec_unit) * qty)
                unit_after_sale = rec_unit
                subtotal = _q2(unit_after_sale * qty)
                if rec_intent.offer_promo_code:
                    applied_promo_code = rec_intent.offer_promo_code
            rec_intent.status = "converted"

    # Apply Promo Code if supplied and no recovery direct price already replaced it
    if promo_code_raw and recovery_disc == Decimal("0.00"):
        chk = await validate_web_coupon(
            session,
            code_raw=promo_code_raw,
            goods_id=goods.id,
            quantity=qty,
            unit_price_jod=unit_after_sale,
            has_active_sale=pricing["sale_percent"] > 0,
            allow_promo_stacking=pricing["allow_promo_stacking"],
            settings=settings,
        )
        if chk.get("ok"):
            promo_disc = _q2(chk["discount_jod"])
            applied_promo_code = str(chk["code"])
            # Increment promo usage counter safely
            promo_row = (
                await session.execute(select(PromoCodes).where(PromoCodes.id == chk["promo_id"]))
            ).scalar_one_or_none()
            if promo_row is not None:
                promo_row.current_uses = int(promo_row.current_uses or 0) + 1

    # First-Order Referral Friend Discount (when visiting via friend's ?ref=ID-XXXX link)
    referral_disc = Decimal("0.00")
    if (
        visitor is not None
        and bool(getattr(settings, "referral_enabled", True))
        and visitor.referred_by_visitor_id is not None
        and int(visitor.total_orders or 0) == 0
        and promo_disc == Decimal("0.00")
        and recovery_disc == Decimal("0.00")
    ):
        ref_pct = Decimal(str(getattr(settings, "referral_friend_discount_percent", Decimal("5.00")) or 0))
        if ref_pct > 0:
            referral_disc = _q2(subtotal * ref_pct / Decimal("100"))

    pre_cb_total = _q2(max(Decimal("0.05"), subtotal - promo_disc - referral_disc))

    # Optional Cashback / Refund Wallet Redemption (always spendable whenever visitor has balance > 0!)
    cashback_used = Decimal("0.00")
    if use_cashback and visitor is not None:
        avail_cb = _q2(getattr(visitor, "cashback_balance_jod", 0) or 0)
        max_usable = _q2(max(Decimal("0.00"), pre_cb_total - Decimal("0.05")))
        if avail_cb > Decimal("0.00") and max_usable > Decimal("0.00"):
            cashback_used = min(avail_cb, max_usable)
            visitor.cashback_balance_jod = _q2(max(Decimal("0.00"), avail_cb - cashback_used))

    total_jod = _q2(max(Decimal("0.05"), pre_cb_total - cashback_used))

    # Resolve payment label & alias hint
    methods = settings.payment_methods if isinstance(settings.payment_methods, list) else DEFAULT_PAYMENT_METHODS
    pay_key = (payment_method or "cliq").strip().lower()[:40]
    pay_label = pay_key
    pay_alias_hint = ""
    for m in methods:
        if str(m.get("key", "")).lower() == pay_key or str(m.get("label", "")).lower() == pay_key:
            pay_key = str(m.get("key") or pay_key)
            pay_label = str(m.get("label") or pay_key)
            pay_alias_hint = str(m.get("alias_hint") or "").strip()
            break

    smart_title, smart_sub = smart_split_product_name(goods.name)
    title = (wcfg.custom_title if (wcfg and wcfg.custom_title) else None) or goods.name_ar or smart_title
    subtitle_for_w = (
        wcfg.custom_subtitle
        if (wcfg is not None and wcfg.custom_subtitle is not None)
        else smart_sub
    )
    desc_for_w = strip_html_tags(
        (wcfg.custom_description if (wcfg and wcfg.custom_description) else None)
        or goods.description_ar
        or goods.description_en
        or goods.description
        or ""
    )
    custom_w = (wcfg.custom_warranty or "").strip() if wcfg is not None else ""
    warranty_label = custom_w if custom_w else extract_warranty_label(goods.name, subtitle_for_w, desc_for_w)

    # Automatic Phone-Merge: unify cross-browser/PWA sessions under ONE canonical ID-XXXX profile!
    merged_identity = False
    if visitor is not None:
        await ensure_visitor_member_code(session, visitor)
        if customer_phone and is_valid_jordan_mobile(customer_phone):
            visitor, merged_identity = await link_and_merge_visitor_by_phone(
                session, visitor, customer_phone, customer_name=customer_name
            )

    norm_phone = normalize_jordan_phone(customer_phone) or (visitor.phone if visitor else None) or None
    clean_name = (customer_name or "").strip()[:120] or (visitor.customer_name if visitor else None) or None
    clean_note = (customer_note or "").strip()[:300] or None
    member_code = visitor.member_code if visitor else None

    public_id = f"AVK-{now.strftime('%m%d')}-{secrets.randbelow(9000) + 1000}"
    # Ensure uniqueness
    while (await session.execute(select(WebOrder.id).where(WebOrder.public_id == public_id))).scalar_one_or_none():
        public_id = f"AVK-{now.strftime('%m%d')}-{secrets.randbelow(9000) + 1000}"

    # Allocate unique CliQ Instant expected amount (exact price unless another buyer collides simultaneously!)
    cliq_instant_on = bool(getattr(settings, "cliq_instant_enabled", False))
    expected_pay_jod = total_jod
    if cliq_instant_on:
        from bot.misc.services.avoking_cliq import allocate_unique_expected_pay_jod

        # If this SAME visitor already had an older unpaid pending order for the exact same item, supersede it cleanly
        if visitor is not None:
            old_same = (
                await session.execute(
                    select(WebOrder).where(
                        WebOrder.visitor_id == visitor.id,
                        WebOrder.goods_id == goods.id,
                        WebOrder.status == "pending_whatsapp",
                    )
                )
            ).scalars().all()
            for old_o in old_same:
                if _q2(getattr(old_o, "cashback_used_jod", 0) or 0) > Decimal("0.00"):
                    from bot.misc.services.avoking_growth import refund_order_cashback_on_cancel

                    await refund_order_cashback_on_cancel(session, old_o)
                old_o.status = "cancelled"
                old_o.admin_notes = "Replaced by newer order from same customer"

        expected_pay_jod = await allocate_unique_expected_pay_jod(
            session,
            total_jod,
            use_unique_fils=bool(getattr(settings, "cliq_unique_fils_enabled", True)),
            exclude_visitor_id=visitor.id if visitor else None,
        )

    order = WebOrder(
        public_id=public_id,
        visitor_id=visitor.id if visitor else None,
        goods_id=goods.id,
        product_name_snapshot=title[:160],
        quantity=qty,
        original_unit_price_jod=orig_unit,
        unit_price_jod=unit_after_sale,
        subtotal_jod=subtotal,
        sale_campaign_id=pricing["sale_campaign_id"],
        sale_discount_jod=sale_disc,
        promo_code=applied_promo_code,
        promo_discount_jod=promo_disc,
        recovery_discount_jod=recovery_disc,
        cashback_used_jod=cashback_used,
        referral_discount_jod=referral_disc,
        total_jod=total_jod,
        expected_pay_jod=expected_pay_jod if cliq_instant_on else None,
        cost_usd_snapshot=Decimal(str(pricing["cost_usd"])) if pricing["cost_usd"] is not None else Decimal(str(pricing["telegram_usd"])),
        payment_method=pay_key,
        customer_phone=norm_phone,
        customer_name=clean_name,
        customer_email=clean_email,
        customer_note=clean_note,
        acquisition_source=(visitor.acquisition_source if visitor else "organic"),
        status="pending_whatsapp",
    )
    session.add(order)
    await session.flush()

    # Mark open abandoned intents for this visitor/product as converted
    if visitor is not None:
        if norm_phone:
            visitor.phone = norm_phone
        if clean_name:
            visitor.customer_name = clean_name
        open_intents = (
            await session.execute(
                select(WebAbandonedIntent).where(
                    WebAbandonedIntent.visitor_id == visitor.id,
                    WebAbandonedIntent.goods_id == goods.id,
                    WebAbandonedIntent.status.in_(("open", "offered")),
                )
            )
        ).scalars().all()
        for it in open_intents:
            it.status = "converted"

    wa_url, wa_msg = build_whatsapp_order_url(
        whatsapp_number=settings.whatsapp_number,
        store_name=settings.store_name,
        public_id=public_id,
        product_name=title,
        quantity=qty,
        total_jod=total_jod,
        currency_symbol=settings.currency_symbol or "د.أ",
        payment_label=pay_label,
        warranty_label=warranty_label,
        promo_code=applied_promo_code,
        cashback_used_jod=cashback_used,
        referral_discount_jod=referral_disc,
        customer_email=clean_email,
        customer_note=clean_note,
        member_code=member_code,
        rich_emoji=(str(client_platform or "mobile").lower() != "desktop"),
    )

    exp_mins = int(getattr(settings, "pending_order_expire_minutes", 60) if getattr(settings, "pending_order_expire_minutes", None) is not None else 60)
    expires_at_iso = (now + timedelta(minutes=exp_mins)).isoformat() if exp_mins > 0 else None

    return {
        "ok": True,
        "visitor_uid": visitor.visitor_uid if visitor else None,
        "member_code": member_code or "",
        "merged_identity": merged_identity,
        "order": {
            "id": int(order.id),
            "goods_id": int(order.goods_id) if order.goods_id is not None else None,
            "public_id": public_id,
            "member_code": member_code or "",
            "product_name": title,
            "product_description": desc_for_w,
            "warranty_label": warranty_label,
            "customer_email": clean_email or "",
            "quantity": qty,
            "total_jod": float(total_jod),
            "expected_pay_jod": float(expected_pay_jod),
            "pay_alias_hint": pay_alias_hint,
            "cliq_instant_enabled": cliq_instant_on,
            "currency_symbol": settings.currency_symbol or "د.أ",
            "payment_method": pay_key,
            "payment_label": pay_label,
            "promo_code": applied_promo_code,
            "status": order.status,
            "fulfillment_status": "unfulfilled",
            "delivered_credentials": "",
            "created_at": now.isoformat(),
            "expires_at": expires_at_iso,
        },
        "whatsapp_url": wa_url,
        "whatsapp_message": wa_msg,
    }


async def expire_stale_pending_web_orders(
    session: AsyncSession,
    settings: Optional[WebStoreSettings] = None,
) -> int:
    """Auto-cancel pending_whatsapp orders older than configured pending_order_expire_minutes (0 = disabled)."""
    s = settings or await get_or_create_web_settings(session)
    raw_mins = getattr(s, "pending_order_expire_minutes", 60)
    mins = int(raw_mins) if raw_mins is not None else 60
    if mins <= 0:
        return 0
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=mins)
    # Refund any reserved Cashback wallet balance on orders about to auto-expire
    stale_with_cb = (
        await session.execute(
            select(WebOrder).where(
                WebOrder.status == "pending_whatsapp",
                WebOrder.created_at < cutoff,
                WebOrder.cashback_used_jod > 0,
            )
        )
    ).scalars().all()
    if stale_with_cb:
        from bot.misc.services.avoking_growth import refund_order_cashback_on_cancel

        for st_ord in stale_with_cb:
            await refund_order_cashback_on_cancel(session, st_ord)

    res = await session.execute(
        update(WebOrder)
        .where(
            WebOrder.status == "pending_whatsapp",
            WebOrder.created_at < cutoff,
        )
        .values(
            status="cancelled",
            admin_notes=func.coalesce(func.nullif(WebOrder.admin_notes, ""), "Auto-cancelled (unconfirmed timeout)"),
            updated_at=now,
        )
    )
    cnt = int(res.rowcount or 0)
    if cnt > 0:
        await session.flush()
    return cnt


async def load_visitor_visible_orders(
    session: AsyncSession,
    visitor: WebVisitor,
    settings: Optional[WebStoreSettings] = None,
) -> list[dict[str, Any]]:
    """Return customer-visible orders (auto-expiring stale pending orders & hiding cancelled ones)."""
    from sqlalchemy import or_

    s = settings or await get_or_create_web_settings(session)
    await expire_stale_pending_web_orders(session, s)

    raw_mins = getattr(s, "pending_order_expire_minutes", 60)
    exp_mins = int(raw_mins) if raw_mins is not None else 60
    methods = s.payment_methods if isinstance(s.payment_methods, list) and s.payment_methods else DEFAULT_PAYMENT_METHODS
    pay_lbl_map = {str(m.get("key") or "").lower(): str(m.get("label") or m.get("key") or "") for m in methods if isinstance(m, dict)}

    conds = [WebOrder.visitor_id == visitor.id]
    if visitor.phone:
        conds.append(WebOrder.customer_phone == visitor.phone)

    rows = (
        await session.execute(
            select(WebOrder)
            .where(or_(*conds), WebOrder.status != "cancelled")
            .order_by(WebOrder.created_at.desc())
            .limit(25)
        )
    ).scalars().all()

    order_ids = [int(o.id) for o in rows]
    reviewed_oids: set[int] = set()
    if order_ids:
        reviewed_oids = {
            int(rid)
            for rid in (
                await session.execute(select(WebReview.order_id).where(WebReview.order_id.in_(order_ids)))
            ).scalars().all()
            if rid is not None
        }

    # Batch-load exact product descriptions & warranties so buyers can ALWAYS inspect activation steps after purchase!
    gids = sorted({int(o.goods_id) for o in rows if o.goods_id is not None})
    goods_map: dict[int, Goods] = {}
    ov_map: dict[int, WebProductConfig] = {}
    if gids:
        for g_row in (await session.execute(select(Goods).where(Goods.id.in_(gids)))).scalars().all():
            goods_map[int(g_row.id)] = g_row
        for ov_row in (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id.in_(gids)))).scalars().all():
            ov_map[int(ov_row.goods_id)] = ov_row

    out: list[dict[str, Any]] = []
    for o in rows:
        created_utc = _utc(o.created_at)
        expires_at = (
            (created_utc + timedelta(minutes=exp_mins)).isoformat()
            if (o.status == "pending_whatsapp" and exp_mins > 0 and created_utc is not None)
            else None
        )
        is_confirmed = o.status in ("paid", "completed")
        f_stat = getattr(o, "fulfillment_status", None) or "unfulfilled"
        creds = (
            (o.delivered_credentials or "").strip()
            if (is_confirmed and f_stat in ("delivered", "invite_sent") and o.delivered_credentials)
            else ""
        )
        inv_sent = _utc(getattr(o, "invite_sent_at", None))
        inv_auto_mins = max(10, int(getattr(s, "invite_auto_complete_minutes", 60) or 60))
        inv_auto_at = (inv_sent + timedelta(minutes=inv_auto_mins)).isoformat() if (inv_sent and f_stat == "invite_sent") else ""
        pkey = str(o.payment_method or "cliq").lower()
        sub_exp = _utc(getattr(o, "expires_at", None))
        g_obj = goods_map.get(int(o.goods_id)) if o.goods_id is not None else None
        wcfg = ov_map.get(int(o.goods_id)) if o.goods_id is not None else None
        prod_desc = ""
        w_label = ""
        if g_obj is not None or wcfg is not None:
            raw_d = (
                (wcfg.custom_description if (wcfg and wcfg.custom_description) else None)
                or (g_obj.description_ar if g_obj else None)
                or (g_obj.description_en if g_obj else None)
                or (g_obj.description if g_obj else None)
                or ""
            )
            prod_desc = strip_html_tags(raw_d)
            custom_w = (wcfg.custom_warranty or "").strip() if wcfg is not None else ""
            _, smart_sub = smart_split_product_name(g_obj.name if g_obj else (o.product_name_snapshot or ""))
            sub_for_w = wcfg.custom_subtitle if (wcfg is not None and wcfg.custom_subtitle is not None) else smart_sub
            w_label = custom_w if custom_w else extract_warranty_label(
                g_obj.name if g_obj else (o.product_name_snapshot or ""), sub_for_w, prod_desc
            )
        out.append({
            "id": int(o.id),
            "goods_id": int(o.goods_id) if o.goods_id is not None else None,
            "public_id": o.public_id,
            "product_name": o.product_name_snapshot,
            "product_description": prod_desc,
            "warranty_label": w_label,
            "customer_email": getattr(o, "customer_email", None) or "",
            "quantity": int(o.quantity or 1),
            "total_jod": float(o.total_jod),
            "expected_pay_jod": float(o.expected_pay_jod) if getattr(o, "expected_pay_jod", None) is not None else float(o.total_jod),
            "payment_method": o.payment_method,
            "payment_label": pay_lbl_map.get(pkey, o.payment_method),
            "promo_code": o.promo_code,
            "cashback_used_jod": float(_q2(getattr(o, "cashback_used_jod", 0) or 0)),
            "cashback_earned_jod": float(_q2(getattr(o, "cashback_earned_jod", 0) or 0)),
            "referral_discount_jod": float(_q2(getattr(o, "referral_discount_jod", 0) or 0)),
            "status": o.status,
            "fulfillment_status": f_stat,
            "delivered_credentials": creds,
            "invite_sent_at": inv_sent.isoformat() if inv_sent else "",
            "invite_auto_complete_at": inv_auto_at,
            "subscription_days": getattr(o, "subscription_days", None),
            "subscription_expires_at": sub_exp.isoformat() if sub_exp else "",
            "has_review": int(o.id) in reviewed_oids,
            "created_at": o.created_at.isoformat() if o.created_at else "",
            "completed_at": o.completed_at.isoformat() if o.completed_at else "",
            "expires_at": expires_at,
        })
    return out


async def compute_web_intelligence(
    session: AsyncSession,
    *,
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
    segment: str = "all_buyers",
) -> dict[str, Any]:
    """Compute full Store Intelligence analytics, campaign attribution & customer segments for AvoKing."""
    settings = await get_or_create_web_settings(session)
    await expire_stale_pending_web_orders(session, settings)
    fx = Decimal(str(settings.exchange_rate or Decimal("0.7200")))

    def _in_win(col):
        conds = []
        if start_dt is not None:
            conds.append(col >= start_dt)
        if end_dt is not None:
            conds.append(col < end_dt)
        return conds

    visitors = (await session.execute(select(WebVisitor))).scalars().all()
    orders = (await session.execute(select(WebOrder).order_by(WebOrder.created_at.desc()))).scalars().all()
    intents = (await session.execute(select(WebAbandonedIntent).order_by(WebAbandonedIntent.created_at.desc()))).scalars().all()
    campaigns = (await session.execute(select(WebTrafficCampaign).order_by(WebTrafficCampaign.created_at.desc()))).scalars().all()
    restocks = (await session.execute(select(WebRestockAlert).order_by(WebRestockAlert.created_at.desc()))).scalars().all()

    goods_names = {
        int(gid): (nar or n)
        for gid, n, nar in (await session.execute(select(Goods.id, Goods.name, Goods.name_ar))).all()
    }

    def _dt_ok(dt: Optional[datetime], s: Optional[datetime] = start_dt, e: Optional[datetime] = end_dt) -> bool:
        u = _utc(dt)
        if u is None:
            return False
        if s and u < s:
            return False
        if e and u >= e:
            return False
        return True

    win_visitors = [v for v in visitors if _dt_ok(v.first_seen_at)]
    active_visitors = [v for v in visitors if _dt_ok(v.last_seen_at)]
    win_orders = [o for o in orders if _dt_ok(o.created_at)]
    win_intents = [i for i in intents if _dt_ok(i.created_at)]

    completed_orders = [o for o in win_orders if o.status in ("paid", "completed")]
    pending_orders = [o for o in win_orders if o.status == "pending_whatsapp"]

    revenue_jod = sum((Decimal(str(o.total_jod or 0)) for o in completed_orders), Decimal("0.00"))
    pending_jod = sum((Decimal(str(o.total_jod or 0)) for o in pending_orders), Decimal("0.00"))
    avg_order_jod = _q2(revenue_jod / Decimal(len(completed_orders))) if completed_orders else Decimal("0.00")
    est_profit_jod = Decimal("0.00")
    for o in completed_orders:
        cost_usd = Decimal(str(o.cost_usd_snapshot or 0)) * Decimal(o.quantity or 1)
        est_profit_jod += Decimal(str(o.total_jod or 0)) - (cost_usd * fx)

    # Previous-period comparison deltas (for Apple-style ▲ +18% / ▼ -5% trend chips!)
    deltas: dict[str, Optional[float]] = {"revenue_pct": None, "orders_pct": None, "visitors_pct": None}
    if start_dt is not None:
        eff_end = end_dt or datetime.now(timezone.utc)
        span = eff_end - start_dt
        if span.total_seconds() >= 3600:
            prev_end = start_dt
            prev_start = start_dt - span
            prev_completed = [o for o in orders if o.status in ("paid", "completed") and _dt_ok(o.created_at, prev_start, prev_end)]
            prev_rev = sum((Decimal(str(o.total_jod or 0)) for o in prev_completed), Decimal("0.00"))
            prev_vis_cnt = sum(1 for v in visitors if _dt_ok(v.last_seen_at, prev_start, prev_end))

            def _pct_delta(cur_v: float, prev_v: float) -> Optional[float]:
                if prev_v <= 0:
                    return 100.0 if cur_v > 0 else 0.0
                return round(((cur_v - prev_v) / prev_v) * 100.0, 1)

            deltas["revenue_pct"] = _pct_delta(float(revenue_jod), float(prev_rev))
            deltas["orders_pct"] = _pct_delta(float(len(completed_orders)), float(len(prev_completed)))
            deltas["visitors_pct"] = _pct_delta(float(len(active_visitors)), float(prev_vis_cnt))

    sale_orders = [o for o in completed_orders if o.sale_campaign_id is not None or Decimal(str(o.sale_discount_jod or 0)) > 0]
    sale_pending = [o for o in pending_orders if o.sale_campaign_id is not None or Decimal(str(o.sale_discount_jod or 0)) > 0]
    coupon_orders = [o for o in completed_orders if o.promo_code]
    coupon_pending = [o for o in pending_orders if o.promo_code]
    recovery_orders = [o for o in completed_orders if Decimal(str(o.recovery_discount_jod or 0)) > 0]
    recovery_pending = [o for o in pending_orders if Decimal(str(o.recovery_discount_jod or 0)) > 0]

    sale_rev_jod = sum((Decimal(str(o.total_jod or 0)) for o in sale_orders), Decimal("0.00"))
    sale_disc_jod = sum((Decimal(str(o.sale_discount_jod or 0)) for o in sale_orders), Decimal("0.00"))
    coupon_rev_jod = sum((Decimal(str(o.total_jod or 0)) for o in coupon_orders), Decimal("0.00"))
    coupon_disc_jod = sum((Decimal(str(o.promo_discount_jod or 0)) for o in coupon_orders), Decimal("0.00"))
    recovery_rev_jod = sum((Decimal(str(o.total_jod or 0)) for o in recovery_orders), Decimal("0.00"))
    recovery_disc_jod = sum((Decimal(str(o.recovery_discount_jod or 0)) for o in recovery_orders), Decimal("0.00"))

    # Top coupon codes breakdown (completed + pending uses so owner sees live traction!)
    code_tally: dict[str, dict[str, Any]] = {}
    for o in (coupon_orders + coupon_pending):
        c_key = str(o.promo_code or "").upper()
        if not c_key:
            continue
        slot = code_tally.setdefault(c_key, {"code": c_key, "completed": 0, "pending": 0, "revenue_jod": Decimal("0.00"), "discount_jod": Decimal("0.00")})
        if o.status in ("paid", "completed"):
            slot["completed"] += 1
            slot["revenue_jod"] += Decimal(str(o.total_jod or 0))
            slot["discount_jod"] += Decimal(str(o.promo_discount_jod or 0))
        else:
            slot["pending"] += 1
    top_coupon_codes = sorted(
        [
            {
                "code": v["code"],
                "completed": v["completed"],
                "pending": v["pending"],
                "revenue_jod": float(_q2(v["revenue_jod"])),
                "discount_jod": float(_q2(v["discount_jod"])),
            }
            for v in code_tally.values()
        ],
        key=lambda x: (x["revenue_jod"], x["completed"], x["pending"]),
        reverse=True,
    )[:6]

    # Lifetime buyer order counts (by phone or visitor_id) + Period-accurate buyer & conversion metrics!
    buyer_order_counts: dict[str, int] = {}
    buyer_spent: dict[str, Decimal] = {}
    lifetime_buyer_vids: set[int] = set()
    for o in orders:
        if o.status not in ("paid", "completed"):
            continue
        if o.visitor_id is not None:
            lifetime_buyer_vids.add(int(o.visitor_id))
        key = o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")
        buyer_order_counts[key] = buyer_order_counts.get(key, 0) + 1
        buyer_spent[key] = buyer_spent.get(key, Decimal("0.00")) + Decimal(str(o.total_jod or 0))

    period_buyer_keys: set[str] = set()
    period_buyer_vids: set[int] = set()
    for o in completed_orders:
        if o.visitor_id is not None:
            period_buyer_vids.add(int(o.visitor_id))
        pkey = o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")
        period_buyer_keys.add(pkey)

    # Visitors active in this period who have NEVER completed a purchase (high-intent non-buyers!)
    non_buyer_visitors = [
        v for v in active_visitors
        if int(v.id) not in lifetime_buyer_vids and int(v.total_orders or 0) == 0
    ]
    non_buyer_visitors.sort(
        key=lambda v: (int(v.checkout_opens or 0), int(v.page_views or 0), _utc(v.last_seen_at) or datetime.min.replace(tzinfo=timezone.utc)),
        reverse=True,
    )

    real_buyers_count = len(buyer_order_counts)
    period_buyers_count = len(period_buyer_keys)
    repeat_buyers_count = sum(1 for c in buyer_order_counts.values() if c >= 2)
    total_wallet_jod = sum((Decimal(str(getattr(v, "cashback_balance_jod", 0) or 0)) for v in visitors), Decimal("0.00"))

    abandoned_open = [i for i in win_intents if i.status in ("open", "offered")]
    # Count ONLY intents where the on-site Follow-Up / Recovery Banner was actually displayed to the visitor
    abandoned_offered = [
        i for i in win_intents
        if i.status == "offered" or i.offer_expires_at is not None or i.offer_price_jod is not None
    ]
    # True Follow-Up Wins = Paid/Completed orders actually purchased via the Follow-Up / Recovery Banner!
    follow_up_wins_count = len(recovery_orders)
    abandoned_converted = [
        i for i in win_intents
        if i.status == "converted" and (i.offer_expires_at is not None or i.offer_price_jod is not None)
    ]
    recovery_denom = max(len(abandoned_offered), follow_up_wins_count)
    recovery_rate_pct = round(min(100.0, (follow_up_wins_count / recovery_denom) * 100.0), 1) if recovery_denom else 0.0

    # True Unique-Buyer Conversion Rate (0%–100% — never exceeds 100% when 1 buyer places multiple orders!)
    conv_denom = max(len(active_visitors), period_buyers_count)
    conv_rate = round(min(100.0, (period_buyers_count / conv_denom) * 100.0), 1) if conv_denom else 0.0
    win_order_vis_keys = {
        (o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}"))
        for o in win_orders
    }
    intent_conv_rate = round(min(100.0, (len(win_order_vis_keys) / max(1, max(len(active_visitors), len(win_order_vis_keys)))) * 100.0), 1) if active_visitors else 0.0

    # 4-Step Live Conversion Funnel (Visited -> Opened Checkout -> Created Order -> Paid & Completed)
    win_intent_vids = {int(i.visitor_id) for i in win_intents if i.visitor_id is not None}
    win_order_vids = {int(o.visitor_id) for o in win_orders if o.visitor_id is not None}
    f_visited = max(len(active_visitors), len(win_order_vis_keys), period_buyers_count)
    f_checkout_vids = {
        int(v.id) for v in active_visitors if int(v.checkout_opens or 0) > 0
    } | win_intent_vids | win_order_vids | period_buyer_vids
    f_checkout = min(f_visited, max(len(f_checkout_vids), len(win_order_vis_keys), period_buyers_count))
    f_ordered = min(f_checkout, max(len(win_order_vis_keys), period_buyers_count))
    f_paid = min(f_ordered, period_buyers_count)

    funnel = {
        "visited": f_visited,
        "opened_checkout": f_checkout,
        "created_order": f_ordered,
        "paid_completed": f_paid,
        "checkout_pct": round((f_checkout / f_visited) * 100.0, 1) if f_visited else 0.0,
        "order_pct": round((f_ordered / f_visited) * 100.0, 1) if f_visited else 0.0,
        "paid_pct": round((f_paid / f_visited) * 100.0, 1) if f_visited else 0.0,
        "checkout_to_order_pct": round((f_ordered / f_checkout) * 100.0, 1) if f_checkout else 0.0,
        "order_to_paid_pct": round((f_paid / f_ordered) * 100.0, 1) if f_ordered else 0.0,
    }

    # Payment Method & Device Mix Breakdowns
    pay_counts: dict[str, dict[str, Any]] = {}
    for o in completed_orders:
        pm = (o.payment_method or "other").strip().lower()
        slot = pay_counts.setdefault(pm, {"key": pm, "orders": 0, "revenue_jod": Decimal("0.00")})
        slot["orders"] += 1
        slot["revenue_jod"] += Decimal(str(o.total_jod or 0))
    payment_mix = sorted(
        [{"key": v["key"], "orders": v["orders"], "revenue_jod": float(_q2(v["revenue_jod"]))} for v in pay_counts.values()],
        key=lambda x: (x["revenue_jod"], x["orders"]),
        reverse=True,
    )
    dev_mobile = sum(1 for v in active_visitors if (v.device_type or "mobile").lower() != "desktop")
    dev_desktop = max(0, len(active_visitors) - dev_mobile)
    device_mix = {
        "mobile": dev_mobile,
        "desktop": dev_desktop,
        "mobile_pct": round((dev_mobile / len(active_visitors)) * 100.0, 1) if active_visitors else 0.0,
        "desktop_pct": round((dev_desktop / len(active_visitors)) * 100.0, 1) if active_visitors else 0.0,
    }

    # Campaign Attribution Table (True period-accurate conversion!)
    camp_rows: list[dict[str, Any]] = []
    camp_codes = {c.code: c for c in campaigns}
    all_sources = list(camp_codes.keys()) + ["organic"]
    for src in all_sources:
        cobj = camp_codes.get(src)
        src_new = sum(1 for v in win_visitors if (v.acquisition_source or "organic") == src)
        src_active = sum(1 for v in active_visitors if (v.acquisition_source or "organic") == src)
        src_total = sum(1 for v in visitors if (v.acquisition_source or "organic") == src)
        src_orders = [o for o in win_orders if (o.acquisition_source or "organic") == src]
        src_paid = [o for o in src_orders if o.status in ("paid", "completed")]
        src_paid_buyers = len({(o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")) for o in src_paid})
        src_rev = sum((Decimal(str(o.total_jod or 0)) for o in src_paid), Decimal("0.00"))
        clicks = int(cobj.total_clicks) if cobj else src_total
        denom_vis = max(src_active, src_new, src_paid_buyers)
        camp_rows.append({
            "id": int(cobj.id) if cobj else None,
            "code": src,
            "name": cobj.name if cobj else "Direct / Organic",
            "channel": cobj.channel if cobj else "organic",
            "url": f"https://{settings.domain}/?ref={src}" if cobj else f"https://{settings.domain}/",
            "clicks": clicks,
            "new_visitors": src_new,
            "active_visitors": src_active,
            "total_visitors": src_total,
            "orders_total": len(src_orders),
            "orders_completed": len(src_paid),
            "revenue_jod": float(_q2(src_rev)),
            "conv_pct": round(min(100.0, (src_paid_buyers / denom_vis) * 100.0), 1) if denom_vis else 0.0,
        })

    # Top Selling Web Products
    prod_tally: dict[str, dict[str, Any]] = {}
    for o in completed_orders:
        nm = o.product_name_snapshot
        slot = prod_tally.setdefault(nm, {"name": nm, "qty": 0, "orders": 0, "revenue_jod": Decimal("0.00")})
        slot["qty"] += int(o.quantity or 1)
        slot["orders"] += 1
        slot["revenue_jod"] += Decimal(str(o.total_jod or 0))
    top_products = sorted(
        [{"name": v["name"], "qty": v["qty"], "orders": v["orders"], "revenue_jod": float(_q2(v["revenue_jod"]))} for v in prod_tally.values()],
        key=lambda x: x["revenue_jod"],
        reverse=True,
    )[:8]

    # Actionable Segments (with 1-click WhatsApp outreach & unified ID-XXXX!)
    vis_by_id = {int(v.id): v for v in visitors}
    def _seg_lbl(v_obj: Optional[WebVisitor], name_hint: Optional[str], phone_hint: str, fallback: str) -> str:
        nm = (name_hint or (v_obj.customer_name if v_obj else "") or "").strip()
        mc = (v_obj.member_code if v_obj and v_obj.member_code else "").strip()
        if nm and not _is_generic_visitor_name(nm):
            return f"{nm} ({mc})" if mc else nm
        if mc:
            return f"{mc} · {phone_hint}" if phone_hint else mc
        return phone_hint or fallback

    def _has_push(v_obj: Optional[WebVisitor]) -> bool:
        return bool(v_obj and isinstance(v_obj.push_subscription, dict) and v_obj.push_subscription.get("endpoint"))

    segment_counts = {
        "non_buyers": len(non_buyer_visitors),
        "all_buyers": period_buyers_count,
        "pending_orders": len(pending_orders),
        "abandoned": len(abandoned_open),
        "recovery_wins": follow_up_wins_count,
        "repeat_vip": repeat_buyers_count,
        "flash_sale_buyers": len({(o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")) for o in sale_orders}),
        "coupon_users": len({(o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")) for o in coupon_orders}),
        "restock": len(restocks),
    }

    seg_rows: list[dict[str, Any]] = []
    if segment == "non_buyers":
        for v in non_buyer_visitors[:50]:
            phone = v.phone or ""
            dev = "💻 Desktop" if (v.device_type or "").lower() == "desktop" else "📱 Mobile"
            seg_rows.append({
                "visitor_id": int(v.id),
                "has_push": _has_push(v),
                "label": _seg_lbl(v, v.customer_name, phone, f"ID-{v.id}"),
                "phone": phone,
                "detail": f"{dev} · 👁️ {int(v.page_views or 0)} زيارات · 🛒 {int(v.checkout_opens or 0)} فتح شراء",
                "metric": "لم يشترِ بعد",
                "source": v.acquisition_source or "organic",
                "when": _utc(v.last_seen_at).strftime("%Y-%m-%d %H:%M") if v.last_seen_at else "",
                "wa_prefill": f"مرحباً بك في *AvoKing* ✨! لاحظنا زيارتك للمتجر — إذا عندك أي استفسار أو حاب مساعدة باختيار أفضل اشتراك، نحن جاهزين نخدمك فوراً 🚀",
            })
    elif segment == "pending_orders":
        for o in pending_orders[:50]:
            v = vis_by_id.get(int(o.visitor_id)) if o.visitor_id is not None else None
            phone = o.customer_phone or (v.phone if v else "")
            seg_rows.append({
                "visitor_id": int(v.id) if v else None,
                "order_id": int(o.id),
                "order_public_id": o.public_id,
                "product_name": o.product_name_snapshot,
                "has_push": _has_push(v),
                "label": _seg_lbl(v, o.customer_name, phone or "", f"#{o.public_id}"),
                "phone": phone or "",
                "detail": f"#{o.public_id} · {o.product_name_snapshot} × {o.quantity}",
                "metric": f"{float(_q2(o.total_jod)):.2f} د.أ",
                "source": o.acquisition_source or "organic",
                "when": _utc(o.created_at).strftime("%Y-%m-%d %H:%M") if o.created_at else "",
                "wa_prefill": f"مرحباً، بخصوص طلبك رقم #{o.public_id} من *AvoKing* ({o.product_name_snapshot} - {float(_q2(o.total_jod)):.2f} د.أ)، جاهزين للتفعيل الفوري ✨",
            })
    elif segment == "recovery_wins":
        for o in recovery_orders[:50]:
            v = vis_by_id.get(int(o.visitor_id)) if o.visitor_id is not None else None
            phone = o.customer_phone or (v.phone if v else "")
            seg_rows.append({
                "visitor_id": int(v.id) if v else None,
                "order_id": int(o.id),
                "order_public_id": o.public_id,
                "product_name": o.product_name_snapshot,
                "has_push": _has_push(v),
                "label": _seg_lbl(v, o.customer_name, phone or "", f"#{o.public_id}"),
                "phone": phone or "",
                "detail": f"🎁 اشترى عبر بنر المتابعة · {o.product_name_snapshot} × {o.quantity}",
                "metric": f"{float(_q2(o.total_jod)):.2f} د.أ (خصم -{float(_q2(o.recovery_discount_jod or 0)):.2f})",
                "source": o.acquisition_source or "organic",
                "when": _utc(o.created_at).strftime("%Y-%m-%d %H:%M") if o.created_at else "",
                "wa_prefill": f"أهلاً بك من *AvoKing* ✨! سعيدين إنك استفدت من عرض المتابعة الخاص في طلبك #{o.public_id} — نحن دائماً بخدمتك!",
            })
    elif segment == "abandoned":
        for it in abandoned_open[:50]:
            v = vis_by_id.get(int(it.visitor_id))
            phone = v.phone if v else ""
            pname = goods_names.get(int(it.goods_id), f"Product #{it.goods_id}")
            seg_rows.append({
                "visitor_id": int(v.id) if v else None,
                "has_push": _has_push(v),
                "label": _seg_lbl(v, None, phone or "", f"ID-{it.visitor_id}"),
                "phone": phone or "",
                "detail": f"ترك شاشة الشراء: {pname} × {it.quantity}",
                "metric": f"{float(_q2(it.unit_price_jod)):.2f} د.أ ({it.status})",
                "source": (v.acquisition_source if v else "organic") or "organic",
                "when": _utc(it.updated_at).strftime("%Y-%m-%d %H:%M") if it.updated_at else "",
                "wa_prefill": f"مرحباً من *AvoKing* ✨! شفنا إنك كنت مهتم بـ {pname}، وفرنالك عرض خاص وتفعيل فوري — حاب نكمل الطلب؟",
            })
    elif segment == "flash_sale_buyers":
        seen_fs: set[str] = set()
        for o in sale_orders:
            key = o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")
            if key in seen_fs:
                continue
            seen_fs.add(key)
            v = vis_by_id.get(int(o.visitor_id)) if o.visitor_id is not None else None
            phone = o.customer_phone or (v.phone if v else "")
            seg_rows.append({
                "visitor_id": int(v.id) if v else None,
                "has_push": _has_push(v),
                "label": _seg_lbl(v, o.customer_name, phone or "", f"#{o.public_id}"),
                "phone": phone or "",
                "detail": f"🔥 {o.product_name_snapshot} × {o.quantity}",
                "metric": f"{float(_q2(o.total_jod)):.2f} د.أ (خصم -{float(_q2(o.sale_discount_jod or 0)):.2f})",
                "source": o.acquisition_source or "organic",
                "when": _utc(o.created_at).strftime("%Y-%m-%d %H:%M") if o.created_at else "",
                "wa_prefill": f"أهلاً بك من *AvoKing* 🔥! شكراً لشرائك من عروض الفلاش سيل — جهزنالك عروض جديدة اليوم على https://{settings.domain}",
            })
            if len(seg_rows) >= 50:
                break
    elif segment == "coupon_users":
        seen_cp: set[str] = set()
        for o in coupon_orders:
            key = o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")
            if key in seen_cp:
                continue
            seen_cp.add(key)
            v = vis_by_id.get(int(o.visitor_id)) if o.visitor_id is not None else None
            phone = o.customer_phone or (v.phone if v else "")
            seg_rows.append({
                "visitor_id": int(v.id) if v else None,
                "has_push": _has_push(v),
                "label": _seg_lbl(v, o.customer_name, phone or "", f"#{o.public_id}"),
                "phone": phone or "",
                "detail": f"🎟️ كود {o.promo_code} · {o.product_name_snapshot}",
                "metric": f"{float(_q2(o.total_jod)):.2f} د.أ (خصم -{float(_q2(o.promo_discount_jod or 0)):.2f})",
                "source": o.acquisition_source or "organic",
                "when": _utc(o.created_at).strftime("%Y-%m-%d %H:%M") if o.created_at else "",
                "wa_prefill": f"أهلاً بك من *AvoKing* 🎟️! عندنا أكواد خصم جديدة وحصرية لعملائنا اليوم على https://{settings.domain}",
            })
            if len(seg_rows) >= 50:
                break
    elif segment == "restock":
        for r in restocks[:50]:
            v = vis_by_id.get(int(r.visitor_id)) if r.visitor_id else None
            phone = r.phone or (v.phone if v else "")
            pname = goods_names.get(int(r.goods_id), f"Product #{r.goods_id}")
            seg_rows.append({
                "visitor_id": int(v.id) if v else None,
                "has_push": _has_push(v),
                "label": _seg_lbl(v, None, phone or "", f"طلب توفر #{r.id}"),
                "phone": phone or "",
                "detail": f"ينتظر توفر: {pname}",
                "metric": "تم التبليغ" if r.notified else "بانتظار التوفر",
                "source": (v.acquisition_source if v else "organic") or "organic",
                "when": _utc(r.created_at).strftime("%Y-%m-%d %H:%M") if r.created_at else "",
                "wa_prefill": f"أهلاً بك من *AvoKing* ✨! أبشرك منتج {pname} توفر الآن بالمخزون — تقدر تطلبه فوراً من https://{settings.domain}",
            })
    elif segment == "repeat_vip":
        for key, cnt in sorted(buyer_order_counts.items(), key=lambda kv: buyer_spent.get(kv[0], 0), reverse=True):
            if cnt < 2:
                continue
            phone = key if not key.startswith(("v:", "o:")) else ""
            v_match = vis_by_id.get(int(key[2:])) if key.startswith("v:") and key[2:].isdigit() else None
            if v_match is None and phone:
                v_match = next((vv for vv in visitors if vv.phone == phone), None)
            seg_rows.append({
                "visitor_id": int(v_match.id) if v_match else None,
                "has_push": _has_push(v_match),
                "label": _seg_lbl(v_match, None, phone, key),
                "phone": phone,
                "detail": f"زبون مكرر VIP · {cnt} طلبات مكتملة",
                "metric": f"{float(_q2(buyer_spent.get(key, 0))):.2f} د.أ",
                "source": (v_match.acquisition_source if v_match else "vip") or "vip",
                "when": _utc(v_match.last_seen_at).strftime("%Y-%m-%d %H:%M") if (v_match and v_match.last_seen_at) else "",
                "wa_prefill": f"مرحباً يا ملك من *AvoKing* ✨! لأنك من زبايننا المميزين، جهزنالك خصم خاص على طلبك الجاي من https://{settings.domain}",
            })
    else:  # all_buyers (in selected period!)
        seen_keys: set[str] = set()
        for o in completed_orders:
            key = o.customer_phone or (f"v:{o.visitor_id}" if o.visitor_id else f"o:{o.id}")
            if key in seen_keys:
                continue
            seen_keys.add(key)
            v = vis_by_id.get(int(o.visitor_id)) if o.visitor_id is not None else None
            phone = o.customer_phone or (v.phone if v else "")
            seg_rows.append({
                "visitor_id": int(v.id) if v else None,
                "has_push": _has_push(v),
                "label": _seg_lbl(v, o.customer_name, phone or "", f"#{o.public_id}"),
                "phone": phone or "",
                "detail": f"آخر طلب: {o.product_name_snapshot}",
                "metric": f"{float(_q2(buyer_spent.get(key, o.total_jod))):.2f} د.أ ({buyer_order_counts.get(key, 1)}×)",
                "source": o.acquisition_source or "organic",
                "when": _utc(o.created_at).strftime("%Y-%m-%d %H:%M") if o.created_at else "",
                "wa_prefill": f"أهلاً بك من *AvoKing* ✨! عندنا عروض فلاش سيل جديدة بالأردن اليوم على https://{settings.domain}",
            })
            if len(seg_rows) >= 50:
                break

    from bot.misc.services.avoking_push import resolve_push_segment_visitor_ids

    push_seg_sets = await resolve_push_segment_visitor_ids(session)
    push_segment_counts = {k: len(v) for k, v in push_seg_sets.items()}

    return {
        "kpis": {
            "revenue_jod": float(_q2(revenue_jod)),
            "avg_order_jod": float(avg_order_jod),
            "pending_jod": float(_q2(pending_jod)),
            "est_profit_jod": float(_q2(est_profit_jod)),
            "orders_total": len(win_orders),
            "orders_completed": len(completed_orders),
            "orders_pending": len(pending_orders),
            "visitors_new": len(win_visitors),
            "visitors_active": len(active_visitors),
            "visitors_total": len(visitors),
            "non_buyers": len(non_buyer_visitors),
            "conv_rate": conv_rate,
            "intent_conv_rate": intent_conv_rate,
            "period_buyers": period_buyers_count,
            "real_buyers": real_buyers_count,
            "repeat_buyers": repeat_buyers_count,
            "total_wallet_jod": float(_q2(total_wallet_jod)),
            "abandoned_open": len(abandoned_open),
            "abandoned_converted": len(abandoned_converted),
            "sale_orders": len(sale_orders),
            "coupon_orders": len(coupon_orders),
            "recovery_orders": len(recovery_orders),
            "restock_waiting": sum(1 for r in restocks if not r.notified),
            "push_subscribers": push_segment_counts["all"],
        },
        "deltas": deltas,
        "funnel": funnel,
        "payment_mix": payment_mix,
        "device_mix": device_mix,
        "segment_counts": segment_counts,
        "push_segment_counts": push_segment_counts,
        "promos_breakdown": {
            "flash_sales": {
                "completed_orders": len(sale_orders),
                "pending_orders": len(sale_pending),
                "revenue_jod": float(_q2(sale_rev_jod)),
                "discount_given_jod": float(_q2(sale_disc_jod)),
            },
            "coupons": {
                "completed_orders": len(coupon_orders),
                "pending_orders": len(coupon_pending),
                "revenue_jod": float(_q2(coupon_rev_jod)),
                "discount_given_jod": float(_q2(coupon_disc_jod)),
                "top_codes": top_coupon_codes,
            },
            "recovery": {
                "abandoned_open": len(abandoned_open),
                "offered_count": len(abandoned_offered),
                "follow_up_wins": follow_up_wins_count,
                "converted_intents": len(abandoned_converted),
                "completed_orders": len(recovery_orders),
                "pending_orders": len(recovery_pending),
                "revenue_jod": float(_q2(recovery_rev_jod)),
                "discount_given_jod": float(_q2(recovery_disc_jod)),
                "recovery_rate_pct": recovery_rate_pct,
            },
        },
        "campaigns": camp_rows,
        "top_products": top_products,
        "segments": seg_rows,
    }


_ORDER_STATUS_AR = {
    "pending_whatsapp": "بانتظار تأكيد الدفع عبر واتساب أو إرسال وصل التحويل",
    "paid": "مدفوع — جاري التفعيل والتجهيز",
    "completed": "مكتمل وتم التسليم بنجاح",
    "cancelled": "ملغي",
}
_FULFILLMENT_STATUS_AR = {
    "delivered": "تم تسليم الاشتراك بنجاح",
    "processing": "جاري التفعيل التلقائي الآن",
    "failed": "تعذر التفعيل التلقائي — يتولى فريق الدعم المتابعة",
    "unfulfilled": "بانتظار تأكيد الدفع للتسليم الفوري",
}


def _serialize_order_for_ai(o: WebOrder) -> dict[str, Any]:
    return {
        "order_id": o.public_id,
        "product": o.product_name_snapshot,
        "quantity": int(o.quantity or 1),
        "total_jod": float(_q2(o.total_jod)),
        "payment_method": o.payment_method,
        "status_code": o.status,
        "status_ar": _ORDER_STATUS_AR.get(o.status, o.status),
        "fulfillment_ar": _FULFILLMENT_STATUS_AR.get(getattr(o, "fulfillment_status", "") or "unfulfilled", ""),
        "promo_code": o.promo_code or "",
        "sale_discount_jod": float(_q2(o.sale_discount_jod or 0)),
        "recovery_discount_jod": float(_q2(o.recovery_discount_jod or 0)),
        "created_at": _utc(o.created_at).strftime("%Y-%m-%d %H:%M") if o.created_at else "",
    }


async def build_ai_live_web_context(
    session: AsyncSession,
    *,
    visitor: WebVisitor,
    chat_session_label: Optional[str],
    query: str,
    prior_history: Optional[list[dict[str, Any]]],
    settings: WebStoreSettings,
    catalog: dict[str, Any],
) -> dict[str, Any]:
    """Assemble live, customer-scoped AvoKing web store context for the AI Concierge.

    Gives the AI live visibility into the customer's orders, exact order-code lookups (#AVK-...),
    restock waitlist items, active abandoned-checkout recovery offer, and coupon code checks
    without ever exposing other users' PII or raw delivered account passwords.
    """
    from sqlalchemy import or_

    await expire_stale_pending_web_orders(session, settings)

    # 1. Customer's own live orders (by visitor_id OR verified visitor.phone on this session, excluding cancelled)
    conds = [WebOrder.visitor_id == visitor.id]
    if visitor.phone:
        conds.append(WebOrder.customer_phone == visitor.phone)
    own_orders = (
        await session.execute(
            select(WebOrder)
            .where(or_(*conds), WebOrder.status != "cancelled")
            .order_by(WebOrder.created_at.desc())
            .limit(15)
        )
    ).scalars().all()
    own_order_ids = {o.public_id.upper() for o in own_orders}
    orders_out = [_serialize_order_for_ai(o) for o in own_orders]

    # 2. Direct order lookup if customer mentions an explicit #AVK-MMDD-XXXX order code in current or recent message
    recent_text = " ".join(
        [str(query or "")]
        + [str(t.get("text") or "") for t in (prior_history or [])[-6:] if t.get("role") == "user"]
    )
    mentioned_codes = {
        f"AVK-{g1}-{g2}"
        for g1, g2 in re.findall(r"AVK[-\s]?(\d{4})[-\s]?(\d{4})", recent_text, flags=re.IGNORECASE)
    }
    looked_up_orders: list[dict[str, Any]] = []
    missing_codes = [c for c in mentioned_codes if c not in own_order_ids]
    if missing_codes:
        found = (
            await session.execute(
                select(WebOrder)
                .where(func.upper(WebOrder.public_id).in_(missing_codes[:5]))
                .order_by(WebOrder.created_at.desc())
            )
        ).scalars().all()
        looked_up_orders = [_serialize_order_for_ai(o) for o in found]

    # 3. Customer's active abandoned-checkout recovery offer (if any)
    recovery_offer = await get_eligible_recovery_offer(session, visitor, settings)

    # 4. Customer's restock waitlist alerts + live availability status
    prod_by_gid = {int(p["id"]): p for p in (catalog.get("products") or [])}
    restock_rows = (
        await session.execute(
            select(WebRestockAlert, Goods.name)
            .join(Goods, Goods.id == WebRestockAlert.goods_id)
            .where(WebRestockAlert.visitor_id == visitor.id)
            .order_by(WebRestockAlert.created_at.desc())
            .limit(8)
        )
    ).all()
    restock_alerts = []
    for ra, g_name in restock_rows:
        live_p = prod_by_gid.get(int(ra.goods_id))
        restock_alerts.append({
            "product": live_p["name"] if live_p else g_name,
            "now_in_stock": bool(live_p["in_stock"]) if live_p else False,
            "price_jod": live_p["price_jod"] if live_p else None,
            "notified": bool(ra.notified),
        })

    # 5. Live coupon code check if customer typed an explicit promo code alongside coupon/discount words
    checked_coupons: list[dict[str, Any]] = []
    q_low = (query or "").lower()
    if any(w in q_low for w in ("كوبون", "كود", "خصم", "برومو", "coupon", "promo", "code")):
        cand_codes = {
            c.upper()
            for c in re.findall(r"\b[A-Za-z0-9_-]{3,24}\b", str(query or ""))
            if c.lower() not in {"cliq", "zain", "cash", "code", "promo", "coupon", "chatgpt", "gemini", "canva", "capcut", "avoking"}
            and not c.upper().startswith("AVK-")
        }
        if cand_codes:
            now_utc = datetime.now(timezone.utc)
            p_rows = (
                await session.execute(
                    select(PromoCodes).where(func.upper(PromoCodes.code).in_(list(cand_codes)[:4]))
                )
            ).scalars().all()
            for pr in p_rows:
                exp = _utc(pr.expires_at)
                is_active = bool(pr.is_active) and (exp is None or exp > now_utc)
                if pr.max_uses is not None and int(pr.current_uses or 0) >= int(pr.max_uses):
                    is_active = False
                checked_coupons.append({
                    "code": pr.code,
                    "valid": is_active,
                    "discount_type": pr.discount_type,
                    "discount_value": float(pr.discount_value or 0),
                })

    raw_name = (chat_session_label or visitor.customer_name or "").strip()
    if _is_generic_visitor_name(raw_name):
        raw_name = ""

    return {
        "customer_profile": {
            "member_code": visitor.member_code or "",
            "name": raw_name,
            "phone": visitor.phone or "",
            "completed_orders_count": int(visitor.total_orders or 0),
            "total_spent_jod": float(_q2(visitor.total_spent_jod or 0)),
            "notifications_enabled": bool(isinstance(visitor.push_subscription, dict) and visitor.push_subscription.get("endpoint")),
        },
        "orders": orders_out,
        "looked_up_orders": looked_up_orders,
        "recovery_offer": recovery_offer,
        "restock_alerts": restock_alerts,
        "checked_coupons": checked_coupons,
    }
