"""Group 1 Luxury UX: Branded Verified Receipt Card (PNG) Generator — 1080x720 FrogKing Signature Glass Edition."""

from __future__ import annotations

import io
import logging
import math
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
_BRAND_ICON_CACHE_DIR = _PROJECT_ROOT / "data" / "brand_icon_cache"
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

_TG_EMOJI_TAG_RE = re.compile(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", re.DOTALL | re.IGNORECASE)
_ANY_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _load_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _strip_html_and_emojis(text: str) -> str:
    """Strip HTML tags (including `<tg-emoji ...>...</tg-emoji>`) and non-BMP emojis safely for Pillow fonts."""
    cleaned = _TG_EMOJI_TAG_RE.sub("", str(text or ""))
    cleaned = _ANY_HTML_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"[\U00010000-\U0010ffff]", "", cleaned)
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
    for cand in _DEFAULT_BRAND_LOGO_CANDIDATES:
        if cand.is_file():
            return str(cand)
    if logo_path and os.path.isfile(logo_path):
        return logo_path
    return None


def _format_human_utc_date(raw_ts: Optional[str]) -> str:
    if not raw_ts:
        return datetime.now(timezone.utc).strftime("%d %b %Y · %H:%M UTC")
    txt = str(raw_ts).strip()
    if "UTC" in txt:
        return txt
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(txt[:19], fmt)
            return dt.strftime("%d %b %Y · %H:%M UTC")
        except ValueError:
            continue
    return txt


def _draw_spaced_text(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font,
    fill: tuple[int, int, int, int],
    tracking: int = 6,
) -> float:
    cur_x = float(x)
    for ch in text:
        draw.text((cur_x, y), ch, font=font, fill=fill)
        cur_x += draw.textlength(ch, font=font) + tracking
    return cur_x


def _draw_gradient_line(
    layer: Image.Image,
    x0: int,
    x1: int,
    y: int,
    thickness: int,
    c_mid: tuple[int, int, int, int],
    c_edge: tuple[int, int, int, int],
) -> None:
    d = ImageDraw.Draw(layer)
    w = max(1, x1 - x0)
    for dx in range(w):
        t = dx / max(1, w - 1)
        bell = math.sin(t * math.pi)  # 0 at edges -> 1 in center
        col = tuple(int(c_edge[i] + (c_mid[i] - c_edge[i]) * bell) for i in range(4))
        d.line([(x0 + dx, y), (x0 + dx, y + thickness - 1)], fill=col)


def _draw_top_specular_bar(
    layer: Image.Image,
    rect: tuple[int, int, int, int],
) -> None:
    x0, y0, x1, y1 = rect
    w = max(1, x1 - x0)
    d = ImageDraw.Draw(layer)
    # Telegram Cyan -> Royal Blue -> Soft Crown Gold -> Telegram Cyan
    stops = [
        (0.0, (56, 189, 248, 0)),
        (0.18, (42, 171, 238, 225)),
        (0.52, (56, 189, 248, 245)),
        (0.82, (251, 191, 36, 210)),
        (1.0, (251, 191, 36, 0)),
    ]
    for dx in range(w):
        t = dx / max(1, w - 1)
        col = stops[-1][1]
        for idx in range(len(stops) - 1):
            t0, c0 = stops[idx]
            t1, c1 = stops[idx + 1]
            if t0 <= t <= t1:
                u = (t - t0) / max(1e-6, t1 - t0)
                col = tuple(int(c0[i] + (c1[i] - c0[i]) * u) for i in range(4))
                break
        d.line([(x0 + dx, y0), (x0 + dx, y1)], fill=col)


def _draw_silk_mesh_waves(img: Image.Image) -> Image.Image:
    """Sculpted multi-layered 3D silk contour waves sweeping edge-to-edge."""
    W, H = img.size
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # Top sculpted silk wave ribbon
    for i in range(20):
        alpha = max(7, 32 - i)
        pts = []
        for x in range(-24, W + 28, 16):
            t = (x + 24) / (W + 52)
            base_y = -62 + 162 * math.sin(t * 2.55 - 0.15) + 40 * math.cos(t * 4.2)
            spread = i * (3.9 + 2.8 * math.sin(t * 3.1 + 0.5))
            pts.append((x, base_y + spread))
        d.line(pts, fill=(92, 198, 248, alpha), width=1)

    # Bottom sculpted silk wave ribbon
    for i in range(24):
        alpha = max(9, 44 - i)
        pts = []
        for x in range(-24, W + 28, 16):
            t = (x + 24) / (W + 52)
            base_y = H - 24 - 66 * math.sin(t * 3.55 - 0.45) + 26 * math.cos(t * 6.0)
            spread = i * (3.4 + 2.2 * math.sin(t * 3.9 + 0.8))
            pts.append((x, base_y + spread - 36))
        d.line(pts, fill=(64, 180, 242, alpha), width=1)

    return Image.alpha_composite(img, layer)


