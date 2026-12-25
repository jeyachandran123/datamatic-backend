"""Connections and disposable databases for the DM-02 PostgreSQL tests.

Credentials come only from the run's secret files; the database is the run's own,
reachable only on its internal network. Disposable databases are created by the
bootstrap role for one test and dropped afterwards.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from app.datamatic.db import BOOTSTRAP_ROLE, DATABASE, MIGRATOR_ROLE, RUNTIME_ROLE
from app.datamatic.db.bootstrap import bootstrap_cluster, bootstrap_database
from app.datamatic.db.engine import database_url, read_secret
from app.datamatic.settings import RuntimeSettings
from tests_datamatic.conftest import DATABASE_ENV, DATABASE_TESTS

HERE = Path(__file__).resolve().parent


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if DATABASE_TESTS:
        return
    skip = pytest.mark.skip(
        reason="PostgreSQL tests run only inside a DM-02 run's test container (stack db-tests)."
    )
    for item in items:
        if HERE in Path(item.path).resolve().parents:
            item.add_marker(skip)


HOST = DATABASE_ENV.get("DATAMATIC_DB_HOST", "postgres")
TARGET_ID = DATABASE_ENV.get("DATAMATIC_TARGET_ID", "")
PASSWORD_FILES = {
    BOOTSTRAP_ROLE: DATABASE_ENV.get("DATAMATIC_BOOTSTRAP_PASSWORD_FILE", ""),
    MIGRATOR_ROLE: DATABASE_ENV.get("DATAMATIC_MIGRATOR_PASSWORD_FILE", ""),
    RUNTIME_ROLE: DATABASE_ENV.get("DATAMATIC_RUNTIME_PASSWORD_FILE", ""),
}
FIXTURES = HERE / "fixtures"


def engine(role: str, database: str = DATABASE) -> Engine:
    url = database_url(
        host=HOST,
        port=5432,
        database=database,
        user=role,
        password=read_secret(PASSWORD_FILES[role], "password"),
        driver="psycopg",
    )
    return create_engine(url, poolclass=NullPool, hide_parameters=True)


def runtime_settings(database: str = DATABASE) -> RuntimeSettings:
    return RuntimeSettings(  # type: ignore[call-arg]
        _env_file=None,
        mode="data",
        db_host=HOST,
        db_name=database,
        db_user=RUNTIME_ROLE,
        db_password_file=PASSWORD_FILES[RUNTIME_ROLE],
    )


def runtime_async_engine(database: str = DATABASE) -> AsyncEngine:
    from app.datamatic.db.engine import create_runtime_engine

    return create_runtime_engine(runtime_settings(database))


@pytest.fixture
def disposable_database() -> Iterator[tuple[str, str]]:
    """A fresh, bootstrapped (not migrated) database and its target ID; dropped afterwards."""
    name = f"datamatic_t{secrets.token_hex(4)}"
    target = f"disposable-{secrets.token_hex(4)}"
    passwords = {
        role: read_secret(PASSWORD_FILES[role], "password")
        for role in (MIGRATOR_ROLE, RUNTIME_ROLE)
    }
    admin = engine(BOOTSTRAP_ROLE, "postgres")
    with admin.connect() as conn:
        auto = conn.execution_options(isolation_level="AUTOCOMMIT")
        bootstrap_cluster(auto, database=name, target_id=target, passwords=passwords)
    target_engine = engine(BOOTSTRAP_ROLE, name)
    with target_engine.begin() as conn:
        bootstrap_database(conn)
    target_engine.dispose()
    try:
        yield name, target
    finally:
        with admin.connect() as conn:
            auto = conn.execution_options(isolation_level="AUTOCOMMIT")
            auto.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()
