"""DM-04A: identity traces hold no secret, proved with a test-only in-memory exporter.

The API's own tracer provider gets an in-memory exporter (no collector, nothing leaves the
process). Four identity cases run through the real routes and request middleware: sign-in
success, refusal (no second factor), callback failure (wrong state, an issuer outage and an
unexpected error carrying a marker) and logout. Every request carries synthetic secret
markers in its code, state, binding, session token, CSRF token and issuer error text.

For each case a real server span must be captured (an empty capture fails), carry the
route, status and the fixed sign-in outcome code, and contain none of the markers in its
name, attributes, events, links, status or exception details. A deliberately marked test
span proves the checker would catch one. Only counts are reported.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.datamatic.factory import create_app
from app.datamatic.identity.oidc import SignInError, VerifiedIdentity
from app.datamatic.identity.sessions import (
    ClaimedSignIn,
    PendingSignIn,
    SessionContext,
    new_token,
)
from app.datamatic.observability import tracer_provider
from tests_datamatic.test_dm04_identity import ISSUER, NONCE, closed_port, identity_settings

MARKERS = {
    "code": "dm04a-trace-marker-code-5e1d",
    "state": "dm04a-trace-marker-state-90ab",
    "binding": "dm04a-trace-marker-binding-c3f7",
    "session": "dm04a-trace-marker-session-2b8e",
    "csrf": "dm04a-trace-marker-csrf-77d0",
    # The issued session token has a fixed shape: a fresh random one is the marker.
    "issued": new_token(),
    "issuer_error": "dm04a-trace-marker-issuer-error-11fe",
    "exception": "dm04a-trace-marker-exception-d9a2",
    "subject": "dm04a-trace-marker-subject-6b31",
    "verifier": "dm04a-trace-marker-verifier-0c55",
}
EMPLOYEE = uuid.UUID("00000000-0000-4000-8000-00000000d04a")


def leaks(spans: list[ReadableSpan], markers: list[str]) -> list[str]:
    """Where a marker appears in any part of any span. Locations only, never the value."""
    found: list[str] = []

    def scan(where: str, value: Any) -> None:
        text = repr(value)
        if any(m in text for m in markers):
            found.append(where)

    for index, span in enumerate(spans):
        scan(f"{index}:name", span.name)
        for key, value in (span.attributes or {}).items():
            scan(f"{index}:attribute", f"{key}={value}")
        for event in span.events:
            scan(f"{index}:event", event.name)
            for key, value in (event.attributes or {}).items():
                scan(f"{index}:event_attribute", f"{key}={value}")
        for link in span.links:
            scan(f"{index}:link", dict(link.attributes or {}))
        scan(f"{index}:status", span.status.description)
        scan(f"{index}:resource", dict(span.resource.attributes))
    return found


class FakeResult:
    def __init__(self, row: Any) -> None:
        self.row = row

    def first(self) -> Any:
        return self.row


class FakeConnection:
    async def execute(self, statement: Any, params: Any = None) -> FakeResult:
        if "resolve_identity" in str(statement):
            return FakeResult(_Row())
        return FakeResult(None)  # the audit write


class _Row:
    employee_id = EMPLOYEE
    status = "active"
    kind = "employee"


class FakeEngine:
    @asynccontextmanager
    async def begin(self) -> AsyncIterator[FakeConnection]:
        yield FakeConnection()


class Sessions:
    """The session store's interface, holding only synthetic markers."""

    def __init__(self) -> None:
        self.pending = PendingSignIn(
            MARKERS["binding"], MARKERS["state"], NONCE, MARKERS["verifier"]
        )
        self.claimed: ClaimedSignIn | None = ClaimedSignIn(NONCE, MARKERS["verifier"], "/today")

    async def begin_sign_in(self, return_path: str | None) -> tuple[PendingSignIn, str]:
        return self.pending, "/today"

    async def claim_sign_in(self, binding: str, state: str) -> ClaimedSignIn | None:
        claimed, self.claimed = self.claimed, None
        ok = binding == self.pending.binding and state == self.pending.state
        return claimed if ok else None

    async def create(self, employee_id: uuid.UUID, acr: str, auth_time: datetime) -> str:
        return MARKERS["issued"]

    async def resolve(self, token: str | None) -> SessionContext | None:
        if token != MARKERS["session"]:
            return None
        now = datetime.now(UTC)
        return SessionContext(
            uuid.uuid4(), EMPLOYEE, "00" * 32, "Synthetic", "Manager", 1, now, now
        )

    def csrf_ok(self, ctx: SessionContext, presented: str | None) -> bool:
        return presented == MARKERS["csrf"]

    async def revoke(self, ctx: SessionContext, reason: str) -> None:
        return None


class Oidc:
    """The issuer's code exchange: succeeds, refuses, or fails with marked error text."""

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome

    def authorization_url(self, **_: str) -> str:
        return "https://issuer.test/auth"

    async def exchange(self, *, code: str, code_verifier: str, nonce: str) -> VerifiedIdentity:
        assert code == MARKERS["code"] and code_verifier == MARKERS["verifier"]
        if self.outcome == "ok":
            return VerifiedIdentity(ISSUER, MARKERS["subject"], "mfa", datetime.now(UTC))
        if self.outcome == "crash":
            raise RuntimeError(f"issuer said {MARKERS['exception']} {MARKERS['code']}")
        error = SignInError(self.outcome)
        error.__cause__ = ValueError(MARKERS["issuer_error"])
        raise error


