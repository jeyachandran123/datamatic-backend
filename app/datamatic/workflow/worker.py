"""The outbox worker: ``python -m app.datamatic.workflow.worker``.

The only process that retries anything. Each turn it recovers leases that ran out, asks about
unknown outcomes that are due, and claims due jobs, but only while the runtime can take them:
with the engine, a workflow or the service down, jobs stay queued and use up no retries.

It reports what it last saw of every part. When the worker itself stops, those reports go
stale, which the health view shows as stale, never as healthy.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import signal
import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from sqlalchemy import Row

from app.datamatic.observability import start_private_listener, tracer_from, tracer_provider
from app.datamatic.request_context import configure_logging
from app.datamatic.workflow import envelope as env
from app.datamatic.workflow.http import client, code_in, key_text
from app.datamatic.workflow.settings import (
    DISPATCH_HOOK,
    HOOK_HEADER,
    WorkflowSettings,
    load_settings,
)
from app.datamatic.workflow.store import Refused, Store, Unavailable, create_workflow_engine
from app.datamatic.workflow.telemetry import WorkflowMetrics, note

#: A round trip speaks for no account; the envelope still names one, in the reserved form.
PROBE_ACCOUNT = "round-trip"


class Worker:
    def __init__(
        self,
        settings: WorkflowSettings,
        store: Store,
        signer: env.Signer,
        hook_token: str,
        http: httpx.AsyncClient,
        metrics: WorkflowMetrics,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.store = store
        self.signer = signer
        self.http = http
        self.metrics = metrics
        self._headers = {HOOK_HEADER: hook_token}
        self._clock = clock
        self._next_probe = 0.0
        self._next_round_trip = 0.0
        self._up: dict[str, bool] = {}
        self._tracer = tracer_from(
            tracer_provider(service="datamatic-workflow-worker"), "datamatic-workflow-worker"
        )

    @property
    def can_dispatch(self) -> bool:
        return all(self._up.get(k, False) for k in ("engine", "service", "round_trip"))

    # ── what the worker sees ────────────────────────────────────────────────────

    async def _status(self, url: str) -> tuple[bool, str | None]:
        try:
            response = await self.http.get(url, timeout=3.0)
        except httpx.HTTPError:
            return False, "unreachable"
        return (True, None) if response.status_code == 200 else (False, "part_not_ready")

    async def _report(self, key: str, up: bool, code: str | None) -> None:
        if self._up.get(key) != up:
            note("component", component=key, state="up" if up else "down", code=code)
        self._up[key] = up
        if self.metrics.ledger is not None:
            self.metrics.ledger.component(key, up)
        await self.store.component(self.settings.worker_id, key, up, code)

    async def _round_trip(self) -> tuple[bool, str | None]:
        """A signed question through the real Dispatch workflow and back."""
        nonce = secrets.token_hex(16)
        sealed = self.signer.sign(
            "engine.probe",
            env.ProbeBody(nonce=nonce),
            provider="whatsapp",
            account=PROBE_ACCOUNT,
            lifetime=30,
        )
        started = time.perf_counter()
        try:
            response = await self._hand_over("engine.probe", sealed)
        except httpx.HTTPError:
            self.metrics.step("probe", "unavailable")
            return False, "no_answer"
        body = code_in(response)
        if response.status_code == 200 and body.get("nonce") == nonce:
            self.metrics.step("probe", "ok", time.perf_counter() - started)
            return True, None
        self.metrics.step("probe", "refused")
        return False, "workflow_inactive" if response.status_code == 404 else "wrong_answer"

    async def probe(self) -> None:
        now = self._clock()
        if now < self._next_probe:
            return
        self._next_probe = now + self.settings.probe_seconds
        engine = self.settings.engine_url.rstrip("/")
        (up, code), (db_up, db_code), service, gateway = await asyncio.gather(
            self._status(f"{engine}/healthz"),
            self._status(f"{engine}/healthz/readiness"),
            self._status(self.settings.service_url.rstrip("/") + "/health/ready"),
            self._status(self.settings.gateway_url.rstrip("/") + "/health/live"),
        )
        recovered = up and db_up and not (self._up.get("engine") and self._up["engine_database"])
        await self._report("worker", True, None)
        await self._report("engine", up, code)
        # Only the engine can see its own database: while it is down, that is not known.
        await self._report("engine_database", db_up, db_code if up else "engine_down")
        await self._report("service", *service)
        await self._report("gateway", *gateway)
        if not (up and db_up and service[0]):
            await self._report("round_trip", False, "runtime_down")
            self._next_round_trip = 0.0
        elif recovered or not self._up.get("round_trip") or now >= self._next_round_trip:
            self._next_round_trip = now + self.settings.round_trip_seconds
            await self._report("round_trip", *await self._round_trip())
        if self.metrics.ledger is not None:
            self.metrics.ledger.record(await self.store.stats())

    # ── work ────────────────────────────────────────────────────────────────────

    async def _hand_over(self, purpose: str, sealed: str) -> httpx.Response:
        return await self.http.post(
            self.settings.engine_url.rstrip("/") + DISPATCH_HOOK,
            json={"v": 1, "purpose": purpose, "envelope": sealed},
            headers=self._headers,
        )

    async def dispatch(self, job: Row[Any]) -> None:
        started = time.perf_counter()
        who = {"job_id": job.job_id, "attempt": job.attempt, "delivery_id": job.delivery_id}
        sealed = self.signer.sign(
            "job.dispatch",
            env.DispatchBody(
                job_id=job.job_id, attempt=job.attempt, payload_sha256=job.payload_sha256
            ),
            provider=job.provider,
            account=job.account_key,
            connection_revision=job.connection_revision,
            # Useless once the lease is over.
            lifetime=max(1, int(job.lease_until.timestamp() - time.time())),
            delivery_id=uuid.UUID(str(job.delivery_id)),
        )
        code = "engine_failed"
        with self._tracer.start_as_current_span("workflow.dispatch", record_exception=False):
            try:
                response = await self._hand_over("job.dispatch", sealed)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                code = "engine_unavailable"
            except httpx.HTTPError:
                code = "engine_no_answer"
            else:
                body = code_in(response)
                if response.status_code < 500 and body.get("status") in ("ok", "refused"):
                    # The service recorded the result, or the reason nothing happened.
                    self.metrics.step("dispatch", "handed_over", time.perf_counter() - started)
                    note("dispatch", outcome="handed_over", code=body.get("code"), **who)
                    return
            # Only a job whose effect was never allowed goes back to the queue. If it was
            # allowed, this changes nothing: the lease runs out and the outcome is looked up.
            self._next_probe = 0.0
            state = await self.store.release(self.settings.worker_id, job.job_id, job.attempt, code)
            self.metrics.step("dispatch", "unavailable", time.perf_counter() - started)
            note("dispatch", outcome="unavailable", code=code, state=state, **who)

    async def reconcile(self, job: Row[Any]) -> None:
        sealed = self.signer.sign(
            "job.reconcile",
            env.ReconcileBody(job_id=job.job_id, attempt=job.attempt),
            provider=job.provider,
            account=job.account_key,
            connection_revision=job.connection_revision,
            lifetime=30,
        )
        with (
            self._tracer.start_as_current_span("workflow.reconcile", record_exception=False),
            contextlib.suppress(httpx.HTTPError),
        ):
            # Unanswered: it is due again later.
            await self.http.post(
                self.settings.service_url.rstrip("/") + "/internal/v1/reconcile",
                json={"v": 1, "purpose": "job.reconcile", "envelope": sealed},
            )

    async def turn(self) -> None:
        """One pass. A database outage ends the pass; nothing is assumed about the work."""
        await self.probe()
        requeued, uncertain = await self.store.recover(self.settings.worker_id)
        if requeued or uncertain:
            note("recovered", requeued=requeued, uncertain=uncertain)
        limit = self.settings.concurrency
        if self._up.get("service"):
            due = await self.store.reconcile_due(self.settings.worker_id, limit)
            await asyncio.gather(*(self.reconcile(j) for j in due))
        if self.can_dispatch:
            jobs = await self.store.claim(self.settings.worker_id, limit)
            await asyncio.gather(*(self.dispatch(j) for j in jobs))
            if len(jobs) == limit:  # more may be waiting: drain without pausing
                return
        await asyncio.sleep(self.settings.tick_seconds)

    async def run(self, stop: asyncio.Event) -> None:
        note("worker_started")
        while not stop.is_set():
            try:
                await self.turn()
            except (Refused, Unavailable):
                self._next_probe = 0.0
                self.metrics.step("dispatch", "unavailable")
                note("database_unavailable")
                await asyncio.sleep(max(1.0, self.settings.tick_seconds))
        note("worker_stopped")


async def main() -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    metrics = WorkflowMetrics(ledger=True)
    store = Store(create_workflow_engine(settings, "datamatic-workflow-worker"))
    http = client(settings.engine_timeout_seconds)
    signer = env.Signer(
        env.DISPATCH, env.load_key(key_text(settings, "wf_dispatch_key"), env.DISPATCH)
    )
    worker = Worker(settings, store, signer, key_text(settings, "wf_dispatch_hook"), http, metrics)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGINT"):
        with contextlib.suppress(NotImplementedError, AttributeError):
            loop.add_signal_handler(getattr(signal, name), stop.set)
    close = (
        start_private_listener(metrics, settings.metrics_host, settings.metrics_port)
        if settings.metrics_port
        else None
    )
    try:
        await worker.run(stop)
    finally:
        await http.aclose()
        await store.engine.dispose()
        if close is not None:
            close()


if __name__ == "__main__":
    asyncio.run(main())
