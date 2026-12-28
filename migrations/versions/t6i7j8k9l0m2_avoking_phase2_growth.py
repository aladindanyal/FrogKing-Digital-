"""Add AvoKing Phase 2 columns: AI Concierge (Gemini/OpenAI) settings & 1-Click Order Fulfillment tracking.

Revision ID: t6i7j8k9l0m2
Revises: s5h6i7j8k9l1
Create Date: 2026-12-28 14:10:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "t6i7j8k9l0m2"
down_revision: Union[str, None] = "s5h6i7j8k9l1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table_name: str, col_name: str) -> bool:
    return any(c["name"] == col_name for c in insp.get_columns(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_store_settings"):
        if not _has_column(insp, "web_store_settings", "ai_provider"):
            op.add_column(
                "web_store_settings",
                sa.Column("ai_provider", sa.String(length=20), nullable=False, server_default="builtin"),
            )
        if not _has_column(insp, "web_store_settings", "ai_model"):
            op.add_column("web_store_settings", sa.Column("ai_model", sa.String(length=64), nullable=True))
        if not _has_column(insp, "web_store_settings", "ai_api_key_encrypted"):
            op.add_column("web_store_settings", sa.Column("ai_api_key_encrypted", sa.Text(), nullable=True))
        if not _has_column(insp, "web_store_settings", "ai_system_prompt"):
            op.add_column("web_store_settings", sa.Column("ai_system_prompt", sa.Text(), nullable=True))

    if insp.has_table("web_orders"):
        if not _has_column(insp, "web_orders", "fulfillment_status"):
            op.add_column(
                "web_orders",
                sa.Column("fulfillment_status", sa.String(length=24), nullable=False, server_default="unfulfilled"),
            )
        if not _has_column(insp, "web_orders", "supplier_id"):
            op.add_column(
                "web_orders",
                sa.Column(
                    "supplier_id",
                    sa.Integer(),
                    sa.ForeignKey("digital_suppliers.id", ondelete="SET NULL"),
                    nullable=True,
                ),
            )
        if not _has_column(insp, "web_orders", "supplier_remote_order_id"):
            op.add_column(
                "web_orders",
                sa.Column("supplier_remote_order_id", sa.String(length=128), nullable=True),
            )
        if not _has_column(insp, "web_orders", "delivered_credentials"):
            op.add_column("web_orders", sa.Column("delivered_credentials", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_orders"):
        for col in ("delivered_credentials", "supplier_remote_order_id", "supplier_id", "fulfillment_status"):
            if _has_column(insp, "web_orders", col):
                op.drop_column("web_orders", col)

    if insp.has_table("web_store_settings"):
        for col in ("ai_system_prompt", "ai_api_key_encrypted", "ai_model", "ai_provider"):
            if _has_column(insp, "web_store_settings", col):
                op.drop_column("web_store_settings", col)
