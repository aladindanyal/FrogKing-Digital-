"""AvoKing CliQ / Orange Money / ZainCash Instant Auto-Verify & Auto-Fulfill Engine.

Works seamlessly with:
  - iPhone Apple Shortcuts Automation (Message trigger -> Get Contents of URL POST)
  - Android SMS Forwarder / MacroDroid (SMS trigger -> HTTP POST)
  - Gmail / Email Forwarder (Bank/Wallet notification email -> HTTP POST)

Zero SMS gateway cost, zero third-party middleman, 100% private on your own server.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.models.main import (
    WebIncomingPayment,
    WebOrder,
    WebStoreSettings,
    WebVisitor,
)

logger = logging.getLogger(__name__)

_DIGIT_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫", "01234567890123456789.")

_INCOMING_CUES = (
    # Arabic
    "تم استلام", "استلمت", "استلام مبلغ", "استلام حوالة", "استلام تحويل",
    "تم استقبال", "استقبلت", "استقبال حوالة", "استقبال مبلغ", "استقبال تحويل",
    "تم إيداع", "تم ايداع", "إيداع مبلغ", "ايداع مبلغ", "إيداع نقدي", "ايداع نقدي",
    "إضافة مبلغ", "اضافة مبلغ", "حوالة كليك واردة",
    "وصلتك حوالة", "وصلك مبلغ", "وصلتك دفعة", "حوالة واردة", "تحويل وارد",
    "إلى حسابك", "الى حسابك", "لحسابك", "في حسابك",
    "إلى محفظتك", "الى محفظتك", "لمحفظتك", "في محفظتك",
    "أضيف إلى", "اضيف الى", "تم قيد مبلغ", "قيد دائن", "حركة دائنة",
    # English
    "credited", "credit alert", "received", "you received", "incoming",
    "deposited", "deposit of", "money in", "transfer in", "added to your",
    "fund received", "payment received", "cliq in",
)

_OUTGOING_CUES = (
    # Arabic
    "تم خصم", "خصم مبلغ", "تم سحب", "سحب نقدي", "سحب من",
    "عملية شراء", "شراء ببطاقة", "شراء عبر", "تم دفع", "دفع فاتورة",
    "تم إرسال", "تم ارسال", "حوالة صادرة", "تحويل صادر",
    "قيد مدين", "حركة مدينة", "تم سداد",
    # English
    "debited", "debit alert", "withdrawn", "withdrawal", "purchase at",
    "pos purchase", "card purchase", "paid to", "sent to", "outgoing",
    "transferred to", "deducted", "bill payment", "payment to",
)

_OTP_CUES = (
    "otp", "one-time", "verification code", "passcode", "security code",
    "رمز التحقق", "كود التحقق", "الرمز السري", "كلمة المرور لمرة واحدة", "رمز التفعيل",
)

# Remove balance clauses before extracting transaction amount so we NEVER mistake account balance for payment!
_BALANCE_CLAUSE_RE = re.compile(
    r"(?i)(?:available\s+bal(?:ance)?|new\s+bal(?:ance)?|current\s+bal(?:ance)?|bal(?:ance)?|"
    r"الرصيد\s+المتاح|الرصيد\s+الحالي|رصيدك\s+الحالي|رصيدك\s+الجديد|رصيدك\s+المتاح|رصيدك|الرصيد)"
    r"\s*(?:هو|الآن|الان|is|:|=|-|بقيمة)?\s*"
    r"(?:(?:jod|jd|د\.?\s*[أا]|دينار(?:\s*أردني|\s*اردني)?)\s*)?"
    r"[0-9][0-9,]*(?:\.[0-9]{1,3})?"
    r"(?:\s*(?:jod|jd|د\.?\s*[أا]|دينار(?:\s*أردني|\s*اردني)?))?",
)

_AMOUNT_PATTERNS = (
    # Number followed by JOD / JD / دينار / د.أ
    re.compile(r"(?i)\b([0-9]{1,5}(?:,[0-9]{3})*(?:\.[0-9]{1,3})?)\s*(?:jod|jd|دينار(?:\s*أردني|\s*اردني)?|د\.?\s*[أا])\b"),
    # Currency symbol / label before number
    re.compile(r"(?i)(?:jod|jd|د\.?\s*[أا]|دينار(?:\s*أردني|\s*اردني)?|amount|amt|مبلغ|بمبلغ|بقيمة)\s*[:=\-]?\s*([0-9]{1,5}(?:,[0-9]{3})*(?:\.[0-9]{1,3})?)\b"),
    # Verb directly followed by number (e.g., "credited with 10.01", "received 6.01", "استلام 10.01")
    re.compile(r"(?i)(?:credited(?:\s+with)?|received|deposited|استلام|إيداع|ايداع)\s+(?:مبلغ\s+)?([0-9]{1,5}(?:,[0-9]{3})*(?:\.[0-9]{1,3})?)\b"),
)

_REF_PATTERNS = (
    re.compile(r"(?i)(?:ref(?:erence)?(?:\s*(?:no|num|number|id|#))?|txn(?:\s*id)?|trxn(?:\s*id)?|rrn|رقم\s*المرجع|الرقم\s*المرجعي|مرجع|رقم\s*العملية|رقم\s*الحركة|رقم\s*الحوالة)\s*[:#=\-]?\s*([A-Za-z0-9][A-Za-z0-9\-/]{3,36})"),
)

_SENDER_PATTERNS = (
    re.compile(r"(?i)(?:\bfrom\b|من\s+(?:السيد|السيدة|حساب|محفظة)?)\s*[:\-]?\s*([A-Za-z\u0600-\u06FF][A-Za-z\u0600-\u06FF0-9\s._\-]{1,48})"),
)

_SENDER_STOP_RE = re.compile(
    r"(?i)\s*(?:\.|,|،|\n|\b(?:via|ref|reference|txn|on|at|date|avail|available|bal|balance|cliq|orange|zain|using|to|with)\b|"
    r"(?:من\s+مزود|مزود\s+الخدمة|رقم|المرجع|الرقم|رصيد|رصيدك|الرصيد|بتاريخ|عبر|في|إلى|الى|بمبلغ|مبلغ|دينار|د\.أ)).*$"
)

_ORDER_ID_RE = re.compile(r"(?i)\b(AVK-\d{4}-\d{4})\b")


def _q2(val: Decimal | float | str | int) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def normalize_digits(text: str) -> str:
    return (text or "").translate(_DIGIT_TRANS)


async def ensure_cliq_webhook_secret(session: AsyncSession, settings: WebStoreSettings) -> str:
    sec = (getattr(settings, "cliq_webhook_secret", None) or "").strip()
    if len(sec) >= 16:
        return sec
    sec = secrets.token_urlsafe(24)
    settings.cliq_webhook_secret = sec
    await session.flush()
    return sec


def detect_payment_provider(raw_text: str, sender: str = "", source_hint: str = "") -> str:
    hay = f"{sender} {source_hint} {raw_text}".lower()
    if any(k in hay for k in ("orange", "أورانج", "اورانج", "orangemoney")):
        return "orange_money"
    if any(k in hay for k in ("zaincash", "zain cash", "زين كاش", "زينكاش")):
        return "zaincash"
    if any(k in hay for k in ("etihad", "الاتحاد", "بنك الاتحاد")):
        return "bank_etihad"
    if any(k in hay for k in ("arab bank", "arabbank", "البنك العربي", "العربي")):
        return "arab_bank"
    if any(k in hay for k in ("housing", "الإسكان", "الاسكان", "hbtf")):
        return "housing_bank"
    if any(k in hay for k in ("islamic", "الإسلامي", "الاسلامي", "jib")):
        return "islamic_bank"
    if any(k in hay for k in ("cliq", "كليك")):
        return "cliq"
    if any(k in hay for k in ("email", "gmail", "mail")):
        return "email"
    return "sms"


def parse_jordan_payment_sms(raw_text: str, sender: str = "", source_hint: str = "") -> dict[str, Any]:
    """Parse Arabic/English Jordan Bank, Orange Money, ZainCash & CliQ notification SMS/Email."""
    clean_raw = normalize_digits((raw_text or "").strip())
    clean_sender = normalize_digits((sender or "").strip())
    low = clean_raw.lower()
    provider = detect_payment_provider(clean_raw, clean_sender, source_hint)

    # 1. Reject OTP / verification messages immediately
    if any(k in low for k in _OTP_CUES):
        return {
            "provider": provider,
            "is_credit": False,
            "direction": "otp_ignored",
            "amount_jod": None,
            "reference": None,
            "sender_name": None,
            "order_public_id": None,
            "reason": "Verification/OTP message ignored",
        }

    # 2. Direction detection (credit vs debit)
    has_in = any(k in low for k in _INCOMING_CUES)
    has_out = any(k in low for k in _OUTGOING_CUES)

    if has_out and not has_in:
        direction = "outgoing"
        is_credit = False
    elif has_in:
        direction = "incoming"
        is_credit = True
    else:
        direction = "unknown"
        is_credit = False

    # 3. Strip balance clauses BEFORE extracting transaction amount
    text_no_bal = _BALANCE_CLAUSE_RE.sub(" ", clean_raw)
    amount_jod: Optional[Decimal] = None
    for pat in _AMOUNT_PATTERNS:
        m = pat.search(text_no_bal)
        if m:
            num_str = m.group(1).replace(",", "").strip()
            try:
                val = Decimal(num_str)
                if Decimal("0.05") <= val <= Decimal("50000"):
                    amount_jod = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    break
            except (InvalidOperation, ValueError):
                continue

    # 4. Extract reference number
    reference: Optional[str] = None
    for rpat in _REF_PATTERNS:
        rm = rpat.search(clean_raw)
        if rm:
            cand = rm.group(1).strip(" .,:;#-")
            if len(cand) >= 4:
                reference = cand[:120]
                break

    # 5. Extract sender name
    sender_name: Optional[str] = None
    for spat in _SENDER_PATTERNS:
        sm = spat.search(text_no_bal)
        if sm:
            cand = _SENDER_STOP_RE.sub("", sm.group(1)).strip(" .,:;-")
            # Ignore generic bank words
            if cand and len(cand) >= 2 and cand.lower() not in ("cliq", "كليك", "بطاقتك", "حسابك", "محفظتك", "your account"):
                sender_name = cand[:120]
                break

    # 6. Optional explicit order code (#AVK-MMDD-XXXX) if customer wrote it in CliQ notes
    om = _ORDER_ID_RE.search(clean_raw)
    order_public_id = om.group(1).upper() if om else None

    reason = "OK"
    if not is_credit:
        reason = "Outgoing/debit SMS ignored" if direction == "outgoing" else "No incoming credit keyword detected"
    elif amount_jod is None:
        reason = "Incoming SMS detected but no valid JOD amount found"
        is_credit = False

    return {
        "provider": provider,
        "is_credit": is_credit,
        "direction": direction,
        "amount_jod": amount_jod,
        "reference": reference,
        "sender_name": sender_name,
        "order_public_id": order_public_id,
        "reason": reason,
    }


async def allocate_unique_expected_pay_jod(
    session: AsyncSession,
    base_total_jod: Decimal,
    *,
    use_unique_fils: bool = True,
    exclude_visitor_id: Optional[int] = None,
) -> Decimal:
    """Keep the EXACT order price by default — NEVER add extra cents on top of the customer's price!

    - Only considers recent active pending orders (last 45 minutes) from OTHER visitors so a customer retrying
      never collides with their own previous test/abandoned order.
    - If no other active pending order holds the exact amount (98%+ of orders): returns exact `base_total_jod` (e.g. 1.00 JOD).
    - Only on a true simultaneous collision between two different buyers at the same exact price:
      * When `use_unique_fils=True`: deducts a tiny -0.01..-0.25 JOD instant discount (e.g. 0.99 JOD) so both auto-match in ~3s!
      * When `use_unique_fils=False`: keeps exact `base_total_jod`.
    """
    base = _q2(base_total_jod)
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=45)
    q = select(WebOrder.expected_pay_jod, WebOrder.total_jod).where(
        WebOrder.status == "pending_whatsapp",
        WebOrder.created_at >= cutoff,
    )
    if exclude_visitor_id is not None:
        q = q.where((WebOrder.visitor_id.is_(None)) | (WebOrder.visitor_id != int(exclude_visitor_id)))
    rows = (await session.execute(q)).all()
    used: set[Decimal] = set()
    for exp_v, tot_v in rows:
        if exp_v is not None:
            used.add(_q2(exp_v))
        elif tot_v is not None:
            used.add(_q2(tot_v))

    # First priority: ALWAYS exact price when no live collision exists!
    if base not in used or not use_unique_fils:
        return base

    # Only on a live simultaneous same-price collision: subtract tiny -0.01..-0.25 JOD discount (never above base!)
    for step in range(1, 26):
        cand = _q2(base - (Decimal(step) * Decimal("0.01")))
        if cand >= Decimal("0.05") and cand not in used:
            return cand
    return base


async def _notify_owner_telegram_cliq_match(
    order: WebOrder,
    payment: WebIncomingPayment,
    fulfilled: bool,
    fulfill_note: str = "",
) -> None:
    """Send an instant Telegram alert to the store owner whenever CliQ Instant auto-confirms a payment."""
    try:
        from bot.misc.env import EnvKeys
        from bot.misc.runtime import bot_runtime

        bot = bot_runtime.bot
        owner_id = getattr(EnvKeys, "OWNER_ID", None)
        if not bot or not owner_id:
            return

        status_line = (
            "⚡ <b>تم التسليم التلقائي للزبون فوراً!</b>"
            if fulfilled
            else f"💳 <b>تم تأكيد الدفع (بانتظار التفعيل اليدوي):</b> {fulfill_note}"
        )
        amt = payment.parsed_amount_jod if payment.parsed_amount_jod is not None else order.total_jod
        ref_str = payment.parsed_reference or "—"
        sender_str = payment.parsed_sender_name or payment.sender or "—"
        msg = (
            f"⚡ <b>AvoKing CliQ Instant — دفعة مؤكدة تلقائياً!</b>\n\n"
            f"🧾 <b>الطلب:</b> <code>#{order.public_id}</code>\n"
            f"📦 <b>المنتج:</b> {order.product_name_snapshot} × {order.quantity}\n"
            f"💰 <b>المبلغ المستلم:</b> <b>{float(amt):.2f} د.أ</b>\n"
            f"🏦 <b>المصدر:</b> {payment.source_provider} · المرسل: {sender_str}\n"
            f"🔖 <b>المرجع:</b> <code>{ref_str}</code>\n\n"
            f"{status_line}"
        )
        await bot.send_message(int(owner_id), msg, parse_mode="HTML")
    except Exception as exc:
        logger.debug("Owner Telegram CliQ alert skipped: %s", exc)


async def _complete_matched_order_payment(
    session: AsyncSession,
    payment: WebIncomingPayment,
    order: WebOrder,
    settings: WebStoreSettings,
) -> dict[str, Any]:
    """Bind payment to order, mark paid, auto-fulfill if enabled, and notify customer + admin."""
    from bot.misc.services.avoking_growth import send_visitor_web_push
    from bot.misc.services.avoking_service import fulfill_web_order_from_stock_or_supplier

    payment.matched_order_id = int(order.id)
    payment.status = "matched"
    order.payment_reference = (payment.parsed_reference or f"CLIQ-{payment.id}")[:120]
    if order.status == "pending_whatsapp":
        order.status = "paid"
    order.admin_notes = (
        f"CliQ Instant auto-verified ({payment.source_provider}, {float(payment.parsed_amount_jod or order.total_jod):.2f} JOD"
        + (f", Ref: {payment.parsed_reference}" if payment.parsed_reference else "")
        + ")"
    )[:480]
    await session.flush()

    auto_fulfilled = False
    fulfill_note = ""
    if bool(getattr(settings, "cliq_auto_fulfill", True)):
        f_res = await fulfill_web_order_from_stock_or_supplier(session, order_id=int(order.id))
        if f_res.get("ok"):
            auto_fulfilled = True
        else:
            fulfill_note = str(f_res.get("error") or "Requires manual action")
            is_invite = bool(f_res.get("awaiting_invite"))
            cust_em = (f_res.get("customer_email") or getattr(order, "customer_email", None) or "").strip()
            # Keep order paid + alert customer via free Web Push that payment was confirmed!
            if order.visitor_id:
                vis = await session.get(WebVisitor, int(order.visitor_id))
                if vis:
                    await send_visitor_web_push(
                        session,
                        vis,
                        title=f"💳 تم تأكيد دفعتك لطلب #{order.public_id}!",
                        body=(
                            f"وصلت حوالتك بنجاح — جاري إرسال الدعوة إلى بريدك {cust_em} خلال دقائق!"
                            if (is_invite and cust_em)
                            else f"وصلت حوالتك لـ {order.product_name_snapshot} بنجاح — جاري تجهيز التفعيل الآن خلال لحظات."
                        ),
                        url="/?open=orders",
                        settings=settings,
                    )
    else:
        fulfill_note = "Auto-fulfill disabled in settings"
        if order.visitor_id:
            vis = await session.get(WebVisitor, int(order.visitor_id))
            if vis:
                await send_visitor_web_push(
                    session,
                    vis,
                    title=f"💳 تم تأكيد دفعتك لطلب #{order.public_id}!",
                    body=f"وصلت حوالتك بنجاح — سيتم تفعيل {order.product_name_snapshot} فوراً.",
                    url="/?open=orders",
                    settings=settings,
                )

    await session.flush()
    # Keep AvoKing strictly isolated from Telegram — never push AvoKing customer/email orders to Telegram!

    return {
        "matched": True,
        "order_id": int(order.id),
        "order_public_id": order.public_id,
        "order_status": order.status,
        "auto_fulfilled": auto_fulfilled,
        "fulfill_note": fulfill_note,
    }


async def process_incoming_payment_webhook(
    session: AsyncSession,
    *,
    raw_text: str,
    sender: str = "",
    source_hint: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Process an incoming bank/Orange Money/ZainCash/CliQ SMS or email notification."""
    from bot.misc.services.avoking_service import expire_stale_pending_web_orders, get_or_create_web_settings

    settings = await get_or_create_web_settings(session)
    await expire_stale_pending_web_orders(session, settings)

    parsed = parse_jordan_payment_sms(raw_text, sender=sender, source_hint=source_hint)
    amt = parsed["amount_jod"]
    ref = parsed["reference"]
    pub_hint = parsed["order_public_id"]

    # Dry-run test mode (from Admin Dashboard SMS Tester): parse + preview potential order match without DB writes!
    if dry_run:
        would_match_order = None
        if parsed["is_credit"] and amt is not None:
            cand = await _find_matching_pending_order(session, amt, pub_hint, parsed["sender_name"])
            if cand is not None:
                would_match_order = {
                    "id": int(cand.id),
                    "public_id": cand.public_id,
                    "product_name": cand.product_name_snapshot,
                    "expected_pay_jod": float(cand.expected_pay_jod or cand.total_jod),
                }
        return {
            "ok": True,
            "dry_run": True,
            "parsed": {
                "provider": parsed["provider"],
                "is_credit": parsed["is_credit"],
                "direction": parsed["direction"],
                "amount_jod": float(amt) if amt is not None else None,
                "reference": ref,
                "sender_name": parsed["sender_name"],
                "order_public_id": pub_hint,
                "reason": parsed["reason"],
            },
            "would_match_order": would_match_order,
        }

    now = datetime.now(timezone.utc)
    raw_clean = (raw_text or "").strip()[:2000]

    # Deduplication guard (identical SMS within 10 mins OR reference already matched)
    dup_cutoff = now - timedelta(minutes=10)
    dup_same_txt = (
        await session.execute(
            select(WebIncomingPayment.id).where(
                WebIncomingPayment.raw_text == raw_clean,
                WebIncomingPayment.created_at >= dup_cutoff,
            ).limit(1)
        )
    ).scalar_one_or_none()
    dup_same_ref = None
    if ref and len(ref) >= 5:
        dup_same_ref = (
            await session.execute(
                select(WebIncomingPayment.id).where(
                    WebIncomingPayment.parsed_reference == ref,
                    WebIncomingPayment.status == "matched",
                ).limit(1)
            )
        ).scalar_one_or_none()

    if dup_same_txt is not None or dup_same_ref is not None:
        row = WebIncomingPayment(
            source_provider=parsed["provider"],
            sender=(sender or "")[:120] or None,
            raw_text=raw_clean,
            parsed_amount_jod=amt,
            parsed_reference=ref,
            parsed_sender_name=parsed["sender_name"],
            status="duplicate",
        )
        session.add(row)
        await session.flush()
        return {"ok": True, "status": "duplicate", "payment_id": int(row.id)}

    if not parsed["is_credit"] or amt is None:
        row = WebIncomingPayment(
            source_provider=parsed["provider"],
            sender=(sender or "")[:120] or None,
            raw_text=raw_clean,
            parsed_amount_jod=amt,
            parsed_reference=ref,
            parsed_sender_name=parsed["sender_name"],
            status="ignored",
        )
        session.add(row)
        await session.flush()
        return {"ok": True, "status": "ignored", "reason": parsed["reason"], "payment_id": int(row.id)}

    payment_row = WebIncomingPayment(
        source_provider=parsed["provider"],
        sender=(sender or "")[:120] or None,
        raw_text=raw_clean,
        parsed_amount_jod=amt,
        parsed_reference=ref,
        parsed_sender_name=parsed["sender_name"],
        status="unmatched",
    )
    session.add(payment_row)
    await session.flush()

    matched_order = await _find_matching_pending_order(session, amt, pub_hint, parsed["sender_name"])
    if matched_order is None:
        return {
            "ok": True,
            "status": "unmatched",
            "payment_id": int(payment_row.id),
            "parsed_amount_jod": float(amt),
            "reference": ref,
        }

    res = await _complete_matched_order_payment(session, payment_row, matched_order, settings)
    return {
        "ok": True,
        "status": "matched",
        "payment_id": int(payment_row.id),
        "parsed_amount_jod": float(amt),
        **res,
    }


