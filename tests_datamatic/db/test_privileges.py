"""The run's migrated database: what the runtime role may read and every change it is denied.
Also the migration role's limits and the extension's owner and version."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.datamatic.db import BOOTSTRAP_ROLE, DATABASE, MIGRATOR_ROLE, RUNTIME_ROLE, SCHEMA_REVISION
from tests_datamatic.db.conftest import engine

INSUFFICIENT_PRIVILEGE = "42501"

RUNTIME_DENIED = {
    "create table in datamatic": "CREATE TABLE datamatic.dm_probe (id int)",
    "create table in public": "CREATE TABLE public.dm_probe (id int)",
    "create schema": "CREATE SCHEMA dm_probe",
    "create temporary table": "CREATE TEMP TABLE dm_probe (id int)",
    "create function": "CREATE FUNCTION public.dm_probe() RETURNS int LANGUAGE sql AS 'SELECT 1'",
    "drop table": "DROP TABLE datamatic.alembic_version",
    "alter table": "ALTER TABLE datamatic.alembic_version ADD COLUMN dm_probe int",
    "insert": "INSERT INTO datamatic.alembic_version VALUES ('dm_probe')",
    "update": "UPDATE datamatic.alembic_version SET version_num = 'dm_probe'",
    "delete": "DELETE FROM datamatic.alembic_version",
    "truncate": "TRUNCATE datamatic.alembic_version",
    "comment on schema": "COMMENT ON SCHEMA datamatic IS 'dm_probe'",
    "create role": "CREATE ROLE dm_probe",
    "alter own role": "ALTER ROLE datamatic_runtime CREATEDB",
    "create extension": "CREATE EXTENSION pg_trgm",
    "drop extension": "DROP EXTENSION vector",
    "set role to migrator": "SET ROLE datamatic_migrator",
    "set role to bootstrap": "SET ROLE dm_bootstrap",
}
MIGRATOR_DENIED = {
    "create extension": "CREATE EXTENSION pg_trgm",
    "drop extension": "DROP EXTENSION vector",
    "create schema": "CREATE SCHEMA dm_probe",
    "create table in public": "CREATE TABLE public.dm_probe (id int)",
    "create role": "CREATE ROLE dm_probe",
    "set role to bootstrap": "SET ROLE dm_bootstrap",
}


def _denials(role: str, statements: dict[str, str]) -> dict[str, str | None]:
    """Run each statement in its own rolled-back transaction; return its SQLSTATE."""
    found: dict[str, str | None] = {}
    eng = engine(role)
    try:
        for label, statement in statements.items():
            with eng.connect() as conn:
                try:
                    conn.exec_driver_sql(statement)
                    found[label] = None
                except DBAPIError as exc:
                    found[label] = getattr(exc.orig, "sqlstate", "unknown")
                finally:
                    conn.rollback()
    finally:
        eng.dispose()
    return found


def test_runtime_reads_the_revision_and_uses_the_vector_type() -> None:
    eng = engine(RUNTIME_ROLE)
    try:
        with eng.connect() as conn:
            revision = conn.execute(text("SELECT version_num FROM datamatic.alembic_version")).all()
            distance = conn.execute(text("SELECT '[1,0,0]'::vector <-> '[2,0,0]'::vector")).scalar()
            who = conn.execute(text("SELECT current_user, current_setting('search_path')")).one()
    finally:
        eng.dispose()
    assert [r[0] for r in revision] == [SCHEMA_REVISION]
    assert distance == 1.0
    assert who[0] == RUNTIME_ROLE and who[1].replace(" ", "") == "datamatic,public"
    print(
        "EVIDENCE "
        + json.dumps({"runtime_reads": {"revision": SCHEMA_REVISION, "vector_distance": distance}})
    )


def test_runtime_is_denied_every_schema_and_role_change() -> None:
    found = _denials(RUNTIME_ROLE, RUNTIME_DENIED)
    print("EVIDENCE " + json.dumps({"runtime_denied_sqlstate": found}, sort_keys=True))
    assert found == dict.fromkeys(RUNTIME_DENIED, INSUFFICIENT_PRIVILEGE)


def test_migrator_cannot_touch_extensions_roles_or_other_schemas() -> None:
    found = _denials(MIGRATOR_ROLE, MIGRATOR_DENIED)
    print("EVIDENCE " + json.dumps({"migrator_denied_sqlstate": found}, sort_keys=True))
    assert found == dict.fromkeys(MIGRATOR_DENIED, INSUFFICIENT_PRIVILEGE)


def test_role_attributes_memberships_ownership_and_extension() -> None:
    eng = engine(BOOTSTRAP_ROLE)
    try:
        with eng.connect() as conn:
            roles = {
                r.rolname: {
                    k: getattr(r, k)
                    for k in (
                        "rolsuper",
                        "rolcreaterole",
                        "rolcreatedb",
                        "rolreplication",
                        "rolbypassrls",
                        "rolinherit",
                        "rolcanlogin",
                    )
                }
                for r in conn.execute(
                    text("SELECT * FROM pg_catalog.pg_roles WHERE rolname IN (:m, :r)"),
                    {"m": MIGRATOR_ROLE, "r": RUNTIME_ROLE},
                ).all()
            }
            memberships = conn.execute(
                text(
                    "SELECT count(*) FROM pg_catalog.pg_auth_members a"
                    " JOIN pg_catalog.pg_roles r ON r.oid = a.member"
                    " WHERE r.rolname IN (:m, :r)"
                ),
                {"m": MIGRATOR_ROLE, "r": RUNTIME_ROLE},
            ).scalar_one()
            runtime_owns = conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM pg_catalog.pg_class WHERE relowner = r.oid)"
                    " + (SELECT count(*) FROM pg_catalog.pg_namespace WHERE nspowner = r.oid)"
                    " + (SELECT count(*) FROM pg_catalog.pg_proc WHERE proowner = r.oid)"
                    " + (SELECT count(*) FROM pg_catalog.pg_type WHERE typowner = r.oid)"
                    " + (SELECT count(*) FROM pg_catalog.pg_database WHERE datdba = r.oid)"
                    " FROM pg_catalog.pg_roles r WHERE r.rolname = :r"
                ),
                {"r": RUNTIME_ROLE},
            ).scalar_one()
            privileges = (
                conn.execute(
                    text(
                        "SELECT has_database_privilege(:r, :db, 'CONNECT') AS connect,"
                        " has_database_privilege(:r, :db, 'CREATE') AS db_create,"
                        " has_database_privilege(:r, :db, 'TEMP') AS db_temp,"
                        " has_schema_privilege(:r, 'datamatic', 'USAGE') AS schema_usage,"
                        " has_schema_privilege(:r, 'datamatic', 'CREATE') AS schema_create,"
                        " has_schema_privilege(:r, 'public', 'CREATE') AS public_create,"
                        " has_database_privilege(:m, :db, 'CREATE') AS migrator_db_create,"
                        " has_schema_privilege(:m, 'public', 'CREATE') AS migrator_public_create,"
                        " (SELECT pg_get_userbyid(datdba) FROM pg_catalog.pg_database"
                        "  WHERE datname = :db) AS database_owner,"
                        " (SELECT pg_get_userbyid(nspowner) FROM pg_catalog.pg_namespace"
                        "  WHERE nspname = 'datamatic') AS schema_owner,"
                        " (SELECT pg_get_userbyid(relowner) FROM pg_catalog.pg_class"
                        "  WHERE oid = 'datamatic.alembic_version'::regclass) AS version_table_owner,"
                        " (SELECT coalesce(array_to_string(datacl, ','), '') FROM pg_catalog.pg_database"
                        "  WHERE datname = :db) AS database_acl"
                    ),
                    {"r": RUNTIME_ROLE, "m": MIGRATOR_ROLE, "db": DATABASE},
                )
                .one()
                ._asdict()
            )
            extension = conn.execute(
                text(
                    "SELECT e.extversion, pg_get_userbyid(e.extowner) AS owner, n.nspname"
                    " FROM pg_catalog.pg_extension e"
                    " JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace"
                    " WHERE e.extname = 'vector'"
                )
            ).one()
            server = conn.execute(text("SHOW server_version")).scalar_one()
    finally:
        eng.dispose()

    for role, attributes in roles.items():
        assert attributes == {
            "rolsuper": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": False,
            "rolbypassrls": False,
            "rolinherit": False,
            "rolcanlogin": True,
        }, role
    assert set(roles) == {MIGRATOR_ROLE, RUNTIME_ROLE}
    assert memberships == 0
    assert runtime_owns == 0
    acl = privileges.pop("database_acl")
    assert not any(item.startswith("=") for item in acl.split(",") if item), "PUBLIC has access"
    assert privileges == {
        "connect": True,
        "db_create": False,
        "db_temp": False,
        "schema_usage": True,
        "schema_create": False,
        "public_create": False,
        "migrator_db_create": False,
        "migrator_public_create": False,
        "database_owner": BOOTSTRAP_ROLE,
        "schema_owner": MIGRATOR_ROLE,
        "version_table_owner": MIGRATOR_ROLE,
    }
    assert extension.owner == BOOTSTRAP_ROLE and extension.nspname == "public"
    assert server.startswith("18.")
    print(
        "EVIDENCE "
        + json.dumps(
            {
                "server_version": server,
                "vector": {
                    "version": extension.extversion,
                    "owner": extension.owner,
                    "schema": extension.nspname,
                },
                "role_attributes": roles,
                "role_memberships": memberships,
                "runtime_owned_objects": runtime_owns,
                "privileges": privileges,
                "database_acl_has_public": False,
            },
            sort_keys=True,
        )
    )


@pytest.mark.parametrize("role", [MIGRATOR_ROLE, RUNTIME_ROLE])
def test_application_roles_cannot_open_the_maintenance_database(role: str) -> None:
    eng = engine(role, "postgres")
    try:
        with pytest.raises(DBAPIError) as caught, eng.connect():
            pass
    finally:
        eng.dispose()
    # Refused at connection time (libpq reports no SQLSTATE there): CONNECT was revoked.
    message = str(caught.value.orig)
    assert 'permission denied for database "postgres"' in message
    assert "CONNECT privilege" in message
