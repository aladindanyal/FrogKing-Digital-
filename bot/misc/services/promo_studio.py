"""Promo Post Studio Service:
1. Generates Telegram-ready HTML promotional posts (Store Catalog / Hot Deals / Free-Text Magic)
   with animated glowing 3D letters (zonghe813_by_TgEmojis_bot), real brand logos, live prices,
   Flash Sale discounts, and Campaign Tracking Links (?start=ad_<code>).
2. Generates high-resolution FrogKing Signature Glass Price Table PNG cards with real cached
   brand logos & USDT badges for high-impact posting in Telegram groups & channels.
"""

from __future__ import annotations

import html
import io
import logging
import re
from decimal import Decimal
from typing import Any, Optional

from PIL import Image, ImageDraw

from bot.misc.brand_icons import format_brand_icon_html, match_brand_icon
from bot.misc.services.receipt_card import (
    _FONT_BOLD_CANDIDATES,
    _FONT_REG_CANDIDATES,
    _draw_gradient_line,
    _draw_silk_mesh_waves,
    _draw_spaced_text,
    _draw_telegram_verified_seal,
    _draw_top_specular_bar,
    _load_font,
    _resolve_brand_logo,
    _strip_html_and_emojis,
    _truncate_text,
    resolve_product_brand_icon_bytes,
)
from bot.misc.ui_theme import (
    ANIMATED_EMOJI_LETTERS,
    SALE_CLOCK_HTML,
    SALE_FIRE_HTML,
    render_animated_word,
)

logger = logging.getLogger(__name__)

# Visually verified animated custom emojis for promotional messages (all have valid Unicode fallbacks!)
PROMO_EMOJI_ARROW = '<tg-emoji emoji-id="6186028657555803763">➡️</tg-emoji>'
PROMO_EMOJI_DIAMOND = '<tg-emoji emoji-id="5332814802702056788">💎</tg-emoji>'
PROMO_EMOJI_STAR = '<tg-emoji emoji-id="6185825226429829690">⭐</tg-emoji>'
PROMO_EMOJI_CHECK = '<tg-emoji emoji-id="6186121914180701970">✅</tg-emoji>'
PROMO_EMOJI_USDT = '<tg-emoji emoji-id="6224462992742813755">💵</tg-emoji>'
PROMO_EMOJI_MONEY = '<tg-emoji emoji-id="6253359902077489275">💰</tg-emoji>'
PROMO_EMOJI_BOLT = '<tg-emoji emoji-id="5233732076141828188">⚡</tg-emoji>'
PROMO_EMOJI_NEW = '<tg-emoji emoji-id="6224268469379011014">🆕</tg-emoji>'
PROMO_EMOJI_VIP = '<tg-emoji emoji-id="6262421986719305892">👑</tg-emoji>'
PROMO_EMOJI_SIREN = '<tg-emoji emoji-id="6269266558271361090">🚨</tg-emoji>'

ANIMATED_WORD_PRESETS: list[dict[str, str]] = [
    {"word": "FROGKING", "label": "FROGKING"},
    {"word": "SALE!", "label": "SALE!"},
    {"word": "FLASH SALE!", "label": "FLASH SALE!"},
    {"word": "HOT DEALS", "label": "HOT DEALS"},
    {"word": "VIP", "label": "VIP"},
    {"word": "NEW", "label": "NEW"},
    {"word": "AI STORE", "label": "AI STORE"},
    {"word": "BEST PRICE", "label": "BEST PRICE"},
    {"word": "24-7", "label": "24-7"},
]

_BRACKET_WORD_RE = re.compile(r"\[([A-Za-z0-9!\-\s]{1,24})\]")


def _fmt_price(val: Decimal | float | str, currency: str = "USD") -> str:
    d = Decimal(str(val or 0)).quantize(Decimal("0.01"))
    cur = (currency or "USD").upper()
    if cur in ("USD", "USDT"):
        return f"${d:,.2f}"
    return f"{d:,.2f} {cur}"


def _clean_promo_name(raw_name: str, max_len: int = 44) -> str:
    txt = " ".join(str(raw_name or "").split())
    if len(txt) > max_len:
        txt = txt[: max_len - 1].rstrip(" ·-,|(") + "…"
    return txt


def _brand_emoji_html(icon_id: Optional[str], name: str, cat_name: str = "") -> str:
    eid = str(icon_id or "").strip()
    if not eid.isdigit():
        eid = match_brand_icon(name, cat_name) or ""
    if eid.isdigit():
        return format_brand_icon_html(eid, "🔹")
    return "🔹"


