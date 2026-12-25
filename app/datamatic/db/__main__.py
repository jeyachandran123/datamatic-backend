"""Explicit database steps. Never run by the API.

    python -m app.datamatic.db bootstrap            as dm_bootstrap (local clusters only)
    python -m app.datamatic.db migrate upgrade      as datamatic_migrator
    python -m app.datamatic.db migrate downgrade REV
    python -m app.datamatic.db migrate current
    python -m app.datamatic.db head                 the newest revision (offline)
    python -m app.datamatic.db designate-admin --issuer URL --subject ID --display-name NAME
                                     [--ttl-minutes 30]   DM-05, as datamatic_migrator
    python -m app.datamatic.db revoke-designation        DM-05, as datamatic_migrator

Connection settings come from DATAMATIC_DB_HOST, DATAMATIC_DB_PORT and
DATAMATIC_DB_NAME. Credentials come only from files:
DATAMATIC_BOOTSTRAP_PASSWORD_FILE, DATAMATIC_MIGRATOR_PASSWORD_FILE and
DATAMATIC_RUNTIME_PASSWORD_FILE, and (only for a run with the workflow profile)
DATAMATIC_WORKFLOW_PASSWORD_FILE. DATAMATIC_TARGET_ID names the run's target;
both steps refuse a database that does not carry it. Output is JSON without
any credential, address or SQL.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from app.datamatic.db import (
    BOOTSTRAP_ROLE,
    DATABASE,
    MIGRATOR_ROLE,
    RUNTIME_ROLE,
    WORKFLOW_ROLE,
)
from app.datamatic.db.bootstrap import TargetError, bootstrap_cluster, bootstrap_database
from app.datamatic.db.engine import CONNECT_TIMEOUT_SECONDS, database_url, read_secret
from app.datamatic.db.operator import OperatorRefusal
from app.datamatic.settings import SettingsError


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or not value.strip():
        raise SettingsError(f"{name} is required.")
    return value.strip()


def engine_for(role: str, password_variable: str, database: str) -> Engine:
    url = database_url(
        host=_env("DATAMATIC_DB_HOST"),
        port=int(_env("DATAMATIC_DB_PORT", "5432")),
        database=database,
        user=role,
        password=read_secret(_env(password_variable), f"{role} password"),
        driver="psycopg",
    )
    return create_engine(
        url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": "datamatic-db",
        },
    )


def do_bootstrap(database: str) -> dict[str, Any]:
    target_id = _env("DATAMATIC_TARGET_ID")
    passwords = {
        MIGRATOR_ROLE: read_secret(_env("DATAMATIC_MIGRATOR_PASSWORD_FILE"), "migrator password"),
        RUNTIME_ROLE: read_secret(_env("DATAMATIC_RUNTIME_PASSWORD_FILE"), "runtime password"),
    }
    if os.environ.get("DATAMATIC_WORKFLOW_PASSWORD_FILE", "").strip():
        passwords[WORKFLOW_ROLE] = read_secret(
            _env("DATAMATIC_WORKFLOW_PASSWORD_FILE"), "workflow password"
        )
    maintenance = engine_for(BOOTSTRAP_ROLE, "DATAMATIC_BOOTSTRAP_PASSWORD_FILE", "postgres")
    try:
        with maintenance.connect() as conn:
            conn = conn.execution_options(isolation_level="AUTOCOMMIT")
            cluster = bootstrap_cluster(
                conn, database=database, target_id=target_id, passwords=passwords
            )
    finally:
        maintenance.dispose()
    target = engine_for(BOOTSTRAP_ROLE, "DATAMATIC_BOOTSTRAP_PASSWORD_FILE", database)
    try:
        with target.begin() as conn:
            schema = bootstrap_database(conn)
    finally:
        target.dispose()
    return {"step": "bootstrap", **cluster, **schema}


def do_migrate(database: str, action: str, revision: str) -> dict[str, Any]:
    from app.datamatic.db.migrate import run, verify_target

    target_id = _env("DATAMATIC_TARGET_ID")
    engine = engine_for(MIGRATOR_ROLE, "DATAMATIC_MIGRATOR_PASSWORD_FILE", database)
    try:
        with engine.connect() as conn:
            verified = verify_target(conn, target_id, database)
            conn.commit()
            return {"step": "migrate", "verified": verified, **run(conn, action, revision)}
    finally:
        engine.dispose()


def do_operator(database: str, args: argparse.Namespace) -> dict[str, Any]:
    """DM-05 first-administrator designation. Outside the web runtime, as the migrator."""
    from app.datamatic.db import operator
    from app.datamatic.db.migrate import verify_target

    target_id = _env("DATAMATIC_TARGET_ID")
    engine = engine_for(MIGRATOR_ROLE, "DATAMATIC_MIGRATOR_PASSWORD_FILE", database)
    try:
        with engine.connect() as conn:
            verify_target(conn, target_id, database)
            conn.commit()
            with conn.begin():
                if args.command == "designate-admin":
                    result = operator.designate(
                        conn,
                        issuer=args.issuer,
                        subject=args.subject,
                        display_name=args.display_name,
                        minutes=args.ttl_minutes,
                    )
                else:
                    result = operator.revoke(conn)
            return {"step": args.command, **result}
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.datamatic.db")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("bootstrap")
    migrate = sub.add_parser("migrate")
    migrate.add_argument("action", choices=["upgrade", "downgrade", "current"])
    migrate.add_argument("revision", nargs="?", default="head")
    sub.add_parser("head")
    designate = sub.add_parser("designate-admin")
    designate.add_argument("--issuer", required=True)
    designate.add_argument("--subject", required=True)
    designate.add_argument("--display-name", required=True)
    designate.add_argument("--ttl-minutes", type=int, default=30)
    sub.add_parser("revoke-designation")
    args = parser.parse_args(argv)
    database = os.environ.get("DATAMATIC_DB_NAME", DATABASE).strip() or DATABASE
    try:
        if args.command == "head":
            from app.datamatic.db.migrate import head_revision

            result: dict[str, Any] = {"head": head_revision()}
        elif args.command == "bootstrap":
            result = do_bootstrap(database)
        elif args.command in ("designate-admin", "revoke-designation"):
            result = do_operator(database, args)
        else:
            result = do_migrate(database, args.action, args.revision)
    except OperatorRefusal as exc:
        print(json.dumps({"ok": False, "refused": exc.code}))
        return 3
    except (SettingsError, TargetError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    except Exception as exc:  # noqa: BLE001 - only the type: the text may hold addresses
        print(json.dumps({"ok": False, "error": type(exc).__name__}))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
