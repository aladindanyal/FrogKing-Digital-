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
    gdraw.ellipse((640, -140, 1080, 290), fill=(16, 185, 129, 78))
    gdraw.ellipse((-140, 280, 340, 680), fill=(56, 189, 248, 65))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=70))
    img = Image.alpha_composite(img, glow)
    draw = ImageDraw.Draw(img)

    # Subtle geometric diagonal accent lines
    for i in range(-2, 12):
        x0 = i * 110
        draw.line([(x0, 0), (x0 + 220, H)], fill=(148, 163, 184, 14), width=1)

    # 3. Frosted main card container
    card_rect = (36, 32, W - 36, H - 32)
    draw.rounded_rectangle(
        card_rect,
        radius=28,
        fill=(18, 28, 48, 224),
        outline=(148, 163, 184, 60),
        width=2,
    )
    # Top emerald-cyan specular accent line inside card
    draw.rounded_rectangle(
        (64, 33, W - 64, 37),
        radius=2,
        fill=(16, 185, 129, 210),
    )

    # Fonts
    f_brand = _load_font(_FONT_BOLD_CANDIDATES, 28)
    f_sub = _load_font(_FONT_REG_CANDIDATES, 14)
    f_badge = _load_font(_FONT_BOLD_CANDIDATES, 16)
    f_label = _load_font(_FONT_BOLD_CANDIDATES, 13)
    f_prod = _load_font(_FONT_BOLD_CANDIDATES, 28)
    f_price = _load_font(_FONT_BOLD_CANDIDATES, 42)
    f_val = _load_font(_FONT_BOLD_CANDIDATES, 18)
    f_mono = _load_font(_FONT_MONO_CANDIDATES, 18)
    f_footer = _load_font(_FONT_REG_CANDIDATES, 14)

    # 4. Header: Logo + Store Name (left) & VERIFIED ORDER badge (right)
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
    clean_store = _truncate_text(draw, clean_store, f_brand, 460)
    draw.text((148, 64), clean_store, font=f_brand, fill=(248, 250, 252, 255))
    draw.text((148, 100), "OFFICIAL VERIFIED DIGITAL RECEIPT", font=f_sub, fill=(148, 163, 184, 255))

    # Verified badge pill (top right)
    badge_text = "✓  VERIFIED ORDER"
    bw = int(draw.textlength(badge_text, font=f_badge)) + 40
    bx1 = W - 68
    bx0 = bx1 - bw
    by0, by1 = 70, 114
    draw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=22,
        fill=(16, 185, 129, 45),
        outline=(16, 185, 129, 230),
        width=2,
    )
    draw.text((bx0 + 20, by0 + 12), badge_text, font=f_badge, fill=(110, 231, 183, 255))

    # Divider line
    draw.line([(68, 146), (W - 68, 146)], fill=(148, 163, 184, 42), width=1)

    # 5. Center Hero Product & Price Box
    hero_rect = (68, 170, W - 68, 326)
    draw.rounded_rectangle(
        hero_rect,
        radius=20,
        fill=(26, 40, 66, 200),
        outline=(56, 189, 248, 65),
        width=1,
    )

    draw.text((96, 190), "PURCHASED ITEM", font=f_label, fill=(56, 189, 248, 235))
    clean_prod = _strip_non_bmp_emojis(product_name) or "Digital Product"
    clean_prod = _truncate_text(draw, clean_prod, f_prod, 520)
    draw.text((96, 214), clean_prod, font=f_prod, fill=(255, 255, 255, 255))

    qty_pill = f"QTY: {quantity}"
    qw = int(draw.textlength(qty_pill, font=f_label)) + 26
    draw.rounded_rectangle(
        (96, 266, 96 + qw, 298),
        radius=10,
        fill=(56, 189, 248, 36),
        outline=(56, 189, 248, 120),
        width=1,
    )
    draw.text((109, 275), qty_pill, font=f_label, fill=(186, 230, 253, 255))

    # Right side of hero box: Total Paid
    amt_str = f"{total_amount} {currency}".strip()
    total_lbl = "TOTAL PAID"
    tlw = draw.textlength(total_lbl, font=f_label)
    aw = draw.textlength(amt_str, font=f_price)
    draw.text((W - 96 - tlw, 194), total_lbl, font=f_label, fill=(148, 163, 184, 240))
    draw.text((W - 96 - aw, 224), amt_str, font=f_price, fill=(52, 211, 153, 255))

    # 6. Metadata 3-Column Strip
    meta_y0, meta_y1 = 350, 444
    col_gap = 18
    total_meta_w = (W - 136) - 2 * col_gap
    col_w = total_meta_w // 3
    cols = [
        ("ORDER REFERENCE", _truncate_text(draw, str(order_ref), f_mono, col_w - 32), True),
        ("STATUS", _truncate_text(draw, _strip_non_bmp_emojis(payment_label) or "Verified & Delivered", f_val, col_w - 32), False),
        ("DATE (UTC)", _truncate_text(draw, str(purchased_at), f_val, col_w - 32), False),
    ]
    for idx, (lbl, val, is_mono) in enumerate(cols):
        cx0 = 68 + idx * (col_w + col_gap)
        cx1 = cx0 + col_w
        draw.rounded_rectangle(
            (cx0, meta_y0, cx1, meta_y1),
            radius=16,
            fill=(15, 24, 42, 210),
            outline=(148, 163, 184, 38),
            width=1,
        )
        draw.text((cx0 + 18, meta_y0 + 16), lbl, font=f_label, fill=(148, 163, 184, 235))
        draw.text(
            (cx0 + 18, meta_y0 + 46),
            val,
            font=f_mono if is_mono else f_val,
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
            parse_mode="HTML",
        )
        return True
    except Exception as exc:
        logger.warning("Failed to send branded receipt card for %s: %s", order_ref, exc)
        return False
