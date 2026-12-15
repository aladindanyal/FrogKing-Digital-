"""Group 1 Luxury UX: Branded Receipt Card, Live Social Proof, Custom Animated Emojis, Telegram Mini App URL.

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
Create Date: 2026-12-15 10:45:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e1f2a3b4c5d6"
down_revision: Union[str, Sequence[str], None] = "d0e1f2a3b4c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "store_settings",
        sa.Column("receipt_card_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "store_settings",
        sa.Column("social_proof_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "store_settings",
        sa.Column("miniapp_url", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "store_settings",
        sa.Column("welcome_emoji_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "main_menu_button_settings",
        sa.Column("icon_custom_emoji_id", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("main_menu_button_settings", "icon_custom_emoji_id")
    op.drop_column("store_settings", "welcome_emoji_id")
    op.drop_column("store_settings", "miniapp_url")
    op.drop_column("store_settings", "social_proof_enabled")
    op.drop_column("store_settings", "receipt_card_enabled")
