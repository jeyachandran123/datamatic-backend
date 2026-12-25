"""What the private service and gateway share: bounded bodies, fixed answers, keys."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.datamatic.db.engine import read_secret
from app.datamatic.errors import install_error_handlers
from app.datamatic.observability import tracer_from, tracer_provider
from app.datamatic.request_context import RequestContextMiddleware, configure_logging
from app.datamatic.workflow.envelope import (
    MAX_CONTENT_ENVELOPE_BYTES,
    Envelope,
    EnvelopeRefused,
    Verifier,
)
from app.datamatic.workflow.settings import WorkflowSettings
from app.datamatic.workflow.telemetry import WorkflowMetrics, note

MAX_BODY_BYTES = MAX_CONTENT_ENVELOPE_BYTES + 1024

#: The status each envelope refusal is answered with.
REFUSAL_STATUS = {
    "oversized": 413,
    "malformed": 400,
    "unsupported": 400,
    "not_yet_valid": 401,
    "expired": 401,
    "unknown_issuer": 401,
    "invalid_signature": 401,
    "wrong_audience": 401,
    "wrong_purpose": 403,
    "identity_not_allowed": 403,
}


class Carrier(BaseModel):
    """All the engine ever sees: a version, a purpose and a sealed envelope."""

    model_config = ConfigDict(extra="forbid")

    v: Literal[1]
    purpose: Annotated[str, Field(max_length=40)]
    envelope: Annotated[str, Field(min_length=1, max_length=MAX_CONTENT_ENVELOPE_BYTES + 1)]


class BodyLimit:
    """Refuse a body over the limit before it is read into memory."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = dict(scope.get("headers", [])).get(b"content-length", b"0")
        if not declared.isdigit() or int(declared) > MAX_BODY_BYTES:
            await answer(413, "oversized")(scope, receive, send)
            return
        seen = 0

        async def bounded() -> Message:
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > MAX_BODY_BYTES:  # chunked, without a declared length
                return {"type": "http.disconnect"}
            return message

        await self.app(scope, bounded, send)


def answer(status: int, code: str, **fields: Any) -> JSONResponse:
    state = "ok" if status < 400 else "refused" if status < 500 else "error"
    return JSONResponse({"status": state, "code": code, **fields}, status_code=status)


def refused(metrics: WorkflowMetrics, step: str, exc: EnvelopeRefused) -> JSONResponse:
    metrics.refused(exc.code)
    metrics.step(step, "refused")
    note("envelope_refused", step=step, code=exc.code)
    return answer(REFUSAL_STATUS.get(exc.code, 400), exc.code)


def open_carrier(verifier: Verifier, carrier: Carrier, *purposes: str) -> Envelope:
    """The envelope, whose signed purpose must also be the one the carrier declared."""
    envelope = verifier.open(carrier.envelope, *purposes)
    if envelope.purpose != carrier.purpose:
        raise EnvelopeRefused("wrong_purpose")
    return envelope


def key_text(settings: WorkflowSettings, name: str) -> str:
    return read_secret(str(Path(settings.keys_dir) / name), name.replace("_", " "))


def client(timeout: float) -> httpx.AsyncClient:
    """Private peers only: no proxy or credentials from the environment, no redirects."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=3.0), trust_env=False, follow_redirects=False
    )


def code_in(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def private_app(
    settings: WorkflowSettings, name: str, metrics: WorkflowMetrics, lifespan: Any
) -> FastAPI:
    """An app with no documentation routes, bounded bodies and sanitised logs and spans."""
    configure_logging(settings.log_level)
    provider = tracer_provider(service=name)
    app = FastAPI(title=name, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(BodyLimit)
    app.add_middleware(
        RequestContextMiddleware, metrics=metrics, tracer=tracer_from(provider, name)
    )
    install_error_handlers(app)

    @app.get("/health/live", include_in_schema=False)
    async def live(_: Request) -> JSONResponse:
        return JSONResponse({"service": name, "status": "live"})

    return app
