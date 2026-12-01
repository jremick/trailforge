"""Replay-safe DDL that still fails closed on a weaker existing object.

A missing table, column, or index is created. An existing one is compared
with a definition built in a temporary schema from the same Alembic call.
Type, nullability, default, constraint text, foreign-key delete action,
``convalidated``, and index columns, expressions, uniqueness, and predicate
must match. A mismatch raises and does not stamp the revision.
"""

from __future__ import annotations

import re

import sqlalchemy as sa
from alembic import op
from sqlalchemy.sql.schema import Column, SchemaItem

from trailforge.db.base import Base

_EXPECT_SCHEMA = "tf_ddl_expect"
_SCHEMA_PREFIX = re.compile(r"\b(?:public|tf_ddl_expect)\.")
_SPACE = re.compile(r"\s+")


def _ensure_naming_convention() -> None:
    """Match env.py so a replay builds the same constraint names as the first apply."""
    context = op.get_context()
    if context.opts.get("target_metadata") is None:
        context.opts["target_metadata"] = Base.metadata


def create_table_exact(table_name: str, *items: SchemaItem, **kw: object) -> None:
    _ensure_naming_convention()
    bind = op.get_bind()
    if not _table_exists(bind, "public", table_name):
        op.create_table(table_name, *items, **kw)
        return
    with _expected_schema(bind):
        op.create_table(table_name, *items, schema=_EXPECT_SCHEMA, **kw)
        problems = _diff_tables(bind, table_name)
    if problems:
        raise RuntimeError(
            f"{table_name} does not match the migration definition: " + "; ".join(problems)
        )


def create_index_exact(
    index_name: str,
    table_name: str,
    columns: list[object],
    *,
    schema: str | None = None,
    unique: bool = False,
    if_not_exists: bool | None = None,
    **kw: object,
) -> None:
    del if_not_exists
    _ensure_naming_convention()
    bind = op.get_bind()
    live_schema = schema or "public"
    if not _index_exists(bind, live_schema, index_name):
        op.create_index(
            index_name, table_name, columns, schema=schema, unique=unique, **kw
        )
        return
    with _expected_schema(bind):
        _clone_table(bind, live_schema, table_name)
        op.create_index(
            index_name,
            table_name,
            columns,
            schema=_EXPECT_SCHEMA,
            unique=unique,
            **kw,
        )
        actual = _index_fingerprint(bind, live_schema, index_name)
        expected = _index_fingerprint(bind, _EXPECT_SCHEMA, index_name)
    if actual != expected:
        raise RuntimeError(
            f"index {index_name} does not match the migration definition: "
            f"{actual} != {expected}"
        )


def add_column_exact(
    table_name: str,
    column: Column[object],
    *,
    schema: str | None = None,
    if_not_exists: bool | None = None,
    **kw: object,
) -> None:
    del if_not_exists
    _ensure_naming_convention()
    bind = op.get_bind()
    live_schema = schema or "public"
    if not _has_column(bind, live_schema, table_name, column.name):
        op.add_column(table_name, column, schema=schema, **kw)
        return
    with _expected_schema(bind):
        _clone_table(bind, live_schema, table_name)
        bind.execute(
            sa.text(
                f"ALTER TABLE {_quote(_EXPECT_SCHEMA)}.{_quote(table_name)} "
                f"DROP COLUMN {_quote(column.name)}"
            )
        )
        op.add_column(table_name, column, schema=_EXPECT_SCHEMA, **kw)
        actual = _column_fingerprint(bind, live_schema, table_name, column.name)
        expected = _column_fingerprint(bind, _EXPECT_SCHEMA, table_name, column.name)
    if actual != expected:
        raise RuntimeError(
            f"column {table_name}.{column.name} does not match the migration definition: "
            f"{actual} != {expected}"
        )


class _expected_schema:
    def __init__(self, bind: sa.Connection) -> None:
        self._bind = bind
        self._savepoint: sa.Transaction | None = None

    def __enter__(self) -> None:
        self._savepoint = self._bind.begin_nested()
        self._bind.execute(sa.text(f"CREATE SCHEMA {_EXPECT_SCHEMA}"))

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._savepoint is not None:
            self._savepoint.rollback()


def _diff_tables(bind: sa.Connection, table_name: str) -> list[str]:
    problems: list[str] = []
    live_columns = _columns(bind, "public", table_name)
    expected_columns = _columns(bind, _EXPECT_SCHEMA, table_name)
    for name, expected in expected_columns.items():
        live = live_columns.get(name)
        if live != expected:
            problems.append(f"column {name} {live} != {expected}")
    live_constraints = _constraints(bind, "public", table_name)
    expected_constraints = _constraints(bind, _EXPECT_SCHEMA, table_name)
    for name, expected in expected_constraints.items():
        live = live_constraints.get(name)
        if live != expected:
            problems.append(f"constraint {name} {live} != {expected}")
    live_indexes = _indexes(bind, "public", table_name)
    expected_indexes = _indexes(bind, _EXPECT_SCHEMA, table_name)
    for name, expected in expected_indexes.items():
        live = live_indexes.get(name)
        if live != expected:
            problems.append(f"index {name} {live} != {expected}")
    return problems


