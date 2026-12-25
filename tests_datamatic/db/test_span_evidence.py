"""Span evidence against the real PostgreSQL 18 (DM-03 follow-up to DM-02).

The host tests prove spans exist and correlate using an unreachable database. This
test runs inside a run's test container, against the run's own migrated database,
with a test-only in-memory exporter (no collector). It proves three things:

* request spans and readiness spans are emitted, and the readiness span is a child
  of the request span that triggered it;
* the access log and the readiness log carry the same trace and span IDs as the spans;
* synthetic markers in the path, query, a header, a body, a role name, a database name
  and a password file never reach a span (name, attributes, events, status, links or
  resource) or a log line, even though PostgreSQL's own error text quotes some of them.

The evidence printed here is sanitised: span names, kinds, attribute keys and values,
status codes and parent links. Trace IDs are shortened; no value comes from a request.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.datamatic.db import DATABASE, RUNTIME_ROLE
from app.datamatic.db.engine import create_runtime_engine, read_secret
from app.datamatic.db.readiness import DatabaseReadiness
from app.datamatic.factory import create_app
from app.datamatic.observability import tracer_from, tracer_provider
from tests_datamatic.db.conftest import HOST, PASSWORD_FILES, runtime_settings

TOKEN = secrets.token_hex(4)
MARKERS = {
    "path": f"dm03pathmarker{TOKEN}",
    "query": f"dm03querymarker{TOKEN}",
    "header": f"dm03headermarker{TOKEN}",
    "body": f"dm03bodymarker{TOKEN}",
    "role": f"datamatic_dm03rolemarker{TOKEN}",
    "database": f"datamatic_dm03dbmarker{TOKEN}",
    "password": f"dm03passwordmarker{TOKEN}",
}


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


def serialise(span: ReadableSpan) -> str:
    """Everything a span carries, as text, for the marker sweep."""
    return json.dumps(
        {
            "name": span.name,
            "kind": str(span.kind),
            "attributes": dict(span.attributes or {}),
            "events": [
                {"name": e.name, "attributes": dict(e.attributes or {})} for e in span.events
            ],
            "links": [dict(link.attributes or {}) for link in span.links],
            "status": [str(span.status.status_code), span.status.description],
            "resource": dict(span.resource.attributes),
        },
        default=str,
        sort_keys=True,
    )


def summary(span: ReadableSpan, ids: dict[int, str]) -> dict[str, Any]:
    """Sanitised evidence: no IDs beyond short aliases, no request values."""
    parent = span.parent.span_id if span.parent is not None else None
    return {
        "name": span.name,
        "kind": span.kind.name,
        "trace": ids.setdefault(span.context.trace_id, f"t{len(ids) + 1}"),
        "parent_is_request_span": parent is not None,
        "attributes": dict(span.attributes or {}),
        "status": span.status.status_code.name,
        "events": len(span.events),
    }


def raw_error_quotes(marker: str, **connect: Any) -> bool:
    """True when PostgreSQL's own error text contains the marker. The text is never printed."""
    try:
        psycopg.connect(host=HOST, port=5432, connect_timeout=5, **connect).close()
    except psycopg.Error as exc:
        return marker in str(exc)
    return False