def _draw_telegram_verified_seal(img: Image.Image, cx: int, cy: int, radius: int = 19) -> None:
    """Draw the iconic Telegram official scalloped starburst Verified Blue Seal with crisp white checkmark (3x SSAA)."""
    sc = 3
    dim = (radius * 2 + 12) * sc
    tmp = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    c = dim / 2.0
    r_base = radius * sc

    # Smooth 8-scallop Telegram verified rosette silhouette
    lobes = 8
    poly = []
    steps = 96
    for i in range(steps):
        ang = (2.0 * math.pi * i) / steps
        r = r_base * (0.91 + 0.11 * math.cos(lobes * ang))
        poly.append((c + r * math.cos(ang), c + r * math.sin(ang)))
    # Outer soft halo
    td.polygon(poly, fill=(42, 171, 238, 255))
    # Subtle inner bright top highlight
    inner_poly = []
    for i in range(steps):
        ang = (2.0 * math.pi * i) / steps
        r = r_base * 0.84 * (0.92 + 0.08 * math.cos(lobes * ang))
        inner_poly.append((c + r * math.cos(ang), c - 1.5 * sc + r * math.sin(ang)))
    td.polygon(inner_poly, fill=(56, 189, 248, 255))

    # Crisp white official checkmark inside seal
    p1 = (c - r_base * 0.36, c + r_base * 0.03)
    p2 = (c - r_base * 0.08, c + r_base * 0.32)
    p3 = (c + r_base * 0.42, c - r_base * 0.28)
    sw = max(2, int(radius * 0.21)) * sc
    td.line([p1, p2, p3], fill=(255, 255, 255, 255), width=sw, joint="curve")
    er = sw / 2.0
    for px, py in (p1, p2, p3):
        td.ellipse((px - er, py - er, px + er, py + er), fill=(255, 255, 255, 255))

    final_sz = radius * 2 + 12
    tmp = tmp.resize((final_sz, final_sz), Image.Resampling.LANCZOS)
    img.alpha_composite(tmp, (cx - final_sz // 2, cy - final_sz // 2))


def _draw_icon_cube(img: Image.Image, x: int, y: int, size: int = 54) -> None:
    """3x supersampled Telegram-blue 3D isometric box icon (Quantity)."""
    sc = 3
    dim = size * sc
    tmp = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    cx, cy = dim // 2, dim // 2
    r = int(dim * 0.42)
    top = (cx, cy - r)
    ur = (cx + int(r * 0.88), cy - int(r * 0.44))
    lr = (cx + int(r * 0.88), cy + int(r * 0.44))
    bot = (cx, cy + r)
    ll = (cx - int(r * 0.88), cy + int(r * 0.44))
    ul = (cx - int(r * 0.88), cy - int(r * 0.44))
    mid = (cx, cy + int(r * 0.04))

    td.polygon([top, ur, mid, ul], fill=(56, 189, 248, 95))
    td.polygon([ul, mid, bot, ll], fill=(42, 171, 238, 70))
    td.polygon([mid, ur, lr, bot], fill=(37, 99, 235, 86))
    stroke = 3 * sc
    outline = (96, 200, 255, 255)
    td.polygon([top, ur, lr, bot, ll, ul], outline=outline, width=stroke)
    td.line([ul, mid, ur], fill=outline, width=stroke)
    td.line([mid, bot], fill=outline, width=stroke)
    t1 = ((top[0] + ul[0]) // 2, (top[1] + ul[1]) // 2)
    t2 = ((ur[0] + mid[0]) // 2, (ur[1] + mid[1]) // 2)
    td.line([t1, t2], fill=(210, 238, 255, 230), width=max(2, stroke - sc))

    tmp = tmp.resize((size, size), Image.Resampling.LANCZOS)
    img.alpha_composite(tmp, (x, y))


def _draw_icon_bill(img: Image.Image, x: int, y: int, size: int = 54) -> None:
    """3x supersampled glowing cyan-mint banknote icon (Total)."""
    sc = 3
    dim = size * sc
    tmp = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    pad_x = int(dim * 0.05)
    pad_y = int(dim * 0.20)
    rect = (pad_x, pad_y, dim - pad_x, dim - pad_y)
    stroke = 3 * sc
    col = (56, 224, 198, 255)
    td.rounded_rectangle(rect, radius=7 * sc, fill=(14, 165, 233, 62), outline=col, width=stroke)
    cx, cy = dim // 2, dim // 2
    cr = int(dim * 0.16)
    td.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), outline=col, width=stroke)
    dot_r = int(dim * 0.045)
    td.ellipse((pad_x + 8 * sc - dot_r, cy - dot_r, pad_x + 8 * sc + dot_r, cy + dot_r), fill=col)
    td.ellipse((dim - pad_x - 8 * sc - dot_r, cy - dot_r, dim - pad_x - 8 * sc + dot_r, cy + dot_r), fill=col)

    tmp = tmp.resize((size, size), Image.Resampling.LANCZOS)
    img.alpha_composite(tmp, (x, y))


def _draw_icon_clock(img: Image.Image, x: int, y: int, size: int = 54) -> None:
    """3x supersampled Telegram sky-blue clock icon (Purchase Time)."""
    sc = 3
    dim = size * sc
    tmp = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    pad = int(dim * 0.09)
    stroke = 3 * sc
    col = (96, 200, 255, 255)
    td.ellipse((pad, pad, dim - pad, dim - pad), fill=(42, 171, 238, 62), outline=col, width=stroke)
    cx, cy = dim // 2, dim // 2
    td.line([(cx, cy), (cx, int(dim * 0.26))], fill=(224, 244, 255, 255), width=stroke)
    td.line([(cx, cy), (int(dim * 0.71), int(dim * 0.63))], fill=(224, 244, 255, 255), width=stroke)
    dot_r = 2 * sc
    td.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=(255, 255, 255, 255))

    tmp = tmp.resize((size, size), Image.Resampling.LANCZOS)
    img.alpha_composite(tmp, (x, y))


def _paste_product_logo_tile(
    img: Image.Image,
    *,
    x: int,
    y: int,
    size: int,
    product_name: str,
    product_logo_bytes: Optional[bytes] = None,
) -> None:
    """Render a crisp rounded squircle product brand tile (real Telegram brand icon or luxury sapphire monogram)."""
    draw = ImageDraw.Draw(img)
    radius = int(size * 0.24)
    pasted = False

    if product_logo_bytes:
        try:
            with Image.open(io.BytesIO(product_logo_bytes)) as raw_ic:
                raw_ic = raw_ic.convert("RGBA")
                bbox = raw_ic.getbbox()
                if bbox:
                    bw = bbox[2] - bbox[0]
                    bh = bbox[3] - bbox[1]
                    if bw > 8 and bh > 8:
                        pad_b = max(2, int(max(bw, bh) * 0.06))
                        cx = (bbox[0] + bbox[2]) / 2
                        cy = (bbox[1] + bbox[3]) / 2
                        side = min(max(raw_ic.width, raw_ic.height), max(bw, bh) + 2 * pad_b)
                        x0 = max(0, int(cx - side / 2))
                        y0 = max(0, int(cy - side / 2))
                        x1 = min(raw_ic.width, int(cx + side / 2))
                        y1 = min(raw_ic.height, int(cy + side / 2))
                        if x1 - x0 > 12 and y1 - y0 > 12:
                            raw_ic = raw_ic.crop((x0, y0, x1, y1))

                w_ic, h_ic = raw_ic.size
                corner_alphas = [
                    raw_ic.getpixel((0, 0))[3],
                    raw_ic.getpixel((w_ic - 1, 0))[3],
                    raw_ic.getpixel((0, h_ic - 1))[3],
                    raw_ic.getpixel((w_ic - 1, h_ic - 1))[3],
                ]
                has_transparent_bg = sum(1 for a in corner_alphas if a < 180) >= 3

                tile = Image.new("RGBA", (size, size), (0, 0, 0, 0))
                if has_transparent_bg:
                    ImageDraw.Draw(tile).rounded_rectangle(
                        (0, 0, size, size),
                        radius=radius,
                        fill=(248, 250, 252, 255),
                    )
                    inner = int(size * 0.78)
                    ic_resized = raw_ic.resize((inner, inner), Image.Resampling.LANCZOS)
                    off = (size - inner) // 2
                    tile.alpha_composite(ic_resized, (off, off))
                else:
                    ic_resized = raw_ic.resize((size, size), Image.Resampling.LANCZOS)
                    mask = Image.new("L", (size, size), 0)
                    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), radius=radius, fill=255)
                    tile.paste(ic_resized, (0, 0), mask)

                img.alpha_composite(tile, (x, y))
                draw.rounded_rectangle(
                    (x - 1, y - 1, x + size + 1, y + size + 1),
                    radius=radius + 1,
                    outline=(125, 211, 252, 165),
                    width=2,
                )
                pasted = True
        except Exception as exc:
            logger.debug("Product logo tile decode fallback: %s", exc)
            pasted = False

    if not pasted:
        draw.rounded_rectangle(
            (x, y, x + size, y + size),
            radius=radius,
            fill=(18, 56, 124, 245),
            outline=(56, 189, 248, 200),
            width=2,
        )
        words = re.findall(r"[A-Za-z0-9]+", _strip_html_and_emojis(product_name) or "FK")
        if len(words) >= 2:
            mono = (words[0][0] + words[1][0]).upper()
        elif words:
            mono = words[0][:2].upper()
        else:
            mono = "FK"
        f_mono = _load_font(_FONT_BOLD_CANDIDATES, int(size * 0.43))
        mw = draw.textlength(mono, font=f_mono)
        draw.text((x + (size - mw) / 2, y + size * 0.24), mono, font=f_mono, fill=(248, 250, 252, 255))


