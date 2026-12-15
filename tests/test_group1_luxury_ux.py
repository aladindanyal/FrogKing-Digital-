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


def test_flagship_personalized_main_menu_keeps_social_proof():
    settings = SimpleNamespace(
        main_menu_title="FrogKing Digital",
        main_menu_description="Support after purchase",
        main_menu_footer="Choose Shop to start:",
        social_proof_enabled=True,
        welcome_emoji_id=None,
    )
    txt = build_main_menu_text(
        settings,
        social_proof_stats={"completed_orders": 12, "review_count": 0, "avg_rating": 0.0},
        locale="en",
        user_name="ALADIN",
        user_id=6469038641,
        balance=25.5,
        currency="USD",
        rank_badge_line="👑 <b>Pro</b> · 1.5% Cashback",
    )
    assert "Hello, <b>ALADIN</b>!" in txt
    assert "6469038641" in txt
    assert "$25.50" in txt
    assert "Pro" in txt
    assert "12+</b> Orders" in txt
    assert "Instant" in txt
    assert "24/7" in txt
    assert "<b>Choose Shop to start:</b>" in txt


def test_flagship_button_styles_and_recover_referrals_actions():
    from aiogram.enums import ButtonStyle
    from bot.keyboards.inline import referral_system_keyboard
    from bot.misc.utils import strip_custom_emojis_from_markup

    btns = [
        SimpleNamespace(
            id=1, action_key="recover_order", label_en="🔄 Recover Order", label_ar="🔄 استرجاع طلب",
            is_enabled=True, row_order=0, column_order=0, owner_only=False,
            button_style="primary", icon_custom_emoji_id="5368324170671202286",
        ),
        SimpleNamespace(
            id=2, action_key="referrals", label_en="💸 Refer & Earn", label_ar="💸 شارك واربح",
            is_enabled=True, row_order=0, column_order=1, owner_only=False,
            button_style="success", icon_custom_emoji_id=None,
        ),
        SimpleNamespace(
            id=3, action_key="support", label_en="🆘 Support", label_ar="🆘 الدعم",
            is_enabled=True, row_order=1, column_order=0, owner_only=False,
            button_style="danger", icon_custom_emoji_id=None,
        ),
    ]
    kb = main_menu(role=1, buttons_config=btns, locale="en", allow_custom_emojis=True)
    assert len(kb.inline_keyboard) == 2
    assert len(kb.inline_keyboard[0]) == 2
    assert kb.inline_keyboard[0][0].callback_data == "recover_order"
    assert kb.inline_keyboard[0][0].style == ButtonStyle.PRIMARY
    assert kb.inline_keyboard[0][1].callback_data == "referral_system"
    assert kb.inline_keyboard[0][1].style == ButtonStyle.SUCCESS
    assert kb.inline_keyboard[1][0].style == ButtonStyle.DANGER

    stripped = strip_custom_emojis_from_markup(kb)
    assert stripped is not None
    assert stripped.inline_keyboard[0][0].icon_custom_emoji_id is None

    ref_kb = referral_system_keyboard(
        has_referrals=True,
        has_earnings=True,
        has_convertible=True,
        referral_link="https://t.me/FrogKing_AiBot?start=12345",
        dashboard_url="https://shop.frogking.example/webapp/referral",
        locale="en",
    )
    flat = [b for row in ref_kb.inline_keyboard for b in row]
    assert any(b.web_app and b.web_app.url.endswith("/webapp/referral") for b in flat)
    assert any(b.copy_text and b.copy_text.text == "https://t.me/FrogKing_AiBot?start=12345" for b in flat)
    assert any(b.url and "t.me/share/url" in b.url for b in flat)


def test_referral_miniapp_template_exists():
    from pathlib import Path
    tpl = Path("bot/web/templates/miniapp/referral.html")
    assert tpl.exists()
    html = tpl.read_text(encoding="utf-8")
    assert "TOTAL EARNED" in html
    assert "/webapp/api/referral" in html


def test_hybrid_support_and_clean_main_menu():
    from bot.handlers.user.support import resolve_direct_support_url, _generate_ticket_code
    from bot.keyboards.inline import main_menu, profile_keyboard

    assert resolve_direct_support_url(SimpleNamespace(support_username="@FrogKingHelp")) == "https://t.me/FrogKingHelp"
    assert resolve_direct_support_url(SimpleNamespace(support_username="https://t.me/custom_help")) == "https://t.me/custom_help"
    code = _generate_ticket_code()
    assert code.startswith("SUP-") and len(code) == 17

    # Support buttons in main menu and profile always route to support_center
    btns = [
        SimpleNamespace(
            id=1, action_key="support", label_en="🆘 Support", label_ar="🆘 الدعم",
            is_enabled=True, row_order=0, column_order=0, owner_only=False,
            button_style="success", icon_custom_emoji_id=None,
        ),
    ]
    kb = main_menu(role=1, buttons_config=btns, locale="en", helper=None)
    assert kb.inline_keyboard[0][0].callback_data == "support_center"
    pkb = profile_keyboard(helper=None)
    assert any(b.callback_data == "support_center" for row in pkb.inline_keyboard for b in row)
    assert any(b.callback_data == "coupons_menu" for row in pkb.inline_keyboard for b in row)

    # Clean main menu has no heavy divider line or 'Account Details' label
    txt = build_main_menu_text(
        SimpleNamespace(main_menu_title="FrogKing", main_menu_description="", main_menu_footer="", social_proof_enabled=True, welcome_emoji_id=None),
        social_proof_stats={"completed_orders": 10, "review_count": 0, "avg_rating": 0.0},
        locale="en",
        user_name="ALADIN",
        user_id=12345,
        balance=5.0,
    )
    assert "━━━" not in txt
    assert "Account Details" not in txt
    assert "12345" in txt
    assert "10+</b> Orders" in txt
