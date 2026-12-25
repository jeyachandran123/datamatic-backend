"""Signed-in API: sign-in, sessions, the employee's own access, Today, administration.

Mounted only when ``DATAMATIC_IDENTITY=oidc`` (data mode). The web app's server is
the only caller: it holds the session cookie and forwards the session token in
``X-Datamatic-Session``; the browser never talks to this API directly.

Every scoped read follows the same order:

1. resolve the session (database clock; revoked, expired or disabled: 401),
2. read inside a transaction whose row-level policies see only this session's
   employee (an outlet that is not theirs and one that does not exist look the
   same: 403 ``scope_not_available``),
3. before releasing anything, recheck the employee's *current committed* access in a
   new transaction, after the release gate, and send nothing if it has gone.

Responses are ``no-store, private``. A state change needs the session's CSRF token.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Body, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.errors import ErrorBody, error_response
from app.datamatic.identity import models as im
from app.datamatic.identity.capabilities import CATALOGUE
from app.datamatic.identity.oidc import OidcClient, SignInError
from app.datamatic.identity.phone import PhoneLinks
from app.datamatic.identity.sessions import SessionContext, SessionStore, audit, scoped
from app.datamatic.today import models as m

logger = logging.getLogger("datamatic.identity")

SESSION_HEADER = "x-datamatic-session"
CSRF_HEADER = "x-datamatic-csrf"
ROTATED_HEADER = "X-Datamatic-Session-Rotated"
ACCESS_HEADER = "X-Datamatic-Access-Version"
NO_STORE = {"Cache-Control": "no-store, private", "Pragma": "no-cache"}

OUTLET_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
SNAPSHOT_PATTERN = r"^snap-[a-z0-9-]{1,80}$"
SUBJECT_PATTERN = r"^(metric|exception):[a-z0-9_-]{1,64}$"

DENIED = "This outlet isn't available to you."
MISMATCH = "This figure belongs to a different version of Today. Refresh Today and try again."
UNAVAILABLE = "Datamatic is temporarily unavailable. Try again shortly."
SIGN_IN_MESSAGES = {
    "callback_invalid": "That sign-in link has expired or was already used. Sign in again.",
    "sign_in_cancelled": "Sign-in was cancelled.",
    "mfa_required": "Your company sign-in did not include a second factor. Sign in again "
    "and complete the verification step.",
    "not_authorised": "Your company account isn't set up for Datamatic. Contact your "
    "administrator.",
    "issuer_unavailable": "Company sign-in is temporarily unavailable. Try again shortly.",
}


@dataclass
class Identity:
    engine: AsyncEngine
    sessions: SessionStore
    oidc: OidcClient
    phone: PhoneLinks
    issuer: str
    #: DM-05: resolves connection credential references for local checks (never a value).
    credentials: Any = None


def _identity(request: Request) -> Identity:
    identity: Identity = request.app.state.identity
    return identity


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _error(
    request: Request, status: int, code: str, message: str, ctx: SessionContext | None = None
) -> JSONResponse:
    response = error_response(status, code, message, _rid(request))
    response.headers.update(NO_STORE)
    if ctx is not None and ctx.rotated_token:
        response.headers[ROTATED_HEADER] = ctx.rotated_token
    return response


def _ok(
    body: BaseModel, ctx: SessionContext | None = None, *, access_version: int | None = None
) -> JSONResponse:
    response = JSONResponse(body.model_dump(mode="json"), headers=dict(NO_STORE))
    if ctx is not None and ctx.rotated_token:
        response.headers[ROTATED_HEADER] = ctx.rotated_token
    if access_version is not None:
        response.headers[ACCESS_HEADER] = str(access_version)
    return response


def _unavailable(request: Request) -> JSONResponse:
    return _error(request, 503, "unavailable", UNAVAILABLE)


async def _session(request: Request) -> SessionContext | JSONResponse:
    token = request.headers.get(SESSION_HEADER)
    if not token:
        return _error(request, 401, "no_session", "You are not signed in.")
    try:
        ctx = await _identity(request).sessions.resolve(token)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if ctx is None:
        return _error(request, 401, "session_ended", "Your session has ended. Sign in again.")
    return ctx


#: DM-04A: sign-in and sign-out outcomes a trace span may carry. Fixed codes only: anything
#: else is recorded as "other", so no value from a request, a token or the issuer can reach
#: a span.
AUTH_SPAN_REASONS = frozenset(
    {
        "callback_invalid",
        "sign_in_cancelled",
        "mfa_required",
        "token_invalid",
        "exchange_failed",
        "issuer_unavailable",
        "not_provisioned",
        "not_an_employee",
        "employee_disabled",
        "employee_exited",
        "employee_suspended",
        "csrf",
        "setup_session",
    }
)
AUTH_SPAN_RESULTS = frozenset({"allowed", "denied", "changed"})


def _annotate_auth_span(action: str, result: str, reason: str | None) -> None:
    """Mark the request's span with the sign-in outcome: fixed codes, never values."""
    if action not in ("auth.sign_in", "auth.sign_out"):
        return
    from opentelemetry import trace

    span = trace.get_current_span()
    if not span.is_recording():
        return
    span.set_attribute("datamatic.auth.action", action)
    span.set_attribute("datamatic.auth.result", result if result in AUTH_SPAN_RESULTS else "other")
    if reason is not None:
        span.set_attribute(
            "datamatic.auth.reason", reason if reason in AUTH_SPAN_REASONS else "other"
        )


