"""Metrics, traces and log lines of the workflow processes.

Labels come from fixed sets: a step, an outcome, a state or a refusal code. No account, job,
event, employee, address or text is ever a label. Log lines carry the delivery ID, which is
random, works once and lets one message be followed from process to process.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterable

from opentelemetry import trace
from prometheus_client import Counter, Histogram
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from app.datamatic.observability import ApiMetrics

STEPS = frozenset(
    {"account", "content", "intake", "effect", "receipt", "reconcile", "probe", "dispatch"}
)
OUTCOMES = frozenset(
    {
        "accepted",
        "revised",
        "recorded",
        "duplicate",
        "replayed",
        "review",
        "applied",
        "refused",
        "rejected",
        "transient",
        "unknown",
        "unavailable",
        "handed_over",
        "absent",
        "unanswered",
        "ok",
    }
)
REFUSALS = frozenset(
    {
        "oversized",
        "malformed",
        "unsupported",
        "unknown_issuer",
        "invalid_signature",
        "wrong_audience",
        "wrong_purpose",
        "not_yet_valid",
        "expired",
        "identity_not_allowed",
    }
)
STEP_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0)

logger = logging.getLogger("datamatic.workflow")


def _known(value: str, known: frozenset[str]) -> str:
    return value if value in known else "other"


def note(event: str, **fields: object) -> None:
    """One structured line: codes, counts and random IDs, never content."""
    record = {"event": event, **{k: v for k, v in fields.items() if v is not None}}
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        record["trace_id"] = format(context.trace_id, "032x")
        record["span_id"] = format(context.span_id, "016x")
    logger.info(json.dumps(record, sort_keys=True, default=str))


class LedgerCollector(Collector):
    """The ledger's counts as the worker last read them, with their age.

    Nothing is reported before the first successful read, and a failed read leaves the age
    growing instead of repeating old numbers as current.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._stats: list[tuple[str, str, float]] = []
        self._read_at: float | None = None
        self._components: dict[str, bool] = {}

    def record(self, stats: list[tuple[str, str, float]]) -> None:
        with self._lock:
            self._stats, self._read_at = list(stats), self._clock()

    def component(self, key: str, up: bool) -> None:
        with self._lock:
            self._components[key] = up

    def collect(self) -> Iterable[Metric]:
        with self._lock:
            stats, read_at = list(self._stats), self._read_at
            components = dict(self._components)
        up = GaugeMetricFamily(
            "datamatic_workflow_component_up",
            "1 if the component answered the worker's last check, else 0.",
            labels=["component"],
        )
        for key in sorted(components):
            up.add_metric([key], 1.0 if components[key] else 0.0)
        yield up
        if read_at is None:
            return
        yield GaugeMetricFamily(
            "datamatic_workflow_ledger_age_seconds",
            "Seconds since the worker last read the ledger.",
            value=max(0.0, self._clock() - read_at),
        )
        jobs = GaugeMetricFamily(
            "datamatic_workflow_jobs", "Jobs in the ledger by state.", labels=["state"]
        )
        for name, label, value in stats:
            if name == "jobs":
                jobs.add_metric([label], value)
        yield jobs
        for name, metric, text in (
            (
                "oldest_waiting_seconds",
                "datamatic_workflow_oldest_waiting_seconds",
                "Age of the oldest job still waiting or in progress. Absent when none is.",
            ),
            (
                "reviews_open",
                "datamatic_workflow_reviews_open",
                "Messages held for review.",
            ),
            (
                "last_event_timestamp",
                "datamatic_workflow_last_event_timestamp_seconds",
                "When the last event arrived. Absent before the first.",
            ),
            (
                "last_delivered_timestamp",
                "datamatic_workflow_last_delivered_timestamp_seconds",
                "When the last delivery was confirmed. Absent before the first.",
            ),
        ):
            for key, _label, value in stats:
                if key == name:
                    yield GaugeMetricFamily(metric, text, value=value)


class WorkflowMetrics(ApiMetrics):
    """The process's own registry: its HTTP requests plus workflow steps."""

    def __init__(self, *, ledger: bool = False, process: bool = True) -> None:
        super().__init__(readiness=False, process=process)
        self.steps = Counter(
            "datamatic_workflow_steps",
            "Workflow steps by outcome.",
            ["step", "outcome"],
            registry=self.registry,
        )
        self.refusals = Counter(
            "datamatic_workflow_envelopes_refused",
            "Envelopes refused before any business processing, by reason.",
            ["reason"],
            registry=self.registry,
        )
        self.step_duration = Histogram(
            "datamatic_workflow_step_duration_seconds",
            "Duration of a workflow step in seconds.",
            ["step"],
            buckets=STEP_BUCKETS,
            registry=self.registry,
        )
        self.ledger: LedgerCollector | None = None
        if ledger:
            self.ledger = LedgerCollector()
            self.registry.register(self.ledger)

    def step(self, step: str, outcome: str, seconds: float | None = None) -> None:
        name = _known(step, STEPS)
        self.steps.labels(name, _known(outcome, OUTCOMES)).inc()
        if seconds is not None:
            self.step_duration.labels(name).observe(seconds)

    def refused(self, reason: str) -> None:
        self.refusals.labels(_known(reason, REFUSALS)).inc()
