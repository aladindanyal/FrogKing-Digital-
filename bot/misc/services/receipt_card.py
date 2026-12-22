"""Group 1 Luxury UX: Branded Verified Receipt Card (PNG) Generator — 2050 Royal Sapphire Glass Edition."""

from __future__ import annotations

import io
import logging
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional

from aiogram import Bot
from aiogram.types import BufferedInputFile
from PIL import Image, ImageDraw, ImageFilter, ImageFont

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_BRAND_LOGO_CANDIDATES = [
    _PROJECT_ROOT / "assets" / "brand-logo.png",
    _PROJECT_ROOT / "assets" / "apple-touch-icon.png",
    _PROJECT_ROOT / "assets" / "frogking-app-icon.jpg",
    _PROJECT_ROOT / "assets" / "favicon.png",
]

_FONT_BOLD_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]
_FONT_REG_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
]
_FONT_MONO_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "C:/Windows/Fonts/consolab.ttf",
    "C:/Windows/Fonts/courbd.ttf",
]


def _load_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _strip_non_bmp_emojis(text: str) -> str:
    """Remove astral emoji codepoints that bitmap/TTF fonts cannot render as color glyphs."""
    cleaned = re.sub(r"[\U00010000-\U0010ffff]", "", str(text or ""))
    cleaned = re.sub(r"[\u2600-\u27BF\uFE0F]", "", cleaned)
    return " ".join(cleaned.split()).strip()


def _truncate_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    if not text:
        return ""
    if draw.textlength(text, font=font) <= max_width:
        return text
    out = text
    while len(out) > 3 and draw.textlength(out + "...", font=font) > max_width:
        out = out[:-1]
    return out.rstrip() + "..."


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font,
    max_width: int,
    max_lines: int = 2,
) -> list[str]:
    """Word-wrap text cleanly into at most `max_lines` lines without clipping words unnecessarily."""
    words = (text or "").split()
    if not words:
        return []
    lines: list[str] = []
    cur = ""
    for i, w in enumerate(words):
        cand = f"{cur} {w}".strip() if cur else w
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
                if len(lines) >= max_lines - 1:
                    rest = " ".join(words[i:])
                    lines.append(_truncate_text(draw, rest, font, max_width))
                    return lines
                cur = w
            else:
                lines.append(_truncate_text(draw, w, font, max_width))
                if len(lines) >= max_lines:
                    return lines
                cur = ""
    if cur and len(lines) < max_lines:
        lines.append(_truncate_text(draw, cur, font, max_width))
    return lines[:max_lines]


def _resolve_brand_logo(logo_path: Optional[str]) -> Optional[str]:
    """Prefer crisp square FrogKing emblem; use custom logo_path only if square-ish."""
    for cand in _DEFAULT_BRAND_LOGO_CANDIDATES:
        if cand.is_file():
            return str(cand)
    if logo_path and os.path.isfile(logo_path):
        return logo_path
    return None


def _draw_horizontal_gradient_bar(
    layer: Image.Image,
    rect: tuple[int, int, int, int],
    c_start: tuple[int, int, int, int],
    c_mid: tuple[int, int, int, int],
    c_end: tuple[int, int, int, int],
) -> None:
    x0, y0, x1, y1 = rect
    w = max(1, x1 - x0)
    d = ImageDraw.Draw(layer)
    for dx in range(w):
        t = dx / max(1, w - 1)
        if t < 0.5:
            u = t * 2.0
            col = tuple(int(c_start[i] + (c_mid[i] - c_start[i]) * u) for i in range(4))
        else:
            u = (t - 0.5) * 2.0
            col = tuple(int(c_mid[i] + (c_end[i] - c_mid[i]) * u) for i in range(4))
        d.line([(x0 + dx, y0), (x0 + dx, y1)], fill=col)


