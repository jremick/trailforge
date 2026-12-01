"""Prove Alembic revisions can be applied twice when objects already exist.

Railway re-ran ``0008_perf_and_security_indexes`` after a partial apply and
failed with ``DuplicateTable`` on ``ix_tracks_name_trgm``. ``alembic upgrade
head`` a second time does not re-execute a stamped revision, so this test also
invokes that revision's ``upgrade()`` while the trigram index is present.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, text

from trailforge.config import get_settings

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_revision(filename: str):
    path = REPO_ROOT / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(filename.removesuffix(".py"), path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _alembic_config() -> AlembicConfig:
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    return cfg


def test_upgrade_head_twice_and_0008_reruns_with_existing_trgm_index(
    postgis_engine: Engine,
) -> None:
    get_settings.cache_clear()
    cfg = _alembic_config()
    alembic_command.upgrade(cfg, "head")
    alembic_command.upgrade(cfg, "head")

    with postgis_engine.connect() as conn:
        indexdef = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' AND indexname = 'ix_tracks_name_trgm'"
            )
        ).scalar_one()
    assert "gin" in indexdef.lower()
    assert "gin_trgm_ops" in indexdef

    revision = _load_revision("0008_perf_and_security_indexes.py")
    with postgis_engine.connect() as conn:
        transaction = conn.begin()
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            revision.upgrade()
        still = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' AND indexname = 'ix_tracks_name_trgm'"
            )
        ).scalar_one()
        transaction.rollback()

    assert still == indexdef


@pytest.mark.parametrize(
    "filename",
    sorted(p.name for p in (REPO_ROOT / "migrations" / "versions").glob("*.py")),
)
def test_migration_ddl_uses_idempotent_guards(filename: str) -> None:
    """Every create/drop of an index, table, or standalone constraint is guarded."""
    source = (REPO_ROOT / "migrations" / "versions" / filename).read_text(encoding="utf-8")
    tree = ast.parse(source)
    required = {
        "create_index": "if_not_exists",
        "drop_index": "if_exists",
        "create_table": "if_not_exists",
        "drop_table": "if_exists",
        "drop_constraint": "if_exists",
    }
    missing: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "op"
        ):
            continue
        flag = required.get(func.attr)
        if flag is None:
            continue
        if flag not in {kw.arg for kw in node.keywords}:
            missing.append(f"{func.attr} at line {node.lineno}")
    assert missing == []
    if "CREATE EXTENSION" in source:
        bare = source.replace("CREATE EXTENSION IF NOT EXISTS", "")
        assert "CREATE EXTENSION" not in bare
