"""Add traffic_campaigns table and users.acquisition_source / last_active_at columns.

Revision ID: p2e3f4g5h6i8
Revises: o1d2e3f4g5h7
Create Date: 2026-12-26
"""

from alembic import op
import sqlalchemy as sa


revision = "p2e3f4g5h6i8"
down_revision = "o1d2e3f4g5h7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        ucols = {c["name"] for c in inspector.get_columns("users")}
        uidxs = {ix["name"] for ix in inspector.get_indexes("users")}
        if "acquisition_source" not in ucols:
            op.add_column("users", sa.Column("acquisition_source", sa.String(64), nullable=True))
        if "ix_users_acquisition_source" not in uidxs:
            op.create_index("ix_users_acquisition_source", "users", ["acquisition_source"])
        if "last_active_at" not in ucols:
            op.add_column("users", sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=True))
        if "ix_users_last_active_at" not in uidxs:
            op.create_index("ix_users_last_active_at", "users", ["last_active_at"])

    if "traffic_campaigns" not in tables:
        op.create_table(
            "traffic_campaigns",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("code", sa.String(48), nullable=False, unique=True),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("notes", sa.String(255), nullable=True),
            sa.Column("total_clicks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_traffic_campaigns_code", "traffic_campaigns", ["code"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "traffic_campaigns" in tables:
        op.drop_table("traffic_campaigns")

    if "users" in tables:
        ucols = {c["name"] for c in inspector.get_columns("users")}
        uidxs = {ix["name"] for ix in inspector.get_indexes("users")}
        if "ix_users_last_active_at" in uidxs:
            op.drop_index("ix_users_last_active_at", table_name="users")
        if "last_active_at" in ucols:
            op.drop_column("users", "last_active_at")
        if "ix_users_acquisition_source" in uidxs:
            op.drop_index("ix_users_acquisition_source", table_name="users")
        if "acquisition_source" in ucols:
            op.drop_column("users", "acquisition_source")
