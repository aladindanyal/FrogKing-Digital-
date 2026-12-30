"""Add unified member_code (ID-XXXX) on web_visitors and close state on web_chat_sessions.

Revision ID: w9l0m1n2o3p5
Revises: v8k9l0m1n2o4
Create Date: 2026-12-30 11:50:00.000000
"""

from typing import Sequence, Union
import secrets

from alembic import op
import sqlalchemy as sa


revision: str = "w9l0m1n2o3p5"
down_revision: Union[str, None] = "v8k9l0m1n2o4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(insp, table: str, col: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(c["name"] == col for c in insp.get_columns(table))


def _has_index(insp, table: str, idx_name: str) -> bool:
    if not insp.has_table(table):
        return False
    return any(ix.get("name") == idx_name for ix in insp.get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("web_visitors"):
        if not _has_column(insp, "web_visitors", "member_code"):
            op.add_column(
                "web_visitors",
                sa.Column("member_code", sa.String(length=24), nullable=True),
            )
        if not _has_index(insp, "web_visitors", "ix_web_visitors_member_code"):
            op.create_index("ix_web_visitors_member_code", "web_visitors", ["member_code"], unique=True)

        # Backfill unique ID-XXXX member codes for existing visitors
        existing_codes = {
            r[0]
            for r in bind.execute(
                sa.text("SELECT member_code FROM web_visitors WHERE member_code IS NOT NULL")
            ).fetchall()
            if r[0]
        }
        missing_ids = [
            r[0]
            for r in bind.execute(
                sa.text("SELECT id FROM web_visitors WHERE member_code IS NULL ORDER BY id ASC")
            ).fetchall()
        ]
        for vid in missing_ids:
            code = ""
            for _ in range(40):
                cand = f"ID-{secrets.randbelow(9000) + 1000}"
                if cand not in existing_codes:
                    code = cand
                    break
            if not code:
                code = f"ID-{10000 + int(vid)}"
            existing_codes.add(code)
            bind.execute(
                sa.text("UPDATE web_visitors SET member_code = :c WHERE id = :id"),
                {"c": code, "id": vid},
            )

    if insp.has_table("web_chat_sessions"):
        if not _has_column(insp, "web_chat_sessions", "is_closed"):
            op.add_column(
                "web_chat_sessions",
                sa.Column("is_closed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            )
        if not _has_index(insp, "web_chat_sessions", "ix_web_chat_sessions_is_closed"):
            op.create_index("ix_web_chat_sessions_is_closed", "web_chat_sessions", ["is_closed"], unique=False)
        if not _has_column(insp, "web_chat_sessions", "closed_at"):
            op.add_column(
                "web_chat_sessions",
                sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if _has_column(insp, "web_chat_sessions", "closed_at"):
        op.drop_column("web_chat_sessions", "closed_at")
    if _has_index(insp, "web_chat_sessions", "ix_web_chat_sessions_is_closed"):
        op.drop_index("ix_web_chat_sessions_is_closed", table_name="web_chat_sessions")
    if _has_column(insp, "web_chat_sessions", "is_closed"):
        op.drop_column("web_chat_sessions", "is_closed")

    if _has_index(insp, "web_visitors", "ix_web_visitors_member_code"):
        op.drop_index("ix_web_visitors_member_code", table_name="web_visitors")
    if _has_column(insp, "web_visitors", "member_code"):
        op.drop_column("web_visitors", "member_code")