async def _find_matching_pending_order(
    session: AsyncSession,
    amount_jod: Decimal,
    order_public_id_hint: Optional[str] = None,
    sender_name_hint: Optional[str] = None,
) -> Optional[WebOrder]:
    """Find the best active pending_whatsapp order matching an incoming JOD transfer."""
    amt = _q2(amount_jod)

    # Priority 1: Explicit #AVK-MMDD-XXXX order ID written in the transfer note (allow tiny rounding slack)
    if order_public_id_hint:
        by_pub = (
            await session.execute(
                select(WebOrder).where(
                    WebOrder.public_id == order_public_id_hint.upper(),
                    WebOrder.status == "pending_whatsapp",
                )
            )
        ).scalar_one_or_none()
        if by_pub is not None:
            min_ok = _q2(Decimal(str(by_pub.total_jod)) - Decimal("0.05"))
            if amt >= min_ok:
                return by_pub

    # Priority 2: Exact expected_pay_jod match (if unique -> instant match; if tie -> disambiguate by sender name!)
    by_exp_list = (
        await session.execute(
            select(WebOrder)
            .where(
                WebOrder.status == "pending_whatsapp",
                WebOrder.expected_pay_jod == amt,
            )
            .order_by(desc(WebOrder.created_at))
            .limit(5)
        )
    ).scalars().all()
    if len(by_exp_list) == 1:
        return by_exp_list[0]
    if len(by_exp_list) > 1 and sender_name_hint:
        s_low = sender_name_hint.lower()
        for o in by_exp_list:
            cn = (o.customer_name or "").strip().lower()
            if cn and any(len(tok) >= 3 and tok in s_low for tok in cn.split()):
                return o

    # Priority 3: Exact base total_jod match (unique match, OR disambiguated by customer/sender name)
    by_tot = (
        await session.execute(
            select(WebOrder)
            .where(
                WebOrder.status == "pending_whatsapp",
                WebOrder.total_jod == amt,
            )
            .order_by(desc(WebOrder.created_at))
            .limit(5)
        )
    ).scalars().all()
    if len(by_tot) == 1:
        return by_tot[0]
    if len(by_tot) > 1 and sender_name_hint:
        s_low = sender_name_hint.lower()
        for o in by_tot:
            cn = (o.customer_name or "").strip().lower()
            if cn and any(len(tok) >= 3 and tok in s_low for tok in cn.split()):
                return o

    return None


