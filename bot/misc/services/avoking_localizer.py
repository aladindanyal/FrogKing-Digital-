"""Smart Commercial Arabic Localizer & Title/Specs Splitter for AvoKing Jordan Store.

Turns verbose English supplier product names & descriptions into crisp, executive Arabic
storefront cards while strictly preserving official English brand names (ChatGPT, Gemini,
Claude, CapCut, Cursor, Gamma, iCloud+, Adobe, Canva, Grok, DeepSeek, Veo3, etc.).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

import aiohttp

logger = logging.getLogger(__name__)

_GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

# Ordered longest-first so multi-word brand names match before single words
_PROTECTED_BRANDS: list[str] = [
    "Adobe Creative Cloud", "Adobe Express", "Adobe Photoshop", "Adobe Premiere",
    "ChatGPT Business", "ChatGPT Plus", "ChatGPT Pro", "ChatGPT Team", "ChatGPT Go", "ChatGPT",
    "Gemini Team Premium", "Gemini AI Ultra", "Gemini AI Plus", "Gemini AI Pro", "Gemini Advanced",
    "Gemini Ultra", "Gemini Pro", "Gemini Plus", "Gemini API", "Gemini",
    "Google One", "Google AI", "Google Veo3", "Google Veo", "Veo3", "Veo 3",
    "Claude Max", "Claude Pro", "Claude API", "Claude",
    "CapCut Pro", "CapCut Teams", "CapCut",
    "Cursor Ultra", "Cursor Pro", "Cursor API", "Cursor",
    "GitHub Copilot", "GitHub", "Microsoft 365", "Office 365",
    "Codex Astra", "Codex", "OpenAI", "Anthropic",
    "Gamma Pro", "Gamma Plus", "Gamma",
    "SuperGrok", "Grok Plus", "Grok API", "Grok",
    "DeepSeek API", "DeepSeek",
    "Perplexity Pro", "Perplexity",
    "Midjourney Pro", "Midjourney",
    "ElevenLabs", "Eleven Labs",
    "Leonardo AI", "Leonardo",
    "Runway Pro", "Runway", "Kling AI", "Kling", "Hailuo", "Luma", "Pika", "HeyGen", "Suno Pro", "Suno", "Udio",
    "Canva Pro", "Canva", "Figma Pro", "Figma", "Notion Plus", "Notion", "Freepik", "Envato Elements", "Envato",
    "iCloud+", "iCloud", "Apple TV+", "Apple Music", "Apple One", "Apple",
    "NordVPN", "Surfshark", "ExpressVPN", "ProtonVPN", "VPN",
    "Netflix 4K", "Netflix", "Spotify Premium", "Spotify", "YouTube Premium", "YouTube", "Shahid VIP", "Disney+", "IPTV",
    "LinkedIn Premium", "LinkedIn", "Duolingo Super", "Duolingo", "Discord Nitro", "Discord",
    "Telegram Premium", "Telegram", "Shopify", "Antigravity", "Windsurf", "Lovable", "Bolt.new", "Manus AI", "Manus",
    "Kimi", "Sora", "NotebookLM", "Ideogram", "Flux", "Muse AI", "N8N", "Make.com",
    "GPT-5", "GPT-4o", "GPT-4", "GPT", "API", "CliQ", "OTP",
]

# Canonical brand-title extraction rules: (regex, clean_short_title)
_TITLE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bchatgpt\s*business\b", re.I), "ChatGPT Business"),
    (re.compile(r"\bchatgpt\s*team\b", re.I), "ChatGPT Team"),
    (re.compile(r"\bchatgpt\s*pro\b", re.I), "ChatGPT Pro"),
    (re.compile(r"\bchatgpt\s*plus\b", re.I), "ChatGPT Plus"),
    (re.compile(r"\bchatgpt\s*go\b", re.I), "ChatGPT Go"),
    (re.compile(r"\bcodex\s*astra\b", re.I), "Codex Astra API"),
    (re.compile(r"\bcodex\b.*\b(otp|number)\b|\b(otp|number)\b.*\bcodex\b", re.I), "Codex / GPT OTP"),
    (re.compile(r"\bchatgpt\b|\bopenai\b", re.I), "ChatGPT"),
    (re.compile(r"\bveo\s*3\b|\bveo3\b", re.I), "Google Veo3"),
    (re.compile(r"\bantigravity\b.*\bgemini\b|\bgemini\s*team\s*premium\b", re.I), "Gemini Team Premium"),
    (re.compile(r"\bgemini\s*(?:ai\s*)?ultra\b", re.I), "Gemini AI Ultra"),
    (re.compile(r"\bgemini\s*(?:ai\s*)?plus\b", re.I), "Gemini AI Plus"),
    (re.compile(r"\bgemini\s*(?:ai\s*)?pro\b|\bgemini\s*advanced\b", re.I), "Gemini AI Pro"),
    (re.compile(r"\bgemini\s*api\b", re.I), "Gemini API"),
    (re.compile(r"\bgemini\b", re.I), "Google Gemini"),
    (re.compile(r"\bclaude\s*api\b", re.I), "Claude API"),
    (re.compile(r"\bclaude\s*max\b", re.I), "Claude Max"),
    (re.compile(r"\bclaude\s*pro\b", re.I), "Claude Pro"),
    (re.compile(r"\bclaude\b", re.I), "Claude AI"),
    (re.compile(r"\bcapcut\s*pro\b", re.I), "CapCut Pro"),
    (re.compile(r"\bcapcut\b", re.I), "CapCut"),
    (re.compile(r"\bcursor\s*api\b|\bapi\s*cursor\b", re.I), "Cursor Pro API"),
    (re.compile(r"\bcursor\s*ultra\b", re.I), "Cursor Ultra"),
    (re.compile(r"\bcursor\s*pro\b", re.I), "Cursor Pro"),
    (re.compile(r"\bcursor\b", re.I), "Cursor AI"),
    (re.compile(r"\bgamma\s*pro\b", re.I), "Gamma Pro"),
    (re.compile(r"\bgamma\b", re.I), "Gamma AI"),
    (re.compile(r"\bicloud\+?\b.*\b(\d+\s*tb|\d+\s*gb)\b|\b(\d+\s*tb|\d+\s*gb)\b.*\bicloud\b", re.I), "iCloud+"),
    (re.compile(r"\bicloud\b", re.I), "iCloud+"),
    (re.compile(r"\bgrok\s*api\b", re.I), "Grok API"),
    (re.compile(r"\bsuper\s*grok\b", re.I), "SuperGrok"),
    (re.compile(r"\bgrok\s*plus\b", re.I), "Grok Plus"),
    (re.compile(r"\bgrok\b", re.I), "Grok AI"),
    (re.compile(r"\bdeepseek\s*api\b", re.I), "DeepSeek API"),
    (re.compile(r"\bdeepseek\b", re.I), "DeepSeek AI"),
    (re.compile(r"\bperplexity\s*pro\b", re.I), "Perplexity Pro"),
    (re.compile(r"\bperplexity\b", re.I), "Perplexity AI"),
    (re.compile(r"\bmidjourney\b", re.I), "Midjourney"),
    (re.compile(r"\beleven\s*labs?\b", re.I), "ElevenLabs"),
    (re.compile(r"\badobe\s*creative\s*cloud\b", re.I), "Adobe Creative Cloud"),
    (re.compile(r"\badobe\s*express\b", re.I), "Adobe Express"),
    (re.compile(r"\badobe\b", re.I), "Adobe"),
    (re.compile(r"\bcanva\s*pro\b", re.I), "Canva Pro"),
    (re.compile(r"\bcanva\b", re.I), "Canva"),
    (re.compile(r"\bfigma\b", re.I), "Figma Pro"),
    (re.compile(r"\bnotion\b", re.I), "Notion Plus"),
    (re.compile(r"\bnord\s*vpn\b", re.I), "NordVPN"),
    (re.compile(r"\bsurfshark\b", re.I), "Surfshark VPN"),
    (re.compile(r"\bexpress\s*vpn\b", re.I), "ExpressVPN"),
    (re.compile(r"\bnetflix\b", re.I), "Netflix 4K"),
    (re.compile(r"\bspotify\b", re.I), "Spotify Premium"),
    (re.compile(r"\byoutube\b", re.I), "YouTube Premium"),
    (re.compile(r"\bgithub\s*copilot\b", re.I), "GitHub Copilot"),
    (re.compile(r"\bgithub\b", re.I), "GitHub Pro"),
    (re.compile(r"\brunway\b", re.I), "Runway AI"),
    (re.compile(r"\bkling\b", re.I), "Kling AI"),
    (re.compile(r"\bsuno\b", re.I), "Suno Pro"),
    (re.compile(r"\bheygen\b", re.I), "HeyGen AI"),
    (re.compile(r"\bleonardo\b", re.I), "Leonardo AI"),
    (re.compile(r"\bfreepik\b", re.I), "Freepik Premium"),
    (re.compile(r"\benvato\b", re.I), "Envato Elements"),
    (re.compile(r"\bduolingo\b", re.I), "Duolingo Super"),
    (re.compile(r"\blinkedin\b", re.I), "LinkedIn Premium"),
    (re.compile(r"\bdiscord\b", re.I), "Discord Nitro"),
    (re.compile(r"\btelegram\b", re.I), "Telegram Premium"),
    (re.compile(r"\bwindsurf\b", re.I), "Windsurf Pro"),
    (re.compile(r"\blovable\b", re.I), "Lovable Pro"),
    (re.compile(r"\bmanus\b", re.I), "Manus AI"),
    (re.compile(r"\bmuse\s*ai\b", re.I), "Muse AI"),
    (re.compile(r"\bmicrosoft\s*365\b|\boffice\s*365\b", re.I), "Microsoft 365"),
]

_EMOJI_STRIP_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf]+")


def _clean_noise(s: str) -> str:
    txt = _EMOJI_STRIP_RE.sub(" ", s or "")
    txt = re.sub(r"\[(?:cdk|nw|new|hot|vip|fast)\]", " ", txt, flags=re.I)
    txt = re.sub(r"\((?:nw|new|hot)\)", " ", txt, flags=re.I)
    txt = re.sub(r"\s+", " ", txt).strip(" -–—|·/")
    return txt


def _ar_hours(n: int) -> str:
    if n == 1:
        return "ساعة واحدة"
    if n == 2:
        return "ساعتين"
    if 3 <= n <= 10:
        return f"{n} ساعات"
    return f"{n} ساعة"


def _ar_days(n: int) -> str:
    if n == 1:
        return "يوم واحد"
    if n == 2:
        return "يومين"
    if 3 <= n <= 10:
        return f"{n} أيام"
    return f"{n} يوم"


def _ar_months(n: int) -> str:
    if n == 1:
        return "شهر واحد"
    if n == 2:
        return "شهرين"
    if 3 <= n <= 10:
        return f"{n} أشهر"
    return f"{n} شهر"


def _ar_years(n: int) -> str:
    if n == 1:
        return "سنة كاملة"
    if n == 2:
        return "سنتين"
    if 3 <= n <= 10:
        return f"{n} سنوات"
    return f"{n} سنة"


def extract_warranty_label(raw_name: str, subtitle: str = "", description: str = "") -> str:
    """Extract a clean, accurate Arabic warranty duration label from product name, subtitle, or description."""
    for chunk in (raw_name or "", subtitle or "", description or ""):
        txt = _clean_noise(chunk)
        if not txt:
            continue

        if re.search(r"\bno\s*warran|\bwithout\s*warran|بدون\s*ضمان|بلا\s*ضمان|لا\s*يوجد\s*ضمان", txt, re.I):
            return "بدون ضمان"

        if m := re.search(r"\bw(\d+)d\b", txt, re.I):
            return f"ضمان {_ar_days(int(m.group(1)))}"
        if m := re.search(r"\b(\d+)\s*(?:d|day|days)\s*warran|warran\w*\s*[:\-]?\s*(\d+)\s*(?:d|day|days)\b", txt, re.I):
            return f"ضمان {_ar_days(int(m.group(1) or m.group(2)))}"
        if m := re.search(r"ضمان\s*[:\-]?\s*(\d+)\s*(?:يوم|أيام|ايام)", txt):
            return f"ضمان {_ar_days(int(m.group(1)))}"

        if m := re.search(r"\b(\d+)\s*(?:h|hr|hrs|hour|hours)\s*warran|warran\w*\s*[:\-]?\s*(\d+)\s*(?:h|hr|hrs|hour|hours)\b", txt, re.I):
            return f"ضمان {_ar_hours(int(m.group(1) or m.group(2)))}"
        if m := re.search(r"ضمان\s*[:\-]?\s*(\d+)\s*(?:ساعة|ساعات|ساعه)", txt):
            return f"ضمان {_ar_hours(int(m.group(1)))}"

        if m := re.search(r"\b(\d+)\s*(?:m|mo|month|months)\s*warran|warran\w*\s*[:\-]?\s*(\d+)\s*(?:m|mo|month|months)\b", txt, re.I):
            return f"ضمان {_ar_months(int(m.group(1) or m.group(2)))}"
        if m := re.search(r"ضمان\s*[:\-]?\s*(\d+)\s*(?:شهر|أشهر|اشهر)", txt):
            return f"ضمان {_ar_months(int(m.group(1)))}"

        if m := re.search(r"\b(\d+)\s*(?:y|yr|year|years)\s*warran|warran\w*\s*[:\-]?\s*(\d+)\s*(?:y|yr|year|years)\b", txt, re.I):
            return f"ضمان {_ar_years(int(m.group(1) or m.group(2)))}"
        if m := re.search(r"ضمان\s*[:\-]?\s*(\d+)\s*(?:سنة|سنوات|سنه)", txt):
            return f"ضمان {_ar_years(int(m.group(1)))}"

        if re.search(r"\b(?:full|lifetime)\s*warran|ضمان\s*كامل|ضمان\s*طوال|ضمان\s*مدى\s*الحياة", txt, re.I):
            return "ضمان كامل"
        if re.search(r"ضمان\s*(?:شهرين)", txt):
            return "ضمان شهرين"
        if re.search(r"ضمان\s*(?:شهر\s*واحد|شهر)", txt):
            return "ضمان شهر واحد"
        if re.search(r"ضمان\s*(?:يومين)", txt):
            return "ضمان يومين"
        if re.search(r"ضمان\s*(?:يوم\s*واحد|يوم)", txt):
            return "ضمان يوم واحد"
        if re.search(r"ضمان\s*(?:أسبوع|اسبوع)", txt):
            return "ضمان 7 أيام"
        if re.search(r"ضمان\s*(?:سنة|سنه)", txt):
            return "ضمان سنة كاملة"

    return "حسب شروط المنتج"


def smart_split_product_name(raw_name: str) -> tuple[str, str]:
    """Split a long supplier product title into (short_brand_title, clean_arabic_specs_subtitle).

    Example:
      'Veo3 45K Credits (W25D)' -> ('Google Veo3', '45K كريدت · ضمان 25 يوم')
      'Gemini AI Plus 12M (Card Needed)' -> ('Gemini AI Plus', '12 شهر · يتطلب بطاقة تفعيل')
      'ICLOUD SLOT 2TB – 12 Months full warranty' -> ('iCloud+ 2TB', '12 شهر · تفعيل على إيميلك · ضمان كامل')
    """
    cleaned = _clean_noise(raw_name)
    if not cleaned:
        return raw_name.strip()[:60], "تسليم فوري"

    # 1. Extract crisp short brand title
    title = ""
    for pat, label in _TITLE_RULES:
        m = pat.search(cleaned)
        if m:
            title = label
            # Append storage tier directly onto iCloud+ (e.g. iCloud+ 2TB)
            if label == "iCloud+":
                st = re.search(r"\b(\d+\s*(?:TB|GB))\b", cleaned, re.I)
                if st:
                    title = f"iCloud+ {st.group(1).upper().replace(' ', '')}"
            break

    # Fallback: take concise clean part before parentheses / dashes / warranty specs
    if not title:
        base = re.split(r"\(|—|–|\b(?:warranty|full|month|months|year|years|day|days|\d+m|\d+d)\b", cleaned, maxsplit=1, flags=re.I)[0]
        base = base.strip(" -–—|·/")
        title = base[:42] if len(base) >= 3 else cleaned[:42]

    # 2. Extract structured Arabic specs for Line 2 Subtitle
    specs: list[str] = []

    # Storage (if not already in title)
    st_m = re.search(r"\b(\d+\s*(?:TB|GB))\b", cleaned, re.I)
    if st_m and st_m.group(1).upper().replace(" ", "") not in title.upper():
        specs.append(f"مساحة {st_m.group(1).upper().replace(' ', '')}")

    # Credits / Tokens / Dollar API Balance
    cred_m = re.search(r"\b(\d+(?:[.,]\d+)?\s*[kKmMbB]?)\s*(?:credits?|credit|tokens?|token)\b", cleaned, re.I)
    if cred_m:
        val = cred_m.group(1).upper().replace(" ", "")
        unit = "توكن" if "token" in cred_m.group(0).lower() else "كريدت"
        specs.append(f"{val} {unit}")

    bonus_m = re.search(r"bonus\s*(\d+(?:[.,]\d+)?\s*[kKmM]?)", cleaned, re.I)
    if bonus_m:
        specs.append(f"بونص {bonus_m.group(1).upper().replace(' ', '')}")

    usd_m = re.search(r"\$(\d+(?:[.,]\d+)?)", cleaned)
    if usd_m:
        specs.append(f"رصيد ${usd_m.group(1)}")

    # Duration
    dur = ""
    if re.search(r"\blifetime\b", cleaned, re.I):
        dur = "مدى الحياة"
    elif m_yr := re.search(r"\b(\d+)\s*(?:years?|yr|y)\b", cleaned, re.I):
        n = int(m_yr.group(1))
        dur = "سنة كاملة" if n == 1 else (f"سنتين" if n == 2 else f"{n} سنوات")
    elif m_rng := re.search(r"\b(\d+)\s*[-–]\s*(\d+)\s*(?:months?|m)\b", cleaned, re.I):
        dur = f"{m_rng.group(1)}–{m_rng.group(2)} أشهر"
    elif m_mo := re.search(r"\b(\d+)\s*(?:months?|month|mo|m)\b", cleaned, re.I):
        n = int(m_mo.group(1))
        if n == 12:
            dur = "12 شهر (سنة)"
        elif n == 1:
            dur = "شهر واحد"
        elif n == 2:
            dur = "شهرين"
        elif 3 <= n <= 10:
            dur = f"{n} أشهر"
        else:
            dur = f"{n} شهر"
    elif m_dy := re.search(r"\b(\d+)\s*(?:days?|day|d)\b(?!\s*w)", cleaned, re.I):
        # Avoid matching warranty W25D as duration
        if not re.search(rf"w{m_dy.group(1)}d", cleaned, re.I):
            n = int(m_dy.group(1))
            dur = "يوم واحد" if n == 1 else (f"{n} أيام" if n <= 10 else f"{n} يوم")
    if dur:
        specs.append(dur)

    # Account / Delivery Type
    if re.search(r"\bprivate\s*seat\b", cleaned, re.I):
        specs.append("مقعد خاص")
    elif re.search(r"\bprivate\b", cleaned, re.I):
        specs.append("حساب خاص")
    elif re.search(r"\b(?:slot|invite|upgrade|own\s*email)\b", cleaned, re.I):
        specs.append("تفعيل على إيميلك")
    elif re.search(r"\bshared\b", cleaned, re.I):
        specs.append("حساب مشترك")
    elif re.search(r"\b(?:redeem|cdk|key|voucher)\b", cleaned, re.I):
        specs.append("كود تفعيل فوري")

    # Card needed
    if re.search(r"\bcard\s*needed\b", cleaned, re.I):
        specs.append("يتطلب بطاقة تفعيل")

    # Warranty (proper Arabic plural grammar!)
    w_lbl = extract_warranty_label(cleaned)
    if w_lbl != "حسب شروط المنتج":
        specs.append(w_lbl)

    # Tier multiplier like 5x / 20x
    if m_x := re.search(r"\b(\d+x)\b", cleaned, re.I):
        if m_x.group(1).lower() not in title.lower():
            specs.append(f"باقة {m_x.group(1)}")

    subtitle = " · ".join(dict.fromkeys(specs)) if specs else "تسليم رقمي فوري"
    return title, subtitle


def _mask_brands(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Replace official English brand names with numeric placeholders so Google Translate never mangles them."""
    placeholders: list[tuple[str, str]] = []
    masked = text
    for brand in _PROTECTED_BRANDS:
        pat = re.compile(rf"(?<!\w){re.escape(brand)}(?!\w)", re.I)
        if pat.search(masked):
            token = f"AVKBR{len(placeholders)}END"
            # Preserve canonical brand casing
            masked = pat.sub(token, masked)
            placeholders.append((token, brand))
    return masked, placeholders


