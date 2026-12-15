"""Group 1 Luxury UX: Branded Verified Receipt Card (PNG) Generator."""

from __future__ import annotations

import io
import logging
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from aiogram import Bot
from aiogram.types import BufferedInputFile
from PIL import Image, ImageDraw, ImageFilter, ImageFont

logger = logging.getLogger(__name__)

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
    while len(out) > 3 and draw.textlength(out + "…", font=font) > max_width:
        out = out[:-1]
    return out.rstrip() + "…"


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
    """Render a crisp 960x540 luxury dark Nordic verified order receipt PNG."""
    W, H = 960, 540
    img = Image.new("RGBA", (W, H), (11, 18, 32, 255))
    draw = ImageDraw.Draw(img)

    # 1. Deep Nordic Obsidian vertical gradient
    for y in range(H):
        t = y / H
        r = int(10 + 9 * t)
        g = int(17 + 16 * t)
        b = int(32 + 24 * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b, 255))

    # 2. Ambient aurora glow orbs (emerald top-right + glacier cyan bottom-left)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse((620, -160, 1080, 290), fill=(16, 185, 129, 85))
    gdraw.ellipse((-140, 270, 340, 680), fill=(56, 189, 248, 70))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=75))
    img = Image.alpha_composite(img, glow)

    # 3. Frosted glass overlay layer (proper alpha blending!)
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Main frosted card
    card_rect = (36, 32, W - 36, H - 32)
    odraw.rounded_rectangle(
        card_rect,
        radius=28,
        fill=(15, 24, 42, 218),
        outline=(148, 163, 184, 58),
        width=2,
    )
    # Top emerald-cyan specular accent line inside card
    odraw.rounded_rectangle(
        (68, 33, W - 68, 37),
        radius=2,
        fill=(16, 185, 129, 215),
    )

    # Fonts
    f_brand = _load_font(_FONT_BOLD_CANDIDATES, 28)
    f_sub = _load_font(_FONT_REG_CANDIDATES, 13)
    f_badge = _load_font(_FONT_BOLD_CANDIDATES, 15)
    f_label = _load_font(_FONT_BOLD_CANDIDATES, 12)
    f_prod = _load_font(_FONT_BOLD_CANDIDATES, 28)
    f_price = _load_font(_FONT_BOLD_CANDIDATES, 42)
    f_val = _load_font(_FONT_BOLD_CANDIDATES, 16)
    f_mono = _load_font(_FONT_MONO_CANDIDATES, 15)
    f_footer = _load_font(_FONT_REG_CANDIDATES, 13)

    # Verified badge pill (top right, frosted emerald glass)
    badge_text = "✓  VERIFIED ORDER"
    bw = int(odraw.textlength(badge_text, font=f_badge)) + 38
    bx1 = W - 68
    bx0 = bx1 - bw
    by0, by1 = 70, 112
    odraw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=21,
        fill=(16, 185, 129, 46),
        outline=(52, 211, 153, 210),
        width=2,
    )

    # Divider line
    odraw.line([(68, 146), (W - 68, 146)], fill=(148, 163, 184, 38), width=1)

    # Center Hero Product & Price Box (frosted)
    hero_rect = (68, 168, W - 68, 326)
    odraw.rounded_rectangle(
        hero_rect,
        radius=20,
        fill=(26, 40, 68, 165),
        outline=(56, 189, 248, 72),
        width=1,
    )

    # QTY glass pill
    qty_pill = f"QTY: {quantity}"
    qw = int(odraw.textlength(qty_pill, font=f_label)) + 26
    odraw.rounded_rectangle(
        (96, 266, 96 + qw, 296),
        radius=10,
        fill=(56, 189, 248, 38),
        outline=(56, 189, 248, 130),
        width=1,
    )

    # Metadata 3-Column Strip boxes (wider left column for full Order Reference!)
    meta_y0, meta_y1 = 350, 444
    col_gap = 16
    avail_w = (W - 136) - 2 * col_gap
    col_widths = [int(avail_w * 0.40), int(avail_w * 0.30), avail_w - int(avail_w * 0.40) - int(avail_w * 0.30)]
    col_xs = []
    cur_x = 68
    for cw in col_widths:
        col_xs.append((cur_x, cur_x + cw, cw))
        odraw.rounded_rectangle(
            (cur_x, meta_y0, cur_x + cw, meta_y1),
            radius=16,
            fill=(11, 19, 34, 185),
            outline=(148, 163, 184, 42),
            width=1,
        )
        cur_x += cw + col_gap

    img = Image.alpha_composite(img, overlay)
    draw = ImageDraw.Draw(img)

    # 4. Header: Logo + Store Name (strip leading "Welcome to ")
    logo_x, logo_y, logo_size = 68, 62, 62
    logo_drawn = False
    if logo_path and os.path.exists(logo_path):
        try:
            with Image.open(logo_path) as raw_logo:
                raw_logo = raw_logo.convert("RGBA")
                min_side = min(raw_logo.size)
                left = (raw_logo.width - min_side) // 2
                top = (raw_logo.height - min_side) // 2
                raw_logo = raw_logo.crop((left, top, left + min_side, top + min_side))
                raw_logo = raw_logo.resize((logo_size, logo_size), Image.Resampling.LANCZOS)
                mask = Image.new("L", (logo_size, logo_size), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, logo_size, logo_size), fill=255)
                img.paste(raw_logo, (logo_x, logo_y), mask)
                draw.ellipse(
                    (logo_x - 2, logo_y - 2, logo_x + logo_size + 2, logo_y + logo_size + 2),
                    outline=(56, 189, 248, 190),
                    width=2,
                )
                logo_drawn = True
        except Exception:
            logo_drawn = False

    if not logo_drawn:
        draw.rounded_rectangle(
            (logo_x, logo_y, logo_x + logo_size, logo_y + logo_size),
            radius=18,
            fill=(14, 165, 233, 230),
            outline=(125, 211, 252, 220),
            width=2,
        )
        initials = (_strip_non_bmp_emojis(store_name) or "FK")[:2].upper()
        iw = draw.textlength(initials, font=f_brand)
        draw.text((logo_x + (logo_size - iw) / 2, logo_y + 15), initials, font=f_brand, fill=(255, 255, 255, 255))

    clean_store = _strip_non_bmp_emojis(store_name) or "Digital Store"
    clean_store = re.sub(r"^(welcome\s+to\s+)", "", clean_store, flags=re.IGNORECASE).strip() or clean_store
    clean_store = _truncate_text(draw, clean_store, f_brand, 460)
    draw.text((148, 64), clean_store, font=f_brand, fill=(248, 250, 252, 255))
    draw.text((148, 102), "OFFICIAL VERIFIED DIGITAL RECEIPT", font=f_sub, fill=(148, 163, 184, 255))
    draw.text((bx0 + 19, by0 + 12), badge_text, font=f_badge, fill=(110, 231, 183, 255))

    # 5. Center Hero Texts
    draw.text((96, 188), "PURCHASED ITEM", font=f_label, fill=(56, 189, 248, 245))
    clean_prod = _strip_non_bmp_emojis(product_name) or "Digital Product"
    clean_prod = _truncate_text(draw, clean_prod, f_prod, 520)
    draw.text((96, 212), clean_prod, font=f_prod, fill=(255, 255, 255, 255))
    draw.text((109, 274), qty_pill, font=f_label, fill=(186, 230, 253, 255))

    # Right side of hero box: Total Paid
    amt_str = f"{total_amount} {currency}".strip()
    total_lbl = "TOTAL PAID"
    tlw = draw.textlength(total_lbl, font=f_label)
    aw = draw.textlength(amt_str, font=f_price)
    draw.text((W - 96 - tlw, 194), total_lbl, font=f_label, fill=(148, 163, 184, 240))
    draw.text((W - 96 - aw, 224), amt_str, font=f_price, fill=(52, 211, 153, 255))

    # 6. Metadata Texts (fits cleanly with zero truncation!)
    cols_data = [
        ("ORDER REFERENCE", str(order_ref), True),
        ("STATUS", _strip_non_bmp_emojis(payment_label) or "Paid · Instant", False),
        ("DATE (UTC)", str(purchased_at), False),
    ]
    for (cx0, cx1, cw), (lbl, val, is_mono) in zip(col_xs, cols_data):
        font_use = f_mono if is_mono else f_val
        draw.text((cx0 + 18, meta_y0 + 17), lbl, font=f_label, fill=(148, 163, 184, 235))
        draw.text(
            (cx0 + 18, meta_y0 + 48),
            _truncate_text(draw, val, font_use, cw - 32),
            font=font_use,
            fill=(241, 245, 249, 255),
        )

    # 7. Bottom Footer
    footer_txt = "Secured Instant Delivery  •  Shareable Proof of Purchase  •  Private keys are never printed on this card"
    fw = draw.textlength(footer_txt, font=f_footer)
    draw.text(((W - fw) / 2, H - 68), footer_txt, font=f_footer, fill=(100, 116, 139, 235))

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

        settings = await get_store_settings()
        if settings is not None and getattr(settings, "receipt_card_enabled", True) is False:
            return False

        store_name = (
            (getattr(settings, "main_menu_title_en", None) or getattr(settings, "main_menu_title", None) or "Digital Store")
            if settings
            else "Digital Store"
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
        await bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=caption or f"🧾 <b>Verified Order Receipt</b> · <code>{order_ref}</code>",
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
        return True
    except Exception as exc:
        logger.warning("Failed to send branded receipt card for %s: %s", order_ref, exc)
        return False
