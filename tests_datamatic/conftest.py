"""Session set-up for the active checks: the network guard and a clean settings environment."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests_datamatic import egress_guard

ROOT = Path(__file__).resolve().parent.parent
#: Set only inside the DM-02 test container, on the run's private network.
DATABASE_TESTS = os.environ.get("DATAMATIC_TEST_DATABASE") == "1"
#: Values the database tests need, captured before each test clears DATAMATIC_*.
DATABASE_ENV = {k: v for k, v in os.environ.items() if k.startswith("DATAMATIC_")}


def pytest_configure(config: pytest.Config) -> None:
    egress_guard.install()
    if DATABASE_TESTS:
        egress_guard.allow_host(DATABASE_ENV.get("DATAMATIC_DB_HOST", "postgres"))
        egress_guard.allow_host(DATABASE_ENV.get("DATAMATIC_TEST_API_HOST", "api"))


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    summary = egress_guard.summary()
    terminalreporter.write_line(f"egress guard: {json.dumps(summary, sort_keys=True)}")
    report = os.environ.get("DATAMATIC_GUARD_REPORT")
    if report:
        Path(report).write_text(json.dumps(summary, indent=1, sort_keys=True), encoding="utf-8")


@pytest.fixture(scope="session")
def event_loop_policy() -> asyncio.AbstractEventLoopPolicy:
    """psycopg's async driver needs a selector loop; Windows defaults to the Proactor."""
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()  # type: ignore[attr-defined,no-any-return]
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture(autouse=True)
def _no_inherited_datamatic_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[None]:
    """Each test starts with no DATAMATIC_* variable and no settings file in its directory."""
    for name in list(os.environ):
        if name.upper().startswith("DATAMATIC_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    yield