async def _audit_quietly(request: Request, **fields: Any) -> None:
    """Security decisions are audited; an audit outage never turns a refusal into access."""
    _annotate_auth_span(
        str(fields.get("action", "")), str(fields.get("result", "")), fields.get("reason")
    )
    try:
        await audit(_identity(request).engine, correlation=_rid(request), **fields)
    except (SQLAlchemyError, OSError):
        logger.warning("audit write failed", extra={"request_id": _rid(request)})


ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "No session, or the session has ended."},
    403: {"model": ErrorBody, "description": "Not available to this employee."},
    503: {"model": ErrorBody, "description": "Temporarily unavailable."},
}

router = APIRouter(prefix="/api/v1")


# ── sign-in ─────────────────────────────────────────────────────────────────────


@router.post(
    "/auth/sign-in",
    response_model=im.SignInStart,
    operation_id="startSignIn",
    summary="Start company sign-in (authorization code flow with PKCE)",
    responses={503: ERRORS[503]},
)
async def start_sign_in(
    request: Request, body: Annotated[im.SignInRequest, Body()]
) -> JSONResponse:
    identity = _identity(request)
    try:
        pending, return_path = await identity.sessions.begin_sign_in(body.return_path)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    url = identity.oidc.authorization_url(
        state=pending.state, nonce=pending.nonce, code_verifier=pending.code_verifier
    )
    return _ok(
        im.SignInStart(authorization_url=url, binding=pending.binding, return_path=return_path)
    )


