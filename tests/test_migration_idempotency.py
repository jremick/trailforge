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
    """Tables, columns, and indexes go through exact helpers. Drops stay IF EXISTS."""
    source = (REPO_ROOT / "migrations" / "versions" / filename).read_text(encoding="utf-8")
    tree = ast.parse(source)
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
        if func.attr in {"create_table", "create_index", "add_column"}:
            problems.append(f"op.{func.attr} at line {node.lineno}")
        if func.attr in {"drop_index", "drop_column"} and "if_exists" not in names:
            problems.append(f"op.{func.attr} missing if_exists at line {node.lineno}")
    assert problems == []
    if "CREATE EXTENSION" in source:
        bare = source.replace("CREATE EXTENSION IF NOT EXISTS", "")
        assert "CREATE EXTENSION" not in bare


_REJECTED = (
    (
        "weak-users",
        None,
        "CREATE TABLE users (id uuid PRIMARY KEY, email text)",
        None,
        "head",
        "users",
    ),
    (
        "weak-invite-codes",
        "0003_pan_au_source_tracks",
        "CREATE TABLE invite_codes (id uuid PRIMARY KEY, code text)",
        None,
        "0004_public_access_control",
        "invite_codes",
    ),
    (
        "weak-pat",
        "0006_ui_preferences_and_settings",
        "CREATE TABLE personal_access_tokens (id uuid PRIMARY KEY, token_hash text)",
        None,
        "0007_ai_mcp_auth",
        "personal_access_tokens",
    ),
    (
        "weak-oauth-clients",
        "0006_ui_preferences_and_settings",
        "CREATE TABLE oauth_clients (client_id text PRIMARY KEY)",
        None,
        "0007_ai_mcp_auth",
        "oauth_clients",
    ),
    (
        "weak-oauth-codes",
        "0006_ui_preferences_and_settings",
        "CREATE TABLE oauth_authorization_codes (code_hash text PRIMARY KEY)",
        None,
        "0007_ai_mcp_auth",
        "oauth_authorization_codes",
    ),
    (
        "weak-oauth-tokens",
        "0006_ui_preferences_and_settings",
        "CREATE TABLE oauth_tokens (id uuid PRIMARY KEY, access_token_hash text)",
        None,
        "0007_ai_mcp_auth",
        "oauth_tokens",
    ),
    (
        "pkce-check-true",
        "0007_ai_mcp_auth",
        "ALTER TABLE oauth_authorization_codes "
        "DROP CONSTRAINT ck_oauth_authorization_codes_pkce_s256; "
        "ALTER TABLE oauth_authorization_codes "
        "ADD CONSTRAINT ck_oauth_authorization_codes_pkce_s256 CHECK (true)",
        "0006_ui_preferences_and_settings",
        "0007_ai_mcp_auth",
        "ck_oauth_authorization_codes_pkce_s256",
    ),
    (
        "unique-token-hash-with-id",
        "0007_ai_mcp_auth",
        "ALTER TABLE personal_access_tokens DROP CONSTRAINT uq_personal_access_tokens_token_hash; "
        "ALTER TABLE personal_access_tokens ADD CONSTRAINT uq_personal_access_tokens_token_hash "
        "UNIQUE (id, token_hash)",
        "0006_ui_preferences_and_settings",
        "0007_ai_mcp_auth",
        "uq_personal_access_tokens_token_hash",
    ),
    (
        "fk-without-cascade",
        "0007_ai_mcp_auth",
        "ALTER TABLE oauth_tokens DROP CONSTRAINT fk_oauth_tokens_user_id_users; "
        "ALTER TABLE oauth_tokens ADD CONSTRAINT fk_oauth_tokens_user_id_users "
        "FOREIGN KEY (user_id) REFERENCES users (id)",
        "0006_ui_preferences_and_settings",
        "0007_ai_mcp_auth",
        "fk_oauth_tokens_user_id_users",
    ),
    (
        "fk-not-valid",
        "0007_ai_mcp_auth",
        "ALTER TABLE oauth_tokens DROP CONSTRAINT fk_oauth_tokens_user_id_users; "
        "ALTER TABLE oauth_tokens ADD CONSTRAINT fk_oauth_tokens_user_id_users "
        "FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE NOT VALID",
        "0006_ui_preferences_and_settings",
        "0007_ai_mcp_auth",
        "fk_oauth_tokens_user_id_users",
    ),
    (
        "nullable-token-hash",
        "0007_ai_mcp_auth",
        "ALTER TABLE personal_access_tokens ALTER COLUMN token_hash DROP NOT NULL",
        "0006_ui_preferences_and_settings",
        "0007_ai_mcp_auth",
        "token_hash",
    ),
    (
        "nullable-expires-at",
        "0007_ai_mcp_auth",
        "ALTER TABLE oauth_authorization_codes ALTER COLUMN expires_at DROP NOT NULL",
        "0006_ui_preferences_and_settings",
        "0007_ai_mcp_auth",
        "expires_at",
    ),
    (
        "nullable-invite-code",
        "0004_public_access_control",
        "ALTER TABLE invite_codes ALTER COLUMN code DROP NOT NULL",
        "0003_pan_au_source_tracks",
        "0004_public_access_control",
        "code",
    ),
    (
        "index-wrong-column",
        "0007_ai_mcp_auth",
        "DROP INDEX ix_personal_access_tokens_user_id; "
        "CREATE INDEX ix_personal_access_tokens_user_id ON personal_access_tokens (token_hash)",
        "0006_ui_preferences_and_settings",
        "0007_ai_mcp_auth",
        "ix_personal_access_tokens_user_id",
    ),
    (
        "token-version-text",
        "0005_user_token_version",
        "ALTER TABLE users ALTER COLUMN token_version DROP NOT NULL; "
        "ALTER TABLE users ALTER COLUMN token_version DROP DEFAULT; "
        "ALTER TABLE users ALTER COLUMN token_version TYPE text USING token_version::text",
        "0004_public_access_control",
        "0005_user_token_version",
        "token_version",
    ),
    (
        "token-family-text",
        "0008_perf_and_security_indexes",
        "ALTER TABLE oauth_authorization_codes ALTER COLUMN token_family_id "
        "TYPE text USING token_family_id::text",
        "0007_ai_mcp_auth",
        "0008_perf_and_security_indexes",
        "token_family_id",
    ),
    (
        "user-token-version-text",
        "0012_oauth_code_session_version",
        "ALTER TABLE oauth_authorization_codes ALTER COLUMN user_token_version "
        "TYPE text USING user_token_version::text",
        "0011_closure_datasets",
        "0012_oauth_code_session_version",
        "user_token_version",
    ),
    (
        "dataset-key-nullable",
        "0011_closure_datasets",
        "ALTER TABLE closures_alerts ALTER COLUMN dataset_key DROP NOT NULL",
        "0010_community_telemetry",
        "0011_closure_datasets",
        "dataset_key",
    ),
    (
        "lower-email-on-plain-email",
        "0007_ai_mcp_auth",
        "CREATE UNIQUE INDEX uq_users_lower_email ON users (email)",
        None,
        "0008_perf_and_security_indexes",
        "lower(email)",
    ),
)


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


