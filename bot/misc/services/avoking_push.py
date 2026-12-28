"""Pure-Python RFC 8291 (aes128gcm) + RFC 8292 (VAPID ES256) Web Push Engine for AvoKing PWA.

Zero extra third-party push packages required — built directly on `cryptography` + `aiohttp`
for 100% compatibility with iOS 16.4+ Safari Home Screen PWAs, Android Chrome FCM, and Desktop Edge/Firefox.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import struct
import time
import urllib.parse
from typing import Any, Optional

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.database.main import Database
from bot.database.models.main import (
    Goods,
    WebAbandonedIntent,
    WebOrder,
    WebProductConfig,
    WebRestockAlert,
    WebStoreSettings,
    WebVisitor,
)
from bot.misc.services.avoking_localizer import smart_split_product_name
from bot.misc.services.avoking_service import (
    compute_product_jod_pricing,
    get_or_create_web_settings,
    load_stock_map,
)
from bot.misc.services.payment_verifiers import decrypt_provider_secret, encrypt_provider_secret
from bot.misc.services.sale_service import get_active_sales_context

logger = logging.getLogger(__name__)


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    s = (data or "").strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


async def ensure_vapid_keys(session: AsyncSession) -> tuple[str, ec.EllipticCurvePrivateKey]:
    """Ensure singleton WebStoreSettings has a durable P-256 VAPID keypair and return (public_b64u, private_key)."""
    settings = await get_or_create_web_settings(session)
    if settings.vapid_public_key and settings.vapid_private_key:
        try:
            pem_plain = decrypt_provider_secret(settings.vapid_private_key)
            priv = serialization.load_pem_private_key(pem_plain.encode("utf-8"), password=None)
            if isinstance(priv, ec.EllipticCurvePrivateKey):
                return settings.vapid_public_key.strip(), priv
        except Exception as exc:
            logger.warning("Regenerating unreadable AvoKing VAPID private key: %s", exc)

    priv = ec.generate_private_key(ec.SECP256R1())
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    pub_b64 = _b64u_encode(pub_bytes)
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    settings.vapid_public_key = pub_b64
    settings.vapid_private_key = encrypt_provider_secret(priv_pem)
    await session.flush()
    return pub_b64, priv


def encrypt_webpush_payload(payload_bytes: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    """Encrypt push JSON bytes strictly according to RFC 8291 (`aes128gcm`)."""
    ua_pub_bytes = _b64u_decode(p256dh_b64)
    auth_secret = _b64u_decode(auth_b64)

    ua_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)
    as_private_key = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )

    ecdh_secret = as_private_key.exchange(ec.ECDH(), ua_public_key)
    salt = os.urandom(16)

    # RFC 8291 Section 3.3 Key Derivation
    ikm_info = b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=auth_secret, info=ikm_info).derive(ecdh_secret)

    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00").derive(ikm)

    # Record delimiter 0x02 marks final record
    ciphertext = AESGCM(cek).encrypt(nonce, payload_bytes + b"\x02", None)
    header = salt + struct.pack("!I", 4096) + bytes([len(as_pub_bytes)]) + as_pub_bytes
    return header + ciphertext


def build_vapid_authorization(
    endpoint: str,
    public_key_b64: str,
    private_key: ec.EllipticCurvePrivateKey,
    subject: str = "mailto:support@avoking.shop",
) -> str:
    """Build RFC 8292 `Authorization: vapid t=<es256_jwt>, k=<pub>` header."""
    parsed = urllib.parse.urlparse(endpoint)
    aud = f"{parsed.scheme}://{parsed.netloc}"

    header_b64 = _b64u_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    claims = {
        "aud": aud,
        "exp": int(time.time()) + 12 * 3600,
        "sub": subject,
    }
    claims_b64 = _b64u_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")

    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jwt_token = f"{header_b64}.{claims_b64}.{_b64u_encode(raw_sig)}"
    return f"vapid t={jwt_token}, k={public_key_b64}"


async def send_web_push(
    http: aiohttp.ClientSession,
    subscription: dict[str, Any],
    *,
    title: str,
    body: str,
    url: str,
    pub_b64: str,
    priv_key: ec.EllipticCurvePrivateKey,
    subject: str,
) -> tuple[bool, int, str]:
    """Send one encrypted Web Push notification. Returns (ok, http_status, detail)."""
    endpoint = str(subscription.get("endpoint") or "").strip()
    keys = subscription.get("keys") if isinstance(subscription.get("keys"), dict) else {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not endpoint or not p256dh or not auth:
        return False, 400, "Incomplete subscription keys"

    payload_json = json.dumps(
        {
            "title": title[:120],
            "body": body[:280],
            "url": url or "/",
        },
        ensure_ascii=False,
    ).encode("utf-8")

    try:
        encrypted = encrypt_webpush_payload(payload_json, p256dh, auth)
        auth_header = build_vapid_authorization(endpoint, pub_b64, priv_key, subject=subject)
    except Exception as exc:
        return False, 500, f"Encryption error: {exc}"

    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Encoding": "aes128gcm",
        "TTL": "86400",
        "Urgency": "high",
        "Authorization": auth_header,
    }
    try:
        async with http.post(endpoint, data=encrypted, headers=headers, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if 200 <= resp.status < 300:
                return True, resp.status, "ok"
            txt = (await resp.text())[:180]
            return False, resp.status, txt
    except Exception as exc:
        return False, 0, str(exc)[:180]


async def resolve_push_segment_visitor_ids(session: AsyncSession) -> dict[str, set[int]]:
    """Return visitor_id sets for every actionable Web Push segment (only among push-subscribed visitors)."""
    sub_vids = set(
        int(vid)
        for vid in (
            await session.execute(select(WebVisitor.id).where(WebVisitor.push_subscription.isnot(None)))
        ).scalars().all()
    )
    if not sub_vids:
        return {k: set() for k in ("all", "pending_orders", "abandoned", "repeat_vip", "buyers", "non_buyers", "restock")}

    order_rows = (
        await session.execute(
            select(WebOrder.visitor_id, WebOrder.status).where(WebOrder.visitor_id.in_(sub_vids))
        )
    ).all()
    pending_vids: set[int] = set()
    completed_counts: dict[int, int] = {}
    for vid, st in order_rows:
        if vid is None:
            continue
        iv = int(vid)
        if st == "pending_whatsapp":
            pending_vids.add(iv)
        elif st in ("paid", "completed"):
            completed_counts[iv] = completed_counts.get(iv, 0) + 1

    buyers_vids = set(completed_counts.keys())
    repeat_vip_vids = {vid for vid, cnt in completed_counts.items() if cnt >= 2}
    non_buyers_vids = sub_vids - buyers_vids

    abandoned_vids = set(
        int(vid)
        for vid in (
            await session.execute(
                select(WebAbandonedIntent.visitor_id).where(
                    WebAbandonedIntent.visitor_id.in_(sub_vids),
                    WebAbandonedIntent.status.in_(("open", "offered")),
                )
            )
        ).scalars().all()
        if vid is not None
    )
    restock_vids = set(
        int(vid)
        for vid in (
            await session.execute(
                select(WebRestockAlert.visitor_id).where(
                    WebRestockAlert.visitor_id.in_(sub_vids),
                    WebRestockAlert.notified.is_(False),
                )
            )
        ).scalars().all()
        if vid is not None
    )
    return {
        "all": sub_vids,
        "pending_orders": pending_vids,
        "abandoned": abandoned_vids,
        "repeat_vip": repeat_vip_vids,
        "buyers": buyers_vids,
        "non_buyers": non_buyers_vids,
        "restock": restock_vids,
    }


async def broadcast_web_push(
    session: AsyncSession,
    *,
    title: str,
    body: str,
    url: str = "/",
    segment: str = "all",
) -> dict[str, Any]:
    """Send a targeted zero-cost Web Push broadcast to AvoKing subscribers."""
    settings = await get_or_create_web_settings(session)
    pub_b64, priv_key = await ensure_vapid_keys(session)
    subject = f"mailto:support@{settings.domain or 'avoking.shop'}"

    seg_map = await resolve_push_segment_visitor_ids(session)
    seg = (segment or "all").strip().lower()
    target_vids = seg_map.get(seg, seg_map["all"])

    if not target_vids:
        return {"ok": True, "targeted": 0, "sent": 0, "failed": 0, "expired_pruned": 0}

    targets = (
        await session.execute(
            select(WebVisitor).where(WebVisitor.id.in_(target_vids), WebVisitor.push_subscription.isnot(None))
        )
    ).scalars().all()

    if not targets:
        return {"ok": True, "targeted": 0, "sent": 0, "failed": 0, "expired_pruned": 0}

    sem = asyncio.Semaphore(12)
    sent = 0
    failed = 0
    expired_vids: list[int] = []

    async with aiohttp.ClientSession() as http:
        async def _send_one(v: WebVisitor):
            nonlocal sent, failed
            async with sem:
                ok, st_code, _ = await send_web_push(
                    http,
                    v.push_subscription,
                    title=title,
                    body=body,
                    url=url,
                    pub_b64=pub_b64,
                    priv_key=priv_key,
                    subject=subject,
                )
                if ok:
                    sent += 1
                else:
                    failed += 1
                    if st_code in (404, 410):
                        expired_vids.append(int(v.id))

        await asyncio.gather(*(_send_one(v) for v in targets))

    if expired_vids:
        for v in targets:
            if int(v.id) in expired_vids:
                v.push_subscription = None

    await session.flush()
    return {
        "ok": True,
        "targeted": len(targets),
        "sent": sent,
        "failed": failed,
        "expired_pruned": len(expired_vids),
    }


async def dispatch_avoking_restock_pushes(goods_ids: list[int]) -> int:
    """Automatically push restock notifications to AvoKing waitlist subscribers when products return in stock."""
    clean_ids = sorted({int(g) for g in goods_ids if g})
    if not clean_ids:
        return 0

    sent_total = 0
    try:
        async with Database().session() as session:
            alerts = (
                await session.execute(
                    select(WebRestockAlert).where(
                        WebRestockAlert.goods_id.in_(clean_ids),
                        WebRestockAlert.notified.is_(False),
                        WebRestockAlert.visitor_id.isnot(None),
                    )
                )
            ).scalars().all()
            if not alerts:
                return 0

            vids = list({int(a.visitor_id) for a in alerts if a.visitor_id})
            visitors_map = {
                int(v.id): v
                for v in (
                    await session.execute(
                        select(WebVisitor).where(WebVisitor.id.in_(vids), WebVisitor.push_subscription.isnot(None))
                    )
                ).scalars().all()
            }
            if not visitors_map:
                return 0

            settings = await get_or_create_web_settings(session)
            pub_b64, priv_key = await ensure_vapid_keys(session)
            subject = f"mailto:support@{settings.domain or 'avoking.shop'}"
            active_sales, cat_parents = await get_active_sales_context(session=session, channel="avoking")
            _, _, dsp_map = await load_stock_map(session)
            goods_map = {
                int(g.id): g
                for g in (await session.execute(select(Goods).where(Goods.id.in_(clean_ids)))).scalars().all()
            }
            wcfg_map = {
                int(c.goods_id): c
                for c in (await session.execute(select(WebProductConfig).where(WebProductConfig.goods_id.in_(clean_ids)))).scalars().all()
            }
            sym = settings.currency_symbol or "د.أ"

            async with aiohttp.ClientSession() as http:
                for alert in alerts:
                    vis = visitors_map.get(int(alert.visitor_id or 0))
                    g = goods_map.get(int(alert.goods_id))
                    if not vis or not vis.push_subscription or not g:
                        continue
                    wcfg = wcfg_map.get(int(g.id))
                    stitle, _ = smart_split_product_name(g.name)
                    title_name = (wcfg.custom_title if (wcfg and wcfg.custom_title) else None) or g.name_ar or stitle
                    pricing = compute_product_jod_pricing(g, dsp_map.get(int(g.id)), wcfg, settings, active_sales, cat_parents)

                    ok, st_code, _ = await send_web_push(
                        http,
                        vis.push_subscription,
                        title=f"🔥 توفر الآن في {settings.store_name}!",
                        body=f"{title_name} عاد للمخزون بسعر {pricing['final_jod']:.2f} {sym} — اطلبه فوراً قبل النفاد!",
                        url="/",
                        pub_b64=pub_b64,
                        priv_key=priv_key,
                        subject=subject,
                    )
                    if ok:
                        alert.notified = True
                        sent_total += 1
                    elif st_code in (404, 410):
                        vis.push_subscription = None

            await session.commit()
    except Exception as exc:
        logger.warning("AvoKing auto restock push dispatch failed: %s", exc)
    return sent_total