@router.post(
    "/auth/callback",
    response_model=im.SessionIssued,
    operation_id="completeSignIn",
    summary="Complete company sign-in: one-time state, code exchange, MFA, employee",
    responses={400: {"model": ErrorBody, "description": "Invalid or used callback."}, **ERRORS},
)
async def complete_sign_in(
    request: Request, body: Annotated[im.CallbackRequest, Body()]
) -> JSONResponse:
    identity = _identity(request)
    try:
        claimed = await identity.sessions.claim_sign_in(body.binding, body.state)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if claimed is None:
        await _audit_quietly(
            request,
            action="auth.sign_in",
            resource_kind="session",
            result="denied",
            reason="callback_invalid",
        )
        return _error(request, 400, "callback_invalid", SIGN_IN_MESSAGES["callback_invalid"])
    if body.error or not body.code:
        await _audit_quietly(
            request,
            action="auth.sign_in",
            resource_kind="session",
            result="denied",
            reason="sign_in_cancelled",
        )
        return _error(request, 401, "sign_in_cancelled", SIGN_IN_MESSAGES["sign_in_cancelled"])
    try:
        verified = await identity.oidc.exchange(
            code=body.code, code_verifier=claimed.code_verifier, nonce=claimed.nonce
        )
    except SignInError as refused:
        code = {"exchange_failed": "callback_invalid", "token_invalid": "callback_invalid"}.get(
            refused.code, refused.code
        )
        status = {"callback_invalid": 400, "mfa_required": 401, "issuer_unavailable": 503}[code]
        await _audit_quietly(
            request,
            action="auth.sign_in",
            resource_kind="session",
            result="denied",
            reason=refused.code,
        )
        return _error(request, status, code, SIGN_IN_MESSAGES[code])
    try:
        async with identity.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM datamatic.resolve_identity(:i, :s)"),
                    {"i": verified.issuer, "s": verified.subject},
                )
            ).first()
        if row is not None and row.status == "pending" and row.kind == "employee":
            # DM-05: a designated first administrator. Only while their designation is
            # live, only with MFA (the exchange above already refused anything less), and
            # only into a setup session that can do nothing but claim the installation.
            async with identity.engine.begin() as conn:
                live = (
                    await conn.execute(
                        text("SELECT datamatic.designation_live(:i, :s)"),
                        {"i": verified.issuer, "s": verified.subject},
                    )
                ).scalar()
            if live:
                token = await identity.sessions.create(
                    row.employee_id, verified.acr, verified.auth_time, purpose="setup"
                )
                await _audit_quietly(
                    request,
                    action="auth.sign_in",
                    resource_kind="session",
                    result="allowed",
                    actor=row.employee_id,
                    reason="setup_session",
                )
                return _ok(im.SessionIssued(session_token=token, return_path="/setup"))
        if row is None or row.status != "active" or row.kind != "employee":
            # Unknown, disabled, exited or not an employee: one answer for all of them.
            await _audit_quietly(
                request,
                action="auth.sign_in",
                resource_kind="session",
                result="denied",
                target=row.employee_id if row is not None else None,
                reason=_inactive_reason(row),
            )
            return _error(request, 403, "not_authorised", SIGN_IN_MESSAGES["not_authorised"])
        token = await identity.sessions.create(row.employee_id, verified.acr, verified.auth_time)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    await _audit_quietly(
        request,
        action="auth.sign_in",
        resource_kind="session",
        result="allowed",
        actor=row.employee_id,
    )
    return _ok(im.SessionIssued(session_token=token, return_path=claimed.return_path))


def _inactive_reason(row: Any) -> str:
    if row is None:
        return "not_provisioned"
    if row.status != "active":
        return f"employee_{row.status}"
    return "not_an_employee"


@router.post(
    "/auth/sign-out",
    response_model=im.SignedOut,
    operation_id="signOut",
    summary="End this session (needs the CSRF token)",
    responses=ERRORS,
)
async def sign_out(request: Request) -> JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return _ok(im.SignedOut(status="signed_out")) if ctx.status_code == 401 else ctx
    identity = _identity(request)
    if not identity.sessions.csrf_ok(ctx, request.headers.get(CSRF_HEADER)):
        await _audit_quietly(
            request,
            action="auth.sign_out",
            resource_kind="session",
            result="denied",
            actor=ctx.employee_id,
            reason="csrf",
        )
        return _error(request, 403, "csrf_failed", "This request could not be verified.")
    try:
        await identity.sessions.revoke(ctx, "logout")
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    await _audit_quietly(
        request,
        action="auth.sign_out",
        resource_kind="session",
        result="changed",
        actor=ctx.employee_id,
    )
    return _ok(im.SignedOut(status="signed_out"))


# ── the employee's own access ───────────────────────────────────────────────────