def _open_scratch(name: str) -> tuple[Engine, Engine, str]:
    admin = create_engine(_maintenance_url(), isolation_level="AUTOCOMMIT")
    url = _maintenance_url().rsplit("/", 1)[0] + f"/{name}"
    scratch = create_engine(url)
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    with scratch.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
    return admin, scratch, url


def _close_scratch(admin: Engine, scratch: Engine, name: str) -> None:
    scratch.dispose()
    get_settings.cache_clear()
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def _version(engine: Engine) -> str | None:
    with engine.connect() as conn:
        present = conn.execute(
            text("SELECT to_regclass('public.alembic_version')")
        ).scalar_one_or_none()
        if present is None:
            return None
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()


@pytest.mark.parametrize(
    ("case_id", "prepare", "mutate_sql", "stamp", "upgrade_to", "label"),
    _REJECTED,
    ids=[case[0] for case in _REJECTED],
)
def test_weaker_definition_fails_on_its_own(
    postgis_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    prepare: str | None,
    mutate_sql: str,
    stamp: str | None,
    upgrade_to: str,
    label: str,
) -> None:
    """Each weakened table, column, constraint, or index fails by itself."""
    name = "tf_reject_" + case_id.replace("-", "_")
    admin, scratch, url = _open_scratch(name)
    try:
        monkeypatch.setenv("DATABASE_URL", url)
        get_settings.cache_clear()
        cfg = _alembic_config()
        if prepare is not None:
            alembic_command.upgrade(cfg, prepare)
        with scratch.begin() as conn:
            conn.execute(text(mutate_sql))
        if stamp is not None:
            with scratch.begin() as conn:
                conn.execute(
                    text("UPDATE alembic_version SET version_num = :revision"),
                    {"revision": stamp},
                )
        with pytest.raises(Exception) as caught:
            alembic_command.upgrade(cfg, upgrade_to)
        message = _error_text(caught.value)
        assert "already exists" not in message
        assert "does not match the migration definition" in message or "refusing to drop" in message
        assert label in message, case_id
        assert _version(scratch) != "0013_community_contributor_trust"
    finally:
        _close_scratch(admin, scratch, name)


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
        assert "refusing to drop" in _error_text(caught.value)
        assert "already exists" not in _error_text(caught.value)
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


def _catalog(engine: Engine) -> list[tuple[object, ...]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
                       a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
                FROM pg_attribute AS a
                JOIN pg_class AS c ON c.oid = a.attrelid
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                LEFT JOIN pg_attrdef AS d
                  ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE n.nspname = 'public' AND a.attnum > 0 AND NOT a.attisdropped
                  AND c.relkind = 'r'
                ORDER BY 1, 2
                """
            )
        ).all()
        constraints = conn.execute(
            text(
                """
                SELECT c.relname, con.conname, con.convalidated, pg_get_constraintdef(con.oid, true)
                FROM pg_constraint AS con
                JOIN pg_class AS c ON c.oid = con.conrelid
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                ORDER BY 1, 2
                """
            )
        ).all()
        indexes = conn.execute(
            text(
                """
                SELECT tbl.relname, idx.relname, ix.indisunique, pg_get_indexdef(ix.indexrelid)
                FROM pg_index AS ix
                JOIN pg_class AS tbl ON tbl.oid = ix.indrelid
                JOIN pg_class AS idx ON idx.oid = ix.indexrelid
                JOIN pg_namespace AS n ON n.oid = tbl.relnamespace
                WHERE n.nspname = 'public'
                ORDER BY 1, 2
                """
            )
        ).all()
    return [*rows, *constraints, *indexes]


def test_fresh_databases_have_identical_catalogs(
    postgis_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogs = []
    for suffix in ("a", "b"):
        name = f"tf_fresh_{suffix}"
        admin, scratch, url = _open_scratch(name)
        try:
            monkeypatch.setenv("DATABASE_URL", url)
            get_settings.cache_clear()
            alembic_command.upgrade(_alembic_config(), "head")
            catalogs.append(_catalog(scratch))
        finally:
            _close_scratch(admin, scratch, name)
    assert catalogs[0] == catalogs[1]
