"""Database readiness: bounded, fresh on every request, honest about failure.

One check = acquire a pooled runtime connection, confirm the expected schema
revision and that the ``vector`` type works. The *whole* check, including pool
acquisition and connecting, is bounded by ``READINESS_BUDGET_SECONDS``. A
failure is reported only as one of a fixed set of outcome names; exception text
(which can hold addresses, SQL or values) is never logged or returned.

``/health/ready`` runs a new check for every request, so it can never answer
from a stale success. A background monitor runs the same check on a fixed
interval only to keep the readiness metric current; it never retries in a loop
and never migrates anything.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from opentelemetry.trace import SpanKind, StatusCode, Tracer
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.datamatic.db import SCHEMA, SCHEMA_REVISION
from app.datamatic.observability import ReadinessCollector

#: The entire readiness operation, in seconds.
READINESS_BUDGET_SECONDS = 2.0

Outcome = Literal[
    "ready",
    "timeout",
    "pool_exhausted",
    "unavailable",
    "schema_missing",
    "schema_outdated",
    "vector_missing",
    "failed",
]

logger = logging.getLogger("datamatic.readiness")

#: Catalogue facts only; no table data. Runs as the runtime role.
_FACTS = text(
    "SELECT to_regclass(:version_table) IS NOT NULL AS has_version_table,"
    " (SELECT extversion FROM pg_catalog.pg_extension WHERE extname = 'vector') AS vector"
).bindparams(version_table=f"{SCHEMA}.alembic_version")
_REVISIONS = text(f"SELECT version_num FROM {SCHEMA}.alembic_version")  # noqa: S608 - constant
#: Proves the vector type and its L2 operator work for this role: distance must be 1.
_VECTOR = text("SELECT ('[1,0,0]'::vector <-> '[2,0,0]'::vector) = 1 AS ok")


@dataclass(frozen=True)
class ReadinessResult:
    outcome: Outcome
    duration_seconds: float

    @property
    def ready(self) -> bool:
        return self.outcome == "ready"


Probe = Callable[[AsyncConnection], Awaitable[Outcome]]


class DatabaseReadiness:
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        expected_revision: str = SCHEMA_REVISION,
        budget_seconds: float = READINESS_BUDGET_SECONDS,
        collector: ReadinessCollector | None = None,
        tracer: Tracer | None = None,
        probe: Probe | None = None,
    ) -> None:
        self.engine = engine
        self.expected_revision = expected_revision
        self.budget_seconds = budget_seconds
        self.collector = collector
        self.tracer = tracer
        self._probe = probe or self._default_probe
        self._monitor: asyncio.Task[None] | None = None
        self._last_outcome: Outcome | None = None

    async def _default_probe(self, conn: AsyncConnection) -> Outcome:
        facts = (await conn.execute(_FACTS)).one()
        if not facts.has_version_table:
            return "schema_missing"
        revisions = [row[0] for row in (await conn.execute(_REVISIONS)).all()]
        if not revisions:
            return "schema_missing"
        if revisions != [self.expected_revision]:
            return "schema_outdated"
        if facts.vector is None or not (await conn.execute(_VECTOR)).scalar_one():
            return "vector_missing"
        return "ready"

    async def _run(self) -> Outcome:
        try:
            async with asyncio.timeout(self.budget_seconds):
                async with self.engine.connect() as conn:
                    return await self._probe(conn)
        except TimeoutError:
            return "timeout"
        except PoolTimeoutError:
            return "pool_exhausted"
        except (SQLAlchemyError, OSError):
            return "unavailable"

    async def check(self, *, request_id: str | None = None) -> ReadinessResult:
        started = time.perf_counter()
        span_cm = (
            self.tracer.start_as_current_span(
                "db.readiness",
                kind=SpanKind.CLIENT,
                attributes={"db.system.name": "postgresql", "db.operation.name": "readiness"},
                record_exception=False,
            )
            if self.tracer is not None
            else contextlib.nullcontext()
        )
        with span_cm as span:
            try:
                outcome = await self._run()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - reported as an outcome, never as text
                outcome = "failed"
            result = ReadinessResult(outcome, time.perf_counter() - started)
            trace_id = None
            if span is not None:
                span.set_attribute("datamatic.readiness.outcome", outcome)
                if not result.ready:
                    span.set_status(StatusCode.ERROR)
                context = span.get_span_context()
                if context.is_valid:
                    trace_id = format(context.trace_id, "032x")
        if self.collector is not None:
            self.collector.record(outcome, result.duration_seconds)
        self._log(result, request_id, trace_id)
        return result

    def _log(self, result: ReadinessResult, request_id: str | None, trace_id: str | None) -> None:
        # Background checks log only a change of outcome; request checks always log a failure.
        changed = result.outcome != self._last_outcome
        self._last_outcome = result.outcome
        if result.ready and not changed:
            return
        if request_id is None and not changed:
            return
        record: dict[str, object] = {
            "event": "readiness",
            "outcome": result.outcome,
            "duration_ms": round(result.duration_seconds * 1000, 1),
            "source": "request" if request_id else "monitor",
        }
        if request_id:
            record["request_id"] = request_id
        if trace_id:
            record["trace_id"] = trace_id
        level = logging.INFO if result.ready else logging.WARNING
        logger.log(level, json.dumps(record, sort_keys=True))

    def start_monitor(self, interval_seconds: float) -> None:
        if self._monitor is None:
            self._monitor = asyncio.create_task(self._watch(interval_seconds))

    async def _watch(self, interval_seconds: float) -> None:
        while True:
            await self.check()
            await asyncio.sleep(interval_seconds)

    async def close(self) -> None:
        """Stop the monitor and release every pooled connection."""
        task, self._monitor = self._monitor, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.engine.dispose()