@router.get(
    "/me",
    response_model=im.MeResponse,
    operation_id="getMe",
    summary="Safe identity details, effective capabilities and permitted scopes",
    responses=ERRORS,
)
async def me(request: Request) -> JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    identity = _identity(request)
    if ctx.purpose == "setup":
        # A designated first administrator before the claim: no capabilities, no outlets.
        setup = im.MeResponse(
            employee=im.EmployeeSummary(display_name=ctx.display_name, role_label=ctx.role_label),
            capabilities=[],
            scopes=[],
            outlets=[],
            access_version=int(ctx.access_epoch),
            csrf_token=identity.sessions.csrf_token(ctx),
            session=im.SessionTimes(
                idle_expires_at=ctx.idle_expires_at, absolute_expires_at=ctx.absolute_expires_at
            ),
            session_kind="setup",
        )
        return _ok(setup, ctx, access_version=int(ctx.access_epoch))
    try:
        async with scoped(identity.engine, ctx) as conn:
            grants = (
                await conn.execute(
                    text(
                        "SELECT g.capability, n.kind, n.key, n.name FROM datamatic.access_grant g"
                        " JOIN datamatic.scope_node n ON n.id = g.scope_node_id"
                        " WHERE g.revoked_at IS NULL AND g.valid_from <= now()"
                        " AND (g.valid_until IS NULL OR now() < g.valid_until)"
                        " ORDER BY g.capability, n.kind, n.key"
                    )
                )
            ).all()
            outlets = (
                await conn.execute(text("SELECT * FROM datamatic.readable_outlets('today.read')"))
            ).all()
            epoch = (
                await conn.execute(
                    text(
                        "SELECT access_epoch FROM datamatic.employee"
                        " WHERE id = datamatic.current_employee()"
                    )
                )
            ).scalar()
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if epoch is None:
        return _error(request, 401, "session_ended", "Your session has ended. Sign in again.")
    body = im.MeResponse(
        employee=im.EmployeeSummary(display_name=ctx.display_name, role_label=ctx.role_label),
        capabilities=sorted({g.capability for g in grants}),
        scopes=[
            im.ScopeGrant(
                capability=g.capability, scope_kind=g.kind, scope_key=g.key, scope_name=g.name
            )
            for g in grants
        ],
        outlets=[_outlet(o) for o in outlets],
        access_version=int(epoch),
        csrf_token=identity.sessions.csrf_token(ctx),
        session=im.SessionTimes(
            idle_expires_at=ctx.idle_expires_at, absolute_expires_at=ctx.absolute_expires_at
        ),
    )
    return _ok(body, ctx, access_version=int(epoch))


def _outlet(row: Any) -> m.OutletOption:
    return m.OutletOption(
        outlet_id=row.key,
        name=row.name,
        market=row.market or "—",
        timezone=row.timezone or "UTC",
        currency=row.currency or "SGD",
    )


# ── Today, read through row-level security and released only after a recheck ────


async def _release_check(
    identity: Identity, ctx: SessionContext, capability: str, node: uuid.UUID
) -> int | None:
    """The employee's access *now*, after the release gate. None: send nothing."""
    async with scoped(identity.engine, ctx) as conn:
        await conn.execute(text("SET LOCAL lock_timeout = '15s'"))
        await conn.execute(text("SET LOCAL statement_timeout = '20s'"))
        await conn.execute(text("SELECT datamatic.release_gate()"))
        row = (
            await conn.execute(
                text(
                    "SELECT datamatic.may(:c, :n) AS ok, (SELECT access_epoch FROM"
                    " datamatic.employee WHERE id = datamatic.current_employee()) AS epoch"
                ),
                {"c": capability, "n": node},
            )
        ).one()
    return int(row.epoch) if row.ok and row.epoch is not None else None


