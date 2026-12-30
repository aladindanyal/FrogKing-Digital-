"""Live AI Concierge Engine for AvoKing Jordan Web Store (Google Gemini API + OpenAI ChatGPT API + Built-in Fallback).

Grounds every reply in the live JOD catalog, exact warranty labels, and local Jordan payment methods
(CliQ, ZainCash, Orange Money) with strict brand isolation (zero FrogKing / Telegram references).
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
from typing import Any, Optional

import aiohttp

from bot.database.models.main import WebStoreSettings
from bot.misc.services.payment_verifiers import decrypt_provider_secret

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


def _build_grounded_system_prompt(
    catalog: dict[str, Any],
    custom_prompt: Optional[str] = None,
    live_context: Optional[dict[str, Any]] = None,
) -> str:
    settings = catalog.get("settings") or {}
    store_name = settings.get("store_name") or "AvoKing"
    sym = settings.get("currency_symbol") or "د.أ"
    wa_num = settings.get("whatsapp_number") or "962781665534"

    pay_methods_detail = [
        {
            "label": str(m.get("label") or ""),
            "key": str(m.get("key") or ""),
            "alias_or_account": str(m.get("alias_hint") or "").strip(),
        }
        for m in (settings.get("payment_methods") or [])
        if m.get("enabled", True)
    ]
    methods = ", ".join(m["label"] for m in pay_methods_detail if m["label"]) or "كليك CliQ، زين كاش، أورانج موني"

    cats = [
        {
            "name": c.get("name"),
            "products_count": c.get("count", 0),
            "in_stock_count": c.get("in_stock_count", 0),
            "has_sale": bool(c.get("has_sale", False)),
        }
        for c in (catalog.get("categories") or [])
    ]
    cat_name_by_id = {c.get("id"): c.get("name") for c in (catalog.get("categories") or [])}

    all_prods = catalog.get("products") or []
    compact_catalog = [
        {
            "id": p["id"],
            "name": p["name"],
            "category": cat_name_by_id.get(p.get("category_id"), ""),
            "subtitle": p.get("subtitle") or "",
            "warranty": p.get("warranty_label") or "حسب شروط المنتج",
            "price_jod": p["price_jod"],
            "original_jod": p["original_jod"],
            "sale_percent": p.get("sale_percent", 0),
            "in_stock": bool(p.get("in_stock", True)),
            "stock_count": p.get("stock_count", 0),
            "details": (p.get("description") or "")[:240],
        }
        for p in all_prods[:150]
    ]

    store_live_info = {
        "store_name": store_name,
        "currency": sym,
        "whatsapp_support": wa_num,
        "flash_sale": catalog.get("flash_sale"),
        "payment_methods": pay_methods_detail,
        "categories": cats,
    }
    ctx_json = json.dumps(live_context or {}, ensure_ascii=False)
    extra = f"\nتعليمات إضافية هامة من صاحب المتجر (التزم بها دائماً):\n{custom_prompt.strip()[:1200]}\n" if (custom_prompt and custom_prompt.strip()) else ""

    return (
        f"أنت المساعد الذكي الرسمي لمتجر {store_name} الرقمي في الأردن، ومتصل بشكل مباشر ولحظي بكامل بيانات الموقع (الكتالوج والأسعار والمخزون والضمان والأقسام والعروض وطرق الدفع وطلبات الزبون الحية وتنبيهات التوفر وعروض استرجاع السلة).\n"
        f"قواعد صارمة:\n"
        f"1. تحدث بلهجة أردنية مهذبة وودودة ومختصرة وذكية جداً (2 إلى 5 أسطر واضحة ومرتبة).\n"
        f"2. تذكّر سياق المحادثة السابقة بالكامل (مثل اسم الزبون أو اهتمامه أو أسئلته السابقة) ولا تكرر أبداً سؤالاً أجاب عليه الزبون سابقاً (إذا كان اسمه موجوداً في customer_profile.name أو في المحادثة فلا تسأله عن اسمه أبداً!).\n"
        f"3. مهم جداً بخصوص الطلبات (الأوردرات): لديك وصول كامل ومباشر لطلبات هذا الزبون في `customer_context.orders` وأي طلب بحث عنه برقمه في `customer_context.looked_up_orders`. ممنوع منعاً باتاً أن تقول للزبون «ما عندي صلاحية» أو «لا أستطيع رؤية طلباتك»! عندما يسأل عن طلباته أو حالة طلب معيّن، اعرض له بيانات طلباته الحقيقية فوراً (رقم الطلب #AVK-...، اسم المنتج، الكمية، المبلغ بالدينار، الحالة الدقيقة `status_ar` و`fulfillment_ar`، والخطوة التالية). وإذا كانت `orders` فارغة ولا يوجد طلب مطابق، أخبره بلطف أنه لا توجد طلبات مسجّلة على هذا الجهاز حالياً واطلب منه رقم الطلب (مثل AVK-1228-5942) لتفحص حالته فوراً.\n"
        f"4. اعتمد فقط على قائمة المنتجات الحية والأسعار بالدينار الأردني ({sym}) وحالة التوفر (`in_stock`) والضمان وطرق الدفع (مع `alias_or_account` إن وُجد) والعروض (`flash_sale`) المرفقة أدناه؛ لا تخترع أبداً أي سعر أو منتج أو حالة طلب غير موجودة.\n"
        f"5. طرق الدفع المتاحة لدينا في الأردن هي فقط: {methods}، والتسليم فوري عبر واتساب مع ضمان واضح حسب شروط كل منتج.\n"
        f"6. ممنوع تماماً ذكر أي متاجر أخرى أو تليغرام أو عملات رقمية.\n"
        f"7. مهم جداً بخصوص الصور المرفقة (Vision): لديك قدرة كاملة على رؤية وفهم أي صورة يرسلها الزبون!\n"
        f"   - إذا كانت الصورة وصل تحويل (كليك CliQ / زين كاش / أورانج موني): اقرأ منها المبلغ والجهة/المرجع وطابقه مع طلباته المعلقة في `customer_context.orders`، وطمئنه فوراً أن الوصل واضح ووصل لفريق التفعيل، وضع \"handoff_whatsapp\": true.\n"
        f"   - إذا كانت الصورة لقطة شاشة لتطبيق أو باقة أو سعر أو مشكلة/خطأ بحساب: صف ما فهمته باختصار، وقدّم له الحل مباشرة أو رشّح له المنتج المطابق من كتالوجنا في `product_ids` بالسعر الحي بالدينار الأردني.\n"
        f"8. إذا ذكر الزبون أنه دفع أو يريد إرسال وصل التحويل أو يواجه مشكلة بحسابه أو يطلب موظفاً بشرياً (أو لديه طلب بانتظار تأكيد الدفع ويريد إتمامه)، أخبره أنه يمكنه إرفاق صورة الوصل مباشرة هنا عبر زر المشبك (📎) ليراها فريق الدعم ويرد عليه فوراً، أو الضغط على زر «تواصل مع الدعم عبر واتساب»، وضع \"handoff_whatsapp\": true في الـ JSON.\n"
        f"9. أجب بصيغة JSON صالحة فقط بدون أي نص خارج الـ JSON بهذا الشكل:\n"
        f'{{"reply": "ردك المختصر والذكي للزبون بالعربية (يمكن استخدام <strong> للتأكيد و <br> للسطر الجديد)", "product_ids": [1, 2], "handoff_whatsapp": false, "detected_name": ""}}\n'
        f"ملاحظة: إذا ذكر الزبون اسمه الشخصي في هذه الرسالة أو في المحادثة (مثل علاء أو أحمد أو سارة) فاكتب اسمه القصير فقط في detected_name، وإلا اتركه فارغاً \"\".\n"
        f"اختر في product_ids أفضل 1 إلى 3 منتجات متوفرة (in_stock: true) تطابق سؤال الزبون (أو [] إذا كان سؤالاً عن طلباته أو استفساراً عاماً أو مشكلة دعم).\n"
        f"{extra}\n"
        f"بيانات المتجر الحية (store_live_info):\n{json.dumps(store_live_info, ensure_ascii=False)}\n\n"
        f"بيانات وطلبات الزبون الحية (customer_context):\n{ctx_json}\n\n"
        f"المنتجات الحالية في {store_name}:\n"
        f"{json.dumps(compact_catalog, ensure_ascii=False)}"
    )


def _needs_whatsapp_handoff(query: str, reply: str = "") -> bool:
    hay = f"{query or ''} {reply or ''}".lower()
    triggers = (
        "دفعت", "حولت", "حولتلك", "حولتلكم", "وصل", "الوصل", "ايصال", "إيصال", "صورة التحويل",
        "مشكلة", "مشكله", "ما اشتغل", "لا يعمل", "خربان", "توقف", "استرجاع", "استرداد",
        "موظف", "دعم بشري", "بشري",
    )
    return any(t in hay for t in triggers)


def _parse_ai_json(raw_text: str, valid_by_id: dict[int, dict[str, Any]]) -> tuple[str, list[dict[str, Any]], bool, str]:
    txt = (raw_text or "").strip()
    # Strip markdown ```json ... ``` fences if model wraps them
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.S | re.I)
    candidate = fence.group(1) if fence else txt
    if not candidate.startswith("{"):
        m = re.search(r"\{.*\}", candidate, flags=re.S)
        if m:
            candidate = m.group(0)

    try:
        parsed = json.loads(candidate)
        reply = str(parsed.get("reply") or "").strip()
        raw_ids = parsed.get("product_ids") or []
        handoff = bool(parsed.get("handoff_whatsapp", False))
        raw_dname = str(parsed.get("detected_name") or "").strip()
        detected_name = raw_dname[:40] if (2 <= len(raw_dname) <= 40 and not any(ch.isdigit() for ch in raw_dname)) else ""
        picked: list[dict[str, Any]] = []
        seen: set[int] = set()
        if isinstance(raw_ids, list):
            for rid in raw_ids:
                try:
                    pid = int(rid)
                except (TypeError, ValueError):
                    continue
                if pid in valid_by_id and pid not in seen:
                    seen.add(pid)
                    picked.append(valid_by_id[pid])
                    if len(picked) >= 3:
                        break
        if reply:
            # Sanitize anything except <strong> and <br>
            safe_reply = _sanitize_ai_html(reply)
            return safe_reply, picked, handoff, detected_name
    except Exception:
        pass

    # Fallback: plain text reply safely escaped
    return _sanitize_ai_html(txt[:900]), [], False, ""


def _sanitize_ai_html(text: str) -> str:
    clean = (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    clean = clean.replace("&lt;strong&gt;", "<strong>").replace("&lt;/strong&gt;", "</strong>")
    clean = clean.replace("&lt;b&gt;", "<strong>").replace("&lt;/b&gt;", "</strong>")
    clean = re.sub(r"&lt;br\s*/?&gt;", "<br>", clean, flags=re.I)
    clean = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", clean)
    clean = clean.replace("\n", "<br>")
    return clean


def _clean_history(raw_history: Optional[list[dict[str, Any]]]) -> list[dict[str, str]]:
    """Sanitize & cap multi-turn chat history (last 16 messages) for conversational memory."""
    out: list[dict[str, str]] = []
    if not isinstance(raw_history, list):
        return out
    for item in raw_history[-16:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        txt = re.sub(r"<[^>]+>", " ", str(item.get("text") or item.get("content") or ""))
        txt = re.sub(r"\s+", " ", txt).strip()[:600]
        if txt:
            out.append({"role": role, "text": txt})
    return out


def _prepare_vision_image(image_bytes: Optional[bytes], image_mime: str = "") -> Optional[tuple[str, str]]:
    """Normalize & optionally downscale customer image so OpenAI/Gemini Vision reads receipts & screenshots fast."""
    if not image_bytes:
        return None
    mime = (image_mime or "image/jpeg").split(";")[0].strip().lower()
    raw = image_bytes
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(image_bytes))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        elif im.mode == "L":
            im = im.convert("RGB")
        max_side = 1280
        if max(im.size) > max_side or len(image_bytes) > 900_000 or mime not in ("image/jpeg", "image/png", "image/webp"):
            im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=84, optimize=True)
            raw = buf.getvalue()
            mime = "image/jpeg"
    except Exception:
        if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            mime = "image/jpeg"
    return base64.b64encode(raw).decode("ascii"), mime


async def _call_gemini(
    *,
    api_key: str,
    model: str,
    system_prompt: str,
    user_query: str,
    history: Optional[list[dict[str, str]]] = None,
    image_b64: Optional[str] = None,
    image_mime: Optional[str] = None,
) -> tuple[bool, str, str]:
    mdl = (model or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent?key={api_key}"
    contents: list[dict[str, Any]] = []
    for turn in (history or []):
        g_role = "model" if turn["role"] == "assistant" else "user"
        contents.append({"role": g_role, "parts": [{"text": turn["text"]}]})
    user_parts: list[dict[str, Any]] = [{"text": user_query}]
    if image_b64 and image_mime:
        user_parts.append({"inline_data": {"mime_type": image_mime, "data": image_b64}})
    contents.append({"role": "user", "parts": user_parts})

    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.45,
            "maxOutputTokens": 700,
            "responseMimeType": "application/json",
        },
    }
    try:
        async with aiohttp.ClientSession() as http:
            async with http.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=26 if image_b64 else 18)) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200:
                    err = (data.get("error", {}) or {}).get("message") if isinstance(data, dict) else f"HTTP {resp.status}"
                    return False, "", str(err or f"HTTP {resp.status}")[:220]
                cands = data.get("candidates") or []
                parts = (((cands[0] if cands else {}).get("content") or {}).get("parts") or [])
                out_text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                if not out_text:
                    return False, "", "Empty response from Gemini"
                return True, out_text, ""
    except Exception as exc:
        return False, "", str(exc)[:220]


async def _call_openai(
    *,
    api_key: str,
    model: str,
    system_prompt: str,
    user_query: str,
    history: Optional[list[dict[str, str]]] = None,
    image_b64: Optional[str] = None,
    image_mime: Optional[str] = None,
) -> tuple[bool, str, str]:
    mdl = (model or DEFAULT_OPENAI_MODEL).strip() or DEFAULT_OPENAI_MODEL
    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for turn in (history or []):
        messages.append({"role": turn["role"], "content": turn["text"]})
    if image_b64 and image_mime:
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_query},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{image_mime};base64,{image_b64}", "detail": "auto"},
                    },
                ],
            }
        )
    else:
        messages.append({"role": "user", "content": user_query})

    is_reasoning_or_nextgen = bool(re.match(r"^(?:o\d|gpt-[56789])", mdl, re.I))
    payload: dict[str, Any] = {
        "model": mdl,
        "max_completion_tokens": 1400,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }
    if not is_reasoning_or_nextgen:
        payload["temperature"] = 0.45

    try:
        async with aiohttp.ClientSession() as http:
            for attempt in range(2):
                async with http.post(url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=30 if image_b64 else 22)) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status == 200:
                        choices = data.get("choices") or []
                        msg = ((choices[0] if choices else {}).get("message") or {}).get("content") or ""
                        out_text = str(msg).strip()
                        if not out_text:
                            return False, "", "Empty response from OpenAI"
                        return True, out_text, ""

                    err = str((data.get("error", {}) or {}).get("message") if isinstance(data, dict) else f"HTTP {resp.status}")
                    # Auto-adapt on first retry if a specific model rejects temperature or response_format
                    if attempt == 0 and resp.status == 400:
                        err_low = err.lower()
                        changed = False
                        if "temperature" in err_low and "temperature" in payload:
                            payload.pop("temperature", None)
                            changed = True
                        if "response_format" in err_low and "response_format" in payload:
                            payload.pop("response_format", None)
                            changed = True
                        if changed:
                            continue
                    return False, "", err[:240]
        return False, "", "OpenAI request failed"
    except Exception as exc:
        return False, "", str(exc)[:240]


def builtin_assistant_reply(
    query: str,
    catalog: dict[str, Any],
    live_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Fast zero-cost local Jordanian matcher (also serves as seamless fallback if external AI times out)."""
    q = (query or "").strip()
    q_low = q.lower()
    settings = catalog["settings"]
    sym = settings.get("currency_symbol", "د.أ")
    products = [p for p in catalog["products"] if p["in_stock"]]
    ctx = live_context or {}

    # 1. Live Orders Lookup & Status Reporting (NEVER say "no permission"!)
    order_triggers = ("طلبي", "طلباتي", "الطلب", "اوردر", "أوردر", "اوردرات", "أوردرات", "اوردراتي", "أوردراتي", "حالة طلب", "avk-", "orders", "my order")
    if any(t in q_low for t in order_triggers):
        all_orders = list(ctx.get("looked_up_orders") or []) + list(ctx.get("orders") or [])
        seen_oids: set[str] = set()
        uniq_orders = []
        for o in all_orders:
            oid = o.get("order_id")
            if oid and oid not in seen_oids:
                seen_oids.add(oid)
                uniq_orders.append(o)
        if uniq_orders:
            lines = [f"📦 <strong>طلباتك المسجّلة في {settings['store_name']} ({len(uniq_orders)}):</strong>"]
            has_pending = False
            for o in uniq_orders[:5]:
                if o.get("status_code") == "pending_whatsapp":
                    has_pending = True
                lines.append(
                    f"• <strong>#{o['order_id']}</strong> — {o['product']} × {o['quantity']} "
                    f"(<strong>{float(o['total_jod']):.2f} {sym}</strong>) · {o['status_ar']}"
                )
            if has_pending:
                lines.append("💡 لإتمام أي طلب بانتظار الدفع، يمكنك إرفاق صورة الوصل هنا عبر زر 📎 أو التواصل معنا على واتساب مباشرة:")
            return {
                "reply": "<br>".join(lines),
                "products": [],
                "handoff_whatsapp": has_pending,
                "provider": "builtin",
            }
        return {
            "reply": (
                "حالياً ما في طلبات مسجّلة على هذا الجهاز 🥑.<br>"
                "إذا كنت عامل طلب من جهاز ثاني، ابعتلي <strong>رقم الطلب</strong> (مثل <strong>AVK-1228-5942</strong>) وبشيكلك عليه فوراً!"
            ),
            "products": [],
            "handoff_whatsapp": False,
            "provider": "builtin",
        }

    if _needs_whatsapp_handoff(q):
        return {
            "reply": (
                f"أبشر! بخصوص متابعة طلبك أو إرسال وصل التحويل أو أي مساعدة فنية، يمكنك إرفاق صورة الوصل مباشرة هنا عبر زر 📎 أو التواصل مع فريق <strong>{settings['store_name']}</strong> على واتساب ⚡:"
            ),
            "products": [],
            "handoff_whatsapp": True,
            "provider": "builtin",
        }

    if any(w in q_low for w in ("cliq", "كليك", "زين", "zain", "أورانج", "اورانج", "orange", "دفع", "احول", "تحويل", "كيف اشتري", "طريقة")):
        methods = " · ".join(m.get("label", "") for m in settings.get("payment_methods", []) if m.get("enabled", True))
        return {
            "reply": (
                f"طريقة الشراء في <strong>{settings['store_name']}</strong> سريعة جداً خلال 30 ثانية ⚡:<br>"
                f"1️⃣ اختر المنتج والكمية واضغط <strong>«شراء الآن عبر واتساب»</strong>.<br>"
                f"2️⃣ الدفع متاح محلياً عبر: <strong>{methods}</strong>.<br>"
                f"3️⃣ بعد التحويل مباشرة يتم التسليم الفوري على واتساب مع ضمان حسب الشروط 🛡️"
            ),
            "products": products[:2],
            "provider": "builtin",
        }

    if any(w in q_low for w in ("عرض", "عروض", "خصم", "فلاش", "سيل", "sale", "offer", "رخيص", "أرخص", "ارخص", "أوفر", "اوفر")):
        on_sale = [p for p in products if p["sale_percent"] > 0]
        picks = (sorted(on_sale, key=lambda x: x["sale_percent"], reverse=True)[:3] if on_sale else sorted(products, key=lambda x: x["price_jod"])[:3])
        msg = (
            f"🔥 عندنا حالياً <strong>{len(on_sale)} منتج عليها خصم فلاش سيل فعال</strong> بالأردن! هاي أقوى العروض المتوفرة الآن:"
            if on_sale
            else f"✨ هاي أوفر المنتجات المتوفرة للتسليم الفوري في <strong>{settings['store_name']}</strong> الآن:"
        )
        return {"reply": msg, "products": picks, "provider": "builtin"}

    keyword_map = {
        ("مونتاج", "فيديو", "فيديوهات", "تعديل", "capcut", "كاب كات", "video"): ("video", "capcut", "runway", "kling", "adobe"),
        ("كتابة", "بحث", "دراسة", "جامعة", "شات", "chatgpt", "gpt", "جبت", "ذكاء"): ("gpt", "gemini", "claude"),
        ("صوت", "تعليق", "موسيقى", "voice", "eleven"): ("voice", "elevenlabs", "suno"),
        ("تصميم", "صور", "فوتوشوب", "كانفا", "canva", "adobe", "midjourney"): ("adobe", "canva", "image"),
        ("برمجة", "كود", "cursor", "claude", "api", "deepseek", "grok"): ("cursor", "claude", "gpt"),
        ("vpn", "حجب", "سريع", "حماية"): ("vpn", "nordvpn"),
    }
    matched_prods = []
    for triggers, icon_keys in keyword_map.items():
        if any(t in q_low for t in triggers):
            matched_prods = [
                p for p in products
                if p["icon_key"] in icon_keys or any(t in (p["name"] + " " + p["subtitle"]).lower() for t in triggers)
            ]
            break

    if not matched_prods and q_low:
        tokens = [t for t in q_low.split() if len(t) >= 2]
        if tokens:
            scored = []
            for p in products:
                hay = f"{p['name']} {p['subtitle']} {p['description']}".lower()
                score = sum(1 for t in tokens if t in hay)
                if score > 0:
                    scored.append((score, p))
            scored.sort(key=lambda x: (-x[0], x[1]["price_jod"]))
            matched_prods = [p for _, p in scored[:3]]

    if matched_prods:
        top3 = sorted(matched_prods, key=lambda x: x["price_jod"])[:3]
        best = top3[0]
        return {
            "reply": (
                f"أفضل خيار مناسب إلك حالياً هو <strong>{best['name']}</strong> بسعر "
                f"<strong>{best['price_jod']:.2f} {sym}</strong> ({best.get('warranty_label', 'حسب الشروط')}) بتسليم فوري ⚡:"
            ),
            "products": top3,
            "provider": "builtin",
        }

    return {
        "reply": (
            f"أهلاً بك في <strong>{settings['store_name']} 🥑👑</strong>! عندنا <strong>{len(products)} منتج</strong> جاهز للتسليم الفوري بالدينار الأردني.<br>"
            "اكتبلي اسم البرنامج اللي بتدور عليه (مثل ChatGPT، CapCut، Gemini، Canva) أو اسألني عن الدفع بـ CliQ وبساعدك فوراً!"
        ),
        "products": products[:3],
        "provider": "builtin",
    }


