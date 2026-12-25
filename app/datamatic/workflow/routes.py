"""Workflow health for signed-in employees: observation, and a separate right to replay.

Reads the ledger through the caller's own session, so scope is applied by the database before
anything is counted or listed. It never contacts the workflow engine: with the engine stopped
these routes answer as usual and say so. A replay only asks the database for one new audited
attempt; the worker does the rest.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.datamatic.errors import ErrorBody
from app.datamatic.identity.routes import (
    CSRF_HEADER,
    _audit_quietly,
    _error,
    _identity,
    _ok,
    _rid,
    _session,
    _unavailable,
)
from app.datamatic.identity.sessions import SessionContext, scoped
from app.datamatic.onboarding.catalogue import PROVIDERS
from app.datamatic.workflow import models as wm
from app.datamatic.workflow.reasons import REASONS, explain

logger = logging.getLogger("datamatic.workflow")

router = APIRouter(prefix="/api/v1/workflows")

NOT_YOURS = "This isn't available to you."
REFUSALS: dict[str, tuple[int, str, str]] = {
    "not_permitted": (403, "not_permitted", NOT_YOURS),
    "not_found": (403, "not_permitted", NOT_YOURS),
    "not_authenticated": (401, "session_ended", "Your session has ended. Sign in again."),
    "invalid_request": (422, "invalid_request", "The request was not valid."),
    "stale": (
        409,
        "stale",
        "This job changed since you opened it. Review its current state and try again.",
    ),
    "fresh_sign_in_required": (
        403,
        "fresh_sign_in_required",
        "A replay needs a sign-in from the last 15 minutes. Sign out, sign in again and retry.",
    ),
}
#: Only codes the replay itself may answer with; anything else is an unexpected failure.
BLOCKS = frozenset(REASONS)

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "No session, or the session has ended."},
    403: {"model": ErrorBody, "description": "Not available to this employee."},
    422: {"model": ErrorBody, "description": "Invalid request."},
    503: {"model": ErrorBody, "description": "Temporarily unavailable."},
}
REPLAY_ERRORS: dict[int | str, dict[str, Any]] = {
    **ERRORS,
    409: {"model": ErrorBody, "description": "Changed since it was read, or not replayable."},
}

COMPONENT_TITLES: dict[str, str] = {
    "worker": "Outbox worker",
    "service": "Workflow service",
    "gateway": "Provider gateway",
    "engine": "Workflow engine",
    "engine_database": "Engine database",
    "round_trip": "Round trip",
}
#: Reported for the engine's database while the engine itself cannot be asked about it.
UNSEEN = "engine_down"
FILTERS: dict[str, list[str] | None] = {
    "attention": ["blocked", "dead", "rejected", "failed", "unknown"],
    "waiting": ["queued", "leased", "sending"],
    "sent": ["accepted", "delivered"],
    "all": None,
}
TIMELINE: dict[str, str] = {
    "event_accepted": "Update received and stored",
    "event_revised": "Newer version of the update received",
    "older_revision": "Older version of the update received",
    "job_queued": "Approved answer queued",
    "attempt_started": "Attempt started",
    "effect_allowed": "Final checks passed; sending",
    "outcome_accepted": "Accepted by the provider",
    "outcome_rejected": "Rejected by the provider",
    "outcome_unknown": "Outcome unknown",
    "retry_scheduled": "Will be tried again",
    "job_dead": "Gave up after the last allowed attempt",
    "job_blocked": "Stopped before sending",
    "job_cancelled": "Cancelled before sending",
    "held_for_review": "Held for a person",
    "receipt_accepted": "Receipt: accepted",
    "receipt_delivered": "Receipt: delivered",
    "receipt_failed": "Receipt: could not be delivered",
    "replay_requested": "Replay requested",
}
NOTES: dict[str, str] = {
    "found_by_lookup": "Confirmed by asking the provider.",
    "settled_unknown": "This settled an unknown outcome.",
    "late": "It arrived late and was still recorded.",
    "already_known": "Recorded; it changed nothing.",
    "earlier_attempt": "It was about an earlier attempt; recorded, nothing changed.",
    "cause_fixed": "Reason given: the cause was fixed.",
    "provider_recovered": "Reason given: the provider recovered.",
    "access_restored": "Reason given: access or ownership was restored.",
    "operator_retry": "Reason given: operator retry.",
}


def _reason(code: str | None) -> wm.Reason | None:
    if code is None:
        return None
    title, detail = explain(code)
    return wm.Reason(code=code, title=title, detail=detail)


async def _refused(request: Request, ctx: SessionContext, code: str, action: str) -> JSONResponse:
    if code in REFUSALS:
        status, answer, message = REFUSALS[code]
    else:
        status, answer, message = 409, code, explain(code)[1]
    await _audit_quietly(
        request,
        action=action,
        resource_kind="workflow_job",
        result="denied",
        actor=ctx.employee_id,
        reason=code,
    )
    return _error(request, status, answer, message, ctx)


async def _viewer(request: Request) -> SessionContext | JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, SessionContext) and ctx.purpose != "company":
        return _error(request, 403, "not_permitted", NOT_YOURS, ctx)
    return ctx


async def _calls(
    request: Request,
    ctx: SessionContext,
    *calls: tuple[str, dict[str, Any]],
    action: str = "workflow.read",
) -> list[Sequence[Row[Any]]] | JSONResponse:
    """The calls in one scoped transaction, so they describe one moment."""
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            return [(await conn.execute(text(sql), params)).all() for sql, params in calls]
    except DBAPIError as exc:
        diag = getattr(getattr(exc, "orig", None), "diag", None)
        code = str(getattr(diag, "message_primary", None) or "")
        if code in REFUSALS or code in BLOCKS:
            return await _refused(request, ctx, code, action)
        logger.warning("workflow call failed", extra={"request_id": _rid(request)})
        return _unavailable(request)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)


SUMMARIES = {
    "running": "Everything answered the last check, including a signed round trip.",
    "degraded": "Work continues, but new provider updates cannot come in right now.",
    "outage": "Workflows are not running. Queued work is kept and continues when they return.",
    "stale": "Nothing has reported recently, so the present state is not known. The figures "
    "below come from Datamatic's own records and are current.",
    "not_installed": "The workflow runtime has never run in this installation.",
}


def runtime(rows: Sequence[Row[Any]]) -> wm.Runtime:
    """The overall state from what was last reported. Old reports never count as healthy."""
    components = [
        wm.RuntimeComponent(
            key=r.key,
            title=COMPONENT_TITLES[r.key],
            state="stale" if r.stale or r.code == UNSEEN else r.state,
            reason=_reason(r.code) if r.state == "down" else None,
            checked_at=r.checked_at,
            changed_at=r.changed_at,
            last_up_at=r.last_up_at,
        )
        for r in rows
    ]
    states: dict[str, str] = {c.key: c.state for c in components}
    if not components:
        state = "not_installed"
    elif states.get("worker") != "up":
        state = "stale"
    elif any(states.get(k) != "up" for k in ("engine", "engine_database", "service", "round_trip")):
        state = "outage"
    elif states.get("gateway") != "up":
        state = "degraded"
    else:
        state = "running"
    return wm.Runtime.model_validate(
        {
            "state": state,
            "summary": SUMMARIES[state],
            "last_checked_at": max((c.checked_at for c in components), default=None),
            "components": components,
        }
    )


def _job(r: Row[Any]) -> wm.WorkflowJob:
    return wm.WorkflowJob(
        job_id=str(r.job_id),
        state=r.state,
        reason=_reason(r.reason),
        version=r.version,
        attempts=r.attempts,
        max_attempts=r.max_attempts,
        outlet_key=r.outlet_key,
        outlet_name=r.outlet_name,
        timezone=r.timezone or "UTC",
        provider_label=PROVIDERS[r.provider],
        account_name=r.account_name,
        order_ref=r.order_ref,
        business_state=r.business_state,
        created_at=r.created_at,
        updated_at=r.updated_at,
        next_attempt_at=r.next_attempt_at,
        accepted_at=r.accepted_at,
        finished_at=r.finished_at,
        replay=wm.ReplayState(permitted=r.may_replay, blocked=_reason(r.replay_block)),
    )


@router.get(
    "/health",
    response_model=wm.WorkflowHealth,
    operation_id="getWorkflowHealth",
    summary="Workflow runtime, queue and connection eligibility within the viewer's scope",
    responses=ERRORS,
)
async def health(request: Request) -> JSONResponse:
    ctx = await _viewer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    found = await _calls(
        request,
        ctx,
        ("SELECT * FROM datamatic.workflow_overview()", {}),
        ("SELECT * FROM datamatic.workflow_runtime()", {}),
        ("SELECT * FROM datamatic.workflow_connections()", {}),
    )
    if isinstance(found, JSONResponse):
        return found
    (o,), parts, connections = found
    zones = o.timezones or []
    return _ok(
        wm.WorkflowHealth(
            as_of=datetime.now(UTC),
            timezone=zones[0] if len(zones) == 1 else "UTC",
            simulated=True,
            runtime=runtime(parts),
            queue=wm.QueueCounts(
                **{f: getattr(o, f) for f in wm.QueueCounts.model_fields}  # same names
            ),
            last_event_at=o.last_event_at,
            last_delivered_at=o.last_delivered_at,
            reviews=o.reviews,
            connections=[
                wm.WorkflowConnection(
                    connection_id=str(c.connection_id),
                    provider=c.provider,
                    provider_label=PROVIDERS[c.provider],
                    display_name=c.display_name,
                    usable=c.verdict == "usable_local",
                    reason=None if c.verdict == "usable_local" else _reason(c.verdict),
                )
                for c in connections
            ],
            may_replay=o.may_replay,
        ),
        ctx,
    )


@router.get(
    "/jobs",
    response_model=wm.WorkflowJobs,
    operation_id="getWorkflowJobs",
    summary="Workflow jobs within the viewer's scope, latest change first",
    responses=ERRORS,
)
async def jobs(
    request: Request,
    show: Annotated[wm.JobFilter, Query()] = "attention",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> JSONResponse:
    ctx = await _viewer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    found = await _calls(
        request,
        ctx,
        (
            "SELECT * FROM datamatic.workflow_jobs(CAST(:s AS text[]), NULL, :n)",
            {"s": FILTERS[show], "n": limit},
        ),
    )
    if isinstance(found, JSONResponse):
        return found
    rows = found[0]
    return _ok(
        wm.WorkflowJobs(
            as_of=datetime.now(UTC),
            jobs=[_job(r) for r in rows[:limit]],
            truncated=len(rows) > limit,
        ),
        ctx,
    )


def _entry(r: Row[Any]) -> wm.TimelineEntry:
    detail = None
    if r.code is not None:
        detail = NOTES.get(r.code) or explain(r.code)[1]
    return wm.TimelineEntry(
        at=r.at,
        title=TIMELINE.get(r.kind, "Recorded"),
        detail=detail,
        attempt=r.attempt,
        actor=r.actor,
    )


JobId = Annotated[uuid.UUID, Path()]


@router.get(
    "/jobs/{job_id}",
    response_model=wm.WorkflowJobDetail,
    operation_id="getWorkflowJob",
    summary="One job with its redacted timeline",
    responses=ERRORS,
)
async def job(request: Request, job_id: JobId) -> JSONResponse:
    ctx = await _viewer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    found = await _calls(
        request,
        ctx,
        # The timeline first: it refuses an unknown job and one out of scope the same way.
        ("SELECT * FROM datamatic.workflow_timeline(:j)", {"j": job_id}),
        ("SELECT * FROM datamatic.workflow_jobs(NULL, :j, 1)", {"j": job_id}),
    )
    if isinstance(found, JSONResponse):
        return found
    timeline, rows = found
    if not rows:
        return await _refused(request, ctx, "not_found", "workflow.read")
    return _ok(
        wm.WorkflowJobDetail(
            as_of=datetime.now(UTC), job=_job(rows[0]), timeline=[_entry(r) for r in timeline]
        ),
        ctx,
    )


@router.get(
    "/reviews",
    response_model=wm.WorkflowReviews,
    operation_id="getWorkflowReviews",
    summary="Messages held for review: what kind and why, never their content",
    responses=ERRORS,
)
async def reviews(
    request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> JSONResponse:
    ctx = await _viewer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    found = await _calls(
        request, ctx, ("SELECT * FROM datamatic.workflow_reviews(:n)", {"n": limit})
    )
    if isinstance(found, JSONResponse):
        return found
    rows = found[0]
    return _ok(
        wm.WorkflowReviews(
            as_of=datetime.now(UTC),
            reviews=[
                wm.WorkflowReview(
                    review_id=str(r.review_id),
                    direction=r.direction,
                    reason=_known(r.reason),
                    provider_label=PROVIDERS[r.provider],
                    account=r.account_name or f"Unregistered account ending {r.account_hint}",
                    seen=r.seen,
                    first_at=r.first_at,
                    last_at=r.last_at,
                )
                for r in rows[:limit]
            ],
            truncated=len(rows) > limit,
        ),
        ctx,
    )


def _known(code: str) -> wm.Reason:
    title, detail = explain(code)
    return wm.Reason(code=code, title=title, detail=detail)


@router.post(
    "/jobs/{job_id}/replay",
    response_model=wm.ReplayAccepted,
    operation_id="replayWorkflowJob",
    summary="Ask for one new, audited attempt on an existing job",
    responses=REPLAY_ERRORS,
)
async def replay(
    request: Request, job_id: JobId, body: Annotated[wm.ReplayRequest, Body()]
) -> JSONResponse:
    ctx = await _viewer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    if not _identity(request).sessions.csrf_ok(ctx, request.headers.get(CSRF_HEADER)):
        await _audit_quietly(
            request,
            action="workflow.job.replay",
            resource_kind="workflow_job",
            result="denied",
            actor=ctx.employee_id,
            reason="csrf",
        )
        return _error(request, 403, "csrf_failed", "This request could not be verified.", ctx)
    found = await _calls(
        request,
        ctx,
        (
            "SELECT * FROM datamatic.workflow_replay(:j, :v, :r, :c)",
            {"j": job_id, "v": body.expected_version, "r": body.reason, "c": _rid(request)},
        ),
        action="workflow.job.replay",
    )
    if isinstance(found, JSONResponse):
        return found
    done = found[0][0]
    return _ok(
        wm.ReplayAccepted(
            job_id=str(job_id), attempt=done.attempt, version=done.version, state="queued"
        ),
        ctx,
    )


WORKFLOW_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/workflows/health"),
        ("GET", "/api/v1/workflows/jobs"),
        ("GET", "/api/v1/workflows/jobs/{job_id}"),
        ("POST", "/api/v1/workflows/jobs/{job_id}/replay"),
        ("GET", "/api/v1/workflows/reviews"),
    }
)