@router.get(
    "/outlets",
    response_model=im.SignedInOutlets,
    operation_id="getOutlets",
    summary="Outlets this employee may open now",
    responses=ERRORS,
)
async def outlets(request: Request) -> JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    identity = _identity(request)
    try:
        async with scoped(identity.engine, ctx) as conn:
            rows = (
                await conn.execute(text("SELECT * FROM datamatic.readable_outlets('today.read')"))
            ).all()
            epoch = (
                await conn.execute(
                    text(
                        "SELECT access_epoch FROM datamatic.employee"
                        " WHERE id = datamatic.current_employee()"
                    )
                )
            ).scalar()
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if epoch is None:
        return _error(request, 401, "session_ended", "Your session has ended. Sign in again.")
    listed = [_outlet(r) for r in rows]
    body = im.SignedInOutlets(
        data_label="sample",
        viewer=m.Viewer(display_name=ctx.display_name, role=ctx.role_label),
        outlets=listed,
        default_outlet_id=listed[0].outlet_id if listed else None,
    )
    return _ok(body, ctx, access_version=int(epoch))


@router.get(
    "/today",
    response_model=m.TodayResponse,
    operation_id="getToday",
    summary="Today for one outlet the employee may read",
    responses={**ERRORS, 404: {"model": ErrorBody, "description": "No briefing published yet."}},
)
async def today(
    request: Request, outlet_id: Annotated[str, Query(pattern=OUTLET_PATTERN)]
) -> JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    identity = _identity(request)
    try:
        async with scoped(identity.engine, ctx) as conn:
            node = (
                await conn.execute(
                    text("SELECT datamatic.permitted_outlet('today.read', :k)"), {"k": outlet_id}
                )
            ).scalar()
            row = None
            if node is not None:
                row = (
                    await conn.execute(
                        text(
                            "SELECT today FROM datamatic.today_snapshot WHERE outlet_node_id ="
                            " :n AND current ORDER BY trading_date DESC LIMIT 1"
                        ),
                        {"n": node},
                    )
                ).first()
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if node is None:
        await _audit_quietly(
            request,
            action="today.read",
            resource_kind="outlet_day",
            result="denied",
            actor=ctx.employee_id,
            reason="no_grant",
        )
        return _error(request, 403, "scope_not_available", DENIED, ctx)
    if row is None:
        return _error(
            request, 404, "no_briefing", "No briefing has been published for this outlet yet.", ctx
        )
    body = m.TodayResponse.model_validate(row.today)
    try:
        version = await _release_check(identity, ctx, "today.read", node)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if version is None:
        await _audit_quietly(
            request,
            action="today.read",
            resource_kind="outlet_day",
            result="denied",
            actor=ctx.employee_id,
            scope=node,
            reason="access_changed_during_read",
        )
        return _error(request, 403, "scope_not_available", DENIED, ctx)
    return _ok(body, ctx, access_version=version)


@router.get(
    "/today/evidence",
    response_model=m.EvidenceResponse,
    operation_id="getTodayEvidence",
    summary="Calculation and source records behind one figure, for its own snapshot",
    responses={
        **ERRORS,
        404: {"model": ErrorBody, "description": "No such figure."},
        409: {"model": ErrorBody, "description": "Snapshot does not match."},
    },
)
async def evidence(
    request: Request,
    outlet_id: Annotated[str, Query(pattern=OUTLET_PATTERN)],
    trading_date: Annotated[date, Query()],
    snapshot_id: Annotated[str, Query(pattern=SNAPSHOT_PATTERN)],
    subject: Annotated[str, Query(pattern=SUBJECT_PATTERN)],
) -> JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    identity = _identity(request)
    try:
        async with scoped(identity.engine, ctx) as conn:
            node = (
                await conn.execute(
                    text("SELECT datamatic.permitted_outlet('today.read', :k)"), {"k": outlet_id}
                )
            ).scalar()
            snap = doc = None
            if node is not None:
                snap = (
                    await conn.execute(
                        text(
                            "SELECT outlet_node_id, trading_date FROM datamatic.today_snapshot"
                            " WHERE snapshot_id = :s"
                        ),
                        {"s": snapshot_id},
                    )
                ).first()
                if (
                    snap is not None
                    and snap.outlet_node_id == node
                    and (snap.trading_date == trading_date)
                ):
                    doc = (
                        await conn.execute(
                            text(
                                "SELECT document FROM datamatic.today_evidence"
                                " WHERE snapshot_id = :s AND subject = :j"
                            ),
                            {"s": snapshot_id, "j": subject},
                        )
                    ).first()
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if node is None:
        await _audit_quietly(
            request,
            action="today.evidence.read",
            resource_kind="outlet_day",
            result="denied",
            actor=ctx.employee_id,
            reason="no_grant",
        )
        return _error(request, 403, "scope_not_available", DENIED, ctx)
    if snap is None or snap.outlet_node_id != node or snap.trading_date != trading_date:
        # Unknown, another outlet's or another day's: the same answer, with no data.
        return _error(request, 409, "snapshot_mismatch", MISMATCH, ctx)
    if doc is None:
        return _error(request, 404, "not_found", "Not found.", ctx)
    body = m.EvidenceResponse.model_validate(doc.document)
    try:
        version = await _release_check(identity, ctx, "today.read", node)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    if version is None:
        await _audit_quietly(
            request,
            action="today.evidence.read",
            resource_kind="outlet_day",
            result="denied",
            actor=ctx.employee_id,
            scope=node,
            reason="access_changed_during_read",
        )
        return _error(request, 403, "scope_not_available", DENIED, ctx)
    return _ok(body, ctx, access_version=version)


