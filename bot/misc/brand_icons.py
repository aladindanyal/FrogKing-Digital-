"""Automatic Brand Custom-Emoji Matcher powered by Telegram pack `namlc1Emoji`.

Maps product and category names (English & Arabic aliases) to visually verified
Telegram Premium `icon_custom_emoji_id` values so imported supplier products,
synced items, and new categories automatically display official brand logos.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import select

BRAND_EMOJI_PACK_NAME = "namlc1Emoji"

# Ordered from most specific to broader so specific sub-brands (e.g. Prime Video,
# GitHub Copilot, Outlook, PIA VPN) always match before broader brands (Amazon,
# Microsoft, Proxy, Email).
# Tuple format: (brand_label, custom_emoji_id, keywords_tuple, prefix_only)
# When prefix_only=True, keyword must appear at the start of the text (after optional
# leading symbols/whitespace) so phrases like "Canva Pro on your Gmail" don't wrongly
# receive a generic mail icon.
DEFAULT_BRAND_ICON_RULES: list[tuple[str, str, tuple[str, ...], bool]] = [
    # --- Flagship AI Models & Assistants ---
    (
        "ChatGPT / OpenAI",
        "6134246530380472478",  # #89 rounded OpenAI knot
        (
            "chatgpt", "chat gpt", "openai", "open ai",
            "gpt-4o", "gpt4o", "gpt-4", "gpt4", "gpt-5", "gpt5",
            "gpt plus", "gpt pro", "gpt team", "gpt business", "gpt go", "gpt edu",
            "codex", "sora",
            "شات جي بي تي", "تشات جي بي تي", "اوبن اي اي",
        ),
        False,
    ),
    (
        "Claude",
        "6174520215376763867",  # #0 Claude terracotta starburst
        ("claude", "anthropic", "كلود"),
        False,
    ),
    (
        "Google Gemini",
        "6195052993730062178",  # #128 Gemini crisp 4-point star
        (
            "gemini", "google ai", "google one", "veo3", "veo 3", "veo",
            "notebooklm", "notebook lm", "google ultra", "google pro",
            "جيميناي", "جيميني", "قوقل اي اي", "جوجل اي اي",
        ),
        False,
    ),
    (
        "Antigravity",
        "6178962311072456422",  # #3 Antigravity rainbow arch
        ("antigravity", "anti-gravity", "anti gravity", "انتي جرافيتي"),
        False,
    ),
    (
        "Cursor",
        "6273793612715138423",  # #17 Cursor 3D cube
        ("cursor", "كيرسر"),
        False,
    ),
    (
        "Grok / xAI",
        "6179337489350663129",  # #10 Grok slashed ring
        ("grok", "supergrok", "super grok", "xai", "جروك", "غروك"),
        False,
    ),
    (
        "Perplexity",
        "6174854857753631984",  # #6 Perplexity prism
        ("perplexity", "بيربلكستي", "بيربليكسيتي"),
        False,
    ),
    (
        "DeepSeek",
        "6057569608821384517",  # #45 DeepSeek blue whale
        ("deepseek", "deep seek", "ديب سيك"),
        False,
    ),
    (
        "Qwen",
        "6059962850498061099",  # #46 Qwen purple 6-star
        ("qwen", "كوين"),
        False,
    ),
    (
        "Kimi AI",
        "6255849832057938589",  # #135 Kimi K + blue droplet
        ("kimi", "moonshot", "كيمي"),
        False,
    ),
    (
        "Z.ai / GLM",
        "6291558568114004186",  # #141 Z.ai geometric Z
        ("z.ai", "zhipu", "glm-4", "glm4", "chatglm"),
        False,
    ),

    # --- AI Video, Audio, Image & App Builders ---
    (
        "Lovable",
        "6104729848675050039",  # #22 Lovable gradient heart
        ("lovable",),
        False,
    ),
    (
        "Replit",
        "6105050957609968229",  # #24 Replit 3 orange squares
        ("replit",),
        False,
    ),
    (
        "Suno",
        "6174584936238947057",  # #4 Suno orange circle
        ("suno", "سونو"),
        False,
    ),
    (
        "ElevenLabs",
        "6219689196722854904",  # #13 ElevenLabs ||
        ("elevenlabs", "eleven labs", "11labs", "اليفن لابز"),
        False,
    ),
    (
        "Kling AI",
        "6177161027558316737",  # #7 Kling interlocking rings
        ("kling", "كلينج"),
        False,
    ),
    (
        "Runway",
        "6298810706292645760",  # #35 Runway outlined R
        ("runway", "runwayml", "رن واي"),
        False,
    ),
    (
        "HeyGen",
        "6318628415540829579",  # #18 HeyGen geometric diamond
        ("heygen", "hey gen"),
        False,
    ),
    (
        "Higgsfield",
        "6201889194390855235",  # #11 Higgsfield lime squiggle
        ("higgsfield", "higgfield"),
        False,
    ),
    (
        "Krea AI",
        "6321094100430905243",  # #20 Krea KR&A
        ("krea",),
        False,
    ),
    (
        "MiniMax / Hailuo",
        "6320826657112333009",  # #21 MiniMax red waves
        ("minimax", "mini max", "hailuo"),
        False,
    ),
    (
        "OpenArt",
        "6107275003344985788",  # #23 OpenArt black infinity
        ("openart", "open art"),
        False,
    ),
    (
        "Leonardo AI",
        "6133975818591805751",  # #27 Leonardo neon portrait
        ("leonardo", "ليوناردو"),
        False,
    ),
    (
        "GenSpark",
        "6082309311936079345",  # #48 GenSpark double sparkle
        ("genspark", "gen spark"),
        False,
    ),
    (
        "Gamma",
        "6082663389039961048",  # #49 Gamma blue G
        ("gamma", "جاما"),
        False,
    ),
    (
        "Seedance",
        "6082445539708773419",  # #50 Seedance
        ("seedance",),
        False,
    ),
    (
        "Muse AI",
        "6217495168514269020",  # #133 Muse AI blue cursive m
        ("muse ai", "museai", "muse"),
        False,
    ),
    (
        "Granola",
        "6131964704450420501",  # #68 Granola olive spiral G
        ("granola",),
        False,
    ),
    (
        "ChatPRD",
        "6133957217088446991",  # #64 ChatPRD
        ("chatprd",),
        False,
    ),
    (
        "Wispr Flow",
        "6131833836796912125",  # #87 Wispr Flow waveform
        ("wispr",),
        False,
    ),

    # --- Design, Dev, Cloud & Productivity ---
    (
        "Freepik",
        "6174771823150900241",  # #1 Freepik blue robot
        ("freepik", "فري بيك"),
        False,
    ),
    (
        "Figma",
        "6127461826377556681",  # #58 Figma F
        ("figma", "فيجما"),
        False,
    ),
    (
        "Framer",
        "6132084014346937681",  # #67 Framer white F
        ("framer",),
        False,
    ),
    (
        "Notion",
        "6129603885481860870",  # #57 Notion cube N
        ("notion", "نوشن"),
        False,
    ),
    (
        "Mobbin",
        "6131674493510231476",  # #76 Mobbin M
        ("mobbin",),
        False,
    ),
    (
        "Linear",
        "6134000510358789940",  # #74 Linear striped circle
        ("linear",),
        False,
    ),
    (
        "n8n",
        "6133957427541843855",  # #77 n8n pink nodes
        ("n8n",),
        False,
    ),
    (
        "PostHog",
        "6133923175177657835",  # #79 PostHog hedgehog
        ("posthog", "post hog"),
        False,
    ),
    (
        "Railway",
        "6131830684290916405",  # #81 Railway train circle
        ("railway",),
        False,
    ),
    (
        "Resend",
        "6131870047666185981",  # #82 Resend bold R
        ("resend",),
        False,
    ),
    (
        "Supabase",
        "6132184989028064930",  # #84 Supabase green bolt
        ("supabase",),
        False,
    ),
    (
        "Intercom",
        "6131688112851529046",  # #71 Intercom bars + smile
        ("intercom",),
        False,
    ),
    (
        "GitHub",
        "6174942634000259831",  # #5 GitHub Octocat
        ("github", "جيت هب", "جيتهاب"),
        False,
    ),
    (
        "AWS",
        "6165430625764386697",  # #113 AWS smile
        ("aws", "amazon web services"),
        False,
    ),
    (
        "Hostinger",
        "6131816893150929122",  # #70 Hostinger purple H
        ("hostinger", "هوستنجر"),
        False,
    ),
    (
        "AutoDesk",
        "6305045014531548800",  # #38 AutoDesk folded A
        ("autodesk", "autocad", "revit", "3ds max", "اوتوكاد", "اوتوديسك"),
        False,
    ),
    (
        "Outlook / Hotmail",
        "6127473392724485480",  # #56 Outlook blue envelope
        ("outlook", "hotmail", "اوتلوك"),
        False,
    ),
    (
        "Microsoft 365 / Copilot",
        "6129626739002843705",  # #62 Microsoft 365 Copilot ribbon
        (
            "microsoft 365", "office 365", "office365", "m365",
            "copilot", "onedrive", "مايكروسوفت 365", "اوفيس",
        ),
        False,
    ),
    (
        "Windows / Microsoft",
        "6168220185548301591",  # #121 Windows 4 blue panes
        ("windows", "microsoft", "win10", "win11", "win 10", "win 11", "ويندوز", "مايكروسوفت"),
        False,
    ),

    # --- Learning, Writing & Photo/Video Editing ---
    (
        "Grammarly",
        "6145718546941878479",  # #100 Grammarly teal G
        ("grammarly", "جرامرلي"),
        False,
    ),
    (
        "Duolingo",
        "6127504264949408331",  # #60 Super Duolingo owl
        ("duolingo", "ديولينجو", "دولينجو"),
        False,
    ),
    (
        "ELSA Speak",
        "6145211659196572254",  # #98 ELSA blue cursive e
        ("elsa speak", "elsa"),
        False,
    ),
    (
        "Quizlet",
        "6127454473393547001",  # #63 Quizlet blue Q
        ("quizlet", "كويزلت"),
        False,
    ),
    (
        "Kahoot",
        "6129601746588149417",  # #54 Kahoot purple K!
        ("kahoot", "كاهوت"),
        False,
    ),
    (
        "Udemy",
        "6165898059940111443",  # #110 Udemy u^
        ("udemy", "يوديمي"),
        False,
    ),
    (
        "Skillshare",
        "6165884462073652000",  # #117 Skillshare SK.
        ("skillshare", "skill share"),
        False,
    ),
    (
        "Coursera",
        "6334315444287053425",  # #143 Coursera blue circle C
        ("coursera", "كورسيرا"),
        False,
    ),
    (
        "iLovePDF",
        "6206155660283879718",  # #131 I ❤️ PDF
        ("ilovepdf", "i love pdf"),
        False,
    ),
    (
        "Photoroom",
        "6165433627946524386",  # #115 Photoroom purple P
        ("photoroom", "photo room"),
        False,
    ),
    (
        "Meitu",
        "6177045544477662408",  # #2 Meitu pink MT
        ("meitu",),
        False,
    ),
    (
        "Alight Motion",
        "6287057966373805879",  # #136 Alight Motion mint swirl
        ("alight motion", "alightmotion"),
        False,
    ),

    # --- VPN, Privacy, Proxy & Servers ---
    (
        "NordVPN",
        "6174491980261763426",  # #8 NordVPN blue mountain
        ("nordvpn", "nord vpn", "نورد في بي ان"),
        False,
    ),
    (
        "Surfshark",
        "6176797656145206338",  # #9 Surfshark teal S
        ("surfshark", "surf shark", "سيرف شارك"),
        False,
    ),
    (
        "PIA VPN",
        "6165629628779078054",  # #111 PIA green smiley padlock
        ("pia vpn", "piavpn", "private internet access"),
        False,
    ),
    (
        "Hotspot Shield",
        "6165844995619170591",  # #119 Hotspot Shield blue shield
        ("hotspot shield", "hotspotshield"),
        False,
    ),
    (
        "Norton",
        "6165429852670272977",  # #116 Norton yellow checkmark
        ("norton", "نورتون"),
        False,
    ),
    (
        "GPM Login",
        "6165960702038122420",  # #104 GPM Login detective
        ("gpm login", "gpmlogin", "gpm"),
        False,
    ),
    (
        "Proxy / IP",
        "6167910724564690649",  # #114 IP green arc
        ("proxy", "9proxy", "iproyal", "ipvanish", "residential ip", "pia s5", "بروكسي"),
        False,
    ),
    (
        "VPS / Server",
        "6165752086886622991",  # #112 Blue server racks
        ("vps", "rdp", "cloud server", "سيرفر"),
        False,
    ),

    # --- Streaming, Social & Gaming ---
    (
        "YouTube",
        "6167826551795623178",  # #109 YouTube red play circle
        ("youtube", "yt premium", "yt music", "يوتيوب"),
        False,
    ),
    (
        "Prime Video",
        "6287362625583981184",  # #137 Prime Video blue square
        ("prime video", "amazon prime video", "برايم فيديو"),
        False,
    ),
    (
        "Amazon Prime",
        "6203797504195044333",  # #132 Amazon Prime white square
        ("amazon prime", "amazon", "امازون"),
        False,
    ),
    (
        "iQIYI",
        "6165677491894624269",  # #108 iQIYI green square
        ("iqiyi",),
        False,
    ),
    (
        "Youku",
        "6174919776184311543",  # #124 Youku
        ("youku",),
        False,
    ),
    (
        "DramaLand",
        "6195079369124224749",  # #127 DramaLand
        ("dramaland", "drama land"),
        False,
    ),
    (
        "Telegram",
        "6221761539918013737",  # #16 Telegram blue plane
        ("telegram", "تلغرام", "تيليجرام", "تليجرام"),
        False,
    ),
    (
        "Facebook",
        "6129932218551771624",  # #59 Facebook blue f
        ("facebook", "فيسبوك"),
        False,
    ),
    (
        "Meta",
        "6228911135752463657",  # #134 Meta blue infinity
        ("meta verified", "meta ai", "meta"),
        False,
    ),
    (
        "Reddit",
        "6107391478563086567",  # #52 Reddit Snoo
        ("reddit", "ريدت"),
        False,
    ),
    (
        "Snapchat",
        "6134417714891989288",  # #83 Snapchat ghost
        ("snapchat", "سناب شات", "سناب"),
        False,
    ),
    (
        "Roblox",
        "6129532198182723368",  # #61 Roblox blue square
        ("roblox", "robux", "روبلوكس"),
        False,
    ),
    (
        "Xbox",
        "6116431787720712232",  # #26 Xbox green sphere
        ("xbox", "game pass", "gamepass", "اكس بوكس"),
        False,
    ),

    # --- Crypto & Finance ---
    (
        "Binance",
        "6314536973860084922",  # #40 Binance gold circle
        ("binance", "بينانس"),
        False,
    ),
    (
        "Bybit",
        "6222054637076226262",  # #14 Bybit
        ("bybit", "بايبت"),
        False,
    ),
    (
        "TRON",
        "6314596089789948392",  # #41 TRON red circle
        ("tron", "trx"),
        False,
    ),
    (
        "MB Bank",
        "6136709380592116608",  # #94 MB Bank
        ("mb bank", "mbbank"),
        False,
    ),

    # --- Mail-only products (prefix-only so "Canva on your Gmail" never falsely matches) ---
    (
        "Email / Mail",
        "6066553215820767825",  # #144 Animated envelopes
        ("gmail", "edu mail", "edumail", "google mail", "email account", "mail account", "temp mail", "ايميل"),
        True,
    ),
]


def _compile_keyword_pattern(kw: str, *, prefix_only: bool) -> re.Pattern[str]:
    escaped = re.escape(kw)
    is_latin = bool(re.search(r"[a-zA-Z]", kw))
    if prefix_only:
        # Must start the cleaned title (allowing leading emoji/punctuation/spaces)
        if is_latin:
            return re.compile(r"^[^a-zA-Z0-9\u0600-\u06FF]*" + escaped + r"(?![a-zA-Z])", re.IGNORECASE)
        return re.compile(r"^[^a-zA-Z0-9\u0600-\u06FF]*" + escaped)

    if not is_latin:
        # Arabic / non-Latin brand alias
        return re.compile(r"(?<![\u0600-\u06FF])" + escaped + r"(?![\u0600-\u06FF])")

    # Short/mixed codes (e.g. aws, gpm, n8n, vps, rdp, trx, xai, z.ai, veo, m365) use
    # strict alphanumeric boundaries; longer purely-alphabetic brand names allow trailing
    # version digits (e.g. "ChatGPT5", "Gemini2.5", "Claude3", "Grok3", "Kling2").
    if len(kw) <= 3 or any(ch.isdigit() or ch in ".-" for ch in kw):
        return re.compile(r"(?<![a-zA-Z0-9])" + escaped + r"(?![a-zA-Z0-9])", re.IGNORECASE)
    return re.compile(r"(?<![a-zA-Z])" + escaped + r"(?![a-zA-Z])", re.IGNORECASE)


_COMPILED_RULES: list[tuple[str, str, list[re.Pattern[str]]]] = [
    (label, eid, [_compile_keyword_pattern(kw, prefix_only=prefix_only) for kw in kws])
    for label, eid, kws, prefix_only in DEFAULT_BRAND_ICON_RULES
]


def match_brand_icon_with_label(*texts: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Return `(custom_emoji_id, brand_label)` for the first matching brand rule across texts."""
    candidates = [str(t).strip() for t in texts if t and str(t).strip()]
    if not candidates:
        return None, None

    for label, eid, patterns in _COMPILED_RULES:
        for text in candidates:
            for pat in patterns:
                if pat.search(text):
                    return eid, label
    return None, None


