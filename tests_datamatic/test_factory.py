"""The supported factory: allowlisted routes, truthful liveness, request IDs, sanitised logs."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.datamatic.factory import API_VERSION, CORE_ROUTES, SERVICE_TITLE, create_app, route_table
from app.datamatic.request_context import ACCESS_LOGGER
from app.datamatic.settings import RuntimeSettings
from tests_datamatic import egress_guard

ROOT = Path(__file__).resolve().parent.parent
ID = re.compile(r"^[0-9a-f]{32}$")
LEGACY = re.compile(r"atlas|unity\s?works|ai[ -]coding[ -]assistant|\bAI Assistant\b", re.I)


def settings(**values: str) -> RuntimeSettings:
    return RuntimeSettings(_env_file=None, **values)  # type: ignore[arg-type]


def client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://datamatic.test")


class Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def access_log() -> Iterator[Collect]:
    handler = Collect()
    logger = logging.getLogger(ACCESS_LOGGER)
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


def test_the_route_table_is_exactly_the_allowlist() -> None:
    app = create_app(settings())
    assert route_table(app) == CORE_ROUTES
    assert {getattr(r, "path", None) for r in app.routes} == {
        "/health/live",
        "/api/v1/admin/health",
    }


def test_identity_is_datamatic_only() -> None:
    app = create_app(settings())
    info = app.openapi()["info"]
    assert info == {"title": SERVICE_TITLE, "description": app.description, "version": API_VERSION}
    assert app.title == "Datamatic API" and "Datamatic" in app.description
    assert not LEGACY.search(json.dumps(app.openapi()))


async def test_liveness_says_only_that_the_process_is_live() -> None:
    async with client(create_app(settings())) as c:
        response = await c.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"service": "datamatic-api", "status": "live"}
    assert response.headers["cache-control"] == "no-store"
    assert ID.match(response.headers["x-request-id"])


async def test_the_inherited_health_path_keeps_its_contract() -> None:
    async with client(create_app(settings())) as c:
        response = await c.get("/api/v1/admin/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "datamatic-api"}


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/metrics",
        "/api/v1/admin/metrics",
        "/api/v1/chat/stream",
        "/api/v1/repositories",
        "/api/v1/plugins",
        "/api/v1/auth/me",
        "/api/v1/admin/health/detailed",
    ],
)
async def test_everything_else_is_absent_with_a_typed_error(path: str) -> None:
    async with client(create_app(settings())) as c:
        response = await c.get(path)
    body = response.json()
    assert response.status_code == 404
    assert body == {
        "status": "error",
        "code": "not_found",
        "message": "Not found.",
        "request_id": response.headers["x-request-id"],
    }


async def test_a_wrong_method_is_refused_with_a_typed_error() -> None:
    async with client(create_app(settings())) as c:
        response = await c.post("/health/live", json={"x": 1})
    assert response.status_code == 405
    assert response.json()["code"] == "method_not_allowed"


async def test_request_ids_are_issued_here_and_never_reflected() -> None:
    async with client(create_app(settings())) as c:
        first = await c.get("/health/live", headers={"X-Request-ID": "chosen-by-the-caller"})
        second = await c.get("/health/live", headers={"X-Request-ID": "chosen-by-the-caller"})
    ids = [first.headers["x-request-id"], second.headers["x-request-id"]]
    assert all(ID.match(i) for i in ids) and ids[0] != ids[1]
    assert "chosen-by-the-caller" not in ids
    assert first.headers.get_list("x-request-id") == [ids[0]]


async def test_the_access_log_is_sanitised(access_log: Collect) -> None:
    async with client(create_app(settings())) as c:
        ok = await c.get(
            "/health/live?email=person%40example.com&token=synthetic-token-marker",
            headers={
                "Authorization": "Bearer synthetic-bearer-marker",
                "Cookie": "s=synthetic-cookie-marker",
            },
        )
        missing = await c.get("/users/person@example.com/synthetic-path-marker")
    records = [json.loads(line) for line in access_log.lines]
    assert [r["route"] for r in records] == ["/health/live", "unmatched"]
    assert [r["request_id"] for r in records] == [
        ok.headers["x-request-id"],
        missing.headers["x-request-id"],
    ]
    assert set(records[0]) == {"event", "request_id", "method", "route", "status", "duration_ms"}
    text = "\n".join(access_log.lines)
    for marker in (
        "example.com",
        "synthetic",
        "token",
        "Bearer",
        "cookie",
        "?",
        "127.0.0.1",
        "datamatic.test",
    ):
        assert marker not in text


async def test_an_unhandled_error_is_typed_and_keeps_its_id(access_log: Collect) -> None:
    app = create_app(settings())

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("synthetic-secret-marker at C:\\private\\path")

    async with client(app) as c:
        response = await c.get("/boom")
    body = response.json()
    assert response.status_code == 500
    assert body == {
        "status": "error",
        "code": "internal_error",
        "message": "An unexpected error occurred.",
        "request_id": response.headers["x-request-id"],
    }
    assert "synthetic-secret-marker" not in response.text + "\n".join(access_log.lines)


async def test_default_startup_and_a_request_make_zero_connection_attempts() -> None:
    mark = len(egress_guard.ATTEMPTS)
    app = create_app(settings())
    async with app.router.lifespan_context(app), client(app) as c:
        assert (await c.get("/health/live")).status_code == 200
    assert egress_guard.ATTEMPTS[mark:] == []
    assert app.state.enabled_modules == ()


def test_the_factory_imports_no_inherited_module_or_service_client() -> None:
    """A fresh interpreter: what does creating the default app import?"""
    probe = textwrap.dedent(
        """
        import json, sys
        from app.datamatic.factory import create_app
        from app.datamatic.settings import RuntimeSettings
        create_app(RuntimeSettings(_env_file=None))
        print(json.dumps(sorted(sys.modules)))
        """
    )
    out = subprocess.run(  # noqa: S603 - this interpreter, a fixed probe
        [sys.executable, "-E", "-s", "-c", probe],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    modules = json.loads(out)
    inherited = [m for m in modules if m.startswith("app.") and not m.startswith("app.datamatic")]
    clients = [
        m
        for m in modules
        if m.split(".")[0]
        in {
            "sqlalchemy",
            "psycopg",
            "alembic",
            "asyncpg",
            "redis",
            "chromadb",
            "firebase_admin",
            "langgraph",
            "langchain_core",
            "loguru",
            "opentelemetry",
            "prometheus_client",
            "boto3",
            "openai",
            "httpx",
            "requests",
            "git",
        }
    ]
    assert inherited == [] and clients == []
