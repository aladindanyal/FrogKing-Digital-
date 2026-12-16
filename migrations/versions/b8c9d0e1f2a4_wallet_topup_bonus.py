"""Add independent Wallet Top-Up Cashback Bonus fields to growth_settings.

Revision ID: b8c9d0e1f2a4
Revises: a7b8c9d0e1f3
Create Date: 2026-12-16
"""

from alembic import op
import sqlalchemy as sa


revision = "b8c9d0e1f2a4"
down_revision = "a7b8c9d0e1f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("growth_settings")}
    if "topup_bonus_enabled" not in cols:
        op.add_column(
            "growth_settings",
            sa.Column("topup_bonus_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )
    if "topup_bonus_percent" not in cols:
        op.add_column(
            "growth_settings",
            sa.Column("topup_bonus_percent", sa.Numeric(5, 2), nullable=False, server_default="5.00"),
        )
    if "topup_bonus_min_amount" not in cols:
        op.add_column(
            "growth_settings",
            sa.Column("topup_bonus_min_amount", sa.Numeric(10, 2), nullable=False, server_default="10.00"),
        )
    if "topup_bonus_message" not in cols:
        op.add_column(
            "growth_settings",
            sa.Column("topup_bonus_message", sa.String(300), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("growth_settings")}
    for col in ("topup_bonus_message", "topup_bonus_min_amount", "topup_bonus_percent", "topup_bonus_enabled"):
        if col in cols:
            op.drop_column("growth_settings", col)
