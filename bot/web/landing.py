"""Public 2050 Futuristic Portal Landing Page (/) with ISO/IEC 18004 Pure-Python QR Code Generator."""

from __future__ import annotations

import base64
import logging
import os
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import Route

logger = logging.getLogger(__name__)

_LANDING_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "landing.html"
_QR_BRAND_LOGO_PATH = Path(__file__).resolve().parents[2] / "assets" / "favicon.png"
_QR_BRAND_LOGO_B64: str | None = None


def _get_qr_brand_logo_b64() -> str:
    global _QR_BRAND_LOGO_B64
    if _QR_BRAND_LOGO_B64 is None:
        try:
            if _QR_BRAND_LOGO_PATH.exists():
                _QR_BRAND_LOGO_B64 = base64.b64encode(_QR_BRAND_LOGO_PATH.read_bytes()).decode("ascii")
            else:
                _QR_BRAND_LOGO_B64 = ""
        except Exception:
            _QR_BRAND_LOGO_B64 = ""
    return _QR_BRAND_LOGO_B64

# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 QR Code Generator (Byte Mode, High/Quartile ECC)
# Zero external dependencies — supports any Telegram bot URL up to 74 bytes.
# ---------------------------------------------------------------------------

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf() -> None:
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]


_init_gf()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        next_poly = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coef in enumerate(poly):
            next_poly[j] ^= coef
            next_poly[j + 1] ^= _gf_mul(coef, root)
        poly = next_poly
    return poly