async def answer_avoking_assistant(
    query: str,
    catalog: dict[str, Any],
    settings_row: WebStoreSettings,
    history: Optional[list[dict[str, Any]]] = None,
    live_context: Optional[dict[str, Any]] = None,
    image_bytes: Optional[bytes] = None,
    image_mime: str = "",
) -> dict[str, Any]:
    """Answer visitor text & image queries using Gemini or OpenAI Vision with full live web context."""
    provider = str(getattr(settings_row, "ai_provider", "builtin") or "builtin").strip().lower()
    raw_enc_key = getattr(settings_row, "ai_api_key_encrypted", None)
    api_key = decrypt_provider_secret(raw_enc_key).strip() if raw_enc_key else ""

    def _image_fallback() -> dict[str, Any]:
        return {
            "reply": (
                "✅ تم استلام صورتك بنجاح! وصلت مباشرة لفريق <strong>AvoKing</strong> وسنقوم بمراجعتها والرد عليك هنا خلال لحظات ⚡<br>"
                "ويمكنك أيضاً متابعتنا مباشرة عبر واتساب بالزر أدناه:"
            ),
            "products": [],
            "handoff_whatsapp": True,
            "provider": "builtin",
        }

    if provider not in ("gemini", "openai") or not api_key:
        if image_bytes and not (query or "").strip():
            return _image_fallback()
        return builtin_assistant_reply(query, catalog, live_context=live_context)

    sys_prompt = _build_grounded_system_prompt(
        catalog,
        getattr(settings_row, "ai_system_prompt", None),
        live_context=live_context,
    )
    model = str(getattr(settings_row, "ai_model", "") or "").strip()
    valid_by_id = {int(p["id"]): p for p in (catalog.get("products") or []) if p.get("in_stock")}
    clean_hist = _clean_history(history)

    prepared = _prepare_vision_image(image_bytes, image_mime) if image_bytes else None
    img_b64, img_m = prepared if prepared else (None, None)
    eff_query = (query or "").strip()
    if img_b64 and not eff_query:
        eff_query = "أرسل الزبون هذه الصورة بدون نص — افحص محتواها بدقة وأجب عليه بشكل مفيد ومختصر (سواء كانت وصل دفع أو لقطة منتج أو مشكلة تقنية)."
    elif img_b64:
        eff_query = f"رسالة الزبون مع الصورة المرفقة: {eff_query}"

    if provider == "gemini":
        ok, raw_out, err = await _call_gemini(
            api_key=api_key,
            model=model,
            system_prompt=sys_prompt,
            user_query=eff_query,
            history=clean_hist,
            image_b64=img_b64,
            image_mime=img_m,
        )
    else:
        ok, raw_out, err = await _call_openai(
            api_key=api_key,
            model=model,
            system_prompt=sys_prompt,
            user_query=eff_query,
            history=clean_hist,
            image_b64=img_b64,
            image_mime=img_m,
        )

    if not ok or not raw_out:
        logger.warning("AvoKing live AI (%s, vision=%s) failed, falling back: %s", provider, bool(img_b64), err)
        if img_b64:
            return _image_fallback()
        return builtin_assistant_reply(query, catalog, live_context=live_context)

    reply_html, picked_prods, handoff_flag, detected_name = _parse_ai_json(raw_out, valid_by_id)
    if not reply_html:
        if img_b64:
            return _image_fallback()
        return builtin_assistant_reply(query, catalog, live_context=live_context)
    handoff = bool(handoff_flag or _needs_whatsapp_handoff(query, reply_html))
    return {
        "reply": reply_html,
        "products": picked_prods,
        "handoff_whatsapp": handoff,
        "detected_name": detected_name,
        "provider": provider,
    }


