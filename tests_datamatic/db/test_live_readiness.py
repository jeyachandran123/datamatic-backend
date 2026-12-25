"""Readiness against a real PostgreSQL 18 (a migrated disposable database, so the run's API is
never disturbed): ready, pool exhaustion, lock waits, the two-second budget, repeated failures
and recovery, cancellation, shutdown, and that values never reach errors or logs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.datamatic.db import BOOTSTRAP_ROLE, MIGRATOR_ROLE, RUNTIME_ROLE
from app.datamatic.db.engine import create_runtime_engine
from app.datamatic.db.migrate import run
from app.datamatic.db.readiness import DatabaseReadiness
from app.datamatic.settings import RuntimeSettings
from tests_datamatic.db.conftest import HOST, engine, runtime_async_engine

EVIDENCE: dict[str, object] = {}


@pytest.fixture
def migrated(disposable_database: tuple[str, str]) -> Iterator[str]:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    with migrator.connect() as conn:
        run(conn, "upgrade")
    migrator.dispose()
    yield name


@pytest.fixture
async def readiness(migrated: str) -> AsyncIterator[DatabaseReadiness]:
    checker = DatabaseReadiness(runtime_async_engine(migrated))
    yield checker
    await checker.close()


@contextlib.contextmanager
def version_table_locked(database: str) -> Iterator[None]:
    """The migration role (the table's owner) holds an exclusive lock until the block ends."""
    migrator = engine(MIGRATOR_ROLE, database)
    conn: Connection = migrator.connect()
    try:
        conn.exec_driver_sql("LOCK TABLE datamatic.alembic_version IN ACCESS EXCLUSIVE MODE")
        yield
    finally:
        conn.rollback()
        conn.close()
        migrator.dispose()


def sessions(database: str) -> list[str]:
    """States of the runtime role's sessions on ``database`` (seen by the superuser)."""
    admin = engine(BOOTSTRAP_ROLE, "postgres")
    try:
        with admin.connect() as conn:
            return [
                r[0]
                for r in conn.execute(
                    text(
                        "SELECT coalesce(state, '') FROM pg_catalog.pg_stat_activity"
                        " WHERE datname = :db AND usename = :role"
                    ),
                    {"db": database, "role": RUNTIME_ROLE},
                ).all()
            ]
    finally:
        admin.dispose()


async def settle(database: str, predicate: object, seconds: float = 3.0) -> list[str]:
    deadline = time.monotonic() + seconds
    found = sessions(database)
    while not predicate(found) and time.monotonic() < deadline:  # type: ignore[operator]
        await asyncio.sleep(0.1)
        found = sessions(database)
    return found


def record(name: str, value: object) -> None:
    EVIDENCE[name] = value
    print("EVIDENCE " + json.dumps({name: value}, sort_keys=True))


async def test_ready_against_the_real_database(readiness: DatabaseReadiness) -> None:
    result = await readiness.check()
    assert result.outcome == "ready" and result.duration_seconds < 2.0
    record("ready", {"outcome": result.outcome, "seconds": round(result.duration_seconds, 3)})


async def test_pool_exhaustion_is_reported_within_budget_and_recovers(
    readiness: DatabaseReadiness,
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        held: list[AsyncConnection] = []
        for _ in range(2):  # the whole pool (pool_size 2, no overflow)
            held.append(await stack.enter_async_context(readiness.engine.connect()))
        assert readiness.engine.pool.checkedout() == 2  # type: ignore[attr-defined]
        exhausted = await readiness.check()
    recovered = await readiness.check()
    assert exhausted.outcome == "pool_exhausted"
    assert 0.9 <= exhausted.duration_seconds < 2.0
    assert recovered.outcome == "ready"
    record(
        "pool_exhaustion",
        {
            "outcome": exhausted.outcome,
            "seconds": round(exhausted.duration_seconds, 3),
            "after_release": recovered.outcome,
        },
    )


async def test_a_lock_wait_is_bounded_and_repeated_failures_hold_nothing(
    readiness: DatabaseReadiness, migrated: str
) -> None:
    results = []
    with version_table_locked(migrated):
        for _ in range(5):
            results.append(await readiness.check())
        checked_out = readiness.engine.pool.checkedout()  # type: ignore[attr-defined]
        open_sessions = sessions(migrated)
    recovered = await readiness.check()
    outcomes = [r.outcome for r in results]
    durations = [round(r.duration_seconds, 3) for r in results]
    assert set(outcomes) == {"unavailable"}  # lock_timeout (1 s) ends each wait
    assert all(0.9 <= d < 2.0 for d in durations)
    assert checked_out == 0
    assert len(open_sessions) <= 2  # never more than the pool
    assert recovered.outcome == "ready"
    record(
        "lock_wait_repeated",
        {
            "outcomes": outcomes,
            "seconds": durations,
            "checked_out_after": checked_out,
            "runtime_sessions_during": len(open_sessions),
            "after_release": recovered.outcome,
        },
    )


async def test_a_slow_query_is_cut_off_at_the_two_second_budget(migrated: str) -> None:
    async def slow(conn: AsyncConnection) -> str:
        # Each sleep is under the 1.5 s statement timeout; together they exceed the budget.
        await conn.execute(text("SELECT pg_sleep(1.2)"))
        await conn.execute(text("SELECT pg_sleep(1.2)"))
        return "ready"

    checker = DatabaseReadiness(runtime_async_engine(migrated), probe=slow)  # type: ignore[arg-type]
    plain = DatabaseReadiness(checker.engine)
    try:
        result = await checker.check()
        checked_out = checker.engine.pool.checkedout()  # type: ignore[attr-defined]
        still_running = await settle(migrated, lambda s: "active" not in s)
        after = await plain.check()
    finally:
        await checker.close()
    assert result.outcome == "timeout"
    assert 1.9 <= result.duration_seconds < 2.6
    assert checked_out == 0
    assert "active" not in still_running, "the abandoned query must not keep running"
    assert after.outcome == "ready"
    record(
        "budget_timeout",
        {
            "outcome": result.outcome,
            "seconds": round(result.duration_seconds, 3),
            "checked_out_after": checked_out,
            "next_check": after.outcome,
        },
    )


async def test_cancelling_a_check_releases_its_connection(
    readiness: DatabaseReadiness, migrated: str
) -> None:
    with version_table_locked(migrated):
        task = asyncio.create_task(readiness.check())
        await asyncio.sleep(0.3)
        assert readiness.engine.pool.checkedout() == 1  # type: ignore[attr-defined]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        checked_out = readiness.engine.pool.checkedout()  # type: ignore[attr-defined]
    after = await readiness.check()
    assert checked_out == 0 and after.outcome == "ready"
    record("cancellation", {"checked_out_after_cancel": checked_out, "next_check": after.outcome})


async def test_close_stops_the_monitor_and_leaves_no_session(migrated: str) -> None:
    checker = DatabaseReadiness(runtime_async_engine(migrated))
    checker.start_monitor(1.0)
    await asyncio.sleep(0.5)
    during = sessions(migrated)
    await checker.close()
    after = await settle(migrated, lambda s: not s)
    assert checker._monitor is None
    assert len(during) >= 1 and after == []
    record("shutdown", {"sessions_during": len(during), "sessions_after_close": len(after)})


async def test_parameters_credentials_and_addresses_never_reach_errors_or_logs(
    migrated: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    marker = f"dm02-marker-{secrets.token_hex(6)}"
    # Every logger at DEBUG, so even SQLAlchemy's statement log is on: parameters stay hidden.
    caplog.set_level(logging.DEBUG)
    runtime = runtime_async_engine(migrated)
    try:
        async with runtime.connect() as conn:
            with pytest.raises(DBAPIError) as caught:
                await conn.execute(text("SELECT CAST(:value AS integer)"), {"value": marker})
    finally:
        await runtime.dispose()
    error_text = f"{caught.value}\n{caught.value!r}"
    # SQLAlchemy never lists the bound parameters ...
    assert "[SQL parameters hidden due to hide_parameters=True]" in error_text
    assert "[parameters:" not in error_text and f"'value': '{marker}'" not in error_text
    # ... but PostgreSQL's own message may quote a rejected input value. That is why
    # Datamatic never logs, returns or traces exception text: only fixed outcome names.
    server_quotes_value = marker in str(caught.value.orig)
    assert marker not in caplog.text, "a parameter value reached a log"

    secret_file = tmp_path / "wrong-password"
    secret_file.write_text(marker, encoding="utf-8")
    wrong = RuntimeSettings(  # type: ignore[call-arg]
        _env_file=None,
        mode="data",
        db_host=HOST,
        db_name=migrated,
        db_user=RUNTIME_ROLE,
        db_password_file=str(secret_file),
    )
    checker = DatabaseReadiness(create_runtime_engine(wrong))
    caplog.clear()
    try:
        result = await checker.check(request_id="dm02-request-marker")
    finally:
        await checker.close()
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("datamatic"))
    assert result.outcome == "unavailable"
    assert '"outcome": "unavailable"' in ours
    assert marker not in caplog.text and str(secret_file) not in caplog.text
    for forbidden in (RUNTIME_ROLE, HOST, migrated, "SELECT", "password"):
        assert forbidden not in ours, "a value reached Datamatic's log"
    record(
        "sanitised",
        {
            "sqlalchemy_parameter_list_hidden": True,
            "postgres_error_text_quotes_rejected_value": server_quotes_value,
            "parameter_marker_in_any_log": False,
            "password_marker_in_log": False,
            "wrong_password_outcome": result.outcome,
        },
    )
