"""Prove Alembic revisions can be applied twice when objects already exist.

Railway re-ran ``0008_perf_and_security_indexes`` after a partial apply and
failed with ``DuplicateTable`` on ``ix_tracks_name_trgm``. ``alembic upgrade
head`` a second time does not re-execute a stamped revision, so this test also
invokes that revision's ``upgrade()`` while the trigram index is present.
"""

from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, text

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
    """Indexes are idempotent. CREATE TABLE stays strict so a weaker table cannot be stamped."""
    source = (REPO_ROOT / "migrations" / "versions" / filename).read_text(encoding="utf-8")
    tree = ast.parse(source)
    required = {
        "create_index": "if_not_exists",
        "drop_index": "if_exists",
        "drop_constraint": "if_exists",
        "add_column": "if_not_exists",
        "drop_column": "if_exists",
    }
    problems: list[str] = []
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
        names = {kw.arg for kw in node.keywords}
        if func.attr == "create_table" and "if_not_exists" in names:
            problems.append(f"create_table if_not_exists at line {node.lineno}")
        flag = required.get(func.attr)
        if flag is not None and flag not in names:
            problems.append(f"{func.attr} missing {flag} at line {node.lineno}")
    assert problems == []
    if "CREATE EXTENSION" in source:
        bare = source.replace("CREATE EXTENSION IF NOT EXISTS", "")
        assert "CREATE EXTENSION" not in bare


_WEAK_TABLES_SQL = """
CREATE TABLE users (id uuid PRIMARY KEY, email text);
CREATE TABLE invite_codes (id uuid PRIMARY KEY, code text);
CREATE TABLE personal_access_tokens (id uuid PRIMARY KEY, token_hash text);
CREATE TABLE oauth_clients (client_id text PRIMARY KEY);
CREATE TABLE oauth_authorization_codes (
    code_hash text PRIMARY KEY,
    code_challenge_method text
);
CREATE TABLE oauth_tokens (
    id uuid PRIMARY KEY,
    access_token_hash text,
    refresh_token_hash text
);
"""


def _maintenance_url() -> str:
    url = ""
    for key in ("TEST_DATABASE_URL", "DATABASE_URL"):
        url = (os.environ.get(key) or "").strip()
        if url:
            break
    if not url:
        url = "postgresql+psycopg://trailforge:trailforge@localhost:5432/trailforge_test"
    return url.rsplit("/", 1)[0] + "/postgres"


def _error_text(exc: BaseException) -> str:
    parts: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(str(current))
        current = current.__cause__ or current.__context__
    return "\n".join(parts).lower()


def test_precreated_weaker_tables_fail_upgrade(
    postgis_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A weaker users/invite/OAuth table must not let upgrade head stamp 0013."""
    name = "trailforge_weaker_tables"
    admin = create_engine(_maintenance_url(), isolation_level="AUTOCOMMIT")
    scratch_url = _maintenance_url().rsplit("/", 1)[0] + f"/{name}"
    scratch = create_engine(scratch_url)
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        with scratch.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
            conn.execute(text(_WEAK_TABLES_SQL))
        monkeypatch.setenv("DATABASE_URL", scratch_url)
        get_settings.cache_clear()
        with pytest.raises(Exception) as caught:
            alembic_command.upgrade(_alembic_config(), "head")
        message = _error_text(caught.value)
        assert "already exists" in message or "missing" in message
        with scratch.connect() as conn:
            version_table = conn.execute(
                text("SELECT to_regclass('public.alembic_version')")
            ).scalar_one_or_none()
            if version_table is not None:
                revision = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one_or_none()
                assert revision != "0013_community_contributor_trust"
    finally:
        scratch.dispose()
        get_settings.cache_clear()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_every_revision_upgrade_replays_after_it_applied(
    postgis_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Call each revision's upgrade() again on the schema that revision just created."""
    name = "trailforge_revision_replay"
    admin = create_engine(_maintenance_url(), isolation_level="AUTOCOMMIT")
    scratch_url = _maintenance_url().rsplit("/", 1)[0] + f"/{name}"
    scratch = create_engine(scratch_url)
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        with scratch.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        monkeypatch.setenv("DATABASE_URL", scratch_url)
        get_settings.cache_clear()
        cfg = _alembic_config()
        for path in sorted((REPO_ROOT / "migrations" / "versions").glob("*.py")):
            revision = _load_revision(path.name)
            alembic_command.upgrade(cfg, revision.revision)
            with scratch.connect() as conn:
                transaction = conn.begin()
                context = MigrationContext.configure(conn)
                try:
                    with Operations.context(context):
                        revision.upgrade()
                except Exception as exc:
                    transaction.rollback()
                    raise AssertionError(f"{path.name} upgrade() failed on replay") from exc
                transaction.rollback()
    finally:
        scratch.dispose()
        get_settings.cache_clear()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_nonunique_lower_email_index_blocks_dropping_email_uniqueness(
    postgis_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "trailforge_email_unique_guard"
    admin = create_engine(_maintenance_url(), isolation_level="AUTOCOMMIT")
    scratch_url = _maintenance_url().rsplit("/", 1)[0] + f"/{name}"
    scratch = create_engine(scratch_url)
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        with scratch.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        monkeypatch.setenv("DATABASE_URL", scratch_url)
        get_settings.cache_clear()
        alembic_command.upgrade(_alembic_config(), "0007_ai_mcp_auth")
        with scratch.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ix_users_lower_email"))
            conn.execute(
                text("CREATE INDEX uq_users_lower_email ON users (lower(email))")
            )
        with pytest.raises(Exception) as caught:
            alembic_command.upgrade(_alembic_config(), "0008_perf_and_security_indexes")
        assert "not unique" in _error_text(caught.value)
        with scratch.connect() as conn:
            still_unique = conn.execute(
                text(
                    "SELECT 1 FROM pg_constraint "
                    "WHERE conname = 'uq_users_email' AND contype = 'u'"
                )
            ).scalar_one_or_none()
        assert still_unique == 1
    finally:
        scratch.dispose()
        get_settings.cache_clear()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
