"""The API's database engine: runtime role only, small pool, hard server-side limits.

Nothing here connects. ``create_async_engine`` opens connections on first use,
so a process whose database is offline still starts and serves liveness.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.datamatic.settings import RuntimeSettings, SettingsError

#: Seconds a request may wait for a pooled connection. Below the readiness budget,
#: so an exhausted pool is reported as such instead of as a generic timeout.
POOL_TIMEOUT_SECONDS = 1.0
#: libpq's connect timeout (seconds; libpq's minimum is 2). The readiness budget is the
#: real bound; this only stops an abandoned attempt lingering in the background.
CONNECT_TIMEOUT_SECONDS = 2
#: Server-side backstops, applied to every session the API opens.
SESSION_OPTIONS = (
    "-c statement_timeout=1500 -c lock_timeout=1000 -c idle_in_transaction_session_timeout=5000"
)


def read_secret(path: str, what: str) -> str:
    """Read a secret from a file. Errors never include the path or the value."""
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        raise SettingsError(f"The {what} file cannot be read.") from None
    if not value:
        raise SettingsError(f"The {what} file is empty.")
    return value


def database_url(
    *, host: str, port: int, database: str, user: str, password: str, driver: str
) -> URL:
    return URL.create(
        f"postgresql+{driver}",
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
    )


def create_runtime_engine(settings: RuntimeSettings) -> AsyncEngine:
    """The runtime pool. Reads the password file now; opens no connection."""
    password = read_secret(settings.db_password_file, "database password")
    url = database_url(
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
        user=settings.db_user,
        password=password,
        driver="psycopg",
    )
    return create_async_engine(
        url,
        pool_size=settings.db_pool_size,
        max_overflow=0,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_recycle=300,
        pool_pre_ping=False,
        # SQL parameters never appear in exception text, so they cannot reach a log.
        hide_parameters=True,
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": "datamatic-api",
            "options": SESSION_OPTIONS,
        },
    )