def _build_footer_lines(
    *,
    bot_username: str,
    campaign_code: str = "",
    support_username: str = "",
    lang: str = "en",
    custom_footer: str = "",
    allow_custom_emojis: bool = True,
) -> list[str]:
    clean_bot = (bot_username or "").lstrip("@").strip()
    clean_camp = re.sub(r"[^a-z0-9_-]", "", (campaign_code or "").strip().lower())[:48]
    clean_sup = (support_username or "").strip()
    if clean_sup and not clean_sup.startswith(("@", "http")):
        clean_sup = f"@{clean_sup}"

    bolt = PROMO_EMOJI_BOLT if allow_custom_emojis else "⚡"
    chk = PROMO_EMOJI_CHECK if allow_custom_emojis else "✅"

    lines: list[str] = []
    if custom_footer.strip():
        lines.append(html.escape(custom_footer.strip()))
    if clean_bot:
        bot_url = f"https://t.me/{clean_bot}?start=ad_{clean_camp}" if clean_camp else f"https://t.me/{clean_bot}"
        if lang == "ar":
            lines.append(f'{bolt} <b>اطلب الآن تلقائياً 24/7:</b> <a href="{bot_url}">@{html.escape(clean_bot)}</a>')
        else:
            lines.append(f'{bolt} <b>AUTO SHOP 24/7:</b> <a href="{bot_url}">@{html.escape(clean_bot)}</a>')
    if clean_sup:
        sup_lbl = "الدعم الفني" if lang == "ar" else "Support"
        lines.append(f"{chk} <b>{sup_lbl}:</b> {html.escape(clean_sup)}")
    return lines


