"""Bootstrap a local Datamatic cluster: roles, database, extension, privileges.

Runs as the cluster superuser (``dm_bootstrap``), explicitly, never from the API.
It first verifies the target: PostgreSQL 18, superuser session, ``vector``
available, and, if the database already exists, that it carries this target's
marker. A database without the marker is refused, so bootstrap cannot adopt a
database it did not create.

Ownership after bootstrap:

* ``vector`` extension and the ``datamatic`` database: ``dm_bootstrap``.
* ``datamatic`` schema: ``datamatic_migrator`` (migrations create objects there).
* ``datamatic_runtime``: CONNECT, USAGE on the schemas and SELECT on the
  migrator's tables through default privileges. No CREATE or TEMP anywhere,
  no ownership, no role attributes.
* ``datamatic_workflow`` (DM-05A): CONNECT and USAGE on the ``datamatic`` schema, and no
  default privilege on anything. It exists in every cluster, because migration 0007 grants it
  functions, but can log in only when this step is given a password for it.

Passwords are sent as SCRAM-SHA-256 verifiers computed here, so the server
never receives (or could log) a clear-text password.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Connection, text

from app.datamatic.db import (
    BOOTSTRAP_ROLE,
    MIGRATOR_ROLE,
    RUNTIME_ROLE,
    SCHEMA,
    WORKFLOW_ROLE,
)

TARGET_PREFIX = "datamatic-target:"
#: The only attributes the two application roles may have.
APP_ROLE_ATTRIBUTES = (
    "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"
)


class TargetError(RuntimeError):
    """The target is not the one this run may change. Nothing was changed."""


def scram_verifier(password: str, *, iterations: int = 4096, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = base64.b64encode
    return (
        f"SCRAM-SHA-256${iterations}:{b64(salt).decode()}"
        f"${b64(stored_key).decode()}:{b64(server_key).decode()}"
    )


def target_marker(target_id: str) -> str:
    if not target_id or not all(c.isalnum() or c in "-_" for c in target_id):
        raise TargetError("The target ID must be letters, digits, '-' or '_'.")
    return f"{TARGET_PREFIX}{target_id}"


def database_marker(conn: Connection, database: str) -> str | None:
    row = conn.execute(
        text(
            "SELECT shobj_description(oid, 'pg_database') FROM pg_catalog.pg_database"
            " WHERE datname = :name"
        ),
        {"name": database},
    ).first()
    return None if row is None else (row[0] or "")


def verify_cluster(conn: Connection) -> dict[str, Any]:
    """Facts about the cluster the session is connected to. Raises if unusable."""
    facts = conn.execute(
        text(
            "SELECT current_setting('server_version_num')::int AS version_num,"
            " (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) AS su,"
            " (SELECT default_version FROM pg_catalog.pg_available_extensions"
            "  WHERE name = 'vector') AS vector_available"
        )
    ).one()
    if not 180000 <= facts.version_num < 190000:
        raise TargetError("The target is not PostgreSQL 18.")
    if not facts.su:
        raise TargetError("Bootstrap must run as the cluster's bootstrap superuser.")
    if facts.vector_available is None:
        raise TargetError("The vector extension is not available on the target.")
    return {
        "server_version_num": facts.version_num,
        "vector_available": facts.vector_available,
    }


def _ensure_role(conn: Connection, role: str, verifier: str) -> None:
    exists = conn.execute(
        text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r"), {"r": role}
    ).first()
    verb = "ALTER" if exists else "CREATE"
    # Identifiers are module constants; the verifier is a literal the server never logs as a
    # password (it is already hashed). exec_driver_sql: no SQLAlchemy parameter parsing.
    literal = "'" + verifier.replace("'", "''") + "'"
    conn.exec_driver_sql(f"{verb} ROLE {role} {APP_ROLE_ATTRIBUTES} PASSWORD {literal}")


def _ensure_workflow_role(conn: Connection, password: str | None) -> bool:
    """Without a password: create it unable to log in, or leave an existing one as it is."""
    if password:
        _ensure_role(conn, WORKFLOW_ROLE, scram_verifier(password))
        return True
    row = conn.execute(
        text("SELECT rolcanlogin FROM pg_catalog.pg_roles WHERE rolname = :r"),
        {"r": WORKFLOW_ROLE},
    ).first()
    if row is None:
        conn.exec_driver_sql(f"CREATE ROLE {WORKFLOW_ROLE} NO{APP_ROLE_ATTRIBUTES}")
        return False
    return bool(row[0])


def bootstrap_cluster(
    maintenance: Connection, *, database: str, target_id: str, passwords: Mapping[str, str]
) -> dict[str, Any]:
    """Cluster-level part, on the maintenance database. Autocommit connection required."""
    facts = verify_cluster(maintenance)
    marker = target_marker(target_id)
    existing = database_marker(maintenance, database)
    if existing is not None and existing != marker:
        raise TargetError("The database exists but does not carry this target's marker.")
    for role in (MIGRATOR_ROLE, RUNTIME_ROLE):
        _ensure_role(maintenance, role, scram_verifier(passwords[role]))
    workflow_login = _ensure_workflow_role(maintenance, passwords.get(WORKFLOW_ROLE))
    created = existing is None
    if created:
        maintenance.exec_driver_sql(
            f'CREATE DATABASE "{database}" OWNER {BOOTSTRAP_ROLE} TEMPLATE template0'
            " ENCODING 'UTF8'"
        )
        maintenance.exec_driver_sql(f"COMMENT ON DATABASE \"{database}\" IS '{marker}'")
    # The run's cluster serves Datamatic only: application roles never open the maintenance
    # databases (PostgreSQL grants CONNECT on them to PUBLIC by default).
    for maintenance_db in ("postgres", "template1"):
        maintenance.exec_driver_sql(f"REVOKE CONNECT ON DATABASE {maintenance_db} FROM PUBLIC")
    maintenance.exec_driver_sql(f'REVOKE ALL ON DATABASE "{database}" FROM PUBLIC')
    maintenance.exec_driver_sql(
        f'GRANT CONNECT ON DATABASE "{database}"'
        f" TO {MIGRATOR_ROLE}, {RUNTIME_ROLE}, {WORKFLOW_ROLE}"
    )
    return {
        **facts,
        "database_created": created,
        "target": marker,
        "workflow_login": workflow_login,
    }


def bootstrap_database(conn: Connection) -> dict[str, Any]:
    """Database-level part, connected to the target database as the bootstrap superuser."""
    statements = [
        # Nobody but the owner creates in public; both roles may use the vector type there.
        "REVOKE ALL ON SCHEMA public FROM PUBLIC",
        f"GRANT USAGE ON SCHEMA public TO {MIGRATOR_ROLE}, {RUNTIME_ROLE}",
        "CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public",
        f"CREATE SCHEMA IF NOT EXISTS {SCHEMA} AUTHORIZATION {MIGRATOR_ROLE}",
        f"ALTER SCHEMA {SCHEMA} OWNER TO {MIGRATOR_ROLE}",
        f"REVOKE ALL ON SCHEMA {SCHEMA} FROM PUBLIC",
        f"GRANT USAGE ON SCHEMA {SCHEMA} TO {RUNTIME_ROLE}, {WORKFLOW_ROLE}",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {MIGRATOR_ROLE} IN SCHEMA {SCHEMA}"
        f" GRANT SELECT ON TABLES TO {RUNTIME_ROLE}",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {MIGRATOR_ROLE} IN SCHEMA {SCHEMA}"
        f" REVOKE ALL ON FUNCTIONS FROM PUBLIC",
    ]
    for statement in statements:
        conn.exec_driver_sql(statement)
    database: str = conn.execute(text("SELECT current_database()")).scalar_one()
    for role in (MIGRATOR_ROLE, RUNTIME_ROLE):
        conn.exec_driver_sql(
            f'ALTER ROLE {role} IN DATABASE "{database}" SET search_path = {SCHEMA}, public'
        )
    extension = conn.execute(
        text(
            "SELECT e.extversion, r.rolname FROM pg_catalog.pg_extension e"
            " JOIN pg_catalog.pg_roles r ON r.oid = e.extowner WHERE e.extname = 'vector'"
        )
    ).one()
    return {"vector_version": extension[0], "vector_owner": extension[1], "schema": SCHEMA}
