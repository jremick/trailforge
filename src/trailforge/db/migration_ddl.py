"""Strict table creation that still replays when the real table is already there.

``CREATE TABLE IF NOT EXISTS`` would stamp a revision over a weaker table.
If the table is absent, creation stays a normal strict ``CREATE TABLE``.
If it is present, every column, named constraint, and index declared for it
must already exist; otherwise the migration raises and does not continue.
"""

from __future__ import annotations

from collections.abc import Iterable

import sqlalchemy as sa
from alembic import op
from sqlalchemy.sql.schema import SchemaItem

from trailforge.db.base import NAMING_CONVENTION


def create_table_exact(table_name: str, *items: SchemaItem, **kw: object) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table(table_name):
        _require_existing_table(table_name, items, inspector)
        return
    op.create_table(table_name, *items, **kw)


def _require_existing_table(
    table_name: str,
    items: Iterable[SchemaItem],
    inspector: sa.Inspector,
) -> None:
    metadata = sa.MetaData(naming_convention=NAMING_CONVENTION)
    table = sa.Table(table_name, metadata, *items)
    missing_columns = {column.name for column in table.columns} - {
        column["name"] for column in inspector.get_columns(table_name)
    }
    expected_constraints = {
        constraint.name for constraint in table.constraints if constraint.name
    }
    missing_constraints = expected_constraints - _constraint_names(inspector, table_name)
    missing_indexes = {index.name for index in table.indexes if index.name} - {
        index["name"] for index in inspector.get_indexes(table_name)
    }
    if missing_columns or missing_constraints or missing_indexes:
        raise RuntimeError(
            f"{table_name} already exists but is missing "
            f"columns {sorted(missing_columns)}, "
            f"constraints {sorted(missing_constraints)}, "
            f"indexes {sorted(missing_indexes)}"
        )


def _constraint_names(inspector: sa.Inspector, table_name: str) -> set[str]:
    names: set[str] = set()
    primary_key = inspector.get_pk_constraint(table_name)
    if primary_key and primary_key.get("name"):
        names.add(primary_key["name"])
    for getter in (
        inspector.get_unique_constraints,
        inspector.get_check_constraints,
        inspector.get_foreign_keys,
    ):
        for item in getter(table_name):
            name = item.get("name")
            if name:
                names.add(name)
    return names
