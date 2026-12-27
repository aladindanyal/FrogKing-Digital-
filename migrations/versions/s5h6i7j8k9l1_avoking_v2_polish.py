"""Add default_product_layout on web_store_settings and target_channel on discount_campaigns.

Revision ID: s5h6i7j8k9l1
Revises: r4g5h6i7j8k0
Create Date: 2026-12-27 23:55:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "s5h6i7j8k9l1"
down_revision: Union[str, None] = "r4g5h6i7j8k0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table_name: str, col_name: str) -> bool:
    return any(c["name"] == col_name for c in insp.get_columns(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_store_settings"):
        if not _has_column(insp, "web_store_settings", "default_product_layout"):
            op.add_column(
                "web_store_settings",
                sa.Column("default_product_layout", sa.String(length=16), nullable=False, server_default="grid"),
            )

    if insp.has_table("discount_campaigns"):
        if not _has_column(insp, "discount_campaigns", "target_channel"):
            op.add_column(
                "discount_campaigns",
                sa.Column("target_channel", sa.String(length=16), nullable=False, server_default="all"),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("discount_campaigns") and _has_column(insp, "discount_campaigns", "target_channel"):
        op.drop_column("discount_campaigns", "target_channel")
    if insp.has_table("web_store_settings") and _has_column(insp, "web_store_settings", "default_product_layout"):
        op.drop_column("web_store_settings", "default_product_layout")
