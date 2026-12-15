"""Make goods.category_id nullable with ON DELETE SET NULL so products can live directly in Shop without a category."""

from alembic import op
import sqlalchemy as sa


revision = "f6a7b8c9d0e2"
down_revision = "e5f6a7b8c9d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name

    fks = inspector.get_foreign_keys("goods")
    cat_fk_names = [
        fk["name"]
        for fk in fks
        if fk.get("name") and fk.get("constrained_columns") == ["category_id"]
    ]

    if dialect == "postgresql":
        for fk_name in cat_fk_names:
            op.drop_constraint(fk_name, "goods", type_="foreignkey")
        op.alter_column("goods", "category_id", existing_type=sa.Integer(), nullable=True)
        op.create_foreign_key(
            "fk_goods_category_id_set_null",
            "goods",
            "categories",
            ["category_id"],
            ["id"],
            ondelete="SET NULL",
        )
    else:
        with op.batch_alter_table("goods", recreate="auto") as batch_op:
            batch_op.alter_column("category_id", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    pass