def match_brand_icon(*texts: Optional[str]) -> Optional[str]:
    """Return a Telegram Premium `custom_emoji_id` matching a brand name, or `None`."""
    eid, _ = match_brand_icon_with_label(*texts)
    return eid


def resolve_item_brand_emoji(item: Any, inherited_cat_emoji: Optional[str] = None) -> Optional[str]:
    """Resolve the best Custom Emoji ID for a product row in live Telegram keyboards.

    Precedence:
    1. Explicit `icon_custom_emoji_id` stored on the product (manual override always wins)
    2. Exact brand match from the product's own name (great for mixed categories like 'AI Tools')
    3. Inherited icon from parent/ancestor category (great for single-brand categories like 'ChatGPT')
    """
    explicit = str(getattr(item, "icon_custom_emoji_id", "") or "").strip()
    if explicit.isdigit():
        return explicit

    raw_name = item[1] if isinstance(item, (tuple, list)) and len(item) > 1 else getattr(item, "name", None)
    matched = match_brand_icon(
        raw_name,
        getattr(item, "name_en", None),
        getattr(item, "name_ar", None),
    )
    if matched:
        return matched

    inh = str(inherited_cat_emoji or "").strip()
    if inh.isdigit():
        return inh
    return None


def resolve_category_brand_emoji(cat: Any) -> Optional[str]:
    """Resolve the best Custom Emoji ID for a category row in live Telegram keyboards."""
    explicit = str(getattr(cat, "icon_custom_emoji_id", "") or "").strip()
    if explicit.isdigit():
        return explicit
    raw_name = cat[1] if isinstance(cat, (tuple, list)) and len(cat) > 1 else getattr(cat, "name", None)
    return match_brand_icon(
        raw_name,
        getattr(cat, "name_en", None),
        getattr(cat, "name_ar", None),
    )