def _draw_vector_check_badge(img: Image.Image, cx: int, cy: int, radius: int) -> None:
    """Draw an anti-aliased 2x supersampled vector checkmark circle (never breaks into a missing-glyph box!)."""
    scale = 3
    size = (radius * 2 + 8) * scale
    tmp = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    pad = 4 * scale
    r = radius * scale
    td.ellipse((pad, pad, pad + r * 2, pad + r * 2), fill=(14, 165, 233, 255))
    # Subtle bright cyan ring
    td.ellipse((pad, pad, pad + r * 2, pad + r * 2), outline=(186, 230, 253, 235), width=scale)
    # Crisp white checkmark polygon/strokes
    p1 = (pad + int(r * 0.56), pad + int(r * 1.04))
    p2 = (pad + int(r * 0.88), pad + int(r * 1.36))
    p3 = (pad + int(r * 1.48), pad + int(r * 0.68))
    stroke = max(2, int(radius * 0.24)) * scale
    td.line([p1, p2, p3], fill=(255, 255, 255, 255), width=stroke, joint="curve")
    # Round endpoints
    er = stroke // 2
    for px, py in (p1, p2, p3):
        td.ellipse((px - er, py - er, px + er, py + er), fill=(255, 255, 255, 255))

    final_sz = radius * 2 + 8
    tmp = tmp.resize((final_sz, final_sz), Image.Resampling.LANCZOS)
    img.alpha_composite(tmp, (cx - final_sz // 2, cy - final_sz // 2))


def generate_receipt_card_png(
    *,
    store_name: str,
    order_ref: str,
    product_name: str,
    quantity: int,
    total_amount: str,
    currency: str,
    purchased_at: str,
    payment_label: str = "Verified Delivery",
    logo_path: Optional[str] = None,
) -> bytes:
    """Render a crisp 1200x675 FrogKing 2050 Royal Sapphire & Electric Cyan luxury verified receipt PNG."""
    W, H = 1200, 675
    img = Image.new("RGBA", (W, H), (7, 15, 32, 255))
    draw = ImageDraw.Draw(img)

    # 1. Deep Royal Midnight Navy vertical gradient
    for y in range(H):
        t = y / H
        r = int(7 + 8 * t)
        g = int(15 + 16 * t)
        b = int(34 + 30 * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b, 255))

    # 2. Ambient FrogKing aurora glows (Telegram Cyan + Royal Sapphire + subtle Crown Gold warmth)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse((-120, -140, 480, 380), fill=(14, 165, 233, 92))     # Top-left electric cyan
    gdraw.ellipse((740, -180, 1340, 340), fill=(37, 99, 235, 95))     # Top-right royal sapphire
    gdraw.ellipse((760, 330, 1320, 820), fill=(56, 189, 248, 72))     # Bottom-right icy cyan
    gdraw.ellipse((240, 420, 740, 830), fill=(245, 158, 11, 30))      # Subtle crown gold shimmer
    glow = glow.filter(ImageFilter.GaussianBlur(radius=90))
    img = Image.alpha_composite(img, glow)

    # 3. Frosted glass surfaces & architectural micro-grid
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Subtle ambient tech dot matrix in outer background
    for gx in range(28, W, 36):
        for gy in range(28, H, 36):
            odraw.ellipse((gx - 1, gy - 1, gx + 1, gy + 1), fill=(148, 163, 184, 24))

    # Main frosted glass card
    card_rect = (42, 36, W - 42, H - 36)
    odraw.rounded_rectangle(
        card_rect,
        radius=34,
        fill=(12, 22, 43, 226),
        outline=(125, 211, 252, 68),
        width=2,
    )
    # Subtle diagonal luxury light sheen inside top-left of card
    sheen = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(sheen)
    sdraw.polygon([(44, 38), (580, 38), (340, 340), (44, 260)], fill=(186, 230, 253, 12))
    card_mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(card_mask).rounded_rectangle(card_rect, radius=34, fill=255)
    sheen_clipped = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sheen_clipped.paste(sheen, (0, 0), card_mask)
    overlay = Image.alpha_composite(overlay, sheen_clipped)
    odraw = ImageDraw.Draw(overlay)

    # Top gradient accent bar (Electric Cyan -> Royal Blue -> Soft Gold -> Cyan)
    _draw_horizontal_gradient_bar(
        overlay,
        (96, 37, W - 96, 41),
        (56, 189, 248, 235),
        (37, 99, 235, 235),
        (251, 191, 36, 220),
    )

    # Fonts
    f_brand = _load_font(_FONT_BOLD_CANDIDATES, 36)
    f_sub = _load_font(_FONT_BOLD_CANDIDATES, 13)
    f_badge = _load_font(_FONT_BOLD_CANDIDATES, 16)
    f_label = _load_font(_FONT_BOLD_CANDIDATES, 13)
    f_prod_lg = _load_font(_FONT_BOLD_CANDIDATES, 31)
    f_prod_md = _load_font(_FONT_BOLD_CANDIDATES, 26)
    f_pill = _load_font(_FONT_BOLD_CANDIDATES, 14)
    f_val = _load_font(_FONT_BOLD_CANDIDATES, 20)
    f_mono = _load_font(_FONT_MONO_CANDIDATES, 19)
    f_footer = _load_font(_FONT_REG_CANDIDATES, 14)

    # Verified badge pill (top right — frosty sapphire-cyan pill with vector check!)
    badge_text = "VERIFIED ORDER"
    bw = int(odraw.textlength(badge_text, font=f_badge)) + 74
    bx1 = W - 82
    bx0 = bx1 - bw
    by0, by1 = 78, 128
    odraw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=25,
        fill=(14, 165, 233, 38),
        outline=(56, 189, 248, 175),
        width=2,
    )

    # Subtle header divider
    odraw.line([(82, 174), (W - 82, 174)], fill=(125, 211, 252, 34), width=1)

    # Center Hero Product & Price Glass Panel
    hero_rect = (82, 198, W - 82, 412)
    odraw.rounded_rectangle(
        hero_rect,
        radius=24,
        fill=(19, 34, 64, 192),
        outline=(56, 189, 248, 86),
        width=2,
    )
    # Left edge vertical luminous accent inside hero box
    odraw.rounded_rectangle(
        (84, 224, 89, 386),
        radius=3,
        fill=(56, 189, 248, 220),
    )

    # Vertical hairline separating Product Info (left) and Total Paid (right)
    split_x = W - 386
    odraw.line([(split_x, 224), (split_x, 386)], fill=(148, 163, 184, 42), width=1)

    # Pills inside hero panel (QTY + INSTANT)
    qty_pill = f"QTY  {quantity}"
    qw = int(odraw.textlength(qty_pill, font=f_pill)) + 34
    odraw.rounded_rectangle(
        (118, 346, 118 + qw, 382),
        radius=12,
        fill=(14, 165, 233, 46),
        outline=(56, 189, 248, 150),
        width=1,
    )
    inst_pill = "INSTANT DIGITAL ASSET"
    iw_pill = int(odraw.textlength(inst_pill, font=f_pill)) + 34
    ix0 = 118 + qw + 12
    odraw.rounded_rectangle(
        (ix0, 346, ix0 + iw_pill, 382),
        radius=12,
        fill=(245, 158, 11, 28),
        outline=(251, 191, 36, 115),
        width=1,
    )

    # Metadata 3-Column Strip
    meta_y0, meta_y1 = 438, 558
    col_gap = 18
    avail_w = (W - 164) - 2 * col_gap
    col_widths = [int(avail_w * 0.42), int(avail_w * 0.29), avail_w - int(avail_w * 0.42) - int(avail_w * 0.29)]
    col_xs = []
    cur_x = 82
    for cw in col_widths:
        col_xs.append((cur_x, cur_x + cw, cw))
        odraw.rounded_rectangle(
            (cur_x, meta_y0, cur_x + cw, meta_y1),
            radius=20,
            fill=(10, 19, 38, 210),
            outline=(148, 163, 184, 46),
            width=1,
        )
        # Tiny cyan accent indicator dot top-left of each metadata card
        odraw.ellipse((cur_x + 22, meta_y0 + 25, cur_x + 30, meta_y0 + 33), fill=(56, 189, 248, 230))
        cur_x += cw + col_gap

    img = Image.alpha_composite(img, overlay)

    # Draw crisp vector checkmark inside VERIFIED ORDER badge
    _draw_vector_check_badge(img, bx0 + 28, (by0 + by1) // 2, 14)

    draw = ImageDraw.Draw(img)

    # 4. Header: Crisp FrogKing Brand Squircle Logo + Store Name
    logo_x, logo_y, logo_size = 82, 72, 78
    logo_drawn = False
    resolved_logo = _resolve_brand_logo(logo_path)
    if resolved_logo:
        try:
            with Image.open(resolved_logo) as raw_logo:
                raw_logo = raw_logo.convert("RGBA")
                min_side = min(raw_logo.size)
                left = (raw_logo.width - min_side) // 2
                top = (raw_logo.height - min_side) // 2
                raw_logo = raw_logo.crop((left, top, left + min_side, top + min_side))
                raw_logo = raw_logo.resize((logo_size, logo_size), Image.Resampling.LANCZOS)
                mask = Image.new("L", (logo_size, logo_size), 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, logo_size, logo_size), radius=20, fill=255)
                img.paste(raw_logo, (logo_x, logo_y), mask)
                draw.rounded_rectangle(
                    (logo_x - 2, logo_y - 2, logo_x + logo_size + 2, logo_y + logo_size + 2),
                    radius=22,
                    outline=(125, 211, 252, 210),
                    width=2,
                )
                logo_drawn = True
        except Exception:
            logo_drawn = False

    if not logo_drawn:
        draw.rounded_rectangle(
            (logo_x, logo_y, logo_x + logo_size, logo_y + logo_size),
            radius=20,
            fill=(14, 165, 233, 240),
            outline=(186, 230, 253, 230),
            width=2,
        )
        initials = (_strip_non_bmp_emojis(store_name) or "FK")[:2].upper()
        iw = draw.textlength(initials, font=f_brand)
        draw.text((logo_x + (logo_size - iw) / 2, logo_y + 18), initials, font=f_brand, fill=(255, 255, 255, 255))

    clean_store = _strip_non_bmp_emojis(store_name) or "FrogKing"
    clean_store = re.sub(r"^(welcome\s+to\s+)", "", clean_store, flags=re.IGNORECASE).strip() or clean_store
    clean_store = _truncate_text(draw, clean_store, f_brand, 540)
    draw.text((180, 74), clean_store, font=f_brand, fill=(248, 250, 252, 255))
    draw.text((180, 122), "OFFICIAL VERIFIED DIGITAL RECEIPT", font=f_sub, fill=(125, 211, 252, 235))
    draw.text((bx0 + 52, by0 + 16), badge_text, font=f_badge, fill=(224, 242, 254, 255))

    # 5. Center Hero Texts (Smart 2-Line Product Name + Right-Aligned Hero Total)
    draw.text((118, 222), "PURCHASED ITEM", font=f_label, fill=(56, 189, 248, 245))
    clean_prod = _strip_non_bmp_emojis(product_name) or "Digital Product"
    prod_max_w = split_x - 144
    prod_font = f_prod_lg if draw.textlength(clean_prod, font=f_prod_lg) <= prod_max_w else f_prod_md
    prod_lines = _wrap_text(draw, clean_prod, prod_font, prod_max_w, max_lines=2)
    py = 250 if len(prod_lines) > 1 else 264
    line_step = 38 if prod_font == f_prod_lg else 34
    for ln in prod_lines:
        draw.text((118, py), ln, font=prod_font, fill=(255, 255, 255, 255))
        py += line_step

    draw.text((135, 356), qty_pill, font=f_pill, fill=(224, 242, 254, 255))
    draw.text((ix0 + 17, 356), inst_pill, font=f_pill, fill=(253, 230, 138, 245))

    # Right side of hero box: Total Paid with auto-scaling price font
    cur_clean = str(currency or "USD").strip().upper()
    num_str = f"${total_amount}" if cur_clean in ("USD", "USDT") else str(total_amount)
    right_box_w = (W - 114) - (split_x + 24)
    price_size = 54
    f_price = _load_font(_FONT_BOLD_CANDIDATES, price_size)
    while price_size > 34 and draw.textlength(num_str, font=f_price) > right_box_w:
        price_size -= 4
        f_price = _load_font(_FONT_BOLD_CANDIDATES, price_size)

    total_lbl = "TOTAL PAID"
    tlw = draw.textlength(total_lbl, font=f_label)
    aw = draw.textlength(num_str, font=f_price)
    cur_lbl = f"{cur_clean}  ·  SETTLED"
    clw = draw.textlength(cur_lbl, font=f_sub)
    rx = W - 114
    draw.text((rx - tlw, 224), total_lbl, font=f_label, fill=(148, 163, 184, 240))
    draw.text((rx - aw, 256), num_str, font=f_price, fill=(56, 189, 248, 255))
    draw.text((rx - clw, 336), cur_lbl, font=f_sub, fill=(186, 230, 253, 220))

    # 6. Metadata Texts
    cols_data = [
        ("ORDER REFERENCE", str(order_ref), True),
        ("PAYMENT & STATUS", _strip_non_bmp_emojis(payment_label) or "Paid · Instant", False),
        ("DATE (UTC)", str(purchased_at), False),
    ]
    for (cx0, cx1, cw), (lbl, val, is_mono) in zip(col_xs, cols_data):
        font_use = f_mono if is_mono else f_val
        draw.text((cx0 + 38, meta_y0 + 22), lbl, font=f_label, fill=(148, 163, 184, 235))
        draw.text(
            (cx0 + 22, meta_y0 + 62),
            _truncate_text(draw, val, font_use, cw - 40),
            font=font_use,
            fill=(248, 250, 252, 255),
        )

    # 7. Clean Luxury Footer
    footer_txt = "FROGKING.SHOP  •  VERIFIED DIGITAL PROOF OF PURCHASE  •  PRIVATE KEYS ARE NEVER PRINTED HERE"
    fw = draw.textlength(footer_txt, font=f_footer)
    draw.text(((W - fw) / 2, H - 76), footer_txt, font=f_footer, fill=(125, 152, 186, 215))

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


