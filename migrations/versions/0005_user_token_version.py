"""Add server-side user token_version column for session revocation (M-4).

Revision ID: 0005_user_token_version
Revises: 0004_public_access_control
Create Date: 2026-11-26 19:05:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from trailforge.db.migration_ddl import add_column_exact

# revision identifiers, used by Alembic.
revision: str = "0005_user_token_version"
down_revision: str | Sequence[str] | None = "0004_public_access_control"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    add_column_exact(
        "users",
        sa.Column(
            "token_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_column("users", "token_version", if_exists=True)