@pytest.fixture
def traced(tmp_path: Path) -> Iterator[tuple[FastAPI, InMemorySpanExporter]]:
    exporter = InMemorySpanExporter()
    provider = tracer_provider(exporter)
    app = create_app(identity_settings(tmp_path, closed_port()), tracer_provider=provider)
    app.state.identity.engine = FakeEngine()
    app.state.identity.sessions = Sessions()
    yield app, exporter
    provider.shutdown()


async def callback(app: FastAPI, *, state: str = MARKERS["state"], error: str | None = None) -> int:
    body: dict[str, Any] = {"binding": MARKERS["binding"], "state": state}
    if error:
        body["error"] = error
    else:
        body["code"] = MARKERS["code"]
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://datamatic.test") as c:
        response = await c.post("/api/v1/auth/callback", json=body)
    for value in MARKERS.values():
        if value != MARKERS["issued"]:
            assert value not in response.text
    return response.status_code


def server_spans(exporter: InMemorySpanExporter, route: str) -> list[ReadableSpan]:
    return [
        s for s in exporter.get_finished_spans() if (s.attributes or {}).get("http.route") == route
    ]


CALLBACK = "/api/v1/auth/callback"


def _check(exporter: InMemorySpanExporter, route: str, status: int, **auth: str) -> ReadableSpan:
    spans = server_spans(exporter, route)
    assert spans, "an empty capture cannot pass: the case must produce a real span"
    span = spans[-1]
    attributes = dict(span.attributes or {})
    assert attributes["http.response.status_code"] == status
    for key, value in auth.items():
        assert attributes[f"datamatic.auth.{key}"] == value
    all_spans = list(exporter.get_finished_spans())
    assert leaks(all_spans, list(MARKERS.values())) == []
    assert all(not e.name.startswith("exception") for s in all_spans for e in s.events)
    return span


async def test_sign_in_success_is_traced_without_secrets(
    traced: tuple[FastAPI, InMemorySpanExporter],
) -> None:
    app, exporter = traced
    app.state.identity.oidc = Oidc("ok")
    assert await callback(app) == 200
    _check(exporter, CALLBACK, 200, action="auth.sign_in", result="allowed")


async def test_a_refusal_is_traced_without_secrets(
    traced: tuple[FastAPI, InMemorySpanExporter],
) -> None:
    app, exporter = traced
    app.state.identity.oidc = Oidc("mfa_required")
    assert await callback(app) == 401
    _check(exporter, CALLBACK, 401, action="auth.sign_in", result="denied", reason="mfa_required")


@pytest.mark.parametrize(
    "case, status, reason",
    [
        ("wrong_state", 400, "callback_invalid"),
        ("issuer_unavailable", 503, "issuer_unavailable"),
        ("issuer_error", 401, "sign_in_cancelled"),
    ],
)
async def test_callback_failures_are_traced_without_secrets(
    traced: tuple[FastAPI, InMemorySpanExporter], case: str, status: int, reason: str
) -> None:
    app, exporter = traced
    app.state.identity.oidc = Oidc("issuer_unavailable")
    if case == "wrong_state":
        got = await callback(app, state="dm04a-trace-marker-wrong-state-3c3c")
    elif case == "issuer_error":
        got = await callback(app, error=MARKERS["issuer_error"])
    else:
        got = await callback(app)
    assert got == status
    _check(exporter, CALLBACK, status, action="auth.sign_in", result="denied", reason=reason)


async def test_an_unexpected_error_leaves_no_exception_detail_in_the_trace(
    traced: tuple[FastAPI, InMemorySpanExporter],
) -> None:
    app, exporter = traced
    app.state.identity.oidc = Oidc("crash")
    assert await callback(app) == 500
    span = _check(exporter, CALLBACK, 500)
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description is None and span.events == ()


async def test_logout_is_traced_without_secrets(
    traced: tuple[FastAPI, InMemorySpanExporter],
) -> None:
    app, exporter = traced
    headers = {"X-Datamatic-Session": MARKERS["session"], "X-Datamatic-CSRF": MARKERS["csrf"]}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://datamatic.test"
    ) as c:
        response = await c.post("/api/v1/auth/sign-out", headers=headers)
        refused = await c.post(
            "/api/v1/auth/sign-out",
            headers={**headers, "X-Datamatic-CSRF": "dm04a-trace-marker-bad"},
        )
    assert response.status_code == 200 and refused.status_code == 403
    spans = server_spans(exporter, "/api/v1/auth/sign-out")
    assert len(spans) == 2
    results = sorted(str((s.attributes or {}).get("datamatic.auth.result")) for s in spans)
    assert results == ["changed", "denied"]
    markers = [*MARKERS.values(), "dm04a-trace-marker-bad"]
    assert leaks(list(exporter.get_finished_spans()), markers) == []


def test_negative_control_the_checker_catches_a_marked_span() -> None:
    exporter = InMemorySpanExporter()
    provider = tracer_provider(exporter)
    tracer = provider.get_tracer("dm04a-negative-control")
    with tracer.start_as_current_span("deliberately marked") as span:
        span.set_attribute("leak", MARKERS["session"])
        span.add_event("leaked", {"code": MARKERS["code"]})
        span.set_status(StatusCode.ERROR, MARKERS["exception"])
    captured = list(exporter.get_finished_spans())
    provider.shutdown()
    assert len(captured) == 1
    assert sorted(leaks(captured, list(MARKERS.values()))) == [
        "0:attribute",
        "0:event_attribute",
        "0:status",
    ]
    # And an empty capture is never taken as clean evidence.
    assert server_spans(InMemorySpanExporter(), CALLBACK) == []
