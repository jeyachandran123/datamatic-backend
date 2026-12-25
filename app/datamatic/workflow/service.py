"""The private workflow service: verify, decide in PostgreSQL, then (only then) act.

Started with ``uvicorn app.datamatic.workflow.service:create_service --factory``. Reachable on
the run's internal workflow network only. It answers success after the database committed,
never before, and an unavailable database is always a 503.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.datamatic.observability import start_private_listener
from app.datamatic.workflow import envelope as env
from app.datamatic.workflow.http import (
    Carrier,
    answer,
    client,
    key_text,
    open_carrier,
    private_app,
    refused,
)
from app.datamatic.workflow.provider import SimulatedProvider
from app.datamatic.workflow.settings import WorkflowSettings, load_settings
from app.datamatic.workflow.store import Refused, Store, Unavailable, create_workflow_engine
from app.datamatic.workflow.telemetry import WorkflowMetrics, note


def _public_keys(settings: WorkflowSettings) -> env.Verifier:
    return env.Verifier(
        env.SERVICE,
        {
            issuer: env.load_key(key_text(settings, name), issuer)
            for issuer, name in (
                (env.INTAKE, "wf_intake_public"),
                (env.RECEIPTS, "wf_receipts_public"),
                (env.DISPATCH, "wf_dispatch_public"),
            )
        },
    )


def create_service(
    settings: WorkflowSettings | None = None,
    *,
    store: Store | None = None,
    verifier: env.Verifier | None = None,
    provider: SimulatedProvider | None = None,
    metrics: WorkflowMetrics | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    metrics = metrics or WorkflowMetrics()
    verifier = verifier or _public_keys(settings)
    http = client(settings.effect_timeout_seconds)
    provider = provider or SimulatedProvider(
        http, settings.provider_url, key_text(settings, "wf_provider_token")
    )
    store = store or Store(create_workflow_engine(settings, "datamatic-workflow-service"))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop = (
            start_private_listener(metrics, settings.metrics_host, settings.metrics_port)
            if settings.metrics_port
            else None
        )
        try:
            yield
        finally:
            await http.aclose()
            await store.engine.dispose()
            if stop is not None:
                stop()

    app = private_app(settings, "datamatic-workflow-service", metrics, lifespan)

    def _database(step: str, exc: Refused | Unavailable, started: float) -> JSONResponse:
        """The database said no, or did not answer. Neither is ever reported as success."""
        if isinstance(exc, Unavailable):
            metrics.step(step, "unavailable", time.perf_counter() - started)
            note("step", step=step, outcome="unavailable")
            return answer(503, "unavailable")
        if exc.code == "identity_not_allowed":
            return refused(metrics, step, env.EnvelopeRefused(exc.code))
        metrics.step(step, "refused", time.perf_counter() - started)
        note("step", step=step, outcome="refused", code=exc.code)
        return answer(409, exc.code)

    def _done(step: str, outcome: str, started: float, **fields: object) -> None:
        metrics.step(step, outcome, time.perf_counter() - started)
        note("step", step=step, outcome=outcome, **fields)

    @app.get("/health/ready", include_in_schema=False)
    async def ready() -> JSONResponse:
        return answer(200, "ready") if await store.ready() else answer(503, "database_not_ready")

    @app.post("/internal/v1/accounts/resolve", include_in_schema=False)
    async def resolve(carrier: Carrier) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = open_carrier(verifier, carrier, "account.resolve")
            revision = await store.resolve_account(opened)
        except env.EnvelopeRefused as exc:
            return refused(metrics, "account", exc)
        except (Refused, Unavailable) as exc:
            return _database("account", exc, started)
        _done("account", "ok", started, known=revision is not None)
        return answer(200, "resolved", connection_revision=revision)

    @app.post("/internal/v1/content", include_in_schema=False)
    async def content(carrier: Carrier) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = open_carrier(verifier, carrier, "content.stage")
            body = env.body_of(opened, env.ContentBody)
            reference = await store.stage_content(opened, body.external_id, body.text)
        except env.EnvelopeRefused as exc:
            return refused(metrics, "content", exc)
        except (Refused, Unavailable) as exc:
            return _database("content", exc, started)
        _done("content", "accepted", started, delivery_id=opened.delivery_id)
        return answer(201, "staged", content_ref=reference)

    @app.post("/internal/v1/events", include_in_schema=False)
    async def events(carrier: Carrier, request: Request) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = open_carrier(verifier, carrier, "event.intake")
            row = await store.intake(opened, request.state.request_id)
        except env.EnvelopeRefused as exc:
            return refused(metrics, "intake", exc)
        except (Refused, Unavailable) as exc:
            return _database("intake", exc, started)
        _done("intake", row.outcome, started, delivery_id=opened.delivery_id, code=row.code)
        if row.outcome == "replayed":
            return answer(409, "replayed_delivery")
        return answer(202, row.outcome, reason=row.code)

    @app.post("/internal/v1/effects", include_in_schema=False)
    async def effects(carrier: Carrier) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = open_carrier(verifier, carrier, "job.dispatch", "engine.probe")
        except env.EnvelopeRefused as exc:
            return refused(metrics, "effect", exc)
        if opened.purpose == "engine.probe":
            # Proves the whole path (engine, workflow, signature) and does nothing else.
            _done("probe", "ok", started)
            return answer(200, "probe", nonce=env.body_of(opened, env.ProbeBody).nonce)
        body = env.body_of(opened, env.DispatchBody)
        who = {"delivery_id": opened.delivery_id, "job_id": body.job_id, "attempt": body.attempt}
        try:
            gate = await store.effect_begin(opened)
        except (Refused, Unavailable) as exc:
            return _database("effect", exc, started)
        if not gate.allowed:
            _done("effect", "refused", started, code=gate.code, **who)
            return answer(409, gate.code)
        # Committed as "sending". From here only an established outcome is recorded.
        sent = await provider.send(
            opened.account, gate.operation_key, body.attempt, gate.recipient_ref, gate.payload
        )
        try:
            state = await store.effect_finish(
                opened.issuer, body.job_id, body.attempt, sent.outcome, sent.code
            )
        except (Refused, Unavailable):
            # The effect may be real and is not recorded: the lease runs out and the outcome
            # is looked up. Never reported as done, never sent again on a guess.
            _done("effect", "unavailable", started, code="outcome_not_recorded", **who)
            return answer(503, "outcome_not_recorded")
        _done("effect", sent.outcome, started, code=sent.code, **who)
        return answer(200, sent.outcome, state=state)

    @app.post("/internal/v1/receipts", include_in_schema=False)
    async def receipts(carrier: Carrier) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = open_carrier(verifier, carrier, "receipt.record")
            row = await store.receipt(opened)
        except env.EnvelopeRefused as exc:
            return refused(metrics, "receipt", exc)
        except (Refused, Unavailable) as exc:
            return _database("receipt", exc, started)
        _done("receipt", row.outcome, started, delivery_id=opened.delivery_id, code=row.code)
        if row.outcome == "replayed":
            return answer(409, "replayed_delivery")
        return answer(202, row.outcome, reason=row.code)

    @app.post("/internal/v1/reconcile", include_in_schema=False)
    async def reconcile(carrier: Carrier) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = open_carrier(verifier, carrier, "job.reconcile")
        except env.EnvelopeRefused as exc:
            return refused(metrics, "reconcile", exc)
        body = env.body_of(opened, env.ReconcileBody)
        try:
            key = await store.operation_key(opened.issuer, body.job_id, body.attempt)
            if key is None:
                _done("reconcile", "ok", started, code="already_settled")
                return answer(200, "already_settled")
            finding = await provider.look_up(opened.account, key)
            state = await store.reconcile_finish(opened.issuer, body.job_id, body.attempt, finding)
        except (Refused, Unavailable) as exc:
            return _database("reconcile", exc, started)
        _done("reconcile", finding, started, job_id=body.job_id, attempt=body.attempt)
        return answer(200, finding, state=state)

    app.state.metrics = metrics
    return app
