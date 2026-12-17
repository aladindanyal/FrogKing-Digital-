"""Add configurable icon/animated-emoji slots for Main Menu welcome message.

Revision ID: d0e1f2a3b4c6
Revises: c9d0e1f2a3b5
Create Date: 2026-12-17
"""

from alembic import op
import sqlalchemy as sa


revision = "d0e1f2a3b4c6"
down_revision = "c9d0e1f2a3b5"
branch_labels = None
depends_on = None

_NEW_COLUMNS = (
    "greeting_emoji",
    "telegram_id_emoji",
    "balance_emoji",
    "rank_emoji",
    "cashback_emoji",
    "proof_orders_emoji",
    "proof_instant_emoji",
    "proof_support_emoji",
    "footer_emoji",
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "store_settings" not in tables:
        return
    cols = {c["name"] for c in inspector.get_columns("store_settings")}
    for col_name in _NEW_COLUMNS:
        if col_name not in cols:
            op.add_column(
                "store_settings",
                sa.Column(col_name, sa.String(64), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "store_settings" not in tables:
        return
    cols = {c["name"] for c in inspector.get_columns("store_settings")}
    for col_name in reversed(_NEW_COLUMNS):
        if col_name in cols:
            op.drop_column("store_settings", col_name)