async def match_incoming_payment_to_order(
    session: AsyncSession,
    *,
    payment_id: int,
    order_id: int,
) -> dict[str, Any]:
    """Admin 1-click manual link of an unmatched incoming payment to a pending order."""
    from bot.misc.services.avoking_service import get_or_create_web_settings

    payment = await session.get(WebIncomingPayment, int(payment_id))
    if payment is None:
        return {"ok": False, "error": "Payment record not found"}
    if payment.status == "matched" and payment.matched_order_id:
        return {"ok": False, "error": "This payment is already matched to an order"}

    order = await session.get(WebOrder, int(order_id))
    if order is None:
        return {"ok": False, "error": "Order not found"}
    if order.status == "completed":
        return {"ok": False, "error": "Order is already completed"}

    settings = await get_or_create_web_settings(session)
    res = await _complete_matched_order_payment(session, payment, order, settings)
    return {"ok": True, **res}


_ARABIC_NORM_MAP = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ى": "ي", "ئ": "ي", "ة": "ه", "ؤ": "و",
    "ـ": "", "ً": "", "ٌ": "", "ٍ": "", "َ": "", "ُ": "", "ِ": "", "ّ": "", "ْ": "",
})

_AR_TO_CONSONANTS = {
    "ب": "b", "ت": "t", "ث": "t", "ج": "j", "ح": "h", "خ": "k",
    "د": "d", "ذ": "z", "ر": "r", "ز": "z", "س": "s", "ش": "s",
    "ص": "s", "ض": "d", "ط": "t", "ظ": "z", "ع": "", "غ": "g",
    "ف": "f", "ق": "k", "ك": "k", "ل": "l", "م": "m", "ن": "n",
    "ه": "h", "و": "w", "ي": "y", "ا": "",
}

