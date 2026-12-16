"""Tests for Group 2 Growth Engine: Cashback Club VIP Ranks, Buyer Masking, Main Menu Green Header & Rank Badge."""

from decimal import Decimal
from types import SimpleNamespace

from bot.misc.services.growth_service import (
    compute_tier_info,
    format_profile_loyalty_block,
    format_rank_badge,
    mask_buyer_name,
)
from bot.handlers.user.main import build_main_menu_text


def _mock_settings():
    return SimpleNamespace(
        loyalty_enabled=True,
        tier_member_percent=Decimal("0.50"),
        tier_pro_threshold=Decimal("50.00"),
        tier_pro_percent=Decimal("1.50"),
        tier_elite_threshold=Decimal("150.00"),
        tier_elite_percent=Decimal("2.50"),
        tier_king_threshold=Decimal("400.00"),
        tier_king_percent=Decimal("4.00"),
        tier_king_bonus=Decimal("2.00"),
    )


def test_vip_tier_progression_and_margin_safe_rates():
    cfg = _mock_settings()

    m = compute_tier_info(Decimal("25.00"), cfg)
    assert m["key"] == "member"
    assert m["percent"] == Decimal("0.50")
    assert m["next_key"] == "pro"
    assert m["remaining"] == Decimal("25.00")
    assert m["progress_pct"] == 50

    p = compute_tier_info(Decimal("100.00"), cfg)
    assert p["key"] == "pro"
    assert p["percent"] == Decimal("1.50")
    assert p["next_key"] == "elite"
    assert p["remaining"] == Decimal("50.00")

    e = compute_tier_info(Decimal("200.00"), cfg)
    assert e["key"] == "elite"
    assert e["percent"] == Decimal("2.50")
    assert e["next_key"] == "king"

    k = compute_tier_info(Decimal("500.00"), cfg)
    assert k["key"] == "king"
    assert k["percent"] == Decimal("4.00")
    assert k["next_key"] is None
    assert k["progress_pct"] == 100


def test_rank_badge_and_green_main_menu_without_red_blockquote():
    cfg = _mock_settings()
    badge_en = format_rank_badge(Decimal("75.00"), cfg, locale="en")
    assert "⚡" in badge_en and "Pro" in badge_en and "1.5%" in badge_en

    badge_ar = format_rank_badge(Decimal("450.00"), cfg, locale="ar")
    assert "👑" in badge_ar and "King VIP" in badge_ar and "4%" in badge_ar

    settings = SimpleNamespace(
        main_menu_title="Welcome to FrogKing Digital",
        main_menu_description="AI Tools & IPTV",
        main_menu_footer="Choose Shop:",
        social_proof_enabled=True,
        welcome_emoji_id=None,
    )
    txt = build_main_menu_text(
        settings,
        social_proof_stats={"completed_orders": 12, "review_count": 0, "avg_rating": 0.0},
        locale="en",
        rank_badge_line=badge_en,
    )
    assert "<blockquote>" not in txt
    assert "🟢 <b>Welcome to FrogKing Digital</b>" in txt
    assert badge_en in txt

    profile_blk = format_profile_loyalty_block(Decimal("75.00"), Decimal("1.20"), cfg, currency="USD", locale="ar")
    assert "Pro" in profile_blk
    assert "1.20 USD" in profile_blk


def test_mask_buyer_name():
    assert mask_buyer_name("Aladin", None) == "A***n"
    assert mask_buyer_name(None, "@FrogUser") == "F***r"
    assert mask_buyer_name("Al", None) == "A***"


def test_independent_wallet_topup_bonus():
    from bot.misc.services.growth_service import compute_topup_bonus, format_topup_bonus_banner

    # Completely independent of loyalty_enabled=False!
    cfg_off = SimpleNamespace(
        loyalty_enabled=False,
        topup_bonus_enabled=False,
        topup_bonus_percent=Decimal("5.00"),
        topup_bonus_min_amount=Decimal("10.00"),
        topup_bonus_message=None,
    )
    assert compute_topup_bonus(Decimal("20.00"), cfg_off) == Decimal("0.00")
    assert format_topup_bonus_banner(cfg_off, locale="en") == ""

    cfg_on = SimpleNamespace(
        loyalty_enabled=False,  # Ranks OFF, Top-Up Bonus ON!
        topup_bonus_enabled=True,
        topup_bonus_percent=Decimal("5.00"),
        topup_bonus_min_amount=Decimal("10.00"),
        topup_bonus_message=None,
    )
    assert compute_topup_bonus(Decimal("5.00"), cfg_on) == Decimal("0.00")  # Below min
    assert compute_topup_bonus(Decimal("10.00"), cfg_on) == Decimal("0.50")  # Exact min
    assert compute_topup_bonus(Decimal("25.00"), cfg_on) == Decimal("1.25")

    banner_en = format_topup_bonus_banner(cfg_on, locale="en", currency="USD")
    assert "$10+" in banner_en and "+5%" in banner_en
    banner_ar = format_topup_bonus_banner(cfg_on, locale="ar", currency="USD")
    assert "$10+" in banner_ar and "+5%" in banner_ar

    cfg_custom = SimpleNamespace(
        loyalty_enabled=False,
        topup_bonus_enabled=True,
        topup_bonus_percent=Decimal("3.00"),
        topup_bonus_min_amount=Decimal("15.00"),
        topup_bonus_message="Weekend Deal: Top up $15+ and get +3% FREE!",
    )
    assert "Weekend Deal: Top up $15+ and get +3% FREE!" in format_topup_bonus_banner(cfg_custom)
