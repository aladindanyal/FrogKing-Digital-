"""Flagship UX Upgrade: Main Menu button colors, Product/Category custom animated emoji IDs, Recover Order & Referrals menu buttons.

Revision ID: a1b2c3d4e5f7
Revises: f2a3b4c5d6e7
Create Date: 2026-12-15 19:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1b2c3d4e5f7"
down_revision: Union[str, Sequence[str], None] = "f2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "main_menu_button_settings",
        sa.Column("button_style", sa.String(length=20), nullable=False, server_default="default"),
    )
    op.add_column(
        "categories",
        sa.Column("icon_custom_emoji_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "goods",
        sa.Column("icon_custom_emoji_id", sa.String(length=64), nullable=True),
    )

    # Preserve existing green/blue defaults on shop & popular_deals
    op.execute(sa.text("UPDATE main_menu_button_settings SET button_style = 'success' WHERE action_key = 'shop'"))
    op.execute(sa.text("UPDATE main_menu_button_settings SET button_style = 'primary' WHERE action_key = 'popular_deals'"))

    # Seed optional Recover Order & Refer & Earn menu buttons if not yet present
    conn = op.get_bind()
    existing = {r[0] for r in conn.execute(sa.text("SELECT action_key FROM main_menu_button_settings")).fetchall()}
    if "recover_order" not in existing:
        conn.execute(
            sa.text(
                "INSERT INTO main_menu_button_settings "
                "(action_key, label_en, label_ar, label_ru, label_zh, label_vi, label_tr, label_es, is_enabled, row_order, column_order, owner_only, button_style) "
                "VALUES ('recover_order', '🔄 Recover Order', '🔄 استرجاع طلب', '🔄 Восстановить заказ', '🔄 找回订单', '🔄 Khôi phục đơn', '🔄 Sipariş Kurtar', '🔄 Recuperar Pedido', true, 4, 0, false, 'primary')"
            )
        )
    if "referrals" not in existing:
        conn.execute(
            sa.text(
                "INSERT INTO main_menu_button_settings "
                "(action_key, label_en, label_ar, label_ru, label_zh, label_vi, label_tr, label_es, is_enabled, row_order, column_order, owner_only, button_style) "
                "VALUES ('referrals', '💸 Refer & Earn', '💸 شارك واربح', '💸 Рефералы', '💸 邀请赚佣金', '💸 Giới thiệu', '💸 Davet Et Kazan', '💸 Invitar y Ganar', true, 4, 1, false, 'success')"
            )
        )


def downgrade() -> None:
    op.drop_column("goods", "icon_custom_emoji_id")
    op.drop_column("categories", "icon_custom_emoji_id")
    op.drop_column("main_menu_button_settings", "button_style")