_CLAIM_STOPWORDS = {
    "بنك", "محفظة", "محفظه", "حوالة", "حواله", "كليك", "اورانج", "أورانج", "موني",
    "زين", "كاش", "الاتحاد", "العربي", "الاسكان", "الإسكان", "الاسلامي", "الإسلامي",
    "bank", "cliq", "orange", "money", "zain", "cash", "zaincash", "etihad", "arab",
    "jod", "دينار", "تحويل", "مبلغ", "رقم", "المرجع", "المرجعي", "ref", "reference",
}


def _consonant_skeleton(token: str) -> str:
    """Convert Arabic or English name token into a comparable phonetic consonant skeleton (e.g. 'نسرين'/'NISREEN'->'nsrn')."""
    t = normalize_digits((token or "").strip()).translate(_ARABIC_NORM_MAP).lower()
    if any("\u0600" <= ch <= "\u06ff" for ch in t):
        chars: list[str] = []
        for idx, ch in enumerate(t):
            # In Arabic, medial/final 'ي' and 'و' act as long vowels (ee/i, oo/u); keep them only at word start (يوسف/وليد)
            if ch in ("ي", "و") and idx > 0:
                continue
            mapped = _AR_TO_CONSONANTS.get(ch, "")
            if mapped:
                chars.append(mapped)
        out = "".join(chars)
    else:
        s = re.sub(r"[^a-z]", "", t)
        s = s.replace("kh", "k").replace("sh", "s").replace("th", "t").replace("gh", "g").replace("ph", "f").replace("ch", "s")
        s = s.replace("q", "k").replace("c", "k").replace("p", "b").replace("v", "f")
        # Keep leading y/w (Yousef/Waleed), strip vowels & medial y/w
        out = (s[0] if s and s[0] in ("y", "w") else "") + re.sub(r"[aeiouyw]", "", s[1:] if s and s[0] in ("y", "w") else s)
    out = re.sub(r"(.)\1+", r"\1", out)
    if len(out) >= 3 and out[-1] in ("h", "y", "w"):
        out = out[:-1]
    return out


