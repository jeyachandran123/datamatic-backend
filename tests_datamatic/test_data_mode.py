"""Data mode without a database: startup, liveness, bounded readiness, honest telemetry (DM-02).

Every database address here is a loopback port this test owns: closed (it refuses) or a
listener that accepts and never answers (it hangs). No real database is contacted; the
PostgreSQL tests run inside the run's private network (tests_datamatic/db). Every marker
is synthetic and must never reach a response, log line, metric or span.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import socket
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import generate_latest

from app.datamatic.factory import CORE_ROUTES, DATA_ROUTES, create_app, route_table
from app.datamatic.observability import (
    ApiMetrics,
    MetricsListenerError,
    start_private_listener,
    tracer_provider,
)
from app.datamatic.settings import RuntimeSettings, SettingsError
from tests_datamatic import egress_guard

ID = re.compile(r"[0-9a-f]{32}")
PASSWORD_MARKER = "synthetic-password-marker-7d1f"  # noqa: S105 - a synthetic marker
MARKERS = (
    PASSWORD_MARKER,
    "synthetic-query-marker",
    "synthetic-path-marker",
    "synthetic-body-marker",
    "synthetic-bearer-marker",
    "synthetic-cookie-marker",
    "person@example.com",
)


def standalone() -> RuntimeSettings:
    return RuntimeSettings(_env_file=None)  # type: ignore[call-arg]


def data_settings(tmp_path: Path, port: int, **extra: object) -> RuntimeSettings:
    secret = tmp_path / "runtime_password"
    secret.write_text(PASSWORD_MARKER, encoding="utf-8")
    values: dict[str, object] = {
        "mode": "data",
        "db_host": "127.0.0.1",
        "db_port": port,
        "db_user": "datamatic_runtime",
        "db_password_file": str(secret),
        **extra,
    }
    return RuntimeSettings(_env_file=None, **values)  # type: ignore[arg-type]


def client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://datamatic.test")


@contextlib.contextmanager
def closed_port() -> Iterator[int]:
    """A loopback port nothing listens on: connections are refused at once."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    yield port


