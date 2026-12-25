"""Onboarding API: claim, organisation, people and access, source mappings, connections.

Every route resolves the session first. Writes also need the session's CSRF token. The
database functions decide authority (against the caller's own session, never a parameter),
write the change and its audit record in one transaction, and refuse with a fixed code; this
module maps each code to one fixed answer. An unknown record and one outside the caller's
scope get the same 403. Nothing here contacts a provider.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from datetime import time
from typing import Annotated, Any, Literal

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
from app.datamatic.onboarding import mapping_csv as mc
from app.datamatic.onboarding import models as om
from app.datamatic.onboarding.catalogue import (
    LIVE_UNAVAILABLE,
    OPERATION_LABELS,
    OPERATIONS,
    PROVIDER_CAPABILITY,
    PROVIDERS,
    ROLES,
    SETUP_CAPABILITIES,
)
from app.datamatic.onboarding.credentials import CredentialAdapter, NoCredentialStore

logger = logging.getLogger("datamatic.onboarding")

router = APIRouter(prefix="/api/v1/setup")

StepState = Literal["complete", "incomplete", "attention", "not_yours"]
Viewer = Literal["setup", "administrator", "contributor"]
Coverage = Literal["complete", "incomplete", "no_records"]

#: Database refusal codes and the one answer each gets.
REFUSALS: dict[str, tuple[int, str, str]] = {
    "not_permitted": (403, "not_permitted", "This isn't available to you."),
    "self_change": (403, "not_permitted", "This isn't available to you."),
    "not_found": (403, "not_permitted", "This isn't available to you."),
    "not_authenticated": (401, "session_ended", "Your session has ended. Sign in again."),
    "invalid_request": (422, "invalid_request", "The request was not valid."),
    "invalid_parentage": (
        422,
        "invalid_parentage",
        "That combination of parent records isn't allowed for this kind of record.",
    ),
    "invalid_timezone": (422, "invalid_timezone", "Choose a recognised time zone."),
    "stale": (
        409,
        "stale",
        "Someone saved a newer version. Review the latest version and try again.",
    ),
    "conflict": (409, "conflict", "This conflicts with an existing record."),
    "already_claimed": (
        409,
        "already_claimed",
        "Setup has already been claimed for this installation.",
    ),
    "designation_invalid": (403, "setup_not_available", "Setup isn't available to you."),
    "designation_expired": (
        403,
        "setup_not_available",
        "Your setup designation has expired. Ask the operator for a new one.",
    ),
    "mfa_required": (
        401,
        "mfa_required",
        "Setup needs a sign-in with a second factor. Sign in again.",
    ),
    "ownership_unresolved": (
        409,
        "ownership_unresolved",
        "Assign an active, accountable owner before activating this record.",
    ),
    "owner_inactive": (422, "owner_inactive", "Choose an active employee as the owner."),
    "last_administrator": (
        409,
        "last_administrator",
        "This would leave the company without an active administrator.",
    ),
    "target_inactive": (
        422,
        "target_inactive",
        "Access can only be given to an active employee.",
    ),
    "preview_expired": (
        409,
        "preview_expired",
        "This preview has expired. Preview the file again.",
    ),
    "credential_not_approved": (
        422,
        "credential_not_approved",
        "Choose an approved credential reference for this provider and account.",
    ),
    "credential_missing": (
        409,
        "credential_missing",
        "Attach an approved credential reference before running a local check.",
    ),
    "connection_revoked": (
        409,
        "connection_revoked",
        "This connection has been revoked. Register the account again to use it.",
    ),
    "not_ready_for_check": (
        409,
        "not_ready_for_check",
        "Finish mapping this connection (or enable it) before running a local check.",
    ),
    # One answer for every reason (unknown, restricted, disabled, out of scope, forged or
    # from an earlier scope): it never says whether a person exists.
    "owner_not_eligible": (
        422,
        "owner_not_eligible",
        "Choose the owner again from the list for this connection's current scope.",
    ),
    "owner_review": (
        409,
        "owner_review",
        "Choose an eligible owner. The current owner's access no longer covers this "
        "connection's scope, so checks, readiness, enabling and use wait.",
    ),
    "owner_required": (
        409,
        "owner_required",
        "Choose an eligible owner. A connection without an accountable owner cannot be "
        "checked, made ready, enabled or used.",
    ),
    "rate_limited": (
        429,
        "rate_limited",
        "Too many searches in a short time. Wait a minute and try again.",
    ),
}

FILE_ERRORS: dict[str, str] = {
    "file_too_large": "The file is larger than 32 KB.",
    "not_text": "The file is not plain text.",
    "malformed_csv": "The file is not valid CSV.",
    "empty_file": "The file is empty.",
    "unexpected_header": "The first line must be the documented header.",
    "no_rows": "The file has a header but no rows.",
    "too_many_rows": "The file has more than 200 rows.",
}

FAILURES: dict[str, str] = {
    "revoked": "Revoked. The binding has ended.",
    "authorisation_expired": "The test authorisation has expired. Reauthorise the connection.",
    "credential_store_unavailable": "The credential store could not be reached.",
    "local_check_failed": "The local check could not resolve the credential reference.",
}

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "No session, or the session has ended."},
    403: {"model": ErrorBody, "description": "Not available to this employee."},
    409: {"model": ErrorBody, "description": "Conflict, stale revision or refused state."},
    422: {"model": ErrorBody, "description": "Invalid request."},
    503: {"model": ErrorBody, "description": "Temporarily unavailable."},
}
#: The people lookups are bounded per person, purpose and minute (0006).
LOOKUP_ERRORS: dict[int | str, dict[str, Any]] = {
    **ERRORS,
    429: {"model": ErrorBody, "description": "Too many searches; wait a minute."},
}


def _code(exc: DBAPIError) -> str | None:
    diag = getattr(getattr(exc, "orig", None), "diag", None)
    message = getattr(diag, "message_primary", None)
    return str(message) if message in REFUSALS else None


async def _refused(
    request: Request, ctx: SessionContext, code: str, action: str, resource: str
) -> JSONResponse:
    status, answer, message = REFUSALS[code]
    await _audit_quietly(
        request,
        action=action,
        resource_kind=resource,
        result="denied",
        actor=ctx.employee_id,
        reason=code,
    )
    return _error(request, status, answer, message, ctx)


async def _company(request: Request) -> SessionContext | JSONResponse:
    """A company session (not a setup session)."""
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    if ctx.purpose != "company":
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    return ctx


async def _writer(request: Request, *, setup: bool = False) -> SessionContext | JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    if not _identity(request).sessions.csrf_ok(ctx, request.headers.get(CSRF_HEADER)):
        await _audit_quietly(
            request,
            action="setup.change",
            resource_kind="setup",
            result="denied",
            actor=ctx.employee_id,
            reason="csrf",
        )
        return _error(request, 403, "csrf_failed", "This request could not be verified.", ctx)
    if (ctx.purpose == "setup") != setup:
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    return ctx


async def _rows(
    request: Request,
    ctx: SessionContext,
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    action: str,
    resource: str,
) -> Sequence[Row[Any]] | JSONResponse:
    """Run one function call in the caller's scoped transaction (committed on success)."""
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            rows = (await conn.execute(text(sql), params or {})).all()
    except DBAPIError as exc:
        code = _code(exc)
        if code is None:
            logger.warning("setup call failed", extra={"request_id": _rid(request)})
            return _unavailable(request)
        return await _refused(request, ctx, code, action, resource)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    return rows