def _hint_matches_payment_row(hint: str, row: WebIncomingPayment) -> bool:
    """Match customer's reference digits OR bank account name (Arabic or English!) against incoming payment SMS."""
    clean_hint = normalize_digits((hint or "").strip()).translate(_ARABIC_NORM_MAP).lower()
    if not clean_hint:
        return False

    # Never allow generic bank/provider boilerplate alone (e.g. "بنك الاتحاد" or "كليك") to claim someone else's transfer!
    hint_words = [w for w in re.findall(r"[a-z0-9\u0600-\u06ff]{2,}", clean_hint) if w not in _CLAIM_STOPWORDS]
    hint_digits = re.sub(r"\D", "", clean_hint)
    if not hint_words and len(hint_digits) < 4:
        return False

    # 1. Direct substring match against Reference OR Sender Name (never raw boilerplate)
    ref_and_sender = normalize_digits(f"{row.parsed_reference or ''} {row.parsed_sender_name or ''}").translate(_ARABIC_NORM_MAP).lower()
    if len(clean_hint) >= 3 and clean_hint in ref_and_sender:
        return True

    # 2. Numeric reference tail match (strip spaces/dashes from reference)
    if len(hint_digits) >= 4:
        hay_digits = re.sub(r"\D", "", normalize_digits(f"{row.parsed_reference or ''} {row.raw_text or ''}"))
        if hint_digits in hay_digits:
            return True

    # 3. Token & Arabic<->English phonetic name match against sender name (fallback to raw_text only if sender wasn't parsed)
    sender_base = (row.parsed_sender_name or "").strip() or (row.raw_text or "")
    sender_hay = normalize_digits(sender_base).translate(_ARABIC_NORM_MAP).lower()
    sender_words = [w for w in re.findall(r"[a-z\u0600-\u06ff]{2,}", sender_hay) if w not in _CLAIM_STOPWORDS]
    sender_skels = {_consonant_skeleton(w) for w in sender_words}
    sender_skels.discard("")

    for hw in hint_words:
        if len(hw) >= 3 and hw in sender_words:
            return True
        if len(hw) >= 4 and hw in ref_and_sender:
            return True
        sk = _consonant_skeleton(hw)
        if len(sk) >= 2 and sk in sender_skels:
            return True
        if hw in ("علاء", "على", "علي", "ala", "alaa", "ali") and any(w in ("ala", "alaa", "ali", "علاء", "علي") for w in sender_words):
            return True
        if hw in ("عيسي", "عيسى", "essa", "issa", "isa", "eisa") and any(w in ("essa", "issa", "isa", "eisa", "عيسي") for w in sender_words):
            return True
    return False


