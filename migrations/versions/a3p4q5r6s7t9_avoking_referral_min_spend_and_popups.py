"""Add referral cumulative minimum spend threshold & live purchase popup toggle on WebStoreSettings.

Revision ID: a3p4q5r6s7t9
Revises: z2o3p4q5r6s8
Create Date: 2026-12-30 23:05:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a3p4q5r6s7t9"
down_revision: Union[str, None] = "z2o3p4q5r6s8"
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
        if not _has_column(insp, "web_store_settings", "referral_min_friend_spend_jod"):
            op.add_column(
                "web_store_settings",
                sa.Column("referral_min_friend_spend_jod", sa.Numeric(10, 2), nullable=False, server_default="5.00"),
            )
        if not _has_column(insp, "web_store_settings", "live_purchase_popups_enabled"):
            op.add_column(
                "web_store_settings",
                sa.Column("live_purchase_popups_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    for cname in ("live_purchase_popups_enabled", "referral_min_friend_spend_jod"):
        if _has_column(insp, "web_store_settings", cname):
            op.drop_column("web_store_settings", cname)