async def _capabilities(request: Request, ctx: SessionContext) -> set[str] | JSONResponse:
    rows = await _rows(
        request,
        ctx,
        "SELECT DISTINCT capability FROM datamatic.access_grant WHERE revoked_at IS NULL"
        " AND valid_from <= now() AND (valid_until IS NULL OR now() < valid_until)",
        action="setup.read",
        resource="setup",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return {r.capability for r in rows}


async def _still_holds(request: Request, ctx: SessionContext, capability: str) -> bool | None:
    """Access *now*, after the release gate: None means unavailable."""
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            await conn.execute(text("SET LOCAL lock_timeout = '15s'"))
            await conn.execute(text("SET LOCAL statement_timeout = '20s'"))
            await conn.execute(text("SELECT datamatic.release_gate()"))
            held = (
                await conn.execute(text("SELECT datamatic.holds_anywhere(:c)"), {"c": capability})
            ).scalar()
    except (SQLAlchemyError, OSError):
        return None
    return bool(held)


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _hhmm(value: str | None) -> time | None:
    return time.fromisoformat(value) if value else None


def _show_time(value: time | None) -> str | None:
    return value.strftime("%H:%M") if value else None


# ── status and the claim ─────────────────────────────────────────────────────────


def _step(
    step_id: om.StepId,
    title: str,
    items: list[om.SetupItem],
    *,
    next_owner: str | None,
    empty: str,
    mine: bool = True,
    saved: str = "Saved. Nothing needs attention here.",
) -> om.SetupStep:
    if not mine:
        return om.SetupStep(
            id=step_id,
            title=title,
            state="not_yours",
            summary=empty,
            next_owner=next_owner,
            # Items are worked out from what this viewer can see, which for another person's
            # step is partial ("no market saved yet" to someone who sees no markets): none.
            items=[],
        )
    open_items = [i for i in items if i.state in ("incomplete", "blocked")]
    attention = any(i.state == "blocked" for i in items)
    state: StepState = "attention" if attention else "incomplete" if open_items else "complete"
    summary = (
        f"{len(open_items)} of {len(items)} items need attention."
        if open_items
        else (empty if not items else saved)
    )
    return om.SetupStep(
        id=step_id, title=title, state=state, summary=summary, next_owner=next_owner, items=items
    )


def _names(rows: Sequence[Row[Any]], fallback: str) -> str:
    names = [r.display_name for r in rows]
    return ", ".join(names) if names else fallback


@router.get(
    "/status",
    response_model=om.SetupStatus,
    operation_id="getSetupStatus",
    summary="What is ready and what still needs attention, for this person",
    responses=ERRORS,
)
async def setup_status(request: Request) -> JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    if ctx.purpose == "setup":
        state = await _rows(
            request,
            ctx,
            "SELECT * FROM datamatic.setup_state()",
            action="setup.read",
            resource="setup",
        )
        if isinstance(state, JSONResponse):
            return state
        return _ok(
            om.SetupStatus(
                claimed=bool(state[0].claimed),
                origin=state[0].origin,
                viewer="setup",
                company=None,
                capabilities=[],
                steps=[],
            ),
            ctx,
        )
    caps = await _capabilities(request, ctx)
    if isinstance(caps, JSONResponse):
        return caps
    if not caps & SETUP_CAPABILITIES:
        await _audit_quietly(
            request,
            action="setup.read",
            resource_kind="setup",
            result="denied",
            actor=ctx.employee_id,
            reason="not_permitted",
        )
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    try:
        async with scoped(_identity(request).engine, ctx) as conn:

            async def q(sql: str, **params: Any) -> Sequence[Row[Any]]:
                return (await conn.execute(text(sql), params)).all()

            state = (await q("SELECT * FROM datamatic.setup_state()"))[0]
            nodes = await q("SELECT * FROM datamatic.org_nodes()")
            people = await q("SELECT * FROM datamatic.people_directory()")
            counts = {r.item: r.value for r in await q("SELECT * FROM datamatic.setup_counts()")}
            sources = await q("SELECT * FROM datamatic.mapping_sources()")
            open_codes = {
                (s.source, s.account): len(
                    await q(
                        "SELECT * FROM datamatic.mapping_open_codes(:s, :a)",
                        s=s.source,
                        a=s.account,
                    )
                )
                for s in sources
            }
            connections = await q("SELECT * FROM datamatic.connections_list()")
            reviews = await q("SELECT * FROM datamatic.connection_reviews()")
            it_names = await q(
                "SELECT * FROM datamatic.capability_holders('whatsapp.connection.manage')"
            )
            admin_names = await q(
                "SELECT * FROM datamatic.capability_holders('organisation.manage')"
            )
            names_visible = (await q("SELECT datamatic.may_read_directory() AS ok"))[0].ok
    except (SQLAlchemyError, OSError):
        return _unavailable(request)

    admins = _names(admin_names, "An administrator")
    # Names come back only for a people administrator, so only they can be told nobody is assigned.
    it_admins = _names(
        it_names,
        "The IT administrator (not yet assigned)" if names_visible else "The IT administrator",
    )
    steps = [
        _organisation_step(nodes, "organisation.manage" in caps, admins),
        _people_step(
            people,
            counts,
            bool(caps & {"access.employees.manage", "access.grants.manage"}),
            admins,
            directory="access.employees.manage" in caps,
        ),
        _mappings_step(sources, open_codes, bool(caps & {"mapping.review"}), admins),
        _connections_step(
            connections, reviews, counts, bool(caps & set(PROVIDER_CAPABILITY.values())), it_admins
        ),
    ]
    steps.append(_review_step(steps))
    company = (
        om.CompanySummary(
            key=state.company_key,
            name=state.company_name,
            timezone=state.company_timezone or "UTC",
            currency=state.company_currency or "SGD",
        )
        if state.company_key
        else None
    )
    viewer: Viewer = "administrator" if "access.employees.manage" in caps else "contributor"
    return _ok(
        om.SetupStatus(
            claimed=bool(state.claimed),
            origin=state.origin,
            viewer=viewer,
            company=company,
            capabilities=sorted(caps & SETUP_CAPABILITIES),
            steps=steps,
        ),
        ctx,
    )


def _organisation_step(nodes: Sequence[Row[Any]], mine: bool, admins: str) -> om.SetupStep:
    items: list[om.SetupItem] = []
    kinds = {n.kind for n in nodes}
    # Only someone who manages the whole company knows that a missing record does not exist.
    # For anyone else it may exist outside their scope: say what is true, and nothing more.
    whole = any(n.kind == "company" and n.may_manage for n in nodes)
    for kind, label, plural in (
        ("market", "market", "markets"),
        ("brand", "brand", "brands"),
        ("legal_entity", "legal entity", "legal entities"),
        ("outlet", "outlet", "outlets"),
    ):
        if kind in kinds:
            continue
        if whole:
            items.append(
                om.SetupItem(
                    id=f"structure-{kind}",
                    label=f"At least one {label}",
                    state="incomplete",
                    detail=f"No {label} has been saved yet.",
                    action=f"Add a {label}",
                    step="organisation",
                )
            )
        else:
            items.append(
                om.SetupItem(
                    id=f"structure-{kind}",
                    label=plural.capitalize(),
                    state="not_applicable",
                    detail=f"No {plural} are visible in your current scope.",
                    step="organisation",
                )
            )
    for n in nodes:
        if n.kind not in ("outlet", "project"):
            continue
        target = f"{n.kind}:{n.key}"
        state: om.ItemState
        detail: str
        action: str | None
        if n.ownership == "missing":
            state, detail, action = (
                "incomplete",
                "No accountable owner. It cannot be activated until one is assigned.",
                "Assign an owner",
            )
        elif n.ownership == "owner_inactive":
            state, detail, action = (
                "blocked",
                "Needs owner review: the owner is no longer active. Nothing was reassigned"
                " automatically.",
                "Assign a new owner",
            )
        elif n.ownership == "owner_review":
            state, detail, action = (
                "blocked",
                "Needs owner review: the owner's access no longer covers this record. Nothing"
                " was reassigned automatically.",
                "Assign a new owner",
            )
        elif n.status == "draft":
            state, detail, action = "incomplete", "Saved as a draft.", "Review and activate"
        elif n.status == "inactive":
            state, detail, action = "not_applicable", "Inactive.", None
        else:
            state, detail, action = "saved", f"Active. Owner: {n.owner_name}.", None
        items.append(
            om.SetupItem(
                id=f"node-{n.kind}-{n.key}",
                label=n.name,
                state=state,
                detail=detail,
                action=action,
                step="organisation",
                target=target,
            )
        )
    return _step(
        "organisation",
        "Organisation",
        items,
        next_owner=admins,
        empty="Add markets, brands, legal entities, outlets and opening projects.",
        mine=mine,
        saved=(
            "Saved. Nothing needs attention here."
            if whole
            else "Nothing in your current scope needs attention."
        ),
    )


def _people_step(
    people: Sequence[Row[Any]],
    counts: dict[str, int],
    mine: bool,
    admins: str,
    *,
    directory: bool = True,
) -> om.SetupStep:
    items: list[om.SetupItem] = []
    # A delegated grant administrator works here without the directory: no company-wide
    # counts, which would describe people outside their scope.
    if mine and directory:
        roles = (
            ("whatsapp_connection_manage", "IT administrator", "it_administrator"),
            ("mapping_metadata_read", "Data steward", "data_steward"),
            ("mapping_reconcile_view", "Finance reviewer", "finance_reviewer"),
        )
        for capability, title, key in roles:
            held = counts.get(f"capability_{capability.replace('.', '_')}", 0)
            items.append(
                om.SetupItem(
                    id=f"role-{key}",
                    label=title,
                    state="saved" if held else "incomplete",
                    detail=f"Assigned to {held} person(s)." if held else "Not assigned yet.",
                    action=None if held else f"Assign the {title} role",
                    step="people",
                )
            )
        administrators = sum(1 for p in people if p.is_administrator and p.status == "active")
        items.append(
            om.SetupItem(
                id="administrators",
                label="Administrators",
                state="saved",
                detail=f"{administrators} active administrator(s). The last one cannot be removed.",
                step="people",
            )
        )
    return _step(
        "people",
        "People and access",
        items,
        next_owner=admins,
        empty="Assign roles to pre-provisioned employees.",
        mine=mine,
    )


def _mappings_step(
    sources: Sequence[Row[Any]],
    open_codes: dict[tuple[str, str], int],
    mine: bool,
    admins: str,
) -> om.SetupStep:
    items: list[om.SetupItem] = []
    reviewer = admins
    for s in sources:
        count = open_codes.get((s.source, s.account), 0)
        reviewer = s.reviewer_name or admins
        items.append(
            om.SetupItem(
                id=f"source-{s.source}-{s.account}",
                label=f"{s.source} · {s.account}",
                state="incomplete" if count or s.revision == 0 else "saved",
                detail=(
                    f"{count} source code(s) unmapped. Accountable reviewer: {reviewer}."
                    if count
                    else (
                        "No reviewed mappings yet."
                        if s.revision == 0
                        else f"All codes mapped or excluded (revision {s.revision})."
                    )
                ),
                action="Review unmapped codes" if count or s.revision == 0 else None,
                step="mappings",
                target=f"{s.source}:{s.account}",
            )
        )
    return _step(
        "mappings",
        "Source mappings",
        items,
        next_owner=reviewer,
        empty="Preview a mapping file for each source.",
        mine=mine,
    )


CONNECTION_ITEM = {
    "draft": ("incomplete", "Saved. Run a local check.", "Run a local check"),
    "needs_mapping": (
        "incomplete",
        "Its scope is ambiguous. Nothing is routed until it is mapped.",
        "Map the connection",
    ),
    "needs_reauth": ("incomplete", "The test authorisation has expired.", "Reauthorise"),
    "owner_required": (
        "blocked",
        "Not ready: it has no eligible accountable owner.",
        "Choose an eligible owner",
    ),
    "ready_local": (
        "externally_unverified",
        "Local check passed. Not verified with the provider (DM-05B/C).",
        None,
    ),
    "disabled": ("not_applicable", "Disabled.", None),
    "revoked": ("not_applicable", "Revoked.", None),
}


def _connections_step(
    connections: Sequence[Row[Any]],
    reviews: Sequence[Row[Any]],
    counts: dict[str, int],
    mine: bool,
    it_admins: str,
) -> om.SetupStep:
    items: list[om.SetupItem] = []
    if mine:
        for c in connections:
            state, detail, action = CONNECTION_ITEM[c.effective_state]
            if c.owner_state == "review":
                state, detail, action = (
                    "blocked",
                    "The owner is no longer eligible for this scope. Checks, enabling and use"
                    " wait.",
                    "Choose an eligible owner",
                )
            elif c.owner_state == "missing" and c.effective_state not in ("disabled",):
                state, detail, action = (
                    "incomplete",
                    "No accountable owner. Checks, readiness, enabling and use wait for one.",
                    "Choose an eligible owner",
                )
            items.append(
                om.SetupItem(
                    id=f"connection-{c.connection_id}",
                    label=f"{PROVIDERS[c.provider]} · {c.display_name}",
                    state=state,  # type: ignore[arg-type]
                    detail=detail,
                    action=action,
                    step="connections",
                    target=str(c.connection_id),
                )
            )
        for r in reviews:
            items.append(
                om.SetupItem(
                    id=f"review-{r.review_id}",
                    label=f"{PROVIDERS[r.provider]} account in review",
                    state="incomplete",
                    detail=(
                        "An account the credential reaches is not registered."
                        if r.reason == "unknown_account"
                        else "An account's scope is ambiguous."
                    ),
                    action="Review the account",
                    step="connections",
                )
            )
        summary_empty = "Register the company's channel accounts."
    else:
        live = {k.removeprefix("connections_"): v for k, v in counts.items() if "connections_" in k}
        for state_name, value in sorted(live.items()):
            state, detail, _ = CONNECTION_ITEM[state_name]
            items.append(
                om.SetupItem(
                    id=f"connections-{state_name}",
                    label=f"{value} connection(s): {state_name.replace('_', ' ')}",
                    state=state,  # type: ignore[arg-type]
                    detail=detail,
                    step="connections",
                )
            )
        summary_empty = "Connections are maintained by the IT administrator."
    return _step(
        "connections",
        "Connections",
        items,
        next_owner=it_admins,
        empty=summary_empty,
        mine=mine,
    )


def _review_step(steps: list[om.SetupStep]) -> om.SetupStep:
    items = [
        om.SetupItem(
            id=f"review-{s.id}",
            label=s.title,
            state=(
                "saved"
                if s.state == "complete"
                else "not_applicable" if s.state == "not_yours" else "incomplete"
            ),
            detail=s.summary,
            action=None if s.state in ("complete", "not_yours") else f"Open {s.title}",
            step=s.id,
        )
        for s in steps
    ]
    items.append(
        om.SetupItem(
            id="review-provider-verification",
            label="Provider verification",
            state="externally_unverified",
            detail="No provider has been contacted. Live access is not enabled in this phase.",
            step="review",
        )
    )
    return _step("review", "Review", items, next_owner=None, empty="")


@router.post(
    "/claim",
    response_model=om.ClaimResult,
    operation_id="claimInstallation",
    summary="Claim the installation as its designated first administrator (once)",
    responses=ERRORS,
)
async def claim(request: Request, body: Annotated[om.ClaimRequest, Body()]) -> JSONResponse:
    ctx = await _writer(request, setup=True)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.claim_installation(:k, :n, :tz, :cur, :c)",
        {
            "k": body.company_key,
            "n": body.company_name,
            "tz": body.timezone,
            "cur": body.currency,
            "c": _rid(request),
        },
        action="setup.claim",
        resource="installation",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(om.ClaimResult(status="claimed", company_key=body.company_key), ctx)


# ── organisation ─────────────────────────────────────────────────────────────────

#: Database ownership states that need an owner review, and why (contract 2.1.0).
OWNER_REVIEW: dict[str, Literal["inactive", "access_ended"]] = {
    "owner_inactive": "inactive",
    "owner_review": "access_ended",
}


@router.get(
    "/organisation",
    response_model=om.OrgList,
    operation_id="getOrganisation",
    summary="Organisation records this person may manage or map to",
    responses=ERRORS,
)
async def organisation(request: Request) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.org_nodes()",
        action="organisation.read",
        resource="scope_node",
    )
    if isinstance(rows, JSONResponse):
        return rows
    nodes = [
        om.OrgNode(
            kind=r.kind,
            key=r.key,
            name=r.name,
            parents=list(r.parents),
            timezone=r.timezone,
            currency=r.currency,
            trading_day_cutoff=_show_time(r.trading_day_cutoff),
            opens_on=r.opens_on,
            status=r.status,
            revision=r.revision,
            owner=(
                om.OwnerSummary(display_name=r.owner_name, since=r.owner_since)
                if r.owner_name
                else None
            ),
            ownership="owner_inactive" if r.ownership in OWNER_REVIEW else r.ownership,
            ownership_review=OWNER_REVIEW.get(r.ownership),
            may_manage=bool(r.may_manage),
            updated_at=r.updated_at,
        )
        for r in rows
    ]
    return _ok(om.OrgList(nodes=nodes), ctx)


