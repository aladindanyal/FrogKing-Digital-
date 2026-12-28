"""Add AvoKing Live AI + Human Takeover Inbox tables (web_chat_sessions, web_chat_messages).

Revision ID: u7j8k9l0m1n3
Revises: t6i7j8k9l0m2
Create Date: 2026-12-28 22:05:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "u7j8k9l0m1n3"
down_revision: Union[str, None] = "t6i7j8k9l0m2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

    if not insp.has_table("web_chat_sessions"):
        op.create_table(
            "web_chat_sessions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "visitor_id",
                sa.Integer(),
                sa.ForeignKey("web_visitors.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
            ),
            sa.Column("customer_label", sa.String(length=120), nullable=True),
            sa.Column("mode", sa.String(length=16), nullable=False, server_default="ai"),
            sa.Column("needs_attention", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("unread_admin_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("unread_customer_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_message_preview", sa.String(length=240), nullable=True),
            sa.Column("last_sender", sa.String(length=16), nullable=True),
            sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("mode IN ('ai', 'human')", name="ck_wcs_mode"),
        )
        op.create_index("ix_web_chat_sessions_visitor_id", "web_chat_sessions", ["visitor_id"], unique=True)
        op.create_index("ix_web_chat_sessions_mode", "web_chat_sessions", ["mode"])
        op.create_index("ix_web_chat_sessions_needs_attention", "web_chat_sessions", ["needs_attention"])
        op.create_index("ix_web_chat_sessions_last_message_at", "web_chat_sessions", ["last_message_at"])

    if not insp.has_table("web_chat_messages"):
        op.create_table(
            "web_chat_messages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "session_id",
                sa.Integer(),
                sa.ForeignKey("web_chat_sessions.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("sender_role", sa.String(length=16), nullable=False),
            sa.Column("body", sa.Text(), nullable=True),
            sa.Column("media_type", sa.String(length=16), nullable=True),
            sa.Column("media_filename", sa.String(length=160), nullable=True),
            sa.Column("media_mime", sa.String(length=80), nullable=True),
            sa.Column("media_original_name", sa.String(length=180), nullable=True),
            sa.Column("media_duration_sec", sa.Integer(), nullable=True),
            sa.Column("products_json", json_type, nullable=True),
            sa.Column("handoff_whatsapp", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("sender_role IN ('customer', 'ai', 'admin')", name="ck_wcm_sender_role"),
        )
        op.create_index("ix_web_chat_messages_session_id", "web_chat_messages", ["session_id"])
        op.create_index("ix_web_chat_messages_sender_role", "web_chat_messages", ["sender_role"])
        op.create_index("ix_web_chat_messages_created_at", "web_chat_messages", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if insp.has_table("web_chat_messages"):
        op.drop_table("web_chat_messages")
    if insp.has_table("web_chat_sessions"):
        op.drop_table("web_chat_sessions")
