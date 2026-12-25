"""Private metrics and local tracing (DM-02).

Imported only when data mode, a metrics port or tracing is configured; the
standalone process never imports it (tests_datamatic/test_factory.py).

Metrics
    One process, one registry (no multiprocess mode: the API runs one worker).
    Labels are bounded: method (a fixed set, else ``OTHER``), route *template*
    (else ``unmatched``) and status class. No ID, path, query, user or value
    is ever a label. Scrapes go to a separate private listener, so they are not
    counted as API traffic. Readiness is reported honestly: before the first
    check there is no ``datamatic_database_ready`` sample at all, and the age
    of the last check is exported so a dashboard can call it stale.

Tracing
    A local OpenTelemetry tracer provider with no exporter and no collector.
    Spans exist so log lines can carry ``trace_id``/``span_id``; tests attach an
    in-memory exporter. Incoming ``traceparent`` headers are never trusted.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import Tracer
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.process_collector import ProcessCollector
from prometheus_client.registry import Collector

KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
#: Every readiness outcome. A fixed set, so it is a safe label.
READINESS_OUTCOMES = (
    "ready",
    "timeout",
    "pool_exhausted",
    "unavailable",
    "schema_missing",
    "schema_outdated",
    "vector_missing",
    "failed",
)
DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 2.5, 5.0)


def bounded_method(method: str) -> str:
    return method if method in KNOWN_METHODS else "OTHER"


def status_class(status: int) -> str:
    return f"{status // 100}xx" if 100 <= status <= 599 else "other"


@dataclass
class _ReadinessState:
    outcome: str | None = None
    checked_at: float | None = None
    duration_seconds: float | None = None


class ReadinessCollector(Collector):
    """Database readiness as the last *completed* check saw it, never assumed."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._state = _ReadinessState()
        self._counts = dict.fromkeys(READINESS_OUTCOMES, 0)

    def record(self, outcome: str, duration_seconds: float) -> None:
        if outcome not in self._counts:
            outcome = "failed"
        with self._lock:
            self._state = _ReadinessState(outcome, self._clock(), duration_seconds)
            self._counts[outcome] += 1

    def collect(self) -> Iterable[Metric]:
        with self._lock:
            state, counts = self._state, dict(self._counts)
        phase = (
            "unknown"
            if state.outcome is None
            else "ready" if state.outcome == "ready" else "not_ready"
        )
        one_hot = GaugeMetricFamily(
            "datamatic_database_readiness_state",
            "Readiness as last checked: unknown before the first check.",
            labels=["state"],
        )
        for name in ("unknown", "ready", "not_ready"):
            one_hot.add_metric([name], 1.0 if name == phase else 0.0)
        yield one_hot
        checks = CounterMetricFamily(
            "datamatic_database_readiness_checks",
            "Completed readiness checks by outcome.",
            labels=["outcome"],
        )
        for name in READINESS_OUTCOMES:
            checks.add_metric([name], float(counts[name]))
        yield checks
        if state.checked_at is None or state.duration_seconds is None:
            return  # no sample rather than a made-up 0
        yield GaugeMetricFamily(
            "datamatic_database_ready",
            "1 if the last completed readiness check passed, else 0. Absent until one completes.",
            value=1.0 if state.outcome == "ready" else 0.0,
        )
        yield GaugeMetricFamily(
            "datamatic_database_readiness_age_seconds",
            "Seconds since the last completed readiness check.",
            value=max(0.0, self._clock() - state.checked_at),
        )
        yield GaugeMetricFamily(
            "datamatic_database_readiness_duration_seconds",
            "Duration of the last completed readiness check.",
            value=state.duration_seconds,
        )


class ApiMetrics:
    """The API's own registry. Nothing registers on prometheus_client's global one."""

    def __init__(self, *, readiness: bool, process: bool = True) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self.requests = Counter(
            "datamatic_http_requests",
            "HTTP requests served by the API (scrapes excluded).",
            ["method", "route", "status_class"],
            registry=self.registry,
        )
        self.duration = Histogram(
            "datamatic_http_request_duration_seconds",
            "HTTP request duration in seconds.",
            ["method", "route"],
            buckets=DURATION_BUCKETS,
            registry=self.registry,
        )
        self.in_flight = Gauge(
            "datamatic_http_requests_in_flight",
            "HTTP requests being served now (scrapes excluded).",
            registry=self.registry,
        )
        self.readiness: ReadinessCollector | None = None
        if readiness:
            self.readiness = ReadinessCollector()
            self.registry.register(self.readiness)
        if process:
            ProcessCollector(registry=self.registry)

    def observe(self, *, method: str, route: str, status: int, seconds: float) -> None:
        verb = bounded_method(method)
        self.requests.labels(verb, route, status_class(status)).inc()
        self.duration.labels(verb, route).observe(seconds)


class MetricsListenerError(RuntimeError):
    """The private listener cannot start. The message holds no configured value."""


def _private_address(host: str) -> str:
    """Resolve the listener host to one concrete address; never a wildcard."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        raise MetricsListenerError("The metrics listener host cannot be resolved.") from None
    for *_, sockaddr in infos:
        address = str(sockaddr[0])
        if not ipaddress.ip_address(address).is_unspecified:
            return address
    raise MetricsListenerError("The metrics listener must bind one private address.")


def start_private_listener(metrics: ApiMetrics, host: str, port: int) -> Callable[[], None]:
    """Serve the registry on its own port. Returns a function that stops it."""
    address = _private_address(host)
    server, thread = start_http_server(port, addr=address, registry=metrics.registry)

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    return stop


def tracer_provider(
    exporter: SpanExporter | None = None, *, service: str = "datamatic-api"
) -> TracerProvider:
    """A local provider. Without an exporter, spans go nowhere but still carry IDs."""
    provider = TracerProvider(
        resource=Resource({"service.name": service}),
        sampler=ALWAYS_ON,
    )
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider


def tracer_from(provider: TracerProvider, name: str = "datamatic-api") -> Tracer:
    return provider.get_tracer(name)
