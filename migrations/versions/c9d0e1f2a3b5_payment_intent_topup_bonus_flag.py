"""Add idempotent topup_bonus_credited flag to payment_intents.

Revision ID: c9d0e1f2a3b5
Revises: b8c9d0e1f2a4
Create Date: 2026-12-16
"""

from alembic import op
import sqlalchemy as sa


revision = "c9d0e1f2a3b5"
down_revision = "b8c9d0e1f2a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "payment_intents" in tables:
        cols = {c["name"] for c in inspector.get_columns("payment_intents")}
        if "topup_bonus_credited" not in cols:
            op.add_column(
                "payment_intents",
                sa.Column(
                    "topup_bonus_credited",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.text("false"),
                ),
            )
    if "smm_providers" in tables and bind.dialect.name != "sqlite":
        op.alter_column(
            "smm_providers",
            "api_key",
            existing_type=sa.String(255),
            type_=sa.Text(),
            existing_nullable=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "payment_intents" in tables:
        cols = {c["name"] for c in inspector.get_columns("payment_intents")}
        if "topup_bonus_credited" in cols:
            op.drop_column("payment_intents", "topup_bonus_credited")
