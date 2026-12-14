"""Phase 7B & 7C Tests: Binance Pay, Bybit UID, USDT BEP20 (BSC), and USDT TRC20 (TRON) Automatic Verifiers."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.misc.env import EnvKeys
from bot.misc.services.payment_verifiers import (
    BSC_USDT_CONTRACT,
    BinancePayVerifier,
    BybitUidVerifier,
    TRANSFER_TOPIC_HEX,
    TRON_USDT_CONTRACT_HEX,
    UsdtBep20Verifier,
    UsdtTrc20Verifier,
    tron_base58_to_hex20,
)


def _mock_aiohttp_responses(responses_in_order: list[dict]):
    """Build a mocked aiohttp.ClientSession context manager returning JSON dicts in order."""
    call_idx = {"i": 0}

    def _make_resp(*args, **kwargs):
        data = responses_in_order[call_idx["i"]]
        call_idx["i"] += 1
        resp = AsyncMock()
        resp.status = 200
        resp.json = AsyncMock(return_value=data)
        resp.text = AsyncMock(return_value=str(data))
        cm = AsyncMock()
        cm.__aenter__.return_value = resp
        return cm

    session = MagicMock()
    session.get.side_effect = _make_resp
    session.post.side_effect = _make_resp
    session_cm = AsyncMock()
    session_cm.__aenter__.return_value = session
    return session_cm


def test_tron_base58_decoder_matches_official_usdt_contract():
    assert tron_base58_to_hex20("TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t") == TRON_USDT_CONTRACT_HEX
    assert tron_base58_to_hex20("TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6X") is None  # bad checksum
    assert tron_base58_to_hex20("0x9B122fa7d4b0CA8Ac07E79aB35D5Ff287666A555") is None


@pytest.mark.asyncio
async def test_usdt_bep20_verifier_confirmed_pending_and_wrong_recipient():
    dest = "0x9B122fa7d4b0CA8Ac07E79aB35D5Ff287666A555"
    intent = SimpleNamespace(destination=dest, created_at=datetime.now(timezone.utc))
    prov = SimpleNamespace(destination=dest, required_confirmations=3)
    verifier = UsdtBep20Verifier()

    # Invalid format
    bad_fmt = await verifier.verify(intent=intent, provider_settings=prov, tx_reference="not-a-hash")
    assert bad_fmt.status == "rejected"

    tx_hash = "0x" + "a1" * 32
    amount_raw = hex(int(Decimal("12.50") * Decimal(10**18)))
    to_topic = "0x" + ("0" * 24) + dest[2:].lower()

    receipt_ok = {
        "result": {
            "status": "0x1",
            "blockNumber": hex(1000),
            "logs": [
                {
                    "address": BSC_USDT_CONTRACT,
                    "topics": ["0x" + TRANSFER_TOPIC_HEX, "0x" + "0" * 64, to_topic],
                    "data": amount_raw,
                }
            ],
        }
    }

    # 1. Confirmed (1005 - 1000 + 1 = 6 >= 3)
    with patch("aiohttp.ClientSession", return_value=_mock_aiohttp_responses([receipt_ok, {"result": hex(1005)}])):
        res = await verifier.verify(intent=intent, provider_settings=prov, tx_reference=tx_hash)
        assert res.status == "confirmed"
        assert res.received_amount == Decimal("12.50")
        assert res.confirmations == 6

    # 2. Pending (1001 - 1000 + 1 = 2 < 3)
    with patch("aiohttp.ClientSession", return_value=_mock_aiohttp_responses([receipt_ok, {"result": hex(1001)}])):
        res_pend = await verifier.verify(intent=intent, provider_settings=prov, tx_reference=tx_hash)
        assert res_pend.status == "pending"
        assert res_pend.confirmations == 2

    # 3. Wrong recipient rejected
    wrong_to = "0x" + ("0" * 24) + ("b" * 40)
    receipt_wrong = {
        "result": {
            "status": "0x1",
            "blockNumber": hex(1000),
            "logs": [
                {
                    "address": BSC_USDT_CONTRACT,
                    "topics": ["0x" + TRANSFER_TOPIC_HEX, "0x" + "0" * 64, wrong_to],
                    "data": amount_raw,
                }
            ],
        }
    }
    with patch("aiohttp.ClientSession", return_value=_mock_aiohttp_responses([receipt_wrong])):
        res_wrong = await verifier.verify(intent=intent, provider_settings=prov, tx_reference=tx_hash)
        assert res_wrong.status == "rejected"


@pytest.mark.asyncio
async def test_usdt_trc20_verifier_confirmed_and_pending():
    dest_tron = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
    dest_hex20 = tron_base58_to_hex20(dest_tron)
    intent = SimpleNamespace(destination=dest_tron, created_at=datetime.now(timezone.utc))
    prov = SimpleNamespace(destination=dest_tron, required_confirmations=3)
    verifier = UsdtTrc20Verifier()

    tx_id = "b2" * 32
    amount_hex = hex(int(Decimal("25.00") * Decimal(10**6)))[2:].zfill(64)
    info_ok = {
        "id": tx_id,
        "blockNumber": 50000,
        "receipt": {"result": "SUCCESS"},
        "log": [
            {
                "address": TRON_USDT_CONTRACT_HEX,
                "topics": [TRANSFER_TOPIC_HEX, "0" * 64, ("0" * 24) + dest_hex20],
                "data": amount_hex,
            }
        ],
    }

    with patch(
        "aiohttp.ClientSession",
        return_value=_mock_aiohttp_responses([info_ok, {"block_header": {"raw_data": {"number": 50005}}}]),
    ):
        res = await verifier.verify(intent=intent, provider_settings=prov, tx_reference=tx_id)
        assert res.status == "confirmed"
        assert res.received_amount == Decimal("25.00")
        assert res.confirmations == 6

    with patch(
        "aiohttp.ClientSession",
        return_value=_mock_aiohttp_responses([info_ok, {"block_header": {"raw_data": {"number": 50000}}}]),
    ):
        res_p = await verifier.verify(intent=intent, provider_settings=prov, tx_reference=tx_id)
        assert res_p.status == "pending"


@pytest.mark.asyncio
async def test_binance_pay_and_bybit_verifiers(monkeypatch):
    intent = SimpleNamespace(destination="825959351", created_at=datetime.now(timezone.utc))
    prov = SimpleNamespace(destination="825959351", required_confirmations=0)

    # Binance not configured when keys empty
    monkeypatch.setattr(EnvKeys, "BINANCE_API_KEY", "")
    monkeypatch.setattr(EnvKeys, "BINANCE_API_SECRET", "")
    bp = BinancePayVerifier()
    res_nc = await bp.verify(intent=intent, provider_settings=prov, tx_reference="BP-12345")
    assert res_nc.status == "not_configured"

    # Binance confirmed
    monkeypatch.setattr(EnvKeys, "BINANCE_API_KEY", "testkey")
    monkeypatch.setattr(EnvKeys, "BINANCE_API_SECRET", "testsecret")
    bp_payload = {"data": [{"orderId": "BP-12345", "currency": "USDT", "amount": "19.50"}]}
    with patch("aiohttp.ClientSession", return_value=_mock_aiohttp_responses([bp_payload])):
        res_bp = await bp.verify(intent=intent, provider_settings=prov, tx_reference="BP-12345")
        assert res_bp.status == "confirmed"
        assert res_bp.received_amount == Decimal("19.50")

    # Bybit confirmed & pending
    monkeypatch.setattr(EnvKeys, "BYBIT_API_KEY", "bybitkey")
    monkeypatch.setattr(EnvKeys, "BYBIT_API_SECRET", "bybitsecret")
    bybit = BybitUidVerifier()
    bybit_ok = {"retCode": 0, "result": {"rows": [{"txID": "BY-999", "status": 2, "amount": "7.25"}]}}
    with patch("aiohttp.ClientSession", return_value=_mock_aiohttp_responses([bybit_ok])):
        res_by = await bybit.verify(intent=intent, provider_settings=prov, tx_reference="BY-999")
        assert res_by.status == "confirmed"
        assert res_by.received_amount == Decimal("7.25")


def test_telegram_stars_rate_calculation():
    from bot.misc.services.payment_core import VALID_PROVIDER_KEYS, calculate_stars_amount

    assert "telegram_stars" in VALID_PROVIDER_KEYS
    assert calculate_stars_amount(Decimal("1.00"), "80") == 80
    assert calculate_stars_amount(Decimal("0.50"), "80") == 40
    assert calculate_stars_amount(Decimal("0.10"), "77") == 8
    with pytest.raises(ValueError):
        calculate_stars_amount(Decimal("1.00"), "0")