def _builtin_chat_summary(
    messages: list[dict[str, Any]],
    customer_label: str,
    orders_info: list[dict[str, Any]],
) -> str:
    """Fast zero-cost extractive customer brief when external AI is not configured or unavailable."""
    cust_msgs = [str(m.get("text") or "").strip() for m in messages if m.get("sender_role") == "customer" and str(m.get("text") or "").strip()]
    img_cnt = sum(1 for m in messages if m.get("sender_role") == "customer" and m.get("media_type") == "image")
    joined = " ".join(cust_msgs).lower()

    brands = []
    for lbl, kws in (
        ("ChatGPT", ("chatgpt", "gpt", "شات")),
        ("Gemini", ("gemini", "جيمناي", "جيميني")),
        ("CapCut", ("capcut", "كاب كات", "كاب كت")),
        ("Canva", ("canva", "كانفا")),
        ("Claude", ("claude", "كلود")),
        ("Adobe", ("adobe", "أدوبي", "فوتوشوب")),
        ("Cursor", ("cursor", "كيرسر")),
        ("Gamma", ("gamma", "غاما")),
        ("Netflix", ("netflix", "نتفلكس")),
    ):
        if any(k in joined for k in kws):
            brands.append(lbl)

    intent_tags = []
    if any(w in joined for w in ("دفعت", "حولت", "وصل", "ايصال", "إيصال", "cliq", "كليك", "زين", "اورانج", "أورانج")):
        intent_tags.append("استفسار عن الدفع / وصل تحويل")
    if any(w in joined for w in ("مشكلة", "مشكله", "ما اشتغل", "لا يعمل", "توقف", "خربان", "ضمان")):
        intent_tags.append("مشكلة تقنية أو مطالبة ضمان")
    if any(w in joined for w in ("سعر", "بكم", "عرض", "خصم", "اشتراك", "فيه", "متوفر")):
        intent_tags.append("يبحث عن منتج أو سعر")
    if img_cnt:
        intent_tags.append(f"أرفق {img_cnt} صورة")

    lines = [f"👤 الزبون: {customer_label or 'زائر'} ({len(cust_msgs)} رسالة)"]
    if brands:
        lines.append(f"🎯 المنتجات المذكورة: {', '.join(brands[:4])}")
    if intent_tags:
        lines.append(f"📌 ملخص الحالة: {' · '.join(intent_tags)}")
    if orders_info:
        last_o = orders_info[0]
        lines.append(f"🧾 آخر طلب: #{last_o.get('public_id')} · {last_o.get('product_name')} ({last_o.get('status')})")
    if cust_msgs:
        last_q = cust_msgs[-1][:140]
        lines.append(f"💬 آخر رسالة: «{last_q}»")
    return "\n".join(lines)