@contextlib.contextmanager
def hanging_server() -> Iterator[int]:
    """Accepts TCP connections and never sends a byte, like a wedged database."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            with contextlib.suppress(OSError):
                conn, _ = server.accept()
                held.append(conn)

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        yield int(server.getsockname()[1])
    finally:
        stop.set()
        thread.join(timeout=2)
        for conn in held:
            conn.close()
        server.close()


class Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def logs() -> Iterator[Collect]:
    handler = Collect()
    logger = logging.getLogger("datamatic")
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


def assert_no_marker(*texts: str) -> None:
    joined = "\n".join(texts)
    for marker in MARKERS:
        assert marker not in joined, marker


# ── standalone stays exactly as DM-01 left it ────────────────────────────────


async def test_standalone_has_no_readiness_route_no_pool_and_no_metrics() -> None:
    app = create_app(standalone())
    assert route_table(app) == CORE_ROUTES
    assert app.state.readiness is None and app.state.metrics is None
    async with client(app) as c:
        response = await c.get("/health/ready")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


# ── settings ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "values",
    [
        {"mode": "data"},
        {"mode": "data", "db_host": "synthetic-host-marker", "db_user": "datamatic_runtime"},
        {
            "mode": "data",
            "db_host": "synthetic-host-marker",
            "db_user": "dm_bootstrap",
            "db_password_file": "synthetic-file-marker",
        },
        {
            "mode": "data",
            "db_host": "synthetic-host-marker",
            "db_user": "datamatic_migrator",
            "db_password_file": "synthetic-file-marker",
        },
        {
            "mode": "data",
            "db_host": "synthetic-host-marker",
            "db_user": "datamatic_runtime",
            "db_password_file": "synthetic-file-marker",
            "db_name": "ai_coding_assistant",
        },
        {"mode": "data-marker"},
        {"metrics_port": 70000},
    ],
)
def test_unusable_data_settings_fail_closed_without_repeating_values(values: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(ValueError) as caught:
        RuntimeSettings(_env_file=None, **values)
    assert "synthetic" not in str(caught.value)


def test_a_missing_password_file_stops_startup_without_naming_it(tmp_path: Path) -> None:
    settings = data_settings(tmp_path, 5)
    settings.db_password_file = str(tmp_path / "synthetic-missing-marker")
    with pytest.raises(SettingsError) as caught:
        create_app(settings)
    assert "synthetic" not in str(caught.value) and str(tmp_path) not in str(caught.value)


# ── readiness against an offline or wedged database ──────────────────────────


async def test_with_the_database_offline_the_api_starts_and_liveness_stays_up(
    tmp_path: Path, logs: Collect
) -> None:
    with closed_port() as port:
        app = create_app(data_settings(tmp_path, port))
        assert route_table(app) == DATA_ROUTES
        async with app.router.lifespan_context(app), client(app) as c:
            live = await c.get("/health/live")
            started = time.perf_counter()
            ready = await c.get(
                "/health/ready?token=synthetic-query-marker",
                headers={"Authorization": "Bearer synthetic-bearer-marker"},
            )
            elapsed = time.perf_counter() - started
    assert live.status_code == 200 and live.json() == {"service": "datamatic-api", "status": "live"}
    assert ready.status_code == 503 and elapsed < 2.5
    assert ready.json() == {
        "status": "error",
        "code": "not_ready",
        "message": "The service is not ready.",
        "request_id": ready.headers["x-request-id"],
    }
    assert ready.headers["cache-control"] == "no-store"
    readiness = [json.loads(line) for line in logs.lines if '"readiness"' in line]
    assert any(r.get("request_id") == ready.headers["x-request-id"] for r in readiness)
    assert {r["outcome"] for r in readiness} <= {"unavailable", "timeout"}
    assert_no_marker(ready.text, *logs.lines, str(dict(ready.headers)))
    assert "127.0.0.1" not in "\n".join(logs.lines) + ready.text


async def test_a_wedged_database_is_cut_off_at_the_two_second_budget(tmp_path: Path) -> None:
    with hanging_server() as port, egress_guard.allow_port(port):
        app = create_app(data_settings(tmp_path, port))
        readiness = app.state.readiness
        started = time.perf_counter()
        result = await readiness.check()
        elapsed = time.perf_counter() - started
        await readiness.close()
    assert result.outcome == "timeout"
    assert 1.9 <= elapsed < 2.6
    assert readiness.engine.pool.checkedout() == 0


async def test_repeated_failures_stay_bounded_and_hold_nothing(tmp_path: Path) -> None:
    with closed_port() as port:
        app = create_app(data_settings(tmp_path, port))
        readiness = app.state.readiness
        tasks_before = len(asyncio.all_tasks())
        durations = []
        for _ in range(8):
            started = time.perf_counter()
            result = await readiness.check()
            durations.append(time.perf_counter() - started)
            assert not result.ready
        assert max(durations) < 2.5
        assert readiness.engine.pool.checkedout() == 0
        assert len(asyncio.all_tasks()) == tasks_before
        await readiness.close()


async def test_cancelling_a_check_releases_its_connection(tmp_path: Path) -> None:
    with hanging_server() as port, egress_guard.allow_port(port):
        app = create_app(data_settings(tmp_path, port))
        readiness = app.state.readiness
        task = asyncio.create_task(readiness.check())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert readiness.engine.pool.checkedout() == 0
        await readiness.close()


async def test_shutdown_stops_the_monitor_and_disposes_the_pool(tmp_path: Path) -> None:
    with closed_port() as port:
        app = create_app(data_settings(tmp_path, port, readiness_interval_seconds=1.0))
        readiness = app.state.readiness
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.2)
            monitor = readiness._monitor
            assert monitor is not None and not monitor.done()
        assert readiness._monitor is None and monitor.done()
        assert readiness.engine.pool.checkedout() == 0


# ── metrics ──────────────────────────────────────────────────────────────────


async def test_metrics_use_route_templates_and_bounded_labels_only(tmp_path: Path) -> None:
    with closed_port() as port:
        app = create_app(data_settings(tmp_path, port))
        async with client(app) as c:
            await c.get("/health/live?token=synthetic-query-marker&email=person%40example.com")
            await c.get(
                "/users/synthetic-path-marker", headers={"Cookie": "s=synthetic-cookie-marker"}
            )
            await c.post("/health/live", content=b"synthetic-body-marker")
            await c.request("SYNTHETICVERB", "/health/live")
            ready = await c.get("/health/ready")
            await c.get("/metrics")
        await app.state.readiness.close()
    text = generate_latest(app.state.metrics.registry).decode()
    assert ready.status_code == 503
    assert 'route="/health/live",status_class="2xx"' in text
    assert 'route="unmatched",status_class="4xx"' in text
    assert 'route="/health/ready",status_class="5xx"' in text
    assert 'method="OTHER"' in text and "SYNTHETICVERB" not in text
    assert "datamatic_http_requests_in_flight 0.0" in text
    assert "datamatic_database_ready 0.0" in text
    assert not ID.search(text), "a request ID must never be a label"
    assert_no_marker(text)
    assert "/metrics" not in text, "the API never serves or counts a /metrics route"


def test_readiness_is_absent_until_a_check_completes_then_honest() -> None:
    metrics = ApiMetrics(readiness=True, process=False)
    text = generate_latest(metrics.registry).decode()
    assert 'datamatic_database_readiness_state{state="unknown"} 1.0' in text
    assert "datamatic_database_ready " not in text  # no made-up zero before the first check
    assert metrics.readiness is not None
    metrics.readiness.record("timeout", 2.0)
    text = generate_latest(metrics.registry).decode()
    assert 'datamatic_database_readiness_state{state="not_ready"} 1.0' in text
    assert "datamatic_database_ready 0.0" in text
    assert "datamatic_database_readiness_age_seconds" in text
    assert 'datamatic_database_readiness_checks_total{outcome="timeout"} 1.0' in text


def test_the_private_listener_serves_metrics_and_scrapes_are_not_traffic() -> None:
    metrics = ApiMetrics(readiness=True, process=False)
    metrics.observe(method="GET", route="/health/live", status=200, seconds=0.01)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    stop = start_private_listener(metrics, "127.0.0.1", port)
    try:
        with egress_guard.allow_port(port):
            bodies = [
                urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5)  # noqa: S310
                .read()
                .decode()
                for _ in range(3)
            ]
    finally:
        stop()
    counted = [
        line
        for line in bodies[-1].splitlines()
        if line.startswith("datamatic_http_requests_total{")
    ]
    assert counted == [
        'datamatic_http_requests_total{method="GET",route="/health/live",status_class="2xx"} 1.0'
    ]
    with socket.socket() as again:
        again.bind(("127.0.0.1", port))  # released on stop


def test_the_private_listener_refuses_a_wildcard_address() -> None:
    with pytest.raises(MetricsListenerError):
        wildcard = "0.0.0.0"  # noqa: S104 - the address the listener must refuse
        start_private_listener(ApiMetrics(readiness=False, process=False), wildcard, 1)


# ── tracing ──────────────────────────────────────────────────────────────────


async def test_spans_name_route_templates_and_correlate_with_the_access_log(
    tmp_path: Path, logs: Collect
) -> None:
    exporter = InMemorySpanExporter()
    caller_trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    with closed_port() as port:
        app = create_app(data_settings(tmp_path, port), tracer_provider=tracer_provider(exporter))
        async with client(app) as c:
            ready = await c.get(
                "/health/ready?token=synthetic-query-marker",
                headers={"traceparent": f"00-{caller_trace}-00f067aa0ba902b7-01"},
            )
            await c.get("/users/synthetic-path-marker")
        await app.state.readiness.close()
    spans = exporter.get_finished_spans()
    server = [s for s in spans if s.name == "GET /health/ready"]
    db = [s for s in spans if s.name == "db.readiness"]
    assert len(server) == 1 and len(db) == 1
    assert db[0].parent is not None and db[0].parent.span_id == server[0].context.span_id
    assert dict(server[0].attributes or {}) == {
        "http.request.method": "GET",
        "http.route": "/health/ready",
        "http.response.status_code": 503,
    }
    assert db[0].attributes is not None
    assert db[0].attributes["datamatic.readiness.outcome"] in {"unavailable", "timeout"}
    assert format(server[0].context.trace_id, "032x") != caller_trace  # never continued
    assert any(s.name == "GET unmatched" for s in spans)
    access = [json.loads(line) for line in logs.lines if '"event": "request"' in line]
    ready_line = next(r for r in access if r["request_id"] == ready.headers["x-request-id"])
    assert ready_line["trace_id"] == format(server[0].context.trace_id, "032x")
    dumped = "\n".join(
        json.dumps({"attrs": dict(s.attributes or {}), "events": [e.name for e in s.events]})
        for s in spans
    )
    assert_no_marker(dumped, *logs.lines)
    assert "SELECT" not in dumped and "127.0.0.1" not in dumped