def _unmask_brands(text: str, placeholders: list[tuple[str, str]]) -> str:
    out = text
    for token, brand in placeholders:
        out = re.sub(re.escape(token), brand, out, flags=re.I)
    # Natural Arabic polish fixes
    out = re.sub(r"\s+", " ", out).strip()
    return out


async def translate_to_natural_arabic(
    text: str,
    session: aiohttp.ClientSession,
    sem: asyncio.Semaphore,
) -> str:
    """Translate English product description into natural Arabic while keeping all English brand names intact."""
    clean = (text or "").strip()
    if not clean:
        return ""
    # Skip translation if already predominantly Arabic
    ar_chars = sum(1 for ch in clean if "\u0600" <= ch <= "\u06FF")
    latin_chars = sum(1 for ch in clean if "a" <= ch.lower() <= "z")
    if ar_chars > latin_chars and ar_chars >= 12:
        return clean

    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()][:18]
    joined = "\n".join(lines)[:1800]
    masked, placeholders = _mask_brands(joined)

    async with sem:
        try:
            async with session.get(
                _GOOGLE_TRANSLATE_URL,
                params={"client": "gtx", "sl": "auto", "tl": "ar", "dt": "t", "q": masked},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    return clean
                data = await resp.json(content_type=None)
                if isinstance(data, list) and data and isinstance(data[0], list):
                    translated = "".join(
                        str(chunk[0]) for chunk in data[0] if isinstance(chunk, list) and chunk and chunk[0]
                    )
                    # Preserve line breaks cleanly
                    restored_lines = [_unmask_brands(ln, placeholders) for ln in translated.splitlines() if ln.strip()]
                    return "\n".join(restored_lines)
        except Exception as exc:
            logger.warning("AvoKing Arabic localization translate error: %s", exc)
    return clean
