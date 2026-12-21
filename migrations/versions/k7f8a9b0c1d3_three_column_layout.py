"""Allow 1, 2, or 3 buttons per row on store_settings and categories + per-category product_buttons_per_row.

Revision ID: k7f8a9b0c1d3
Revises: j6e7f8a9b0c2
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa


revision = "k7f8a9b0c1d3"
down_revision = "j6e7f8a9b0c2"
branch_labels = None
depends_on = None


def _replace_pg_check(inspector, table: str, name: str, expr: str) -> None:
    checks = {ck["name"] for ck in inspector.get_check_constraints(table)}
    if name in checks:
        op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, expr)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if "categories" in tables:
        cols = {c["name"] for c in inspector.get_columns("categories")}
        if "product_buttons_per_row" not in cols:
            op.add_column(
                "categories",
                sa.Column("product_buttons_per_row", sa.Integer(), nullable=False, server_default="0"),
            )
        if is_pg:
            _replace_pg_check(inspector, "categories", "ck_categories_children_btns", "children_buttons_per_row IN (1, 2, 3)")
            _replace_pg_check(inspector, "categories", "ck_categories_product_btns", "product_buttons_per_row IN (0, 1, 2, 3)")

    if "store_settings" in tables and is_pg:
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_root_cols", "root_category_columns IN (1, 2, 3)")
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_subcat_cols", "subcategory_columns IN (1, 2, 3)")
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_product_cols", "product_columns IN (1, 2, 3)")
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_root_btns", "root_category_buttons_per_row IN (1, 2, 3)")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if "store_settings" in tables and is_pg:
        op.execute("UPDATE store_settings SET root_category_columns = 2 WHERE root_category_columns > 2")
        op.execute("UPDATE store_settings SET subcategory_columns = 2 WHERE subcategory_columns > 2")
        op.execute("UPDATE store_settings SET product_columns = 2 WHERE product_columns > 2")
        op.execute("UPDATE store_settings SET root_category_buttons_per_row = 2 WHERE root_category_buttons_per_row > 2")
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_root_cols", "root_category_columns IN (1, 2)")
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_subcat_cols", "subcategory_columns IN (1, 2)")
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_product_cols", "product_columns IN (1, 2)")
        _replace_pg_check(inspector, "store_settings", "ck_store_settings_root_btns", "root_category_buttons_per_row IN (1, 2)")

    if "categories" in tables:
        if is_pg:
            op.execute("UPDATE categories SET children_buttons_per_row = 2 WHERE children_buttons_per_row > 2")
            checks = {ck["name"] for ck in inspector.get_check_constraints("categories")}
            if "ck_categories_product_btns" in checks:
                op.drop_constraint("ck_categories_product_btns", "categories", type_="check")
            _replace_pg_check(inspector, "categories", "ck_categories_children_btns", "children_buttons_per_row IN (1, 2)")
        cols = {c["name"] for c in inspector.get_columns("categories")}
        if "product_buttons_per_row" in cols:
            op.drop_column("categories", "product_buttons_per_row")
