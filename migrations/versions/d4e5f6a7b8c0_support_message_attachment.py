"""Add optional image attachment_path to support_messages."""

from alembic import op
import sqlalchemy as sa


revision = "d4e5f6a7b8c0"
down_revision = "c3d4e5f6a7b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("support_messages")}
    if "attachment_path" not in cols:
        op.add_column("support_messages", sa.Column("attachment_path", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("support_messages", "attachment_path")
