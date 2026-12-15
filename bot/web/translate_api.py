"""Web Admin 1-Click Auto-Translate API (7 Languages: EN, AR, RU, ZH, VI, TR, ES)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

logger = logging.getLogger(__name__)

_GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
_LANG_MAP = {
    "en": "en",
    "ar": "ar",
    "ru": "ru",
    "zh": "zh-CN",
    "vi": "vi",
    "tr": "tr",
    "es": "es",
}


async def _translate_one(
    session: aiohttp.ClientSession,
    sem: asyncio.Semaphore,
    text: str,
    target_code: str,
) -> str:
    tl = _LANG_MAP.get(target_code)
    if not tl or not text.strip():
        return ""
    async with sem:
        try:
            async with session.get(
                _GOOGLE_TRANSLATE_URL,
                params={
                    "client": "gtx",
                    "sl": "auto",
                    "tl": tl,
                    "dt": "t",
                    "q": text,
                },
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status != 200:
                    logger.warning("Auto-translate HTTP %s for lang=%s", resp.status, target_code)
                    return ""
                data = await resp.json(content_type=None)
                if isinstance(data, list) and data and isinstance(data[0], list):
                    return "".join(
                        str(chunk[0]) for chunk in data[0] if isinstance(chunk, list) and chunk and chunk[0]
                    )
        except Exception as exc:
            logger.warning("Auto-translate failed for lang=%s: %s", target_code, exc)
    return ""


async def auto_translate_endpoint(request: Request) -> JSONResponse:
    """Translate one or more text fields into requested target languages (Admin session required)."""
    if not request.session.get("authenticated"):
        return JSONResponse({"ok": False, "error": "Unauthorized — please log in to Admin Panel."}, status_code=401)

    try:
        payload: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400)

    raw_fields = payload.get("fields")
    if not isinstance(raw_fields, dict) or not raw_fields:
        return JSONResponse({"ok": False, "error": "No text fields provided to translate."}, status_code=400)

    raw_targets = payload.get("targets") or list(_LANG_MAP.keys())
    targets = [str(t).lower() for t in raw_targets if str(t).lower() in _LANG_MAP]
    if not targets:
        return JSONResponse({"ok": False, "error": "No valid target languages provided."}, status_code=400)

    # Cap payload size safely to prevent abuse
    fields: dict[str, str] = {}
    for k, v in list(raw_fields.items())[:25]:
        txt = str(v or "").strip()
        if txt:
            fields[str(k)] = txt[:4000]

    if not fields:
        return JSONResponse({"ok": False, "error": "All source fields are empty. Enter English or Arabic text first."}, status_code=400)

    sem = asyncio.Semaphore(8)
    translations: dict[str, dict[str, str]] = {k: {} for k in fields}

    async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
        tasks = []
        keys_order = []
        for field_key, src_text in fields.items():
            for lang in targets:
                keys_order.append((field_key, lang))
                tasks.append(_translate_one(session, sem, src_text, lang))

        results = await asyncio.gather(*tasks)
        for (field_key, lang), translated in zip(keys_order, results):
            if translated:
                translations[field_key][lang] = translated

    return JSONResponse({"ok": True, "translations": translations})


translate_routes = [
    Route("/api/admin/auto-translate", auto_translate_endpoint, methods=["POST"]),
]
