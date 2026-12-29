"""Persist filesystem cleanup work in the account deletion transaction."""

import sqlalchemy as sa
from alembic import op

from trailforge.db.migration_ddl import create_table_exact

revision = "0014_report_photo_purge"
down_revision = "0013_community_contributor_trust"
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_exact(
        "pending_report_photo_purges",
        sa.Column("filename", sa.Text(), primary_key=True),
        sa.Column(
            "retry_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade() -> None:
    op.drop_table("pending_report_photo_purges", if_exists=True)