async def summarize_avoking_chat(
    *,
    messages: list[dict[str, Any]],
    customer_label: str,
    orders_info: list[dict[str, Any]],
    settings_row: WebStoreSettings,
) -> str:
    """Generate a crisp 3-line Arabic support brief so Admin instantly understands the customer's story."""
    if not messages:
        return "لا توجد رسائل كافية بعد لتوليد ملخص."

    provider = str(getattr(settings_row, "ai_provider", "builtin") or "builtin").strip().lower()
    raw_enc_key = getattr(settings_row, "ai_api_key_encrypted", None)
    api_key = decrypt_provider_secret(raw_enc_key).strip() if raw_enc_key else ""

    if provider not in ("gemini", "openai") or not api_key:
        return _builtin_chat_summary(messages, customer_label, orders_info)

    transcript_lines = []
    for m in messages[-24:]:
        role = m.get("sender_role") or "customer"
        who = "الزبون" if role == "customer" else ("الدعم" if role == "admin" else "AI")
        txt = re.sub(r"<[^>]+>", " ", str(m.get("text") or "")).strip()
        if m.get("media_type") == "image":
            txt = f"[صورة مرفقة] {txt}".strip()
        elif m.get("media_type") == "audio":
            txt = f"[فويس صوتي] {txt}".strip()
        if txt:
            transcript_lines.append(f"{who}: {txt[:300]}")

    orders_str = ", ".join(
        f"#{o.get('public_id')} {o.get('product_name')} ({o.get('total_jod')} JOD, {o.get('status')})"
        for o in orders_info[:4]
    ) or "لا يوجد طلبات بعد"

    sys_prompt = (
        "أنت مساعد داخلي لمدير الدعم في متجر AvoKing الرقمي. "
        "لخّص محادثة الزبون التالية لمدير الدعم بالعربية بوضوح واختصار شديد في 3 إلى 4 نقاط قصيرة فقط، "
        "بصيغة JSON صالحة بهذا الشكل:\n"
        '{"summary": "👤 الزبون: ...\\n🎯 الطلب / المشكلة: ...\\n⚡ ما تم مع الـ AI: ...\\n✅ الخطوة المقترحة للدعم: ..."}\n'
        "كن دقيقاً ومختصراً جداً بحيث يفهم الأدمن القصة كاملة خلال ثانيتين قبل التدخل."
    )
    user_prompt = (
        f"اسم/تسمية الزبون الحالية: {customer_label}\n"
        f"طلباته الأخيرة: {orders_str}\n\n"
        f"نص المحادثة:\n" + "\n".join(transcript_lines)
    )
    model = str(getattr(settings_row, "ai_model", "") or "").strip()

    if provider == "gemini":
        ok, raw_out, _ = await _call_gemini(api_key=api_key, model=model, system_prompt=sys_prompt, user_query=user_prompt)
    else:
        ok, raw_out, _ = await _call_openai(api_key=api_key, model=model, system_prompt=sys_prompt, user_query=user_prompt)

    if ok and raw_out:
        try:
            fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw_out, flags=re.S | re.I)
            cand = fence.group(1) if fence else raw_out
            if not cand.startswith("{"):
                m = re.search(r"\{.*\}", cand, flags=re.S)
                if m:
                    cand = m.group(0)
            parsed = json.loads(cand)
            s_txt = str(parsed.get("summary") or "").strip()
            if s_txt:
                return s_txt[:1500]
        except Exception:
            clean_txt = raw_out.strip()
            if clean_txt and not clean_txt.startswith("{"):
                return clean_txt[:1500]

    return _builtin_chat_summary(messages, customer_label, orders_info)