def _columns(bind: sa.Connection, schema: str, table_name: str) -> dict[str, tuple[object, ...]]:
    rows = bind.execute(
        sa.text(
            """
            SELECT a.attname,
                   format_type(a.atttypid, a.atttypmod),
                   a.attnotnull,
                   a.attgenerated,
                   pg_get_expr(d.adbin, d.adrelid)
            FROM pg_attribute AS a
            JOIN pg_class AS c ON c.oid = a.attrelid
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            LEFT JOIN pg_attrdef AS d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE n.nspname = :schema
              AND c.relname = :table_name
              AND a.attnum > 0
              AND NOT a.attisdropped
            """
        ),
        {"schema": schema, "table_name": table_name},
    )
    return {
        name: (type_name, not_null, generated, _norm(default))
        for name, type_name, not_null, generated, default in rows
    }


def _constraints(
    bind: sa.Connection, schema: str, table_name: str
) -> dict[str, tuple[object, ...]]:
    rows = bind.execute(
        sa.text(
            """
            SELECT con.conname, con.contype, con.convalidated, pg_get_constraintdef(con.oid, true)
            FROM pg_constraint AS con
            JOIN pg_class AS c ON c.oid = con.conrelid
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema AND c.relname = :table_name
            """
        ),
        {"schema": schema, "table_name": table_name},
    )
    return {
        name: (kind, validated, _norm(definition))
        for name, kind, validated, definition in rows
    }


def _indexes(bind: sa.Connection, schema: str, table_name: str) -> dict[str, tuple[object, ...]]:
    rows = bind.execute(
        sa.text(
            """
            SELECT idx.relname,
                   ix.indisunique,
                   pg_get_expr(ix.indpred, ix.indrelid),
                   pg_get_indexdef(ix.indexrelid)
            FROM pg_index AS ix
            JOIN pg_class AS tbl ON tbl.oid = ix.indrelid
            JOIN pg_class AS idx ON idx.oid = ix.indexrelid
            JOIN pg_namespace AS n ON n.oid = tbl.relnamespace
            WHERE n.nspname = :schema AND tbl.relname = :table_name
            """
        ),
        {"schema": schema, "table_name": table_name},
    )
    return {
        name: (unique, _norm(predicate), _norm(definition))
        for name, unique, predicate, definition in rows
    }


def _column_fingerprint(
    bind: sa.Connection, schema: str, table_name: str, column_name: str
) -> tuple[object, ...]:
    column = _columns(bind, schema, table_name)[column_name]
    foreign_keys = tuple(
        sorted(
            (validated, _norm(definition))
            for name, kind, validated, definition in bind.execute(
                sa.text(
                    """
                    SELECT con.conname, con.contype, con.convalidated,
                           pg_get_constraintdef(con.oid, true)
                    FROM pg_constraint AS con
                    JOIN pg_class AS c ON c.oid = con.conrelid
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    JOIN LATERAL unnest(con.conkey) AS key(attnum) ON true
                    JOIN pg_attribute AS a
                      ON a.attrelid = c.oid AND a.attnum = key.attnum
                    WHERE n.nspname = :schema
                      AND c.relname = :table_name
                      AND con.contype = 'f'
                      AND a.attname = :column_name
                    """
                ),
                {"schema": schema, "table_name": table_name, "column_name": column_name},
            )
        )
    )
    return (*column, foreign_keys)


def _index_fingerprint(bind: sa.Connection, schema: str, index_name: str) -> tuple[object, ...]:
    row = bind.execute(
        sa.text(
            """
            SELECT ix.indisunique,
                   pg_get_expr(ix.indpred, ix.indrelid),
                   pg_get_indexdef(ix.indexrelid)
            FROM pg_index AS ix
            JOIN pg_class AS idx ON idx.oid = ix.indexrelid
            JOIN pg_namespace AS n ON n.oid = idx.relnamespace
            WHERE n.nspname = :schema AND idx.relname = :index_name
            """
        ),
        {"schema": schema, "index_name": index_name},
    ).one()
    return (row[0], _norm(row[1]), _norm(row[2]))


def _clone_table(bind: sa.Connection, schema: str, table_name: str) -> None:
    bind.execute(
        sa.text(
            f"CREATE TABLE {_quote(_EXPECT_SCHEMA)}.{_quote(table_name)} "
            f"(LIKE {_quote(schema)}.{_quote(table_name)} "
            "INCLUDING DEFAULTS INCLUDING GENERATED INCLUDING IDENTITY)"
        )
    )


def _table_exists(bind: sa.Connection, schema: str, table_name: str) -> bool:
    return (
        bind.execute(
            sa.text("SELECT to_regclass(:qualified)"),
            {"qualified": f"{schema}.{table_name}"},
        ).scalar_one_or_none()
        is not None
    )


def _index_exists(bind: sa.Connection, schema: str, index_name: str) -> bool:
    return (
        bind.execute(
            sa.text(
                """
                SELECT 1
                FROM pg_class AS idx
                JOIN pg_namespace AS n ON n.oid = idx.relnamespace
                WHERE n.nspname = :schema AND idx.relname = :index_name AND idx.relkind = 'i'
                """
            ),
            {"schema": schema, "index_name": index_name},
        ).scalar_one_or_none()
        is not None
    )


def _has_column(bind: sa.Connection, schema: str, table_name: str, column_name: str) -> bool:
    return (
        bind.execute(
            sa.text(
                """
                SELECT 1
                FROM pg_attribute AS a
                JOIN pg_class AS c ON c.oid = a.attrelid
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = :schema
                  AND c.relname = :table_name
                  AND a.attname = :column_name
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                """
            ),
            {"schema": schema, "table_name": table_name, "column_name": column_name},
        ).scalar_one_or_none()
        is not None
    )


def _norm(value: str | None) -> str:
    if not value:
        return ""
    text = _SCHEMA_PREFIX.sub("", value.lower())
    return _SPACE.sub(" ", text).strip()


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'
