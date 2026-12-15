"""Add selectable button_style column to categories and goods."""

from alembic import op
import sqlalchemy as sa


revision = "c3d4e5f6a7b9"
down_revision = "b2c3d4e5f6a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    cat_cols = {c["name"] for c in inspector.get_columns("categories")}
    if "button_style" not in cat_cols:
        op.add_column("categories", sa.Column("button_style", sa.String(length=20), nullable=False, server_default="auto"))

    goods_cols = {c["name"] for c in inspector.get_columns("goods")}
    if "button_style" not in goods_cols:
        op.add_column("goods", sa.Column("button_style", sa.String(length=20), nullable=False, server_default="auto"))


def downgrade() -> None:
    op.drop_column("goods", "button_style")
    op.drop_column("categories", "button_style")