@router.post(
    "/organisation/nodes",
    response_model=om.NodeSaved,
    operation_id="createOrganisationNode",
    summary="Save a new organisation record (a retry of the same save returns it)",
    responses=ERRORS,
)
async def create_node(request: Request, body: Annotated[om.NodeCreate, Body()]) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.org_create_node(:kind, :key, :name, CAST(:parents AS text[]),"
        " :tz, :cur, :cutoff, :opens, :reason, :c)",
        {
            "kind": body.kind,
            "key": body.key,
            "name": body.name,
            "parents": body.parents,
            "tz": body.timezone,
            "cur": body.currency,
            "cutoff": _hhmm(body.trading_day_cutoff),
            "opens": body.opens_on,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="organisation.node.create",
        resource="scope_node",
    )
    if isinstance(rows, JSONResponse):
        return rows
    row = rows[0]
    return _ok(
        om.NodeSaved(kind=body.kind, key=body.key, revision=row.node_revision, created=row.created),
        ctx,
    )


KIND_PATTERN = r"^(company|market|brand|legal_entity|outlet|kitchen|project)$"
KEY_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"


@router.post(
    "/organisation/nodes/{kind}/{key}",
    response_model=om.NodeSaved,
    operation_id="updateOrganisationNode",
    summary="Change an organisation record at the revision the editor saw",
    responses=ERRORS,
)
async def update_node(
    request: Request,
    kind: Annotated[str, Path(pattern=KIND_PATTERN)],
    key: Annotated[str, Path(pattern=KEY_PATTERN)],
    body: Annotated[om.NodeUpdate, Body()],
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.org_update_node(:kind, :key, :rev, :name, :tz, :cur, :cutoff, :opens,"
        " :status, :reason, :c) AS revision",
        {
            "kind": kind,
            "key": key,
            "rev": body.expected_revision,
            "name": body.name,
            "tz": body.timezone,
            "cur": body.currency,
            "cutoff": _hhmm(body.trading_day_cutoff),
            "opens": body.opens_on,
            "status": body.status,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="organisation.node.update",
        resource="scope_node",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(om.NodeSaved(kind=kind, key=key, revision=rows[0].revision, created=False), ctx)


@router.post(
    "/organisation/nodes/{kind}/{key}/owner",
    response_model=om.NodeSaved,
    operation_id="assignOrganisationOwner",
    summary="Make an eligible employee the accountable owner (grants nothing)",
    responses=ERRORS,
)
async def assign_owner(
    request: Request,
    kind: Annotated[str, Path(pattern=KIND_PATTERN)],
    key: Annotated[str, Path(pattern=KEY_PATTERN)],
    body: Annotated[om.OwnerAssign, Body()],
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.org_assign_owner(:kind, :key, :rev, :e, :reason, :c) AS revision",
        {
            "kind": kind,
            "key": key,
            "rev": body.expected_revision,
            "e": body.owner_selection,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="organisation.owner.assign",
        resource="scope_node",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(om.NodeSaved(kind=kind, key=key, revision=rows[0].revision, created=False), ctx)


@router.post(
    "/organisation/nodes/{kind}/{key}/owner-candidates",
    response_model=om.OwnerCandidates,
    operation_id="findOrganisationOwners",
    summary="Eligible owners for an outlet or project: selection IDs and names only",
    responses=LOOKUP_ERRORS,
)
async def org_owner_candidates(
    request: Request,
    kind: Annotated[str, Path(pattern=KIND_PATTERN)],
    key: Annotated[str, Path(pattern=KEY_PATTERN)],
    body: Annotated[om.PeopleLookup, Body()],
) -> JSONResponse:
    # Its own purpose: organisation managers no longer read the directory, and an ID from
    # here names nobody in a connection or access request.
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.org_owner_candidates(:kind, :key, :q, :limit)",
        {"kind": kind, "key": key, "q": body.query, "limit": body.limit},
        action="organisation.owner.lookup",
        resource="scope_node",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(
        om.OwnerCandidates(
            candidates=[
                om.OwnerCandidate(
                    selection_id=r.selection_id, display_name=r.display_name, label=r.label
                )
                for r in rows[: body.limit]
            ],
            truncated=len(rows) > body.limit,
        ),
        ctx,
    )


@router.get(
    "/organisation/nodes/{kind}/{key}/owners",
    response_model=om.OwnerHistory,
    operation_id="getOrganisationOwnerHistory",
    summary="Who has owned this record, kept as history",
    responses=ERRORS,
)
async def owner_history(
    request: Request,
    kind: Annotated[str, Path(pattern=KIND_PATTERN)],
    key: Annotated[str, Path(pattern=KEY_PATTERN)],
) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.org_owner_history(:kind, :key)",
        {"kind": kind, "key": key},
        action="organisation.read",
        resource="scope_node",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(
        om.OwnerHistory(
            entries=[
                om.OwnerHistoryEntry(
                    owner=r.owner_name,
                    assigned_at=r.assigned_at,
                    ended_at=r.ended_at,
                    reason=r.reason,
                )
                for r in rows
            ]
        ),
        ctx,
    )


# ── people and access ────────────────────────────────────────────────────────────


def _person(r: Any) -> om.Person:
    return om.Person(
        employee_id=str(r.employee_id),
        display_name=r.display_name,
        role_label=r.role_label,
        status=r.status,
        is_self=bool(r.is_self),
        is_administrator=bool(r.is_administrator),
    )


@router.get(
    "/people",
    response_model=om.People,
    operation_id="getPeople",
    summary="Pre-provisioned employees (metadata only) and the role templates",
    responses=ERRORS,
)
async def people(request: Request) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    # The directory needs its own grant: administering a connection is not one (the owner
    # picker names an owner without it).
    rows = await _rows(
        request,
        ctx,
        "SELECT d.*, datamatic.may_read_directory() AS allowed"
        " FROM datamatic.people_directory() d",
        action="people.read",
        resource="employee",
    )
    if isinstance(rows, JSONResponse):
        return rows
    if not rows or not rows[0].allowed:
        await _audit_quietly(
            request,
            action="people.read",
            resource_kind="employee",
            result="denied",
            actor=ctx.employee_id,
            reason="not_permitted",
        )
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    return _ok(om.People(people=[_person(r) for r in rows], roles=_roles()), ctx)


def _roles() -> list[om.RoleTemplateView]:
    """The role templates (catalogue data, nobody's personal data)."""
    return [
        om.RoleTemplateView(
            key=r.key,
            title=r.title,
            description=r.description,
            capabilities=list(r.capabilities),
            scope_kinds=list(r.scope_kinds),
        )
        for r in ROLES.values()
    ]


@router.post(
    "/people/assignees",
    response_model=om.Assignees,
    operation_id="findAccessAssignees",
    summary="People a delegated administrator may manage access for: selections and names",
    responses=LOOKUP_ERRORS,
)
async def assignees(request: Request, body: Annotated[om.PeopleLookup, Body()]) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.access_assignees(:q, :limit)",
        {"q": body.query, "limit": body.limit},
        action="access.assignee.lookup",
        resource="employee",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(
        om.Assignees(
            candidates=[
                om.Assignee(selection_id=r.selection_id, display_name=r.display_name, label=r.label)
                for r in rows[: body.limit]
            ],
            truncated=len(rows) > body.limit,
            roles=_roles(),
        ),
        ctx,
    )


ASSIGNEE = re.compile(r"^ga_[0-9a-f]{40}$")


async def _target(
    conn: Any, ctx: SessionContext, value: str
) -> tuple[uuid.UUID, om.Person | None] | None:
    """The person a path names: an employee ID, or a ``ga_`` selection from the lookup.

    A selection resolves to the person and a minimal view of them (no role label, and the
    selection stands in for the ID). An employee ID is for directory readers and for one's
    own access only: a delegated administrator, who has no directory, uses the selection.
    """
    if ASSIGNEE.match(value):
        try:
            async with conn.begin_nested():
                found = (
                    await conn.execute(
                        text("SELECT * FROM datamatic.assignee_resolve(:s)"), {"s": value}
                    )
                ).all()
        except DBAPIError as exc:
            if _code(exc) is None:
                raise
            return None
        if not found:
            return None
        r = found[0]
        return r.employee_id, om.Person(
            employee_id=value,
            display_name=r.display_name,
            role_label=None,
            status="active",
            is_self=False,
            is_administrator=bool(r.is_administrator),
        )
    target = _uuid(value)
    if target is None:
        return None
    if target != ctx.employee_id:
        directory = (await conn.execute(text("SELECT datamatic.may_read_directory()"))).scalar()
        if not directory:
            return None
    return target, None


def _why(r: Any) -> str:
    role = ROLES[r.role].title if r.role in ROLES else "Direct grant"
    parts = [f"{role}, granted by {r.granted_by_name or 'an earlier phase'}"]
    parts.append(f"on {r.granted_at:%d %b %Y}")
    if r.reason:
        parts.append(f"(reason: {r.reason.replace('_', ' ')})")
    if r.valid_until:
        parts.append(f"until {r.valid_until:%d %b %Y %H:%M} UTC")
    return " ".join(parts)


@router.get(
    "/people/{employee_id}/access",
    response_model=om.PersonAccess,
    operation_id="getPersonAccess",
    summary="Effective access within the administrator's scope, and why it was granted",
    responses=ERRORS,
)
async def person_access(
    request: Request, employee_id: Annotated[str, Path(max_length=48)]
) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            resolved = await _target(conn, ctx, employee_id)
            if resolved is None:
                return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
            target, via_lookup = resolved
            # Someone else's access is for those who administer access. The directory alone
            # (an IT administrator naming a channel's owner) is not enough: an empty answer
            # would say "this person has no access", which is not true and not theirs to know.
            administers = (
                await conn.execute(
                    text(
                        "SELECT datamatic.may('access.employees.manage', datamatic.company_node())"
                        " OR datamatic.holds_anywhere('access.grants.manage')"
                    )
                )
            ).scalar()
            person: list[Any] = (
                [via_lookup]
                if via_lookup is not None
                else [
                    r
                    for r in (
                        await conn.execute(text("SELECT * FROM datamatic.people_directory()"))
                    )
                    if r.employee_id == target
                ]
            )
            grants = (
                await conn.execute(
                    text("SELECT * FROM datamatic.employee_access(:t)"), {"t": target}
                )
            ).all()
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if not person or not (administers or target == ctx.employee_id):
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    views = [
        om.AccessGrantView(
            grant_id=str(g.grant_id),
            capability=g.capability,
            scope_kind=g.scope_kind,
            scope_key=g.scope_key,
            scope_name=g.scope_name,
            role=g.role,
            reason=g.reason,
            granted_by=g.granted_by_name,
            granted_at=g.granted_at,
            valid_until=g.valid_until,
            live=bool(g.live),
            why=_why(g),
        )
        for g in grants
    ]
    effective = sorted({f"{g.capability} @ {g.scope_kind}:{g.scope_key}" for g in grants if g.live})
    employee = person[0] if isinstance(person[0], om.Person) else _person(person[0])
    return _ok(om.PersonAccess(employee=employee, grants=views, effective=effective), ctx)


@router.post(
    "/people/{employee_id}/access",
    response_model=om.AccessChanged,
    operation_id="changePersonAccess",
    summary="Assign a role at a scope, or expire or revoke grants (audited, one transaction)",
    responses=ERRORS,
)
async def change_person_access(
    request: Request,
    employee_id: Annotated[str, Path(max_length=48)],
    body: Annotated[om.AccessChange, Body()],
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            resolved = await _target(conn, ctx, employee_id)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if resolved is None:
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    target = resolved[0]
    revoke: list[str] = []
    expire: list[str] = []
    capabilities: list[str] = []
    role: str | None = None
    scope: uuid.UUID | None = None
    if body.action == "assign":
        template = ROLES.get(body.role or "")
        if (
            template is None
            or body.scope_kind not in template.scope_kinds
            or body.scope_key is None
            or body.grant_ids
        ):
            return await _refused(request, ctx, "invalid_request", "access.change", "grant")
        nodes = await _rows(
            request,
            ctx,
            "SELECT datamatic.node_for_admin(:k, :key) AS node",
            {"k": body.scope_kind, "key": body.scope_key},
            action="access.change",
            resource="grant",
        )
        if isinstance(nodes, JSONResponse):
            return nodes
        scope = nodes[0].node
        if scope is None:
            return await _refused(request, ctx, "not_permitted", "access.change", "grant")
        capabilities, role = list(template.capabilities), template.key
    elif not body.grant_ids or body.role or body.scope_key:
        return await _refused(request, ctx, "invalid_request", "access.change", "grant")
    elif body.action == "expire":
        if body.valid_until is None:
            return await _refused(request, ctx, "invalid_request", "access.change", "grant")
        expire = list(body.grant_ids)
    else:
        revoke = list(body.grant_ids)
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.change_access(:t, CAST(:r AS uuid[]), CAST(:x AS uuid[]), :xat, :role,"
        " CAST(:caps AS text[]), CAST(:scopes AS uuid[]), :until, :reason, :c) AS changed",
        {
            "t": target,
            "r": revoke,
            "x": expire,
            "xat": body.valid_until if body.action == "expire" else None,
            "role": role,
            "caps": capabilities,
            "scopes": [scope] * len(capabilities),
            "until": body.valid_until if body.action == "assign" else None,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="access.change",
        resource="grant",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(om.AccessChanged(changed=int(rows[0].changed)), ctx)


# ── source mappings ──────────────────────────────────────────────────────────────


@router.get(
    "/mappings",
    response_model=om.Mappings,
    operation_id="getMappings",
    summary="Sources, current mappings and open codes (metadata only)",
    responses=ERRORS,
)
async def mappings(request: Request) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    try:
        async with scoped(_identity(request).engine, ctx) as conn:

            async def q(sql: str, **params: Any) -> Sequence[Row[Any]]:
                return (await conn.execute(text(sql), params)).all()

            may_review = bool(
                (await q("SELECT datamatic.holds_anywhere('mapping.review') AS v"))[0].v
            )
            may_read = may_review or bool(
                (await q("SELECT datamatic.holds_anywhere('mapping.metadata.read') AS v"))[0].v
            )
            may_amounts = bool(
                (await q("SELECT datamatic.holds_anywhere('mapping.reconcile.view') AS v"))[0].v
            )
            views: list[om.MappingSourceView] = []
            sources = await q("SELECT * FROM datamatic.mapping_sources()")
            for s in sources:
                current = await q(
                    "SELECT * FROM datamatic.mapping_current(:s, :a)", s=s.source, a=s.account
                )
                open_codes = await q(
                    "SELECT * FROM datamatic.mapping_open_codes(:s, :a)", s=s.source, a=s.account
                )
                views.append(
                    om.MappingSourceView(
                        source=s.source,
                        account=s.account,
                        revision=s.revision,
                        reviewer=s.reviewer_name,
                        mappings=[
                            om.MappingEntry(
                                source_code=m.source_code,
                                decision=m.decision,
                                destination_kind=m.destination_kind,
                                destination_key=m.destination_key,
                                destination_name=m.destination_name,
                                effective_from=m.effective_from,
                                effective_to=m.effective_to,
                                exclude_reason=m.exclude_reason,
                                revision=m.revision,
                                decided_by=m.decided_by_name,
                                decided_at=m.decided_at,
                                reason=m.reason,
                            )
                            for m in current
                        ],
                        open_codes=[
                            om.OpenCode(
                                source_code=o.source_code,
                                first_seen=o.first_seen,
                                last_seen=o.last_seen,
                                lines=o.line_count,
                                reviewer=s.reviewer_name,
                            )
                            for o in open_codes
                        ],
                    )
                )
            destinations = await q("SELECT * FROM datamatic.mapping_destinations()")
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if not (may_read or may_amounts):
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    return _ok(
        om.Mappings(
            sources=views,
            destinations=[
                om.Destination(kind=d.kind, key=d.key, name=d.name, status=d.status)
                for d in destinations
            ],
            may_review=may_review,
            may_read_metadata=may_read,
            may_view_amounts=may_amounts,
        ),
        ctx,
    )


@router.post(
    "/mappings/batches",
    response_model=om.MappingPreview,
    operation_id="checkMappingFile",
    summary="Check a bounded mapping file and classify every row (writes no mapping)",
    responses=ERRORS,
)
async def preview_mappings(
    request: Request, body: Annotated[om.MappingPreviewRequest, Body()]
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    try:
        parsed = mc.parse(body.csv)
    except mc.MappingFileError as refused:
        await _audit_quietly(
            request,
            action="mapping.preview",
            resource_kind="mapping_batch",
            result="denied",
            actor=ctx.employee_id,
            reason=refused.code,
        )
        return _error(request, 422, refused.code, FILE_ERRORS[refused.code], ctx)
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            destinations = {
                (d.kind, d.key): mc.Destination(d.kind, d.key, d.name, d.status)
                for d in await conn.execute(text("SELECT * FROM datamatic.mapping_destinations()"))
            }
            current = [
                mc.Current(
                    m.source_code,
                    m.decision,
                    m.destination_kind,
                    m.destination_key,
                    m.effective_from,
                    m.effective_to,
                )
                for m in await conn.execute(
                    text("SELECT * FROM datamatic.mapping_current(:s, :a)"),
                    {"s": body.source, "a": body.account},
                )
            ]
            rows = mc.classify(parsed, destinations, current)
            counts = mc.summary(rows)
            digest = mc.digest(body.source, body.account, rows)
            stored = (
                await conn.execute(
                    text(
                        "SELECT * FROM datamatic.mapping_preview_store(:s, :a,"
                        " CAST(:rows AS jsonb), CAST(:summary AS jsonb), :d, :c)"
                    ),
                    {
                        "s": body.source,
                        "a": body.account,
                        "rows": json.dumps([asdict(r) for r in rows]),
                        "summary": json.dumps(counts),
                        "d": digest,
                        "c": _rid(request),
                    },
                )
            ).one()
    except DBAPIError as exc:
        code = _code(exc)
        if code is None:
            return _unavailable(request)
        return await _refused(request, ctx, code, "mapping.preview", "mapping_batch")
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    return _ok(
        om.MappingPreview(
            batch_id=str(stored.batch_id),
            source=body.source,
            account=body.account,
            digest=digest,
            base_revision=stored.base_revision,
            reviewer=stored.reviewer_name or None,
            expires_at=stored.expires_at,
            rows=[om.MappingRowView(**r.__dict__) for r in rows],
            summary=counts,
        ),
        ctx,
    )


@router.post(
    "/mappings/batches/{batch_id}/confirm",
    response_model=om.MappingConfirmed,
    operation_id="confirmMappings",
    summary="Apply a previewed batch once (a repeat confirmation changes nothing)",
    responses=ERRORS,
)
async def confirm_mappings(
    request: Request,
    batch_id: Annotated[str, Path(max_length=40)],
    body: Annotated[om.MappingConfirm, Body()],
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    batch = _uuid(batch_id)
    if batch is None:
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.mapping_confirm(:b, :d, :reason, :c)",
        {"b": batch, "d": body.digest, "reason": body.reason, "c": _rid(request)},
        action="mapping.confirm",
        resource="mapping_batch",
    )
    if isinstance(rows, JSONResponse):
        return rows
    r = rows[0]
    return _ok(
        om.MappingConfirmed(outcome=r.outcome, applied=r.applied, revision=r.mapping_revision),
        ctx,
    )


@router.post(
    "/mappings/decisions",
    response_model=om.MappingDecided,
    operation_id="decideMapping",
    summary="Map one open code to a permitted destination at the revision the reviewer saw",
    responses=ERRORS,
)
async def decide_mapping(
    request: Request, body: Annotated[om.MappingDecision, Body()]
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.mapping_decide(:s, :a, :code, :k, :key, :from, :rev, :reason, :c)"
        " AS revision",
        {
            "s": body.source,
            "a": body.account,
            "code": body.source_code,
            "k": body.destination_kind,
            "key": body.destination_key,
            "from": body.effective_from,
            "rev": body.expected_revision,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="mapping.decide",
        resource="source_mapping",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(om.MappingDecided(revision=rows[0].revision), ctx)


@router.get(
    "/mappings/reconciliation",
    response_model=om.Reconciliation,
    operation_id="getMappingReconciliation",
    summary="How much of a source's synthetic amount is covered by mappings (preview only)",
    responses=ERRORS,
)
async def reconciliation(
    request: Request,
    source: Annotated[str, Query(pattern=r"^[a-z0-9][a-z0-9-]{0,40}$")],
    account: Annotated[str, Query(pattern=KEY_PATTERN)],
) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.mapping_reconciliation(:s, :a)",
        {"s": source, "a": account},
        action="mapping.reconcile.view",
        resource="reconciliation",
    )
    if isinstance(rows, JSONResponse):
        return rows
    held = await _still_holds(request, ctx, "mapping.reconcile.view")
    if held is None:
        return _unavailable(request)
    if not held:
        return await _refused(
            request, ctx, "not_permitted", "mapping.reconcile.view", "reconciliation"
        )
    lines = [
        om.ReconciliationLine(
            currency=r.currency,
            eligible=f"{r.eligible:.2f}",
            unmapped=f"{r.unmapped:.2f}",
            excluded=f"{r.excluded:.2f}",
            eligible_lines=r.eligible_lines,
            unmapped_lines=r.unmapped_lines,
            excluded_lines=r.excluded_lines,
        )
        for r in rows
    ]
    coverage: Coverage = (
        "no_records"
        if not lines
        else "incomplete" if any(line.unmapped_lines for line in lines) else "complete"
    )
    note = (
        "A preview of synthetic source lines. It changes no published Today figure."
        if lines
        else "No source lines for this source and account."
    )
    return _ok(
        om.Reconciliation(
            source=source,
            account=account,
            revision=rows[0].mapping_revision if rows else 0,
            coverage=coverage,
            lines=lines,
            note=note,
        ),
        ctx,
    )


# ── connections ──────────────────────────────────────────────────────────────────


def _operations(provider: str, allowed: Sequence[str]) -> list[om.OperationView]:
    return [
        om.OperationView(
            key=op,
            label=OPERATION_LABELS[op],
            allowed=op in allowed,
            live_available=False,
            explanation=LIVE_UNAVAILABLE[provider],
        )
        for op in OPERATIONS[provider]
    ]


def _local_check(r: Any) -> str:
    # The check passed even when the owner then stopped being eligible: readiness.owner and
    # the state say why the connection is not ready.
    if r.effective_state in ("ready_local", "owner_required"):
        return "verified"
    if r.effective_state == "needs_reauth":
        return "expired"
    if r.failure_reason == "local_check_failed":
        return "failed"
    if r.failure_reason == "credential_store_unavailable":
        return "unavailable"
    return "not_checked"


def _connection(r: Any) -> om.ConnectionView:
    return om.ConnectionView(
        connection_id=str(r.connection_id),
        provider=r.provider,
        provider_label=PROVIDERS[r.provider],
        provider_account_id=r.provider_account_id,
        display_name=r.display_name,
        parent_kind=r.parent_kind,
        parent_key=r.parent_key,
        owner=om.ConnectionOwner(display_name=r.owner_name) if r.owner_name else None,
        owner_state=r.owner_state,
        operations=_operations(r.provider, list(r.allowed_operations)),
        routing=r.routing,
        outlets=[
            om.RoutedOutlet(outlet_key=k, route_key=v or None)
            for k, v in zip(r.outlets, r.route_keys, strict=True)
        ],
        state=r.effective_state,
        revision=r.revision,
        credential_label=r.credential_label,
        authorised_until=r.authorised_until,
        last_verified_at=r.last_verified_at,
        last_sync_at=r.last_sync_at,
        sync_label="Never synced" if r.last_sync_at is None else "Synced",
        readiness=om.Readiness(
            owner=r.owner_state,
            mapping="needs_mapping" if r.effective_state == "needs_mapping" else "ready",
            local_check=_local_check(r),  # type: ignore[arg-type]
            provider="not_verified",
        ),
        failure=FAILURES.get(r.failure_reason or ""),
        updated_at=r.updated_at,
    )


@router.get(
    "/connections",
    response_model=om.Connections,
    operation_id="getConnections",
    summary="Connection registry for the providers this person administers (no content)",
    responses=ERRORS,
)
async def connections(request: Request) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            rows = (await conn.execute(text("SELECT * FROM datamatic.connections_list()"))).all()
            reviews = (
                await conn.execute(text("SELECT * FROM datamatic.connection_reviews()"))
            ).all()
            manage = {
                provider: bool(
                    (
                        await conn.execute(
                            text("SELECT datamatic.holds_anywhere(:c)"), {"c": capability}
                        )
                    ).scalar()
                )
                for provider, capability in PROVIDER_CAPABILITY.items()
            }
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if not any(manage.values()):
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    return _ok(
        om.Connections(
            connections=[_connection(r) for r in rows],
            reviews=[
                om.ConnectionReviewItem(
                    review_id=str(v.review_id),
                    provider=v.provider,
                    provider_account_id=v.provider_account_id,
                    reason=v.reason,
                    found_at=v.found_at,
                    scope_kind=v.scope_kind,
                    scope_key=v.scope_key,
                )
                for v in reviews
            ],
            providers=[
                om.ProviderView(
                    key=p,  # type: ignore[arg-type]
                    label=PROVIDERS[p],
                    may_manage=manage[p],
                    operations=_operations(p, ()),
                )
                for p in PROVIDERS
            ],
        ),
        ctx,
    )


@router.get(
    "/connections/credentials",
    response_model=om.CredentialChoices,
    operation_id="getCredentialChoices",
    summary="Approved credential references for one provider, by label only",
    responses=ERRORS,
)
async def credential_choices(
    request: Request,
    provider: Annotated[
        str,
        Query(
            pattern=r"^(whatsapp|gmail|outlook|instagram|facebook_page|google_business_profile)$"
        ),
    ],
) -> JSONResponse:
    ctx = await _company(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.credential_choices(:p)",
        {"p": provider},
        action="connection.read",
        resource="connection",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(
        om.CredentialChoices(
            choices=[
                om.CredentialChoice(
                    credential_id=str(r.credential_id),
                    provider_account_id=r.provider_account_id,
                    label=r.label,
                )
                for r in rows
            ]
        ),
        ctx,
    )


@router.post(
    "/owner-candidates",
    response_model=om.OwnerCandidates,
    operation_id="findConnectionOwners",
    summary="Eligible owners for a connection's scope: selection IDs and names only",
    responses=LOOKUP_ERRORS,
)
async def owner_candidates(
    request: Request, body: Annotated[om.OwnerCandidatesRequest, Body()]
) -> JSONResponse:
    # A POST with the CSRF token: the scope travels in the body (never a URL a cache or log
    # keeps), and the answer is bound to this session.
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.connection_owner_candidates(:p, :cid, :pk, :pkey,"
        " CAST(:outlets AS text[]), :q, :limit)",
        {
            "p": body.provider,
            "cid": body.connection_id,
            "pk": body.parent_kind,
            "pkey": body.parent_key,
            "outlets": body.outlets,
            "q": body.query,
            "limit": body.limit,
        },
        action="connection.owner.lookup",
        resource="connection",
    )
    if isinstance(rows, JSONResponse):
        return rows
    return _ok(
        om.OwnerCandidates(
            candidates=[
                om.OwnerCandidate(
                    selection_id=r.selection_id, display_name=r.display_name, label=r.label
                )
                for r in rows[: body.limit]
            ],
            truncated=len(rows) > body.limit,
        ),
        ctx,
    )


def _routing_args(outlets: Sequence[om.RoutedOutlet]) -> tuple[list[str], list[str]]:
    return [o.outlet_key for o in outlets], [o.route_key or "" for o in outlets]


async def _saved(
    request: Request, ctx: SessionContext, connection_id: uuid.UUID
) -> om.ConnectionSaved | JSONResponse:
    rows = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.connections_list()",
        action="connection.read",
        resource="connection",
    )
    if isinstance(rows, JSONResponse):
        return rows
    for r in rows:
        if r.connection_id == connection_id:
            return om.ConnectionSaved(
                connection_id=str(r.connection_id), revision=r.revision, state=r.effective_state
            )
    return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)


@router.post(
    "/connections",
    response_model=om.ConnectionSaved,
    operation_id="registerConnection",
    summary="Register a company channel account with an approved credential reference",
    responses=ERRORS,
)
async def register_connection(
    request: Request, body: Annotated[om.ConnectionCreate, Body()]
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    if not set(body.allowed_operations) <= set(OPERATIONS[body.provider]):
        return await _refused(request, ctx, "invalid_request", "connection.register", "connection")
    keys, routes = _routing_args(body.outlets)
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.connection_register(:p, :acct, :name, :pk, :pkey, :owner,"
        " CAST(:ops AS text[]), :routing, CAST(:outlets AS text[]), CAST(:routes AS text[]),"
        " :cred, :reason, :c) AS id",
        {
            "p": body.provider,
            "acct": body.provider_account_id,
            "name": body.display_name,
            "pk": body.parent_kind,
            "pkey": body.parent_key,
            "owner": body.owner_selection,
            "ops": body.allowed_operations,
            "routing": body.routing,
            "outlets": keys,
            "routes": routes,
            "cred": body.credential_id,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="connection.register",
        resource="connection",
    )
    if isinstance(rows, JSONResponse):
        return rows
    saved = await _saved(request, ctx, rows[0].id)
    return saved if isinstance(saved, JSONResponse) else _ok(saved, ctx)


def _connection_id(value: str) -> uuid.UUID | None:
    return _uuid(value)


@router.post(
    "/connections/{connection_id}",
    response_model=om.ConnectionSaved,
    operation_id="updateConnection",
    summary="Change a connection's scope, owner or allowed operations at a revision",
    responses=ERRORS,
)
async def update_connection(
    request: Request,
    connection_id: Annotated[str, Path(max_length=40)],
    body: Annotated[om.ConnectionUpdate, Body()],
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    target = _connection_id(connection_id)
    if target is None:
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    keys, routes = _routing_args(body.outlets)
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.connection_update(:id, :rev, :name, :pk, :pkey, :oa, :owner,"
        " CAST(:ops AS text[]), :routing, CAST(:outlets AS text[]), CAST(:routes AS text[]),"
        " :reason, :c) AS revision",
        {
            "id": target,
            "rev": body.expected_revision,
            "name": body.display_name,
            "pk": body.parent_kind,
            "pkey": body.parent_key,
            "oa": body.owner_action,
            "owner": body.owner_selection,
            "ops": body.allowed_operations,
            "routing": body.routing,
            "outlets": keys,
            "routes": routes,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="connection.update",
        resource="connection",
    )
    if isinstance(rows, JSONResponse):
        return rows
    saved = await _saved(request, ctx, target)
    return saved if isinstance(saved, JSONResponse) else _ok(saved, ctx)


@router.post(
    "/connections/{connection_id}/state",
    response_model=om.ConnectionSaved,
    operation_id="changeConnectionState",
    summary="Disable, enable or revoke a connection (revocation ends its binding at once)",
    responses=ERRORS,
)
async def change_connection_state(
    request: Request,
    connection_id: Annotated[str, Path(max_length=40)],
    body: Annotated[om.ConnectionStateChange, Body()],
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    target = _connection_id(connection_id)
    if target is None:
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.connection_set_state(:id, :rev, :state, :reason, :c) AS revision",
        {
            "id": target,
            "rev": body.expected_revision,
            "state": body.state,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="connection.state",
        resource="connection",
    )
    if isinstance(rows, JSONResponse):
        return rows
    saved = await _saved(request, ctx, target)
    return saved if isinstance(saved, JSONResponse) else _ok(saved, ctx)


@router.post(
    "/connections/{connection_id}/reauthorise",
    response_model=om.ConnectionSaved,
    operation_id="reauthoriseConnection",
    summary="Attach a renewed, approved credential reference (needs a new local check)",
    responses=ERRORS,
)
async def reauthorise_connection(
    request: Request,
    connection_id: Annotated[str, Path(max_length=40)],
    body: Annotated[om.ConnectionReauthorise, Body()],
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    target = _connection_id(connection_id)
    if target is None:
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    rows = await _rows(
        request,
        ctx,
        "SELECT datamatic.connection_reauthorise(:id, :rev, :cred, :reason, :c) AS revision",
        {
            "id": target,
            "rev": body.expected_revision,
            "cred": body.credential_id,
            "reason": body.reason,
            "c": _rid(request),
        },
        action="connection.reauthorise",
        resource="connection",
    )
    if isinstance(rows, JSONResponse):
        return rows
    saved = await _saved(request, ctx, target)
    return saved if isinstance(saved, JSONResponse) else _ok(saved, ctx)


CHECK_MESSAGES = {
    "ok": "Local check passed. The provider has not been contacted.",
    "expired": "The test authorisation has expired. Reauthorise the connection.",
    "failed": "The local check could not resolve the credential reference.",
    "unavailable": "The credential store could not be reached. Nothing changed.",
    "stale": "The connection changed while the check ran. The result was not applied.",
    "owner_required": (
        "The owner stopped being eligible while the check ran. The result was not applied: "
        "choose an eligible owner, then check again."
    ),
}


@router.post(
    "/connections/{connection_id}/verify",
    response_model=om.ConnectionCheck,
    operation_id="verifyConnection",
    summary="Run a local check bound to the current revision (no provider is contacted)",
    responses=ERRORS,
)
async def verify_connection(
    request: Request, connection_id: Annotated[str, Path(max_length=40)]
) -> JSONResponse:
    ctx = await _writer(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    target = _connection_id(connection_id)
    if target is None:
        return _error(request, 403, "not_permitted", "This isn't available to you.", ctx)
    started = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.connection_check_start(:id, :c)",
        {"id": target, "c": _rid(request)},
        action="connection.check.start",
        resource="connection",
    )
    if isinstance(started, JSONResponse):
        return started
    check = started[0]
    adapter: CredentialAdapter = _identity(request).credentials or NoCredentialStore()
    try:
        result = await adapter.check(ctx, check.handle, check.store)
    except (SQLAlchemyError, OSError):
        result = None
    del check  # the handle goes no further than the adapter
    outcome = result.outcome if result is not None else "unavailable"
    finished = await _rows(
        request,
        ctx,
        "SELECT * FROM datamatic.connection_check_finish(:k, :o, :until, CAST(:accts AS text[]),"
        " :c)",
        {
            "k": started[0].check_id,
            "o": outcome,
            "until": result.valid_until if result is not None else None,
            "accts": list(result.accounts) if result is not None else [],
            "c": _rid(request),
        },
        action="connection.check.finish",
        resource="connection",
    )
    if isinstance(finished, JSONResponse):
        return finished
    f = finished[0]
    return _ok(
        om.ConnectionCheck(
            outcome=f.outcome,
            state=f.state,
            revision=f.connection_revision,
            message=CHECK_MESSAGES[f.outcome],
        ),
        ctx,
    )


#: Every route this module serves. The factory refuses to start if this drifts.
ONBOARDING_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/setup/status"),
        ("POST", "/api/v1/setup/claim"),
        ("GET", "/api/v1/setup/organisation"),
        ("POST", "/api/v1/setup/organisation/nodes"),
        ("POST", "/api/v1/setup/organisation/nodes/{kind}/{key}"),
        ("POST", "/api/v1/setup/organisation/nodes/{kind}/{key}/owner"),
        ("POST", "/api/v1/setup/organisation/nodes/{kind}/{key}/owner-candidates"),
        ("GET", "/api/v1/setup/organisation/nodes/{kind}/{key}/owners"),
        ("GET", "/api/v1/setup/people"),
        ("POST", "/api/v1/setup/people/assignees"),
        ("GET", "/api/v1/setup/people/{employee_id}/access"),
        ("POST", "/api/v1/setup/people/{employee_id}/access"),
        ("GET", "/api/v1/setup/mappings"),
        ("POST", "/api/v1/setup/mappings/batches"),
        ("POST", "/api/v1/setup/mappings/batches/{batch_id}/confirm"),
        ("POST", "/api/v1/setup/mappings/decisions"),
        ("GET", "/api/v1/setup/mappings/reconciliation"),
        ("GET", "/api/v1/setup/connections"),
        ("GET", "/api/v1/setup/connections/credentials"),
        ("POST", "/api/v1/setup/owner-candidates"),
        ("POST", "/api/v1/setup/connections"),
        ("POST", "/api/v1/setup/connections/{connection_id}"),
        ("POST", "/api/v1/setup/connections/{connection_id}/state"),
        ("POST", "/api/v1/setup/connections/{connection_id}/reauthorise"),
        ("POST", "/api/v1/setup/connections/{connection_id}/verify"),
    }
)