async def auto_apply_brand_icons_to_store(*, overwrite_existing: bool = False) -> dict[str, Any]:
    """Auto-assign brand Custom Emoji IDs to existing Categories and Goods in PostgreSQL.

    By default (`overwrite_existing=False`), preserves any icon already set manually
    by the store owner and only fills empty icons.
    """
    from bot.database import Database
    from bot.database.methods.read import invalidate_category_cache, invalidate_item_cache
    from bot.database.models.main import Categories, Goods

    cats_updated = 0
    goods_updated = 0
    cats_total = 0
    goods_total = 0
    matched_brands: dict[str, int] = {}
    touched_cat_names: list[str] = []
    touched_item_names: list[str] = []

    async with Database().session() as s:
        cats = list(
            (await s.execute(select(Categories).order_by(Categories.display_order.asc(), Categories.id.asc())))
            .scalars()
            .all()
        )
        cats_total = len(cats)

        # Pass 1: match Categories
        cat_by_id: dict[int, Categories] = {int(c.id): c for c in cats}
        for c in cats:
            existing = str(c.icon_custom_emoji_id or "").strip()
            if existing.isdigit() and not overwrite_existing:
                continue
            eid, brand = match_brand_icon_with_label(c.name, c.name_en, c.name_ar)
            if eid and eid != existing:
                c.icon_custom_emoji_id = eid
                cats_updated += 1
                touched_cat_names.append(c.name)
                if brand:
                    matched_brands[brand] = matched_brands.get(brand, 0) + 1

        # Build effective category icon lookup (walking up parent chain)
        def _effective_cat_icon(cid: Optional[int]) -> Optional[str]:
            cur = cid
            seen: set[int] = set()
            while cur is not None and cur not in seen and cur in cat_by_id:
                seen.add(cur)
                obj = cat_by_id[cur]
                eid_val = str(obj.icon_custom_emoji_id or "").strip()
                if eid_val.isdigit():
                    return eid_val
                cur = int(obj.parent_id) if obj.parent_id is not None else None
            return None

        # Pass 2: match Goods (product name first, then category inheritance)
        goods_rows = list((await s.execute(select(Goods).order_by(Goods.id.asc()))).scalars().all())
        goods_total = len(goods_rows)
        for g in goods_rows:
            existing = str(g.icon_custom_emoji_id or "").strip()
            if existing.isdigit() and not overwrite_existing:
                continue
            eid, brand = match_brand_icon_with_label(g.name, g.name_en, g.name_ar)
            if not eid and g.category_id is not None:
                eid = _effective_cat_icon(int(g.category_id))
            if eid and eid != existing:
                g.icon_custom_emoji_id = eid
                goods_updated += 1
                touched_item_names.append(g.name)
                if brand:
                    matched_brands[brand] = matched_brands.get(brand, 0) + 1

        if cats_updated or goods_updated:
            await s.commit()

    for cname in touched_cat_names:
        try:
            await invalidate_category_cache(cname)
        except Exception:
            pass
    for iname in touched_item_names:
        try:
            await invalidate_item_cache(iname)
        except Exception:
            pass

    return {
        "pack": BRAND_EMOJI_PACK_NAME,
        "supported_brands": len(DEFAULT_BRAND_ICON_RULES),
        "cats_total": cats_total,
        "cats_updated": cats_updated,
        "goods_total": goods_total,
        "goods_updated": goods_updated,
        "matched_brands": matched_brands,
    }