async def claim_order_payment_by_customer(
    session: AsyncSession,
    *,
    order: WebOrder,
    hint: str,
) -> dict[str, Any]:
    """Fallback self-service claim: customer enters bank account name (Arabic/English) OR reference digits."""
    from bot.misc.services.avoking_service import get_or_create_web_settings

    if order.status in ("paid", "completed"):
        return {"ok": True, "already_paid": True, "status": order.status}

    clean_hint = normalize_digits((hint or "").strip()).lower()
    if len(clean_hint) < 3:
        return {"ok": False, "error": "يرجى كتابة اسم صاحب الحساب البنكي المحوِّل (بالعربي أو الإنجليزي) أو آخر 4 أرقام من الرقم المرجعي"}

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=90)
    unmatched_rows = (
        await session.execute(
            select(WebIncomingPayment)
            .where(
                WebIncomingPayment.status == "unmatched",
                WebIncomingPayment.created_at >= cutoff,
                WebIncomingPayment.parsed_amount_jod.isnot(None),
            )
            .order_by(desc(WebIncomingPayment.created_at))
            .limit(40)
        )
    ).scalars().all()

    base_jod = _q2(order.total_jod)
    exp_jod = _q2(order.expected_pay_jod) if order.expected_pay_jod is not None else base_jod
    min_acceptable = _q2(min(base_jod, exp_jod) - Decimal("0.05"))
    max_acceptable = _q2(max(base_jod, exp_jod) + Decimal("0.50"))

    for row in unmatched_rows:
        p_amt = _q2(row.parsed_amount_jod)
        # Accepts exact discounted amount (0.98) OR full rounded base amount (1.00) OR slight overpayment safely!
        if p_amt < min_acceptable or p_amt > max_acceptable:
            continue
        if _hint_matches_payment_row(clean_hint, row):
            settings = await get_or_create_web_settings(session)
            res = await _complete_matched_order_payment(session, row, order, settings)
            return {"ok": True, "matched": True, **res}

    return {
        "ok": False,
        "error": "لم تصل حوالة مطابقة لهذا الاسم أو المرجع بعد — انتظر 10 ثوانٍ بعد التحويل وأعد الضغط على «تحقق»، أو أرسل لنا عبر واتساب وحقك محفوظ 100%.",
    }