async def send_branded_receipt_card(
    bot: Bot,
    chat_id: int,
    *,
    order_ref: str,
    product_name: str,
    quantity: int,
    total_amount: Decimal | float | str,
    currency: str,
    purchased_at: Optional[str] = None,
    payment_label: str = "Verified & Delivered",
    caption: Optional[str] = None,
    reply_markup=None,
) -> bool:
    """Generate and send the Branded Receipt Card PNG if enabled in StoreSettings."""
    try:
        from bot.database.methods.read import get_store_settings
        from bot.misc.ui_theme import apply_global_button_theme

        settings = await get_store_settings()
        if settings is not None and getattr(settings, "receipt_card_enabled", True) is False:
            return False

        store_name = (
            (getattr(settings, "main_menu_title_en", None) or getattr(settings, "main_menu_title", None) or "FrogKing")
            if settings
            else "FrogKing"
        )
        logo_path = getattr(settings, "main_menu_image_path", None) if settings else None

        try:
            amt_fmt = f"{Decimal(str(total_amount)).quantize(Decimal('0.01'))}"
        except Exception:
            amt_fmt = str(total_amount)

        ts_str = purchased_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")

        png_bytes = generate_receipt_card_png(
            store_name=store_name,
            order_ref=str(order_ref),
            product_name=str(product_name),
            quantity=int(quantity or 1),
            total_amount=amt_fmt,
            currency=str(currency or "USD"),
            purchased_at=ts_str,
            payment_label=payment_label,
            logo_path=logo_path,
        )
        photo = BufferedInputFile(png_bytes, filename=f"receipt_{order_ref}.png")
        themed_markup = await apply_global_button_theme(reply_markup) if reply_markup is not None else None
        cap_html = caption or f"🧾 <b>Verified Order Receipt</b> · <code>{order_ref}</code>"
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=cap_html,
                reply_markup=themed_markup,
                parse_mode="HTML",
            )
        except Exception as send_exc:
            if "custom_emoji" in str(send_exc).lower() or "emoji" in str(send_exc).lower():
                clean_cap = re.sub(r'<tg-emoji\s+emoji-id="\d+">(.*?)</tg-emoji>', r"\1", cap_html)
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=BufferedInputFile(png_bytes, filename=f"receipt_{order_ref}.png"),
                    caption=clean_cap,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            else:
                raise
        return True
    except Exception as exc:
        logger.warning("Failed to send branded receipt card for %s: %s", order_ref, exc)
        return False