async def test_avoking_ai_connection(
    *,
    provider: str,
    api_key: str,
    model: str,
    catalog: dict[str, Any],
    custom_prompt: Optional[str] = None,
) -> dict[str, Any]:
    prov = (provider or "builtin").strip().lower()
    if prov == "builtin":
        res = builtin_assistant_reply("شو أرخص اشتراك عندكم؟", catalog)
        return {"ok": True, "provider": "builtin", "reply": res["reply"]}
    if not api_key:
        return {"ok": False, "error": "يرجى إدخال مفتاح API أولاً"}

    sys_prompt = _build_grounded_system_prompt(catalog, custom_prompt)
    test_q = "مرحباً، شو أفضل اشتراك ذكاء اصطناعي عندكم حالياً وبكم بالدينار؟"
    if prov == "gemini":
        ok, raw_out, err = await _call_gemini(api_key=api_key, model=model, system_prompt=sys_prompt, user_query=test_q)
    elif prov == "openai":
        ok, raw_out, err = await _call_openai(api_key=api_key, model=model, system_prompt=sys_prompt, user_query=test_q)
    else:
        return {"ok": False, "error": "مزوّد الذكاء غير معروف"}

    if not ok:
        return {"ok": False, "error": err or "فشل الاتصال بالمزود"}

    valid_by_id = {int(p["id"]): p for p in (catalog.get("products") or []) if p.get("in_stock")}
    reply_html, picked, _, _ = _parse_ai_json(raw_out, valid_by_id)
    return {
        "ok": True,
        "provider": prov,
        "model": model or (DEFAULT_GEMINI_MODEL if prov == "gemini" else DEFAULT_OPENAI_MODEL),
        "reply": reply_html,
        "matched_products": len(picked),
    }
