"""Tests for Group 1 Luxury UX: Branded Receipt Card, Live Social Proof, Custom Emojis, and Mini App."""

from types import SimpleNamespace
import io
import pytest
from PIL import Image

from bot.misc.services.receipt_card import generate_receipt_card_png
from bot.keyboards.inline import main_menu
from bot.handlers.user.main import build_main_menu_text


def test_branded_receipt_card_generates_valid_png():
    png_bytes = generate_receipt_card_png(
        store_name="FrogKing Digital 🐸✨",
        order_ref="FGK-20261215-TEST01",
        product_name="Instagram Followers | 10K Instant Refill 🔥",
        quantity=2,
        total_amount="19.99",
        currency="USD",
        purchased_at="2026-12-15 10:45",
        payment_label="USDT BEP20 · Instant",
    )
    assert isinstance(png_bytes, bytes) and len(png_bytes) > 5000
    with Image.open(io.BytesIO(png_bytes)) as img:
        assert img.format == "PNG"
        assert img.size == (960, 540)


def test_main_menu_miniapp_and_custom_emoji():
    btns = [
        SimpleNamespace(
            id=1,
            action_key="shop",
            label_en="🛒 Shop",
            label_ar="🛒 المتجر",
            is_enabled=True,
            row_order=0,
            column_order=0,
            owner_only=False,
            icon_custom_emoji_id="5368324170671202286",
        ),
    ]
    kb = main_menu(
        role=1,
        buttons_config=btns,
        locale="en",
        miniapp_url="https://shop.frogking.example/webapp",
        allow_custom_emojis=True,
    )
    assert len(kb.inline_keyboard) == 2
    assert kb.inline_keyboard[0][0].web_app is not None
    assert kb.inline_keyboard[0][0].web_app.url == "https://shop.frogking.example/webapp"
    assert kb.inline_keyboard[1][0].icon_custom_emoji_id == "5368324170671202286"

    # Non-HTTPS URL should not render a WebApp button; allow_custom_emojis=False strips custom emoji
    kb_plain = main_menu(
        role=1,
        buttons_config=btns,
        locale="en",
        miniapp_url="http://localhost:9090/webapp",
        allow_custom_emojis=False,
    )
    assert len(kb_plain.inline_keyboard) == 1
    assert kb_plain.inline_keyboard[0][0].icon_custom_emoji_id is None


def test_live_social_proof_and_welcome_emoji_text():
    settings = SimpleNamespace(
        main_menu_title="FrogKing Digital",
        main_menu_description="Best digital products",
        main_menu_footer="Choose below:",
        social_proof_enabled=True,
        welcome_emoji_id="5368324170671202286",
    )
    txt = build_main_menu_text(
        settings,
        social_proof_stats={"completed_orders": 1240, "review_count": 88, "avg_rating": 4.9},
        locale="en",
        allow_custom_emojis=True,
    )
    assert '<tg-emoji emoji-id="5368324170671202286">' in txt
    assert "4.9/5" in txt
    assert "1,240+" in txt

    txt_ar = build_main_menu_text(
        settings,
        social_proof_stats={"completed_orders": 0, "review_count": 0, "avg_rating": 0.0},
        locale="ar",
        allow_custom_emojis=False,
    )
    assert "<tg-emoji" not in txt_ar
    assert "متجر موثّق" in txt_ar
