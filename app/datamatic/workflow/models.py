"""Public models for Workflow health (contract 2.1.0). Codes, counts, times and plain words.

Nothing here carries message content, contacts, provider identifiers, envelopes, engine
addresses or credentials.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

ComponentKey = Literal["worker", "service", "gateway", "engine", "engine_database", "round_trip"]
JobState = Literal[
    "queued",
    "leased",
    "sending",
    "accepted",
    "delivered",
    "failed",
    "rejected",
    "unknown",
    "blocked",
    "dead",
    "cancelled",
]
JobFilter = Literal["attention", "waiting", "sent", "all"]
ReplayReason = Literal["cause_fixed", "provider_recovered", "access_restored", "operator_retry"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Reason(Strict):
    code: str
    title: str
    detail: str


class RuntimeComponent(Strict):
    key: ComponentKey
    title: str
    #: What the last check found. ``stale``: not known now, because the check itself is old
    #: or, with a reason, because the part could not be asked.
    state: Literal["up", "down", "stale"]
    reason: Reason | None
    checked_at: datetime
    changed_at: datetime
    last_up_at: datetime | None


class Runtime(Strict):
    #: ``not_installed``: no worker has ever reported here. ``stale``: nothing has reported
    #: recently, so the present state is unknown.
    state: Literal["running", "degraded", "outage", "stale", "not_installed"]
    summary: str
    last_checked_at: datetime | None
    components: list[RuntimeComponent]


class QueueCounts(Strict):
    """Within the viewer's own scope. Zero is a counted zero, never a missing value."""

    waiting: int
    in_progress: int
    awaiting_approval: int
    blocked: int
    dead: int
    rejected: int
    failed: int
    unknown: int
    accepted: int
    delivered: int
    oldest_waiting_at: datetime | None
    next_attempt_at: datetime | None


class WorkflowConnection(Strict):
    connection_id: str
    provider: str
    provider_label: str
    display_name: str
    usable: bool
    reason: Reason | None


class WorkflowHealth(Strict):
    as_of: datetime
    #: The one time zone of the viewer's outlets, or UTC when there are several.
    timezone: str
    #: Always true in this phase: the only provider is a local simulation.
    simulated: Literal[True]
    runtime: Runtime
    queue: QueueCounts
    last_event_at: datetime | None
    last_delivered_at: datetime | None
    reviews: int
    connections: list[WorkflowConnection]
    may_replay: bool


class ReplayState(Strict):
    #: The viewer holds the replay right for this outlet.
    permitted: bool
    #: Why a replay would be refused now, for anyone. Null: it would be checked and queued.
    blocked: Reason | None


class WorkflowJob(Strict):
    job_id: str
    state: JobState
    reason: Reason | None
    version: int
    attempts: int
    max_attempts: int
    outlet_key: str
    outlet_name: str
    timezone: str
    provider_label: str
    account_name: str
    #: Only for someone who may read the outlet's orders or suppliers.
    order_ref: str | None
    #: Sending or delivery never closes the matter itself.
    business_state: Literal["open", "closed"]
    created_at: datetime
    updated_at: datetime
    next_attempt_at: datetime | None
    accepted_at: datetime | None
    finished_at: datetime | None
    replay: ReplayState


class WorkflowJobs(Strict):
    as_of: datetime
    jobs: list[WorkflowJob]
    truncated: bool


class TimelineEntry(Strict):
    at: datetime
    title: str
    detail: str | None
    attempt: int | None
    actor: Literal["service", "employee", "system"]


class WorkflowJobDetail(Strict):
    as_of: datetime
    job: WorkflowJob
    timeline: list[TimelineEntry]


class WorkflowReview(Strict):
    review_id: str
    direction: Literal["intake", "receipt"]
    reason: Reason
    provider_label: str
    #: The registered connection's name, or the last four characters of an unknown account.
    account: str
    seen: int
    first_at: datetime
    last_at: datetime


class WorkflowReviews(Strict):
    as_of: datetime
    reviews: list[WorkflowReview]
    truncated: bool


class ReplayRequest(Strict):
    expected_version: Annotated[int, Field(ge=1, le=1_000_000)]
    reason: ReplayReason
    confirm: Literal[True]


class ReplayAccepted(Strict):
    job_id: str
    attempt: int
    version: int
    state: Literal["queued"]
