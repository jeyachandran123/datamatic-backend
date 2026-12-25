"""The provider's one authenticated entry into the workflow runtime.

Started with ``uvicorn app.datamatic.workflow.gateway:create_gateway --factory``. It verifies
the provider's signature, keeps free text away from the engine (staged directly with the
service, by reference), signs a minimal envelope and hands it to a fixed webhook. It answers
the provider with success only when the service said the message is stored; anything else is a
503, so the provider keeps it and sends it again. It has no database credentials.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.datamatic.observability import start_private_listener
from app.datamatic.workflow import envelope as env
from app.datamatic.workflow.http import (
    MAX_BODY_BYTES,
    answer,
    client,
    code_in,
    key_text,
    private_app,
    refused,
)
from app.datamatic.workflow.settings import (
    HOOK_HEADER,
    INTAKE_HOOK,
    RECEIPTS_HOOK,
    WorkflowSettings,
    load_settings,
)
from app.datamatic.workflow.telemetry import WorkflowMetrics, note

#: What the service says once a message is stored (or was already): safe to acknowledge.
STORED = frozenset({"accepted", "revised", "recorded", "duplicate", "review", "applied"})


class Inbound(BaseModel):
    model_config = ConfigDict(extra="forbid")

    envelope: Annotated[str, Field(min_length=1, max_length=MAX_BODY_BYTES)]


class NotHandedOver(Exception):
    """The message is not stored. The provider must keep it."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def create_gateway(
    settings: WorkflowSettings | None = None,
    *,
    verifier: env.Verifier | None = None,
    signers: dict[str, env.Signer] | None = None,
    hook_tokens: dict[str, str] | None = None,
    http: httpx.AsyncClient | None = None,
    metrics: WorkflowMetrics | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    metrics = metrics or WorkflowMetrics()
    verifier = verifier or env.Verifier(
        env.GATEWAY,
        {env.PROVIDER: env.load_key(key_text(settings, "wf_provider_public"), env.PROVIDER)},
    )
    signers = signers or {
        issuer: env.Signer(issuer, env.load_key(key_text(settings, name), issuer))
        for issuer, name in ((env.INTAKE, "wf_intake_key"), (env.RECEIPTS, "wf_receipts_key"))
    }
    tokens = hook_tokens or {
        INTAKE_HOOK: key_text(settings, "wf_intake_hook"),
        RECEIPTS_HOOK: key_text(settings, "wf_receipts_hook"),
    }
    peer = http or client(settings.engine_timeout_seconds)
    intake, receipts = signers[env.INTAKE], signers[env.RECEIPTS]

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
            await peer.aclose()
            if stop is not None:
                stop()

    app = private_app(settings, "datamatic-workflow-gateway", metrics, lifespan)

    async def _post(url: str, purpose: str, sealed: str, headers: dict[str, str]) -> Any:
        try:
            response = await peer.post(
                url, json={"v": 1, "purpose": purpose, "envelope": sealed}, headers=headers
            )
        except httpx.HTTPError:
            raise NotHandedOver("peer_unavailable") from None
        body = code_in(response)
        if response.status_code >= 500 or not isinstance(body.get("code"), str):
            raise NotHandedOver("peer_failed")
        return response.status_code, body

    async def _direct(path: str, purpose: str, sealed: str) -> dict[str, Any]:
        status, body = await _post(settings.service_url.rstrip("/") + path, purpose, sealed, {})
        if status >= 400:
            raise NotHandedOver("peer_refused")
        return dict(body)

    async def _engine(hook: str, purpose: str, sealed: str) -> dict[str, Any]:
        status, body = await _post(
            settings.engine_url.rstrip("/") + hook, purpose, sealed, {HOOK_HEADER: tokens[hook]}
        )
        if status >= 400 or body["code"] not in STORED:
            raise NotHandedOver("not_stored")
        return dict(body)

    def _not_stored(step: str, exc: NotHandedOver, started: float) -> JSONResponse:
        metrics.step(step, "unavailable", time.perf_counter() - started)
        note("step", step=step, outcome="unavailable", code=exc.code)
        return answer(503, "try_again")

    @app.post("/provider/v1/updates", include_in_schema=False)
    async def updates(inbound: Inbound) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = verifier.open(inbound.envelope, "provider.update")
        except env.EnvelopeRefused as exc:
            return refused(metrics, "intake", exc)
        update = env.body_of(opened, env.ProviderUpdate)
        provider, account = opened.provider, opened.account
        try:
            known = await _direct(
                "/internal/v1/accounts/resolve",
                "account.resolve",
                intake.sign(
                    "account.resolve", env.AccountBody(), provider=provider, account=account
                ),
            )
            reference = None
            if update.text is not None:
                staged = await _direct(
                    "/internal/v1/content",
                    "content.stage",
                    intake.sign(
                        "content.stage",
                        env.ContentBody(external_id=update.external_id, text=update.text),
                        provider=provider,
                        account=account,
                    ),
                )
                reference = str(staged.get("content_ref"))
            sealed = intake.sign(
                "event.intake",
                env.EventBody(
                    kind=update.kind,
                    external_id=update.external_id,
                    revision=update.revision,
                    order_ref=update.order_ref,
                    sender_ref=update.sender_ref,
                    fields=update.fields,
                    content_ref=reference,
                    occurred_at=update.occurred_at,
                ),
                connection_revision=known.get("connection_revision"),
                provider=provider,
                account=account,
            )
            stored = await _engine(INTAKE_HOOK, "event.intake", sealed)
        except NotHandedOver as exc:
            return _not_stored("intake", exc, started)
        metrics.step("intake", stored["code"], time.perf_counter() - started)
        note("step", step="intake", outcome=stored["code"])
        return answer(202, stored["code"])

    @app.post("/provider/v1/receipts", include_in_schema=False)
    async def provider_receipts(inbound: Inbound) -> JSONResponse:
        started = time.perf_counter()
        try:
            opened = verifier.open(inbound.envelope, "provider.receipt")
        except env.EnvelopeRefused as exc:
            return refused(metrics, "receipt", exc)
        try:
            sealed = receipts.sign(
                "receipt.record",
                env.body_of(opened, env.ReceiptBody),
                provider=opened.provider,
                account=opened.account,
            )
            stored = await _engine(RECEIPTS_HOOK, "receipt.record", sealed)
        except NotHandedOver as exc:
            return _not_stored("receipt", exc, started)
        metrics.step("receipt", stored["code"], time.perf_counter() - started)
        note("step", step="receipt", outcome=stored["code"])
        return answer(202, stored["code"])

    app.state.metrics = metrics
    return app