def build_promo_html(
    *,
    style: str,
    headline_word: str,
    subtitle: str,
    items: list[dict[str, Any]],
    bot_username: str,
    campaign_code: str = "",
    support_username: str = "",
    lang: str = "en",
    currency: str = "USD",
    freeform_text: str = "",
    wrap_freeform_quote: bool = True,
    custom_footer: str = "",
    allow_custom_emojis: bool = True,
) -> str:
    """Compile a ready-to-paste Telegram HTML promotional post with animated letters & brand logos."""
    st = (style or "hot_deals").strip().lower()
    hw = (headline_word or "FROGKING").strip()[:24]
    anim_title = render_animated_word(hw, allow_custom_emojis=allow_custom_emojis)
    fire = SALE_FIRE_HTML if allow_custom_emojis else "🔥"
    diam = PROMO_EMOJI_DIAMOND if allow_custom_emojis else "💎"
    arr = PROMO_EMOJI_ARROW if allow_custom_emojis else "➡️"
    usdt = PROMO_EMOJI_USDT if allow_custom_emojis else "💵"
    star = PROMO_EMOJI_STAR if allow_custom_emojis else "✨"

    footer_lines = _build_footer_lines(
        bot_username=bot_username,
        campaign_code=campaign_code,
        support_username=support_username,
        lang=lang,
        custom_footer=custom_footer,
        allow_custom_emojis=allow_custom_emojis,
    )

    # Style 3: Smart Free-Text Magic Converter
    if st == "freeform":
        raw_lines = (freeform_text or "").splitlines()
        body_out: list[str] = []
        if hw:
            body_out.append(f"{diam} {anim_title} {fire}")
        if subtitle.strip():
            body_out.append(f"<b>{html.escape(subtitle.strip())}</b>")

        rendered_lines: list[str] = []
        for raw_line in raw_lines:
            line = raw_line.strip()
            if not line:
                rendered_lines.append("")
                continue

            # Replace [SALE!], [VIP], [FROGKING], etc. with animated neon letters
            def _sub_bracket(m: re.Match) -> str:
                token = m.group(1).strip()
                if not token:
                    return m.group(0)
                return render_animated_word(token, allow_custom_emojis=allow_custom_emojis)

            # Escape first, then replace bracket tokens cleanly
            esc_line = html.escape(line)
            esc_line = _BRACKET_WORD_RE.sub(_sub_bracket, esc_line)

            # Auto-detect brand name at line start if user didn't put an emoji already
            if allow_custom_emojis and not esc_line.startswith("<tg-emoji") and ord(esc_line[0]) < 0x2600:
                matched_eid = match_brand_icon(line)
                if matched_eid:
                    esc_line = f"{format_brand_icon_html(matched_eid, '🔹')} {esc_line}"
            rendered_lines.append(esc_line)

        text_block = "\n".join(rendered_lines).strip()
        if text_block:
            if wrap_freeform_quote:
                body_out.append(f"<blockquote>{text_block}</blockquote>")
            else:
                body_out.append(text_block)
        if footer_lines:
            body_out.append("\n".join(footer_lines))
        return "\n\n".join(p for p in body_out if p)

    # Style 1: DUCKY STORE Multi-Category Catalog (grouped blockquotes)
    if st == "store_catalog":
        blocks: list[str] = []
        header_part = f"{diam} {anim_title} {fire}"
        if subtitle.strip():
            header_part += f"\n{star} <b>{html.escape(subtitle.strip())}</b>"
        blocks.append(header_part)

        grouped: dict[str, list[dict[str, Any]]] = {}
        cat_order: list[str] = []
        for it in items:
            cname = str(it.get("category_name") or ("Featured" if lang != "ar" else "المنتجات المميزة"))
            if cname not in grouped:
                grouped[cname] = []
                cat_order.append(cname)
            grouped[cname].append(it)

        for cname in cat_order:
            c_items = grouped[cname]
            cat_eid = c_items[0].get("category_icon_id") or match_brand_icon(cname)
            cat_ico = format_brand_icon_html(cat_eid, "📂") if (allow_custom_emojis and cat_eid) else "📂"
            q_lines: list[str] = []
            for it in c_items:
                ico = _brand_emoji_html(it.get("icon_id") or cat_eid, it["name"], cname) if allow_custom_emojis else "🔹"
                nm = html.escape(_clean_promo_name(it["name"], 38))
                eff_p = _fmt_price(it["effective_price"], currency)
                if it.get("has_sale"):
                    old_p = _fmt_price(it["base_price"], currency)
                    pct = it.get("percent_str", "")
                    q_lines.append(f"{ico} {nm}: <s>{old_p}</s> <b>{eff_p}</b> {fire} <b>-{pct}%</b>")
                else:
                    q_lines.append(f"{ico} {nm}: <b>{eff_p}</b> {usdt}")
            sec = f"{cat_ico} <b>{html.escape(cname.upper())}</b>\n<blockquote>" + "\n".join(q_lines) + "</blockquote>"
            blocks.append(sec)

        if footer_lines:
            blocks.append("\n".join(footer_lines))
        return "\n\n".join(blocks)

    # Default Style 2: AS_STORE Compact Viral Hot Deals Card (single punchy blockquote)
    blocks = []
    hdr = f"{diam} {anim_title} {fire}"
    if subtitle.strip():
        hdr += f"\n<i>{html.escape(subtitle.strip())}</i>"
    blocks.append(hdr)

    q_lines = []
    for it in items:
        cname = str(it.get("category_name") or "")
        ico = _brand_emoji_html(it.get("icon_id") or it.get("category_icon_id"), it["name"], cname) if allow_custom_emojis else "🔹"
        nm = html.escape(_clean_promo_name(it["name"], 36))
        eff_p = _fmt_price(it["effective_price"], currency)
        if it.get("has_sale"):
            old_p = _fmt_price(it["base_price"], currency)
            pct = it.get("percent_str", "")
            q_lines.append(f"{ico} {nm} {arr} <s>{old_p}</s> <b>{eff_p}</b> {fire} -{pct}%")
        else:
            q_lines.append(f"{ico} {nm} {arr} <b>{eff_p}</b> {fire}")

    if q_lines:
        blocks.append("<blockquote>" + "\n".join(q_lines) + "</blockquote>")
    if footer_lines:
        blocks.append("\n".join(footer_lines))
    return "\n\n".join(blocks)