async def resolve_product_brand_icon_bytes(
    bot: Optional[Bot],
    *,
    product_name: str = "",
    item_id: Optional[int] = None,
    custom_emoji_id: Optional[str] = None,
) -> Optional[bytes]:
    """Fetch & permanently cache the crisp static PNG/WEBP image of a product's Telegram Brand Custom Emoji."""
    eid = str(custom_emoji_id or "").strip()

    if not eid.isdigit() and item_id:
        try:
            from sqlalchemy import select
            from bot.database import Database
            from bot.database.models.main import Goods
            from bot.database.methods.read import get_category_icon_map

            async with Database().session() as s:
                g = (await s.execute(select(Goods).where(Goods.id == int(item_id)))).scalar_one_or_none()
                if g:
                    cand = str(getattr(g, "icon_custom_emoji_id", "") or "").strip()
                    if cand.isdigit():
                        eid = cand
                    elif getattr(g, "category_id", None):
                        cmap = await get_category_icon_map([g.category_id])
                        cand_c = str(cmap.get(int(g.category_id), "") or "").strip()
                        if cand_c.isdigit():
                            eid = cand_c
        except Exception:
            pass

    if not eid.isdigit() and product_name:
        try:
            from bot.misc.brand_icons import match_brand_icon
            cand_m = str(match_brand_icon(product_name) or "").strip()
            if cand_m.isdigit():
                eid = cand_m
        except Exception:
            pass

    if not eid.isdigit():
        return None

    try:
        _BRAND_ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path = _BRAND_ICON_CACHE_DIR / f"{eid}.png"
        if cache_path.is_file() and cache_path.stat().st_size > 100:
            return cache_path.read_bytes()
    except Exception:
        cache_path = None

    if bot is None:
        return None

    try:
        stickers = await bot.get_custom_emoji_stickers([eid])
        if not stickers:
            return None
        st = stickers[0]
        file_id = None
        if not getattr(st, "is_animated", False) and not getattr(st, "is_video", False):
            file_id = st.file_id
        elif getattr(st, "thumbnail", None) and getattr(st.thumbnail, "file_id", None):
            file_id = st.thumbnail.file_id

        if not file_id:
            return None

        buf = io.BytesIO()
        await bot.download(file_id, destination=buf)
        raw_bytes = buf.getvalue()
        if not raw_bytes:
            return None

        with Image.open(io.BytesIO(raw_bytes)) as pil_im:
            out = io.BytesIO()
            pil_im.convert("RGBA").save(out, format="PNG")
            png_bytes = out.getvalue()

        if cache_path is not None:
            try:
                cache_path.write_bytes(png_bytes)
            except Exception:
                pass
        return png_bytes
    except Exception as exc:
        logger.debug("Could not fetch custom emoji image %s: %s", eid, exc)
        return None


