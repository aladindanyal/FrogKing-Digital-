"""Add Apple Liquid Glass Viral Spin & Win settings, visitor bonus_spins, and web_spin_history table.

Revision ID: g9v0w1x2y3z5
Revises: f8u9v0w1x2y4
Create Date: 2027-01-02 16:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "g9v0w1x2y3z5"
down_revision: Union[str, None] = "f8u9v0w1x2y4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_store_settings"):
        cols = [
            ("spin_enabled", sa.Column("spin_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
            ("spin_title", sa.Column("spin_title", sa.String(140), nullable=True)),
            ("spin_subtitle", sa.Column("spin_subtitle", sa.String(240), nullable=True)),
            ("spin_show_floating_btn", sa.Column("spin_show_floating_btn", sa.Boolean(), nullable=False, server_default=sa.text("true"))),
            ("spin_require_phone", sa.Column("spin_require_phone", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
            ("spin_cooldown_hours", sa.Column("spin_cooldown_hours", sa.Integer(), nullable=False, server_default=sa.text("24"))),
            ("spin_max_bonus_spins_per_day", sa.Column("spin_max_bonus_spins_per_day", sa.Integer(), nullable=False, server_default=sa.text("3"))),
            ("spin_prizes", sa.Column("spin_prizes", sa.JSON(), nullable=True)),
        ]
        for cname, col in cols:
            if not _has_column(insp, "web_store_settings", cname):
                op.add_column("web_store_settings", col)

    if insp.has_table("web_visitors"):
        if not _has_column(insp, "web_visitors", "bonus_spins"):
            op.add_column("web_visitors", sa.Column("bonus_spins", sa.Integer(), nullable=False, server_default=sa.text("0")))
        if not _has_column(insp, "web_visitors", "spin_referral_rewarded"):
            op.add_column("web_visitors", sa.Column("spin_referral_rewarded", sa.Boolean(), nullable=False, server_default=sa.text("false")))

    if not insp.has_table("web_spin_history"):
        op.create_table(
            "web_spin_history",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("visitor_id", sa.Integer(), sa.ForeignKey("web_visitors.id", ondelete="CASCADE"), nullable=False),
            sa.Column("prize_id", sa.String(32), nullable=False),
            sa.Column("prize_label", sa.String(120), nullable=False),
            sa.Column("prize_type", sa.String(24), nullable=False, server_default="none"),
            sa.Column("prize_value", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
            sa.Column("coupon_code", sa.String(50), nullable=True),
            sa.Column("used_bonus_spin", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("ip_hash", sa.String(64), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_web_spin_history_visitor_id", "web_spin_history", ["visitor_id"])
        op.create_index("ix_web_spin_history_coupon_code", "web_spin_history", ["coupon_code"])
        op.create_index("ix_web_spin_history_ip_hash", "web_spin_history", ["ip_hash"])
        op.create_index("ix_web_spin_history_created_at", "web_spin_history", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_spin_history"):
        op.drop_table("web_spin_history")
    if insp.has_table("web_visitors"):
        for cname in ("spin_referral_rewarded", "bonus_spins"):
            if _has_column(insp, "web_visitors", cname):
                op.drop_column("web_visitors", cname)
    if insp.has_table("web_store_settings"):
        for cname in (
            "spin_prizes",
            "spin_max_bonus_spins_per_day",
            "spin_cooldown_hours",
            "spin_require_phone",
            "spin_show_floating_btn",
            "spin_subtitle",
            "spin_title",
            "spin_enabled",
        ):
            if _has_column(insp, "web_store_settings", cname):
                op.drop_column("web_store_settings", cname)
