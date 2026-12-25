"""Prepare n8n's own PostgreSQL server: ``python -m app.datamatic.workflow.engine_db``.

One step, before n8n first starts. It creates the restricted login ``n8n_app`` and the
database and schema that login owns, and shuts everyone else out. It is a different server
from Datamatic's, on a network Datamatic's own processes are not on; if it finds a Datamatic
schema or role there, it stops.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.datamatic.db.bootstrap import APP_ROLE_ATTRIBUTES, scram_verifier
from app.datamatic.db.engine import database_url, read_secret
from app.datamatic.settings import SettingsError

ADMIN = "n8n_bootstrap"
ROLE = "n8n_app"
DATABASE = "n8n"
SCHEMA = "n8n"


class WrongServer(RuntimeError):
    """This server is not the workflow engine's own. Nothing was changed."""


def _connect(database: str) -> Any:
    host = os.environ.get("DATAMATIC_ENGINE_DB_HOST", "")
    if host != "n8n-db":
        raise WrongServer("The engine database is always the run's own n8n-db service.")
    url = database_url(
        host=host,
        port=5432,
        database=database,
        user=ADMIN,
        password=read_secret(
            os.environ.get("DATAMATIC_ENGINE_DB_ADMIN_PASSWORD_FILE", ""), "engine admin password"
        ),
        driver="psycopg",
    )
    return create_engine(
        url, poolclass=NullPool, hide_parameters=True, isolation_level="AUTOCOMMIT"
    )


def prepare_server(conn: Connection, password: str) -> bool:
    if conn.execute(
        text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname LIKE 'datamatic%'")
    ).first():
        raise WrongServer("This server holds Datamatic roles: refused.")
    role = conn.execute(
        text("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = :r"), {"r": ROLE}
    ).first()
    verb = "ALTER" if role else "CREATE"
    verifier = scram_verifier(password).replace("'", "''")
    conn.exec_driver_sql(f"{verb} ROLE {ROLE} {APP_ROLE_ATTRIBUTES} PASSWORD '{verifier}'")
    created = not conn.execute(
        text("SELECT 1 FROM pg_catalog.pg_database WHERE datname = :d"), {"d": DATABASE}
    ).first()
    if created:
        conn.exec_driver_sql(f"CREATE DATABASE {DATABASE} TEMPLATE template0 ENCODING 'UTF8'")
    for name in ("postgres", "template1", DATABASE):
        conn.exec_driver_sql(f"REVOKE ALL ON DATABASE {name} FROM PUBLIC")
    # CREATE, in this one database only: n8n starts with CREATE SCHEMA IF NOT EXISTS, which
    # PostgreSQL refuses without it even for a schema that exists, and n8n then hangs silently.
    conn.exec_driver_sql(f"GRANT CONNECT, CREATE ON DATABASE {DATABASE} TO {ROLE}")
    return created


def prepare_database(conn: Connection) -> None:
    conn.exec_driver_sql("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    conn.exec_driver_sql(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA} AUTHORIZATION {ROLE}")
    conn.exec_driver_sql(f"ALTER ROLE {ROLE} IN DATABASE {DATABASE} SET search_path = {SCHEMA}")


def main() -> int:
    try:
        password = read_secret(
            os.environ.get("DATAMATIC_ENGINE_DB_PASSWORD_FILE", ""), "engine password"
        )
        server = _connect("postgres")
        with server.connect() as conn:
            created = prepare_server(conn, password)
        server.dispose()
        own = _connect(DATABASE)
        with own.connect() as conn:
            prepare_database(conn)
        own.dispose()
    except (SettingsError, WrongServer) as exc:
        print(json.dumps({"step": "engine_db", "error": str(exc)}))
        return 2
    except SQLAlchemyError as exc:
        print(json.dumps({"step": "engine_db", "error": type(exc).__name__}))
        return 1
    print(json.dumps({"step": "engine_db", "database_created": created, "role": ROLE}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