def generate_receipt_card_png(
    *,
    store_name: str,
    order_ref: str,
    product_name: str,
    quantity: int,
    total_amount: str,
    currency: str,
    purchased_at: str,
    payment_label: str = "Purchase confirmed",
    logo_path: Optional[str] = None,
    product_logo_bytes: Optional[bytes] = None,
) -> bytes:
    """Render a bold, ultra-luxury 1080x720 (3:2) FrogKing Verified Receipt PNG with Telegram Verified Blue Seal & real product logo."""
    W, H = 1080, 720
    img = Image.new("RGBA", (W, H), (7, 15, 30, 255))
    draw = ImageDraw.Draw(img)

    # 1. Deep Royal Obsidian-Sapphire vertical gradient
    for y in range(H):
        t = y / H
        r = int(11 - 5 * t + 3 * math.sin(t * math.pi))
        g = int(24 - 10 * t + 6 * math.sin(t * math.pi))
        b = int(48 - 17 * t + 11 * math.sin(t * math.pi))
        draw.line([(0, y), (W, y)], fill=(r, g, b, 255))

    # 2. Signature FrogKing ambient aurora (Telegram Blue + Royal Sapphire + subtle Crown Gold sheen)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse((-110, -130, 500, 360), fill=(34, 158, 217, 94))     # Telegram Blue behind logo
    gdraw.ellipse((590, -140, 1180, 310), fill=(37, 99, 235, 84))      # Royal Sapphire behind verified badge
    gdraw.ellipse((620, 360, 1180, 820), fill=(14, 165, 233, 68))      # Luminous cyan behind total
    gdraw.ellipse((-40, 380, 440, 810), fill=(245, 158, 11, 26))       # Subtle crown gold warmth
    glow = glow.filter(ImageFilter.GaussianBlur(radius=92))
    img = Image.alpha_composite(img, glow)

    # 3. Sculpted 3D silk mesh waves
    img = _draw_silk_mesh_waves(img)

    # 4. Signature Frosted Outer Luxury Card Frame + Top Specular Gradient Accent + Luminous Divider
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Subtle outer glass hairline frame (gives unmistakable FrogKing luxury card presence!)
    frame_rect = (22, 20, W - 22, H - 20)
    odraw.rounded_rectangle(
        frame_rect,
        radius=30,
        fill=(10, 20, 40, 88),
        outline=(125, 211, 252, 58),
        width=2,
    )
    # Top edge luminous Cyan -> Sapphire -> Gold accent line
    _draw_top_specular_bar(overlay, (76, 21, W - 76, 24))

    # Fonts (Bold, big, high-impact scale matching reference screenshot!)
    f_brand = _load_font(_FONT_BOLD_CANDIDATES, 34)
    f_badge = _load_font(_FONT_BOLD_CANDIDATES, 27)
    f_prod_xl = _load_font(_FONT_BOLD_CANDIDATES, 50)
    f_prod_lg = _load_font(_FONT_BOLD_CANDIDATES, 44)
    f_prod_sub = _load_font(_FONT_REG_CANDIDATES, 36)
    f_row_lbl = _load_font(_FONT_REG_CANDIDATES, 39)
    f_row_val = _load_font(_FONT_BOLD_CANDIDATES, 42)
    f_total_val = _load_font(_FONT_BOLD_CANDIDATES, 54)
    f_date_val = _load_font(_FONT_BOLD_CANDIDATES, 37)
    f_foot = _load_font(_FONT_BOLD_CANDIDATES, 15)

    # Top-right Telegram Blue Verified Pill: [Telegram Starburst ✓] Purchase confirmed
    badge_txt = "Purchase confirmed"
    bw = int(odraw.textlength(badge_txt, font=f_badge)) + 102
    bx1 = W - 56
    bx0 = bx1 - bw
    by0, by1 = 44, 120
    odraw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=38,
        fill=(16, 62, 108, 168),
        outline=(56, 189, 248, 195),
        width=2,
    )

    # Glowing horizontal divider fading softly at edges
    _draw_gradient_line(overlay, 56, W - 56, 348, 2, (96, 198, 255, 135), (56, 189, 248, 18))

    img = Image.alpha_composite(img, overlay)

    # Draw authentic Telegram Scalloped Verified Blue Checkmark Seal inside pill
    _draw_telegram_verified_seal(img, bx0 + 38, (by0 + by1) // 2, radius=19)

    # Draw 3 large 54px crisp vector icons for Quantity, Total, Purchase
    row_ys = [388, 484, 580]
    _draw_icon_cube(img, 56, row_ys[0], size=54)
    _draw_icon_bill(img, 56, row_ys[1], size=54)
    _draw_icon_clock(img, 56, row_ys[2], size=54)

    # 5. Header Left: Big Crisp FrogKing Logo (74x74) + Spaced Wordmark (HTML/tg-emoji stripped!)
    logo_x, logo_y, logo_sz = 56, 45, 74
    resolved_logo = _resolve_brand_logo(logo_path)
    draw = ImageDraw.Draw(img)
    logo_ok = False
    if resolved_logo:
        try:
            with Image.open(resolved_logo) as raw_logo:
                raw_logo = raw_logo.convert("RGBA")
                side = min(raw_logo.size)
                l_off = (raw_logo.width - side) // 2
                t_off = (raw_logo.height - side) // 2
                raw_logo = raw_logo.crop((l_off, t_off, l_off + side, t_off + side))
                raw_logo = raw_logo.resize((logo_sz, logo_sz), Image.Resampling.LANCZOS)
                mask = Image.new("L", (logo_sz, logo_sz), 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, logo_sz, logo_sz), radius=18, fill=255)
                img.paste(raw_logo, (logo_x, logo_y), mask)
                draw.rounded_rectangle(
                    (logo_x - 2, logo_y - 2, logo_x + logo_sz + 2, logo_y + logo_sz + 2),
                    radius=20,
                    outline=(125, 211, 252, 220),
                    width=2,
                )
                logo_ok = True
        except Exception:
            logo_ok = False

    clean_store = _strip_html_and_emojis(store_name)
    clean_store = re.sub(r"^(welcome\s+to\s+)", "", clean_store, flags=re.IGNORECASE).strip()
    if not clean_store or len(clean_store) < 2:
        clean_store = "FrogKing"
    brand_display = clean_store.upper()[:12]
    brand_x = (logo_x + logo_sz + 22) if logo_ok else 56
    _draw_spaced_text(draw, brand_x, 63, brand_display, f_brand, (248, 250, 255, 255), tracking=6)
    draw.text((bx0 + 70, by0 + 21), badge_txt, font=f_badge, fill=(224, 244, 255, 255))

    # 6. Hero Product Row: Big 116x116 Product Brand Logo + Bold Product Title (+ refined subtitle if parenthetical!)
    prod_logo_x, prod_logo_y, prod_logo_sz = 56, 174, 116
    _paste_product_logo_tile(
        img,
        x=prod_logo_x,
        y=prod_logo_y,
        size=prod_logo_sz,
        product_name=product_name,
        product_logo_bytes=product_logo_bytes,
    )
    draw = ImageDraw.Draw(img)

    clean_prod = _strip_html_and_emojis(product_name) or "Digital Product"
    title_x = prod_logo_x + prod_logo_sz + 30
    title_max_w = W - 56 - title_x

    # Smart parenthetical split: e.g. "YouTube Premium 12 months (full warranty)" -> bold main + soft subtitle!
    paren_m = re.match(r"^(.+?)\s*(\([^()]{3,42}\))$", clean_prod)
    if paren_m and draw.textlength(paren_m.group(1).strip(), font=f_prod_xl) <= title_max_w:
        main_title = paren_m.group(1).strip()
        sub_title = _truncate_text(draw, paren_m.group(2).strip(), f_prod_sub, title_max_w)
        draw.text((title_x, prod_logo_y + 4), main_title, font=f_prod_xl, fill=(255, 255, 255, 255))
        draw.text((title_x, prod_logo_y + 68), sub_title, font=f_prod_sub, fill=(176, 198, 224, 240))
    else:
        prod_font = f_prod_xl if draw.textlength(clean_prod, font=f_prod_xl) <= title_max_w else f_prod_lg
        prod_lines = _wrap_text(draw, clean_prod, prod_font, title_max_w, max_lines=2)
        line_h = 60 if prod_font == f_prod_xl else 54
        total_h = line_h * max(1, len(prod_lines))
        py = prod_logo_y + (prod_logo_sz - total_h) / 2 - 4
        for ln in prod_lines:
            draw.text((title_x, py), ln, font=prod_font, fill=(255, 255, 255, 255))
            py += line_h

    # 7. Clean Bold 3-Row Details Section (Quantity / Total / Purchase Date)
    lbl_x = 132
    right_x = W - 56
    lbl_col = (168, 188, 214, 245)

    # Row 1: Quantity
    qty_int = max(1, int(quantity or 1))
    qty_val = f"{qty_int} pc" if qty_int == 1 else f"{qty_int} pcs"
    draw.text((lbl_x, row_ys[0] + 5), "Quantity:", font=f_row_lbl, fill=lbl_col)
    qw = draw.textlength(qty_val, font=f_row_val)
    draw.text((right_x - qw, row_ys[0] + 3), qty_val, font=f_row_val, fill=(248, 250, 252, 255))

    # Row 2: Total (vibrant luminous electric-cyan-mint highlight!)
    cur_clean = str(currency or "USD").strip().upper()
    tot_str = f"${total_amount} {cur_clean}" if cur_clean in ("USD", "USDT") else f"{total_amount} {cur_clean}"
    draw.text((lbl_x, row_ys[1] + 5), "Total:", font=f_row_lbl, fill=lbl_col)
    tw = draw.textlength(tot_str, font=f_total_val)
    draw.text((right_x - tw, row_ys[1] - 5), tot_str, font=f_total_val, fill=(64, 232, 206, 255))

    # Row 3: Purchase Date UTC
    date_val = _format_human_utc_date(purchased_at)
    draw.text((lbl_x, row_ys[2] + 5), "Purchase:", font=f_row_lbl, fill=lbl_col)
    dw = draw.textlength(date_val, font=f_date_val)
    draw.text((right_x - dw, row_ys[2] + 7), date_val, font=f_date_val, fill=(241, 245, 249, 255))

    # Subtle FrogKing verified signature at bottom-center inside frame
    sig = "F R O G K I N G . S H O P   ·   V E R I F I E D   I N S T A N T   D E L I V E R Y"
    sw = draw.textlength(sig, font=f_foot)
    draw.text(((W - sw) / 2, H - 52), sig, font=f_foot, fill=(130, 166, 204, 155))

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