# ── administration: metadata and access changes, never business content ─────────

ADMIN_REFUSALS = {"not_permitted", "self_change", "not_found", "not_authenticated"}


def _sql_refusal(exc: DBAPIError) -> str | None:
    diag = getattr(getattr(exc, "orig", None), "diag", None)
    message = getattr(diag, "message_primary", None)
    if message in ADMIN_REFUSALS or message == "invalid_request":
        return str(message)
    return None


async def _admin_session(request: Request) -> SessionContext | JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    if not _identity(request).sessions.csrf_ok(ctx, request.headers.get(CSRF_HEADER)):
        await _audit_quietly(
            request,
            action="access.change",
            resource_kind="grant",
            result="denied",
            actor=ctx.employee_id,
            reason="csrf",
        )
        return _error(request, 403, "csrf_failed", "This request could not be verified.", ctx)
    return ctx


def _target(employee_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(employee_id)
    except ValueError:
        return None


@router.get(
    "/admin/employees/{employee_id}/grants",
    response_model=im.EmployeeGrants,
    operation_id="getEmployeeGrants",
    summary="An employee's grants within the administrator's scope (metadata only)",
    responses=ERRORS,
)
async def employee_grants(
    request: Request, employee_id: Annotated[str, Path(max_length=40)]
) -> JSONResponse:
    ctx = await _session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    target = _target(employee_id)
    rows: list[Any] = []
    if target is not None:
        try:
            async with scoped(_identity(request).engine, ctx) as conn:
                rows = list(
                    (
                        await conn.execute(
                            text("SELECT * FROM datamatic.employee_grants(:t)"), {"t": target}
                        )
                    ).all()
                )
        except (SQLAlchemyError, OSError):
            return _unavailable(request)
    return _ok(
        im.EmployeeGrants(
            grants=[
                im.GrantSummary(
                    grant_id=str(r.grant_id),
                    capability=r.capability,
                    scope_kind=r.scope_kind,
                    scope_key=r.scope_key,
                )
                for r in rows
            ]
        ),
        ctx,
    )


@router.post(
    "/admin/employees/{employee_id}/grants",
    response_model=im.GrantChanged,
    operation_id="changeEmployeeGrants",
    summary="Revoke and add grants in one audited transaction (needs CSRF)",
    responses={**ERRORS, 422: {"model": ErrorBody, "description": "Invalid change."}},
)
async def change_grants(
    request: Request,
    employee_id: Annotated[str, Path(max_length=40)],
    body: Annotated[im.GrantChange, Body()],
) -> JSONResponse:
    ctx = await _admin_session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    identity = _identity(request)
    target = _target(employee_id)
    revoke = [_target(g) for g in body.revoke]
    if target is None or any(g is None for g in revoke):
        return _error(request, 403, "not_permitted", "This change isn't permitted.", ctx)
    for addition in body.add:
        known = CATALOGUE.get(addition.capability)
        if (
            known is None
            or known.deferred
            or not known.employee_only
            or addition.scope_kind not in known.scopes
        ):
            # Only catalogued, current employee capabilities, at a scope kind they allow.
            return await _refused(request, ctx, "invalid_request")
    try:
        async with scoped(identity.engine, ctx) as conn:
            scopes: list[uuid.UUID] = []
            for addition in body.add:
                node = (
                    await conn.execute(
                        text("SELECT datamatic.node_by_key(:k, :key)"),
                        {"k": addition.scope_kind, "key": addition.scope_key},
                    )
                ).scalar()
                if node is None:
                    raise PermissionError
                scopes.append(node)
            changed: int = (
                await conn.execute(
                    text(
                        "SELECT datamatic.change_grants(:t, CAST(:r AS uuid[]),"
                        " CAST(:c AS text[]), CAST(:s AS uuid[]), :reason, :corr)"
                    ),
                    {
                        "t": target,
                        "r": revoke,
                        "c": [a.capability for a in body.add],
                        "s": scopes,
                        "reason": body.reason,
                        "corr": _rid(request),
                    },
                )
            ).scalar_one()
    except PermissionError:
        return await _refused(request, ctx, "not_permitted")
    except DBAPIError as exc:
        refusal = _sql_refusal(exc)
        if refusal is None:
            return _unavailable(request)
        return await _refused(request, ctx, refusal)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    return _ok(im.GrantChanged(changed=int(changed), access_version_changed=True), ctx)


async def _refused(request: Request, ctx: SessionContext, refusal: str) -> JSONResponse:
    await _audit_quietly(
        request,
        action="access.change",
        resource_kind="grant",
        result="denied",
        actor=ctx.employee_id,
        reason=refusal,
    )
    if refusal == "invalid_request":
        return _error(request, 422, "invalid_request", "The request was not valid.", ctx)
    # Not permitted, self-change and an unknown target all get the same answer.
    return _error(request, 403, "not_permitted", "This change isn't permitted.", ctx)


@router.post(
    "/admin/employees/{employee_id}/status",
    response_model=im.StatusChanged,
    operation_id="changeEmployeeStatus",
    summary="Disable, re-enable or mark an employee as exited (needs CSRF)",
    responses={**ERRORS, 422: {"model": ErrorBody, "description": "Invalid change."}},
)
async def change_status(
    request: Request,
    employee_id: Annotated[str, Path(max_length=40)],
    body: Annotated[im.StatusChange, Body()],
) -> JSONResponse:
    ctx = await _admin_session(request)
    if isinstance(ctx, JSONResponse):
        return ctx
    target = _target(employee_id)
    if target is None:
        return _error(request, 403, "not_permitted", "This change isn't permitted.", ctx)
    try:
        async with scoped(_identity(request).engine, ctx) as conn:
            await conn.execute(
                text("SELECT datamatic.set_employee_status(:t, :s, :r, :c)"),
                {"t": target, "s": body.status, "r": body.reason, "c": _rid(request)},
            )
    except DBAPIError as exc:
        refusal = _sql_refusal(exc)
        if refusal is None:
            return _unavailable(request)
        return await _refused(request, ctx, refusal)
    except (SQLAlchemyError, OSError):
        return _unavailable(request)
    return _ok(im.StatusChanged(status=body.status), ctx)


#: Every route this module serves. The factory refuses to start if this drifts.
IDENTITY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/auth/sign-in"),
        ("POST", "/api/v1/auth/callback"),
        ("POST", "/api/v1/auth/sign-out"),
        ("GET", "/api/v1/me"),
        ("GET", "/api/v1/outlets"),
        ("GET", "/api/v1/today"),
        ("GET", "/api/v1/today/evidence"),
        ("GET", "/api/v1/admin/employees/{employee_id}/grants"),
        ("POST", "/api/v1/admin/employees/{employee_id}/grants"),
        ("POST", "/api/v1/admin/employees/{employee_id}/status"),
    }
)
