"""Add Launch Promo Popup Banner settings, Manual Invite auto-complete timestamp & product activation steps.

Revision ID: c5r6s7t8u9v1
Revises: b4q5r6s7t8u0
Create Date: 2027-01-01 18:20:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c5r6s7t8u9v1"
down_revision: Union[str, None] = "b4q5r6s7t8u0"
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
            ("promo_popup_enabled", sa.Column("promo_popup_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
            ("promo_popup_badge", sa.Column("promo_popup_badge", sa.String(length=80), nullable=True)),
            ("promo_popup_title", sa.Column("promo_popup_title", sa.String(length=180), nullable=True)),
            ("promo_popup_body", sa.Column("promo_popup_body", sa.Text(), nullable=True)),
            ("promo_popup_image_url", sa.Column("promo_popup_image_url", sa.String(length=500), nullable=True)),
            ("promo_popup_cta_text", sa.Column("promo_popup_cta_text", sa.String(length=80), nullable=True)),
            ("promo_popup_cta_url", sa.Column("promo_popup_cta_url", sa.String(length=300), nullable=True)),
            ("promo_popup_frequency", sa.Column("promo_popup_frequency", sa.String(length=24), nullable=False, server_default="once_day")),
            ("promo_popup_version", sa.Column("promo_popup_version", sa.Integer(), nullable=False, server_default=sa.text("1"))),
            ("invite_auto_complete_minutes", sa.Column("invite_auto_complete_minutes", sa.Integer(), nullable=False, server_default=sa.text("60"))),
        ]
        for cname, col in cols:
            if not _has_column(insp, "web_store_settings", cname):
                op.add_column("web_store_settings", col)

    if insp.has_table("web_product_configs"):
        if not _has_column(insp, "web_product_configs", "activation_steps"):
            op.add_column("web_product_configs", sa.Column("activation_steps", sa.Text(), nullable=True))

    if insp.has_table("web_orders"):
        if not _has_column(insp, "web_orders", "invite_sent_at"):
            op.add_column("web_orders", sa.Column("invite_sent_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_orders") and _has_column(insp, "web_orders", "invite_sent_at"):
        op.drop_column("web_orders", "invite_sent_at")
    if insp.has_table("web_product_configs") and _has_column(insp, "web_product_configs", "activation_steps"):
        op.drop_column("web_product_configs", "activation_steps")
    if insp.has_table("web_store_settings"):
        for cname in (
            "invite_auto_complete_minutes", "promo_popup_version", "promo_popup_frequency",
            "promo_popup_cta_url", "promo_popup_cta_text", "promo_popup_image_url",
            "promo_popup_body", "promo_popup_title", "promo_popup_badge", "promo_popup_enabled",
        ):
            if _has_column(insp, "web_store_settings", cname):
                op.drop_column("web_store_settings", cname)