def _rs_encode(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = res[i]
        if factor != 0:
            for j in range(len(gen)):
                res[i + j] ^= _gf_mul(gen[j], factor)
    return res[len(data):]


# Format info 15-bit BCH codes (pre-XORed with 0x5412):
# Error correction level indicator bits: L=01, M=00, Q=11, H=10
def _format_bits(ec_bits: int, mask_id: int) -> int:
    data = (ec_bits << 3) | mask_id
    rem = data << 10
    for i in range(14, 9, -1):
        if rem & (1 << i):
            rem ^= 0x537 << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


# Version specs: (version, size, ec_bits, align_centers, blocks=[(count, data_cw, ec_cw), ...])
# Uses Level H (30% recovery — ideal for center FrogKing emblem!) for URLs <= 44 bytes,
# and Level Q (25% recovery) for longer URLs up to 74 bytes.
_QR_SPECS = [
    # V4-H: 33x33, capacity 34 bytes (36 data cw - 2 header bytes)
    (4, 33, 0b10, [6, 26], [(4, 9, 16)]),
    # V5-H: 37x37, capacity 44 bytes (46 data cw - 2 header bytes)
    (5, 37, 0b10, [6, 30], [(2, 11, 22), (2, 12, 22)]),
    # V6-Q: 41x41, capacity 74 bytes (76 data cw - 2 header bytes)
    (6, 41, 0b11, [6, 34], [(4, 19, 24)]),
]


def _pick_spec(payload_len: int):
    for spec in _QR_SPECS:
        total_data_cw = sum(cnt * dcw for cnt, dcw, _ in spec[4])
        # Byte mode header = 4 bits mode + 8 bits len + 4 bits terminator <= 2 bytes
        if payload_len + 2 <= total_data_cw:
            return spec
    return _QR_SPECS[-1]


def _build_codewords(payload: bytes, blocks: list[tuple[int, int, int]]) -> list[int]:
    total_data_cw = sum(cnt * dcw for cnt, dcw, _ in blocks)
    bits: list[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode (0100) + 8-bit length
    push_bits(0b0100, 4)
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)

    # Terminator up to 4 zero bits
    max_bits = total_data_cw * 8
    term = min(4, max_bits - len(bits))
    push_bits(0, term)
    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for b in bits[i : i + 8]:
            byte_val = (byte_val << 1) | b
        data_bytes.append(byte_val)

    pad_cycle = (0xEC, 0x11)
    pi = 0
    while len(data_bytes) < total_data_cw:
        data_bytes.append(pad_cycle[pi % 2])
        pi += 1

    # Split into RS blocks
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, dcw, ecw in blocks:
        for _ in range(count):
            blk = data_bytes[offset : offset + dcw]
            offset += dcw
            data_blocks.append(blk)
            ec_blocks.append(_rs_encode(blk, ecw))

    # Interleave data codewords, then EC codewords
    interleaved: list[int] = []
    max_dcw = max(len(b) for b in data_blocks)
    for i in range(max_dcw):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    max_ecw = max(len(b) for b in ec_blocks)
    for i in range(max_ecw):
        for blk in ec_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    return interleaved


def _make_base_matrix(size: int, align_centers: list[int]) -> tuple[list[list[int]], list[list[bool]]]:
    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    # 3 Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    on = (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    set_fn(r, c, 1 if on else 0)
                else:
                    set_fn(r, c, 0)

    # Alignment patterns
    for ar in align_centers:
        for ac in align_centers:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    on = max(abs(dr), abs(dc)) != 1
                    set_fn(ar + dr, ac + dc, 1 if on else 0)

    # Timing patterns
    for i in range(8, size - 8):
        val = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            set_fn(6, i, val)
        if not func[i][6]:
            set_fn(i, 6, val)

    # Dark module
    set_fn(size - 8, 8, 1)

    # Reserve format info areas
    for i in range(9):
        if i != 6:
            func[8][i] = True
            func[i][8] = True
    for i in range(8):
        func[8][size - 1 - i] = True
        func[size - 1 - i][8] = True

    return mat, func


def _apply_format(mat: list[list[int]], size: int, fmt: int) -> None:
    # Bit 14 is MSB placed at (8,0) and (size-1,8)
    for i in range(6):
        bit = (fmt >> (14 - i)) & 1
        mat[8][i] = bit
        mat[size - 1 - i][8] = bit
    mat[8][7] = (fmt >> 8) & 1
    mat[size - 7][8] = (fmt >> 8) & 1
    mat[8][8] = (fmt >> 7) & 1
    mat[8][size - 8] = (fmt >> 7) & 1
    mat[7][8] = (fmt >> 6) & 1
    mat[8][size - 7] = (fmt >> 6) & 1
    for i in range(6):
        bit = (fmt >> (5 - i)) & 1
        mat[5 - i][8] = bit
        mat[8][size - 6 + i] = bit


def _mask_cond(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty(mat: list[list[int]], size: int) -> int:
    score = 0
    # Rule 1: adjacent runs >= 5
    for r in range(size):
        run_len = 1
        for c in range(1, size):
            if mat[r][c] == mat[r][c - 1]:
                run_len += 1
                if run_len == 5:
                    score += 3
                elif run_len > 5:
                    score += 1
            else:
                run_len = 1
    for c in range(size):
        run_len = 1
        for r in range(1, size):
            if mat[r][c] == mat[r - 1][c]:
                run_len += 1
                if run_len == 5:
                    score += 3
                elif run_len > 5:
                    score += 1
            else:
                run_len = 1
    # Rule 2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    # Rule 4: dark ratio balance
    dark = sum(sum(row) for row in mat)
    pct = (dark * 100) / (size * size)
    score += int(abs(pct - 50) // 5) * 10
    return score


def generate_qr_matrix(text: str) -> list[list[int]]:
    """Generate a standards-compliant ISO/IEC 18004 QR boolean/0-1 matrix."""
    payload = text.encode("utf-8")
    _, size, ec_bits, align_centers, blocks = _pick_spec(len(payload))
    codewords = _build_codewords(payload, blocks)
    bitstream = [(cw >> shift) & 1 for cw in codewords for shift in range(7, -1, -1)]

    base_mat, func = _make_base_matrix(size, align_centers)

    # Place data bits in classic right-to-left 2-column zigzag
    data_mat = [row[:] for row in base_mat]
    bi = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    data_mat[r][c] = bitstream[bi] if bi < len(bitstream) else 0
                    bi += 1
        col -= 2
        upward = not upward

    best_mat = None
    best_score = 10**9
    for mask_id in range(8):
        cand = [row[:] for row in data_mat]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_cond(mask_id, r, c):
                    cand[r][c] ^= 1
        _apply_format(cand, size, _format_bits(ec_bits, mask_id))
        sc = _penalty(cand, size)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    return best_mat or data_mat


def render_luxury_qr_svg(url: str) -> str:
    """Render a crisp, modern rounded-module Telegram-style SVG QR code with a FrogKing center badge."""
    mat = generate_qr_matrix(url)
    n = len(mat)
    quiet = 3
    vb = n + quiet * 2

    # Leave a safe central cutout for the emblem (well within ECC Level H 30% tolerance!)
    center = n / 2.0
    cutout_half = 3.1

    def in_finder(r: int, c: int) -> bool:
        return (
            (r < 7 and c < 7)
            or (r < 7 and c >= n - 7)
            or (r >= n - 7 and c < 7)
        )

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" role="img" aria-label="Telegram Bot QR Code">',
        "<defs>",
        '  <linearGradient id="qrModGrad" x1="0" y1="0" x2="1" y2="1">',
        '    <stop offset="0%" stop-color="#0f172a"/>',
        '    <stop offset="55%" stop-color="#15294b"/>',
        '    <stop offset="100%" stop-color="#172554"/>',
        "  </linearGradient>",
        '  <linearGradient id="qrEyeGrad" x1="0" y1="0" x2="1" y2="1">',
        '    <stop offset="0%" stop-color="#0ea5e9"/>',
        '    <stop offset="55%" stop-color="#2563eb"/>',
        '    <stop offset="100%" stop-color="#4f46e5"/>',
        "  </linearGradient>",
        '  <linearGradient id="qrBadgeBg" x1="0" y1="0" x2="1" y2="1">',
        '    <stop offset="0%" stop-color="#38bdf8"/>',
        '    <stop offset="55%" stop-color="#0284c7"/>',
        '    <stop offset="100%" stop-color="#4f46e5"/>',
        "  </linearGradient>",
        "</defs>",
        f'<rect width="{vb}" height="{vb}" rx="3.2" fill="#ffffff"/>',
    ]

    # Stylized rounded finder eyes (100% scanner-compliant 7x7 outer + 5x5 white + 3x3 inner)
    for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
        x = fc + quiet
        y = fr + quiet
        parts.append(
            f'<rect x="{x}" y="{y}" width="7" height="7" rx="1.9" fill="url(#qrModGrad)"/>'
            f'<rect x="{x + 1}" y="{y + 1}" width="5" height="5" rx="1.2" fill="#ffffff"/>'
            f'<rect x="{x + 2}" y="{y + 2}" width="3" height="3" rx="0.85" fill="url(#qrEyeGrad)"/>'
        )

    # Rounded data modules
    dot_paths: list[str] = []
    for r in range(n):
        for c in range(n):
            if not mat[r][c] or in_finder(r, c):
                continue
            if abs((r + 0.5) - center) < cutout_half and abs((c + 0.5) - center) < cutout_half:
                continue
            x = c + quiet + 0.08
            y = r + quiet + 0.08
            dot_paths.append(
                f'<rect x="{x:.2f}" y="{y:.2f}" width="0.84" height="0.84" rx="0.34"/>'
            )

    parts.append('<g fill="url(#qrModGrad)">')
    parts.extend(dot_paths)
    parts.append("</g>")

    # Central FrogKing royal blue emblem badge
    bx = quiet + center - 3.05
    by = quiet + center - 3.05
    logo_b64 = _get_qr_brand_logo_b64()
    if logo_b64:
        parts.append(
            f'<defs><clipPath id="qrLogoClip"><rect x="{bx:.2f}" y="{by:.2f}" width="6.1" height="6.1" rx="1.45"/></clipPath></defs>'
            f'<rect x="{bx - 0.6:.2f}" y="{by - 0.6:.2f}" width="7.3" height="7.3" rx="1.9" fill="#ffffff"/>'
            f'<image href="data:image/png;base64,{logo_b64}" x="{bx:.2f}" y="{by:.2f}" width="6.1" height="6.1" clip-path="url(#qrLogoClip)" preserveAspectRatio="xMidYMid slice"/>'
        )
    else:
        parts.append(
            f'<rect x="{bx - 0.55:.2f}" y="{by - 0.55:.2f}" width="6.9" height="6.9" rx="1.8" fill="#ffffff"/>'
            f'<rect x="{bx:.2f}" y="{by:.2f}" width="5.8" height="5.8" rx="1.45" fill="url(#qrBadgeBg)"/>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


_QR_CACHE: dict[str, str] = {}


def _resolve_public_bot_username() -> str:
    """Resolve live Telegram bot username from BotRuntimeController, with clean fallback."""
    try:
        from bot.misc.services.bot_runtime import bot_runtime

        info = bot_runtime.status_dict() or {}
        uname = str(info.get("username") or "").strip().lstrip("@")
        if uname and uname.lower() != "bot":
            return uname
    except Exception:
        pass
    env_uname = str(os.getenv("BOT_PUBLIC_USERNAME", "") or "").strip().lstrip("@")
    if env_uname:
        return env_uname
    return "FrogKing_AiBot"


def _get_cached_qr_svg(bot_url: str) -> str:
    svg = _QR_CACHE.get(bot_url)
    if svg is None:
        svg = render_luxury_qr_svg(bot_url)
        _QR_CACHE[bot_url] = svg
    return svg


async def landing_page(request: Request) -> Response:
    if not _LANDING_TEMPLATE_PATH.exists():
        return HTMLResponse("<h1>FrogKing Digital</h1>", status_code=200)

    bot_username = _resolve_public_bot_username()
    bot_url = f"https://t.me/{bot_username}"
    qr_svg = _get_cached_qr_svg(bot_url)

    html = _LANDING_TEMPLATE_PATH.read_text(encoding="utf-8")
    html = (
        html.replace("__BOT_USERNAME__", bot_username)
        .replace("__BOT_URL__", bot_url)
        .replace("__QR_SVG__", qr_svg)
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


async def bot_qr_svg_endpoint(request: Request) -> Response:
    bot_username = _resolve_public_bot_username()
    bot_url = f"https://t.me/{bot_username}"
    svg = _get_cached_qr_svg(bot_url)
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


landing_routes = [
    Route("/", landing_page, methods=["GET"]),
    Route("/qr-bot.svg", bot_qr_svg_endpoint, methods=["GET"]),
]
