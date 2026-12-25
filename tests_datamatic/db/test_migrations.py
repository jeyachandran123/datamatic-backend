"""Migrations on a disposable database: fresh upgrade, idempotent re-upgrade, detection of a
missing or outdated schema, downgrade that keeps the extension, re-upgrade, and refusal of a
target that is not this run's."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import Connection, text

from app.datamatic.db import BOOTSTRAP_ROLE, MIGRATOR_ROLE, RUNTIME_ROLE, SCHEMA_REVISION
from app.datamatic.db.bootstrap import TargetError, bootstrap_cluster
from app.datamatic.db.engine import read_secret
from app.datamatic.db.migrate import current_revision, head_revision, run, verify_target
from app.datamatic.db.readiness import DatabaseReadiness
from tests_datamatic.db.conftest import PASSWORD_FILES, engine, runtime_async_engine

CATALOGUE = text(
    "SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner)"
    " FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
    " WHERE n.nspname IN ('datamatic', 'public') ORDER BY 1, 2"
)


def _snapshot(conn: Connection) -> list[tuple[object, ...]]:
    rows = [tuple(r) for r in conn.execute(CATALOGUE).all()]
    comment = conn.execute(
        text("SELECT obj_description('datamatic'::regnamespace, 'pg_namespace')")
    ).scalar()
    return [*rows, ("comment", comment)]


def _extension(conn: Connection) -> tuple[str, str] | None:
    row = conn.execute(
        text(
            "SELECT e.extversion, pg_get_userbyid(e.extowner) FROM pg_catalog.pg_extension e"
            " WHERE e.extname = 'vector'"
        )
    ).first()
    return (row[0], row[1]) if row else None


async def _readiness(database: str, expected: str = SCHEMA_REVISION) -> str:
    readiness = DatabaseReadiness(runtime_async_engine(database), expected_revision=expected)
    try:
        return (await readiness.check()).outcome
    finally:
        await readiness.close()


async def test_fresh_upgrade_then_second_upgrade_changes_nothing(
    disposable_database: tuple[str, str],
) -> None:
    name, target = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    try:
        with migrator.connect() as conn:
            verify_target(conn, target, name)
            assert await _readiness(name) == "schema_missing"
            first = run(conn, "upgrade")
            after_first = _snapshot(conn)
            second = run(conn, "upgrade")
            after_second = _snapshot(conn)
    finally:
        migrator.dispose()
    assert first == {
        "action": "upgrade",
        "before": None,
        "after": SCHEMA_REVISION,
        "head": SCHEMA_REVISION,
    }
    assert second["before"] == second["after"] == SCHEMA_REVISION
    assert after_first == after_second, "a second upgrade must change nothing"
    assert head_revision() == SCHEMA_REVISION
    print(
        "EVIDENCE "
        + json.dumps(
            {
                "fresh_upgrade": first,
                "second_upgrade": second,
                "catalogue_unchanged": after_first == after_second,
            }
        )
    )


async def test_readiness_tells_missing_outdated_and_current_schema_apart(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    outcomes = {"before_migration": await _readiness(name)}
    migrator = engine(MIGRATOR_ROLE, name)
    try:
        with migrator.connect() as conn:
            run(conn, "upgrade")
    finally:
        migrator.dispose()
    outcomes["migrated"] = await _readiness(name)
    outcomes["api_expects_newer"] = await _readiness(name, expected="0005_future")
    assert outcomes == {
        "before_migration": "schema_missing",
        "migrated": "ready",
        "api_expects_newer": "schema_outdated",
    }
    print("EVIDENCE " + json.dumps({"readiness_by_schema_state": outcomes}))


async def test_downgrade_keeps_the_extension_and_re_upgrade_restores_readiness(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    try:
        with migrator.connect() as conn:
            run(conn, "upgrade")
            extension_before = _extension(conn)
            down = run(conn, "downgrade", "base")
            extension_after_down = _extension(conn)
            assert current_revision(conn) is None
        downgraded = await _readiness(name)
        with migrator.connect() as conn:
            up = run(conn, "upgrade")
    finally:
        migrator.dispose()
    re_upgraded = await _readiness(name)
    assert down["before"] == SCHEMA_REVISION and down["after"] is None
    assert extension_before is not None and extension_after_down == extension_before
    assert extension_after_down[1] == BOOTSTRAP_ROLE
    assert downgraded == "schema_missing"
    assert up["after"] == SCHEMA_REVISION and re_upgraded == "ready"
    print(
        "EVIDENCE "
        + json.dumps(
            {
                "downgrade": down,
                "extension_kept": extension_after_down,
                "readiness_after_downgrade": downgraded,
                "re_upgrade": up,
                "readiness_after_re_upgrade": re_upgraded,
            }
        )
    )


def test_migration_refuses_any_target_but_this_one(disposable_database: tuple[str, str]) -> None:
    name, target = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    runtime = engine(RUNTIME_ROLE, name)
    try:
        with migrator.connect() as conn:
            with pytest.raises(TargetError):
                verify_target(conn, "another-target", name)
            with pytest.raises(TargetError):
                verify_target(conn, target, "datamatic")  # connected elsewhere
        with runtime.connect() as conn, pytest.raises(TargetError):
            verify_target(conn, target, name)  # right target, wrong role
    finally:
        migrator.dispose()
        runtime.dispose()


def test_bootstrap_refuses_an_existing_database_with_another_marker(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    passwords = {
        role: read_secret(PASSWORD_FILES[role], "password")
        for role in (MIGRATOR_ROLE, RUNTIME_ROLE)
    }
    admin = engine(BOOTSTRAP_ROLE, "postgres")
    try:
        with admin.connect() as conn:
            auto = conn.execution_options(isolation_level="AUTOCOMMIT")
            with pytest.raises(TargetError):
                bootstrap_cluster(
                    auto, database=name, target_id="someone-else", passwords=passwords
                )
    finally:
        admin.dispose()
