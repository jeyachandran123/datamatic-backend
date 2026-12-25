"""Request IDs and the sanitised access log.

Every response carries an ``X-Request-ID`` that this API generated. A client's
own ``X-Request-ID`` is ignored, never reflected: an ID that appears in our logs
is always one we issued. The access log records the ID, method, route template,
status and duration only. Raw paths, query strings, bodies, headers, client
addresses, email addresses and tokens are never written.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

if TYPE_CHECKING:  # imported only when metrics or tracing are configured
    from opentelemetry.trace import Span, Tracer

    from app.datamatic.observability import ApiMetrics

REQUEST_ID_HEADER = "x-request-id"
ACCESS_LOGGER = "datamatic.access"
#: Methods logged as themselves; anything else is logged as OTHER.
LOGGED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

logger = logging.getLogger(ACCESS_LOGGER)


def new_request_id() -> str:
    """A fresh, unguessable ID: 32 lowercase hex characters."""
    return uuid.uuid4().hex


def route_template(scope: Scope) -> str:
    """The matched route's template, e.g. ``/health/live``; ``unmatched`` otherwise.

    The template never contains a caller's data, unlike the raw path.
    """
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else "unmatched"


class RequestContextMiddleware:
    """Pure ASGI middleware: issue the ID, stamp the response, log one line.

    With ``metrics`` it also counts the request (method, route template, status class),
    times it and tracks requests in flight. With ``tracer`` it opens one server span per
    request, named by method and route template, and adds the span's IDs to the log line.
    Neither ever records a raw path, query, header or body.
    """

    def __init__(
        self, app: ASGIApp, metrics: ApiMetrics | None = None, tracer: Tracer | None = None
    ) -> None:
        self.app = app
        self.metrics = metrics
        self.tracer = tracer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", ""))
        method = method if method in LOGGED_METHODS else "OTHER"
        if self.tracer is None:
            await self._handle(scope, receive, send, method, None)
            return
        from opentelemetry.trace import SpanKind

        # A new root span: a caller's traceparent is never trusted or continued.
        with self.tracer.start_as_current_span(
            f"{method} request",
            kind=SpanKind.SERVER,
            attributes={"http.request.method": method},
            # Exception text can hold paths or values: it never becomes a span event.
            record_exception=False,
        ) as span:
            await self._handle(scope, receive, send, method, span)

    async def _handle(
        self, scope: Scope, receive: Receive, send: Send, method: str, span: Span | None
    ) -> None:
        request_id = new_request_id()
        scope.setdefault("state", {})["request_id"] = request_id
        started = time.perf_counter()
        status = 500
        response_started = False
        if self.metrics is not None:
            self.metrics.in_flight.inc()

        async def send_with_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = int(message["status"])
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != REQUEST_ID_HEADER.encode()
                ]
                headers.append((REQUEST_ID_HEADER.encode(), request_id.encode()))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception as exc:  # noqa: BLE001 - answered here so the reply keeps its ID
            logger.error(
                json.dumps(
                    {
                        "event": "unhandled_error",
                        "request_id": request_id,
                        "error": type(exc).__name__,
                    },
                    sort_keys=True,
                )
            )
            if response_started:
                raise
            body = json.dumps(
                {
                    "status": "error",
                    "code": "internal_error",
                    "message": "An unexpected error occurred.",
                    "request_id": request_id,
                }
            ).encode()
            await send_with_id(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
        finally:
            seconds = time.perf_counter() - started
            route = route_template(scope)
            trace: dict[str, str] = {}
            if span is not None:
                span.update_name(f"{method} {route}")
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status)
                if status >= 500:
                    from opentelemetry.trace import StatusCode

                    span.set_status(StatusCode.ERROR)
                context = span.get_span_context()
                if context.is_valid:
                    trace = {
                        "trace_id": format(context.trace_id, "032x"),
                        "span_id": format(context.span_id, "016x"),
                    }
            log_request(
                request_id=request_id,
                method=method,
                route=route,
                status=status,
                duration_ms=seconds * 1000,
                **trace,
            )
            if self.metrics is not None:
                with contextlib.suppress(Exception):  # telemetry must never fail a request
                    self.metrics.observe(method=method, route=route, status=status, seconds=seconds)
                self.metrics.in_flight.dec()


def log_request(
    *,
    request_id: str,
    method: str,
    route: str,
    status: int,
    duration_ms: float,
    trace_id: str | None = None,
    span_id: str | None = None,
) -> None:
    record: dict[str, Any] = {
        "event": "request",
        "request_id": request_id,
        "method": method,
        "route": route,
        "status": status,
        "duration_ms": round(duration_ms, 1),
    }
    if trace_id and span_id:
        record.update(trace_id=trace_id, span_id=span_id)
    logger.info(json.dumps(record, sort_keys=True))


class JsonLineFormatter(logging.Formatter):
    """One JSON object per line. The message is already sanitised by its caller."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        try:
            payload = json.loads(message)
            if not isinstance(payload, dict):
                payload = {"message": message}
        except ValueError:
            payload = {"message": message}
        payload.setdefault("level", record.levelname)
        payload.setdefault("logger", record.name)
        return json.dumps(payload, sort_keys=True)


def configure_logging(level: str) -> None:
    """Send Datamatic's own loggers to stderr as JSON lines. Idempotent."""
    root = logging.getLogger("datamatic")
    root.setLevel(level)
    if not any(getattr(h, "_datamatic", False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLineFormatter())
        handler._datamatic = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    root.propagate = False