async def test_spans_are_emitted_correlated_and_free_of_synthetic_values(
    tmp_path: Path, logs: Collect
) -> None:
    exporter = InMemorySpanExporter()
    provider = tracer_provider(exporter)
    settings = runtime_settings(DATABASE).model_copy(update={"log_level": "INFO"})
    app = create_app(settings, tracer_provider=provider)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
        ready = await client.get(
            f"/health/ready?token={MARKERS['query']}",
            headers={
                "x-synthetic": MARKERS["header"],
                "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            },
        )
        unmatched = await client.get(f"/health/live/{MARKERS['path']}")
        wrong_method = await client.post("/health/ready", content=MARKERS["body"])
    await app.state.readiness.close()
    assert (ready.status_code, unmatched.status_code, wrong_method.status_code) == (200, 404, 405)

    # Readiness failures whose raw PostgreSQL errors quote a marker: a role that does not
    # exist (with a password from a file holding a marker) and a database that does not exist.
    password_file = tmp_path / "wrong-password"
    password_file.write_text(MARKERS["password"], encoding="utf-8")
    tracer = tracer_from(provider)
    outcomes: dict[str, str] = {}
    for case, update in (
        ("unknown_role", {"db_user": MARKERS["role"], "db_password_file": str(password_file)}),
        ("unknown_database", {"db_name": MARKERS["database"]}),
    ):
        failing = DatabaseReadiness(
            create_runtime_engine(runtime_settings(DATABASE).model_copy(update=update)),
            tracer=tracer,
        )
        outcomes[case] = (await failing.check()).outcome
        await failing.close()
    assert outcomes == {"unknown_role": "unavailable", "unknown_database": "unavailable"}
    runtime_password = read_secret(PASSWORD_FILES[RUNTIME_ROLE], "password")
    raw = {
        "unknown_role": raw_error_quotes(
            MARKERS["role"], user=MARKERS["role"], password=MARKERS["password"], dbname=DATABASE
        ),
        "unknown_database": raw_error_quotes(
            MARKERS["database"],
            user=RUNTIME_ROLE,
            password=runtime_password,
            dbname=MARKERS["database"],
        ),
    }
    provider.shutdown()

    spans = exporter.get_finished_spans()
    by_name: dict[str, list[ReadableSpan]] = {}
    for span in spans:
        by_name.setdefault(span.name, []).append(span)
    request = by_name["GET /health/ready"]
    db_spans = by_name["db.readiness"]
    assert len(request) == 1 and len(by_name["GET unmatched"]) == 1
    assert len(by_name["POST /health/ready"]) == 1
    assert len(db_spans) == 3
    child = [s for s in db_spans if s.parent is not None]
    assert len(child) == 1 and child[0].parent is not None
    assert child[0].parent.span_id == request[0].context.span_id
    assert child[0].context.trace_id == request[0].context.trace_id
    assert format(request[0].context.trace_id, "032x") != "4bf92f3577b34da6a3ce929d0e0e4736"
    assert dict(request[0].attributes or {}) == {
        "http.request.method": "GET",
        "http.route": "/health/ready",
        "http.response.status_code": 200,
    }
    for span in db_spans:
        assert set(span.attributes or {}) == {
            "db.system.name",
            "db.operation.name",
            "datamatic.readiness.outcome",
        }
        assert not span.events and span.status.description is None
    assert sorted(str((s.attributes or {})["datamatic.readiness.outcome"]) for s in db_spans) == [
        "ready",
        "unavailable",
        "unavailable",
    ]

    access = [json.loads(line) for line in logs.lines if '"event": "request"' in line]
    ready_access = next(r for r in access if r["request_id"] == ready.headers["x-request-id"])
    correlated_access = ready_access["trace_id"] == format(
        request[0].context.trace_id, "032x"
    ) and ready_access["span_id"] == format(request[0].context.span_id, "016x")
    readiness_lines = [json.loads(line) for line in logs.lines if '"event": "readiness"' in line]
    failing_lines = [r for r in readiness_lines if r["outcome"] == "unavailable"]
    traced = {format(s.context.trace_id, "032x") for s in db_spans if s.parent is None}
    correlated_readiness = {r.get("trace_id") for r in failing_lines} == traced
    assert correlated_access and correlated_readiness

    dumped = "\n".join(serialise(s) for s in spans)
    everything = dumped + "\n" + "\n".join(logs.lines)
    found = sorted(name for name, marker in MARKERS.items() if marker in everything)
    assert found == []
    # No SQL, no credential, no address and no raw database error text in any span.
    for forbidden in ("SELECT", "password", "5432", runtime_password, "does not exist"):
        assert forbidden not in dumped
    ids: dict[int, str] = {}
    print(
        "EVIDENCE "
        + json.dumps(
            {
                "span_evidence": {
                    "spans": [summary(s, ids) for s in spans],
                    "correlation": {
                        "readiness_span_child_of_request_span": True,
                        "access_log_trace_and_span_match": correlated_access,
                        "readiness_log_trace_matches_span": correlated_readiness,
                        "caller_traceparent_continued": False,
                    },
                    "postgres_raw_error_quotes_marker": raw,
                    "markers_checked": sorted(MARKERS),
                    "markers_found_in_spans_or_logs": found,
                    "exporter": "in-memory (test only)",
                    "log_lines_checked": len(logs.lines),
                }
            },
            sort_keys=True,
        )
    )
