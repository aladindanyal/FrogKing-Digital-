"""Add abandoned_offer_mode column to automation_settings (promo_code vs direct_price).

Revision ID: h4c5d6e7f8a0
Revises: g3b4c5d6e7f9
Create Date: 2026-12-18
"""

from alembic import op
import sqlalchemy as sa


revision = "h4c5d6e7f8a0"
down_revision = "g3b4c5d6e7f9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "automation_settings" not in set(inspector.get_table_names()):
        return

    cols = {c["name"] for c in inspector.get_columns("automation_settings")}
    if "abandoned_offer_mode" not in cols:
        op.add_column(
            "automation_settings",
            sa.Column(
                "abandoned_offer_mode",
                sa.String(length=20),
                nullable=False,
                server_default="promo_code",
            ),
        )
        try:
            op.create_check_constraint(
                "ck_auto_abandoned_offer_mode",
                "automation_settings",
                "abandoned_offer_mode IN ('promo_code', 'direct_price')",
            )
        except Exception:
            pass


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "automation_settings" not in set(inspector.get_table_names()):
        return

    cols = {c["name"] for c in inspector.get_columns("automation_settings")}
    if "abandoned_offer_mode" in cols:
        try:
            op.drop_constraint("ck_auto_abandoned_offer_mode", "automation_settings", type_="check")
        except Exception:
            pass
        op.drop_column("automation_settings", "abandoned_offer_mode")
