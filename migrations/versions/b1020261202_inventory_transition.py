"""Add audit ledger and retirement markers without changing historical rows."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b1020261202"
down_revision = "f72101c7a002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "inventory_transitions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("source_sha256", sa.String(64), nullable=False, unique=True),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column(
            "protected_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "actor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_state", postgresql.JSONB(), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
    )
    op.create_table(
        "inventory_archived_operations",
        sa.Column(
            "operation_id",
            sa.Uuid(),
            sa.ForeignKey("inventory_operations.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "transition_id",
            sa.Uuid(),
            sa.ForeignKey("inventory_transitions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_inventory_archived_operations_transition_id",
        "inventory_archived_operations",
        ["transition_id"],
    )
    op.create_table(
        "inventory_retired_catalog",
        sa.Column("kind", sa.String(20), primary_key=True),
        sa.Column("object_id", sa.Integer(), primary_key=True),
        sa.Column(
            "transition_id",
            sa.Uuid(),
            sa.ForeignKey("inventory_transitions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('ingredient','supplier','category','presentation','menu_item')",
            name="valid_kind",
        ),
    )
    op.create_index(
        "ix_inventory_retired_catalog_transition_id", "inventory_retired_catalog", ["transition_id"]
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM inventory_transitions)")):
        raise RuntimeError("La transición contiene historial y no se elimina automáticamente.")
    op.drop_table("inventory_retired_catalog")
    op.drop_table("inventory_archived_operations")
    op.drop_table("inventory_transitions")