def _draw_usdt_badge(img: Image.Image, cx: int, cy: int, radius: int = 16) -> None:
    """Draw a crisp emerald Tether (₮) circle badge (3x SSAA)."""
    sc = 3
    dim = (radius * 2 + 6) * sc
    tmp = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    c = dim // 2
    r = radius * sc
    td.ellipse([c - r, c - r, c + r, c + r], fill=(16, 185, 129, 255))
    td.ellipse([c - r + 2, c - r + 2, c + r - 2, c + r - 2], outline=(110, 231, 183, 180), width=sc)
    # Draw crisp white T symbol
    lw = max(3, int(radius * 0.22 * sc))
    td.line([(c - int(r * 0.48), c - int(r * 0.34)), (c + int(r * 0.48), c - int(r * 0.34))], fill=(255, 255, 255, 255), width=lw)
    td.line([(c, c - int(r * 0.34)), (c, c + int(r * 0.48))], fill=(255, 255, 255, 255), width=lw)
    # Subtle Tether horizontal ring arc
    td.arc([c - int(r * 0.52), c - int(r * 0.14), c + int(r * 0.52), c + int(r * 0.18)], start=0, end=180, fill=(255, 255, 255, 230), width=max(2, sc * 2))
    sm = tmp.resize((dim // sc, dim // sc), Image.Resampling.LANCZOS)
    img.alpha_composite(sm, (cx - sm.width // 2, cy - sm.height // 2))


def _paste_rounded_logo(
    img: Image.Image,
    raw_bytes: Optional[bytes],
    x: int,
    y: int,
    size: int,
    fallback_text: str,
) -> None:
    """Paste a brand icon (or crisp dark-blue monogram tile) at (x, y) inside a rounded square."""
    if raw_bytes:
        try:
            src = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
            src.thumbnail((size, size), Image.Resampling.LANCZOS)
            tile = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            tile.alpha_composite(src, ((size - src.width) // 2, (size - src.height) // 2))
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=max(8, size // 5), fill=255)
            clipped = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            clipped.paste(tile, (0, 0), mask)
            img.alpha_composite(clipped, (x, y))
            return
        except Exception:
            pass

    # Fallback monogram tile
    tile = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    td = ImageDraw.Draw(tile)
    td.rounded_rectangle([0, 0, size - 1, size - 1], radius=max(8, size // 5), fill=(30, 58, 118, 255), outline=(56, 189, 248, 130), width=2)
    initials = "".join(w[0].upper() for w in re.sub(r"[^A-Za-z0-9 ]", "", fallback_text).split()[:2]) or "FK"
    f_init = _load_font(_FONT_BOLD_CANDIDATES, max(16, int(size * 0.42)))
    bb = td.textbbox((0, 0), initials, font=f_init)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    td.text(((size - tw) // 2 - bb[0], (size - th) // 2 - bb[1]), initials, font=f_init, fill=(224, 242, 254, 255))
    img.alpha_composite(tile, (x, y))


async def render_price_table_png(
    *,
    rows: list[dict[str, Any]],
    title: str = "FROGKING",
    badge_text: str = "24/7 INSTANT DELIVERY",
    bot_username: str = "FrogKing_AiBot",
    support_username: str = "",
    currency: str = "USD",
    bot=None,
) -> bytes:
    """Render a luxury high-res FrogKing Glass Price Table PNG (1080px wide) with real brand logos & USDT badges."""
    rows = rows[:18]
    W = 1080
    ROW_H = 74
    HEADER_H = 178
    TABLE_HEAD_H = 62
    FOOTER_H = 112
    CARD_PAD_X = 48
    H = HEADER_H + TABLE_HEAD_H + max(1, len(rows)) * ROW_H + FOOTER_H + 34

    # 1. Deep sapphire midnight gradient background
    img = Image.new("RGBA", (W, H), (8, 15, 32, 255))
    bg_draw = ImageDraw.Draw(img)
    for y in range(H):
        t = y / max(1, H - 1)
        r = int(10 + 7 * (1 - t))
        g = int(20 + 18 * (1 - t))
        b = int(44 + 28 * (1 - t))
        bg_draw.line([(0, y), (W, y)], fill=(r, g, b, 255))

    img = _draw_silk_mesh_waves(img)

    # 2. Outer luxury glass card container
    card_x0, card_y0, card_x1, card_y1 = CARD_PAD_X, 28, W - CARD_PAD_X, H - 28
    glass = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glass)
    gd.rounded_rectangle(
        [card_x0, card_y0, card_x1, card_y1],
        radius=30,
        fill=(13, 23, 45, 224),
        outline=(56, 189, 248, 88),
        width=2,
    )
    img = Image.alpha_composite(img, glass)

    # Top luminous specular accent bar
    bar_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    _draw_top_specular_bar(bar_layer, (card_x0 + 36, card_y0, card_x1 - 36, card_y0 + 4))
    img = Image.alpha_composite(img, bar_layer)

    draw = ImageDraw.Draw(img)

    # 3. Header: FrogKing Logo + Spaced Brand Name + Verified Seal + Right Pill Badge
    logo_path = _resolve_brand_logo(None)
    logo_x, logo_y, logo_sz = card_x0 + 36, card_y0 + 34, 72
    if logo_path:
        try:
            with open(logo_path, "rb") as lf:
                _paste_rounded_logo(img, lf.read(), logo_x, logo_y, logo_sz, "FK")
        except Exception:
            _paste_rounded_logo(img, None, logo_x, logo_y, logo_sz, "FK")
    else:
        _paste_rounded_logo(img, None, logo_x, logo_y, logo_sz, "FK")

    f_brand = _load_font(_FONT_BOLD_CANDIDATES, 34)
    f_sub = _load_font(_FONT_REG_CANDIDATES, 19)
    f_badge = _load_font(_FONT_BOLD_CANDIDATES, 20)
    f_th = _load_font(_FONT_BOLD_CANDIDATES, 21)
    f_row = _load_font(_FONT_BOLD_CANDIDATES, 25)
    f_price = _load_font(_FONT_BOLD_CANDIDATES, 26)
    f_sale = _load_font(_FONT_BOLD_CANDIDATES, 17)
    f_foot = _load_font(_FONT_BOLD_CANDIDATES, 21)

    clean_title = (_strip_html_and_emojis(title) or "FROGKING").upper()[:18]
    tx = logo_x + logo_sz + 20
    end_tx = _draw_spaced_text(draw, tx, logo_y + 6, clean_title, f_brand, (248, 250, 252, 255), tracking=5)
    _draw_telegram_verified_seal(img, int(end_tx) + 22, logo_y + 26, radius=16)

    clean_bot = (bot_username or "FrogKing_AiBot").lstrip("@")
    draw.text((tx, logo_y + 48), f"@{clean_bot}  ·  Official Price List", font=f_sub, fill=(148, 163, 184, 255))

    # Top-right glowing pill badge
    clean_badge = (_strip_html_and_emojis(badge_text) or "24/7 INSTANT").upper()[:24]
    bw = int(draw.textlength(clean_badge, font=f_badge)) + 44
    bx1 = card_x1 - 36
    bx0 = max(int(end_tx) + 52, bx1 - bw)
    by0, by1 = logo_y + 12, logo_y + 60
    pill = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill)
    is_sale_badge = "SALE" in clean_badge or "%" in clean_badge or "OFF" in clean_badge
    pill_fill = (220, 38, 38, 65) if is_sale_badge else (14, 165, 233, 48)
    pill_out = (248, 113, 113, 210) if is_sale_badge else (56, 189, 248, 190)
    pill_txt = (254, 202, 202, 255) if is_sale_badge else (125, 211, 252, 255)
    pd.rounded_rectangle([bx0, by0, bx1, by1], radius=24, fill=pill_fill, outline=pill_out, width=2)
    img = Image.alpha_composite(img, pill)
    draw = ImageDraw.Draw(img)
    bb = draw.textbbox((0, 0), clean_badge, font=f_badge)
    draw.text(((bx0 + bx1 - (bb[2] - bb[0])) // 2, by0 + 13), clean_badge, font=f_badge, fill=pill_txt)

    # 4. Table Header Row
    tbl_x0, tbl_x1 = card_x0 + 28, card_x1 - 28
    tbl_y0 = card_y0 + 134
    col_split_x = tbl_x1 - 335

    th_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    thd = ImageDraw.Draw(th_layer)
    thd.rounded_rectangle(
        [tbl_x0, tbl_y0, tbl_x1, tbl_y0 + TABLE_HEAD_H],
        radius=16,
        fill=(30, 58, 110, 120),
        outline=(56, 189, 248, 70),
        width=1,
    )
    img = Image.alpha_composite(img, th_layer)
    draw = ImageDraw.Draw(img)
    draw.text((tbl_x0 + 26, tbl_y0 + 18), "PRODUCTS & SERVICES", font=f_th, fill=(147, 197, 253, 255))
    draw.text((col_split_x + 26, tbl_y0 + 18), "PRICE (USDT)", font=f_th, fill=(110, 231, 183, 255))

    # Pre-fetch brand icons cleanly (uses local cache + Telegram Bot API if available)
    icon_bytes_list: list[Optional[bytes]] = []
    for r in rows:
        eid = str(r.get("icon_id") or "").strip()
        if not eid.isdigit():
            eid = match_brand_icon(r.get("name", ""), r.get("category_name", "")) or ""
        raw_ic = None
        if eid.isdigit():
            try:
                raw_ic = await resolve_product_brand_icon_bytes(bot, custom_emoji_id=eid)
            except Exception:
                raw_ic = None
        icon_bytes_list.append(raw_ic)

    # 5. Table Rows
    cur_y = tbl_y0 + TABLE_HEAD_H + 8
    for idx, (row, raw_ic) in enumerate(zip(rows, icon_bytes_list)):
        if idx % 2 == 1:
            stripe = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(stripe).rounded_rectangle(
                [tbl_x0, cur_y + 2, tbl_x1, cur_y + ROW_H - 2],
                radius=14,
                fill=(255, 255, 255, 11),
            )
            img = Image.alpha_composite(img, stripe)
            draw = ImageDraw.Draw(img)

        # Row divider line
        if idx > 0:
            div_l = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            _draw_gradient_line(div_l, tbl_x0 + 14, tbl_x1 - 14, cur_y, 1, (148, 163, 184, 52), (148, 163, 184, 8))
            img = Image.alpha_composite(img, div_l)
            draw = ImageDraw.Draw(img)

        # Brand Logo
        _paste_rounded_logo(img, raw_ic, tbl_x0 + 20, cur_y + 13, 48, row.get("name", "FK"))
        draw = ImageDraw.Draw(img)

        # Product/Category Name
        clean_nm = _strip_html_and_emojis(row.get("name", "Product")) or "Product"
        max_name_w = (col_split_x - 24) - (tbl_x0 + 84)
        disp_nm = _truncate_text(draw, clean_nm, f_row, max_name_w)
        draw.text((tbl_x0 + 84, cur_y + 22), disp_nm, font=f_row, fill=(241, 245, 249, 255))

        # Vertical subtle column separator
        draw.line([(col_split_x, cur_y + 12), (col_split_x, cur_y + ROW_H - 12)], fill=(148, 163, 184, 34), width=1)

        # Price + USDT badge + optional Sale pill
        px_start = col_split_x + 26
        _draw_usdt_badge(img, px_start + 15, cur_y + ROW_H // 2, radius=15)
        draw = ImageDraw.Draw(img)

        prefix = "From " if row.get("is_starting_price") else ""
        price_str = f"{prefix}{_fmt_price(row.get('effective_price', 0), currency)}"
        draw.text((px_start + 42, cur_y + 21), price_str, font=f_price, fill=(110, 231, 183, 255))

        if row.get("has_sale") and row.get("percent_str"):
            stag = f"-{row['percent_str']}%"
            sw = int(draw.textlength(stag, font=f_sale)) + 20
            sx1 = tbl_x1 - 18
            sx0 = sx1 - sw
            sy0, sy1 = cur_y + 21, cur_y + 52
            sp = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(sp).rounded_rectangle([sx0, sy0, sx1, sy1], radius=12, fill=(239, 68, 68, 210))
            img = Image.alpha_composite(img, sp)
            draw = ImageDraw.Draw(img)
            draw.text((sx0 + 10, sy0 + 5), stag, font=f_sale, fill=(255, 255, 255, 255))

        cur_y += ROW_H

    # 6. Footer CTA Bar
    foot_y = cur_y + 18
    fdiv = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    _draw_gradient_line(fdiv, tbl_x0, tbl_x1, foot_y, 2, (56, 189, 248, 130), (56, 189, 248, 10))
    img = Image.alpha_composite(img, fdiv)
    draw = ImageDraw.Draw(img)

    sup_str = f"  ·  Support: {support_username.strip()}" if (support_username or "").strip() else ""
    foot_line = f"Order Instantly 24/7: @{clean_bot}{sup_str}"
    fw = draw.textlength(foot_line, font=f_foot)
    draw.text(((W - fw) // 2, foot_y + 24), foot_line, font=f_foot, fill=(125, 211, 252, 255))

    foot_sub = "USDT (BEP20 / TRC20 / Polygon / TON)  ·  Binance Pay  ·  Bybit  ·  Telegram Stars"
    f_fsub = _load_font(_FONT_REG_CANDIDATES, 17)
    fsw = draw.textlength(foot_sub, font=f_fsub)
    draw.text(((W - fsw) // 2, foot_y + 58), foot_sub, font=f_fsub, fill=(148, 163, 184, 230))

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()