async def build_branded_receipt_png_bytes(
    bot: Optional[Bot],
    *,
    order_ref: str,
    product_name: str,
    quantity: int,
    total_amount: Decimal | float | str,
    currency: str = "USD",
    purchased_at: Optional[str] = None,
    payment_label: str = "Purchase confirmed",
    item_id: Optional[int] = None,
    custom_emoji_id: Optional[str] = None,
) -> bytes:
    """Async builder that loads StoreSettings + product's real Telegram brand logo & returns PNG bytes."""
    from bot.database.methods.read import get_store_settings

    settings = await get_store_settings()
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

    ts_str = _format_human_utc_date(purchased_at)
    prod_logo_bytes = await resolve_product_brand_icon_bytes(
        bot,
        product_name=str(product_name),
        item_id=item_id,
        custom_emoji_id=custom_emoji_id,
    )

    return generate_receipt_card_png(
        store_name=store_name,
        order_ref=str(order_ref),
        product_name=str(product_name),
        quantity=int(quantity or 1),
        total_amount=amt_fmt,
        currency=str(currency or "USD"),
        purchased_at=ts_str,
        payment_label=payment_label,
        logo_path=logo_path,
        product_logo_bytes=prod_logo_bytes,
    )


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
    item_id: Optional[int] = None,
    custom_emoji_id: Optional[str] = None,
) -> bool:
    """Generate and send the Branded Receipt Card PNG if enabled in StoreSettings."""
    try:
        from bot.database.methods.read import get_store_settings
        from bot.misc.ui_theme import apply_global_button_theme

        settings = await get_store_settings()
        if settings is not None and getattr(settings, "receipt_card_enabled", True) is False:
            return False

        png_bytes = await build_branded_receipt_png_bytes(
            bot,
            order_ref=str(order_ref),
            product_name=str(product_name),
            quantity=int(quantity or 1),
            total_amount=total_amount,
            currency=str(currency or "USD"),
            purchased_at=purchased_at,
            payment_label=payment_label,
            item_id=item_id,
            custom_emoji_id=custom_emoji_id,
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
