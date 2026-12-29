"""Keep optional manual leg directions in the same order as saved track IDs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

from trailforge.db.migration_ddl import add_column_exact

revision = "0015_route_leg_directions"
down_revision = "0014_report_photo_purge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_exact("planned_routes", sa.Column("leg_directions", ARRAY(sa.Boolean()), nullable=True))
    expression = "cardinality(leg_directions) = jsonb_array_length(track_ids)"
    existing = op.get_bind().execute(sa.text("""
        SELECT convalidated, pg_get_constraintdef(oid, true)
        FROM pg_constraint
        WHERE conrelid = 'public.planned_routes'::regclass
          AND conname = 'ck_planned_routes_leg_directions_aligned'
    """)).one_or_none()
    if existing is None:
        op.create_check_constraint("leg_directions_aligned", "planned_routes", expression)
    elif tuple(existing) != (True, f"CHECK ({expression})"):
        raise RuntimeError("planned_routes leg directions constraint differs from migration")


def downgrade() -> None:
    op.drop_constraint("leg_directions_aligned", "planned_routes", type_="check", if_exists=True)
    op.drop_column("planned_routes", "leg_directions", if_exists=True)
