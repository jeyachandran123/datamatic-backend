"""Run Datamatic's migrations as the migration role, after verifying the target."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text

from app.datamatic.db import DATABASE, MIGRATOR_ROLE, SCHEMA
from app.datamatic.db.bootstrap import TargetError, database_marker, target_marker

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config()  # no ini file: nothing inherited is read
    config.set_main_option("script_location", str(MIGRATIONS))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


def head_revision() -> str:
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    if head is None:
        raise RuntimeError("No migration revision found.")
    return head


def current_revision(conn: Connection) -> str | None:
    context = MigrationContext.configure(conn, opts={"version_table_schema": SCHEMA})
    return context.get_current_revision()


def verify_target(conn: Connection, target_id: str, database: str = DATABASE) -> dict[str, Any]:
    """Refuse unless this session is the migration role on this run's bootstrapped database."""
    facts = conn.execute(
        text(
            "SELECT current_database() AS db, current_user AS who, r.rolsuper, r.rolcreaterole,"
            " r.rolcreatedb, r.rolbypassrls,"
            " (SELECT pg_get_userbyid(nspowner) FROM pg_catalog.pg_namespace"
            "  WHERE nspname = :schema) AS schema_owner,"
            " (SELECT extversion FROM pg_catalog.pg_extension WHERE extname = 'vector') AS vector"
            " FROM pg_catalog.pg_roles r WHERE r.rolname = current_user"
        ),
        {"schema": SCHEMA},
    ).one()
    if facts.db != database:
        raise TargetError("Connected to a different database than the target.")
    if database_marker(conn, database) != target_marker(target_id):
        raise TargetError("The database does not carry this target's marker.")
    if facts.who != MIGRATOR_ROLE or facts.rolsuper or facts.rolcreaterole or facts.rolcreatedb:
        raise TargetError("Migrations run as the migration role only, without role attributes.")
    if facts.rolbypassrls:
        raise TargetError("The migration role must not bypass row security.")
    if facts.schema_owner != MIGRATOR_ROLE:
        raise TargetError("The Datamatic schema is not owned by the migration role.")
    if facts.vector is None:
        raise TargetError("The target is not bootstrapped (vector extension missing).")
    return {"database": facts.db, "role": facts.who, "vector": facts.vector}


def run(conn: Connection, action: str, revision: str = "head") -> dict[str, Any]:
    before = current_revision(conn)
    config = alembic_config(conn)
    if action == "upgrade":
        command.upgrade(config, revision)
    elif action == "downgrade":
        command.downgrade(config, revision)
    elif action != "current":
        raise ValueError("Unknown migration action.")
    conn.commit()
    return {
        "action": action,
        "before": before,
        "after": current_revision(conn),
        "head": head_revision(),
    }
