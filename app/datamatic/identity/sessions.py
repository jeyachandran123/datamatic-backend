"""Opaque server-side sessions in PostgreSQL, and the one-time sign-in transaction.

The browser holds one random token in a Secure, HttpOnly, host-only cookie set by
the web app. PostgreSQL holds only its SHA-256. The token is rotated on a schedule;
the previous one stays valid for a short grace (concurrent tabs) and is refused
after it. Idle and absolute expiry, revocation and the employee's status are all
decided on the database clock by ``datamatic.session_state``.

The sign-in transaction binds state, nonce and the PKCE verifier to the browser that
started it (a separate short-lived cookie) and can be consumed exactly once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.datamatic.settings import RuntimeSettings

#: Shape of every token this module issues (32 random bytes, URL-safe base64).
TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
SIGN_IN_TTL_SECONDS = 600
#: Local paths a sign-in may return to. Anything else returns to Today. DM-05 adds Setup and
#: its five steps (resume after sign-in); DM-05A adds Workflow health, its lists and one job.
_UUID = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
RETURN_PATHS = re.compile(
    r"^/today(?:\?(?:outlet|owner|evidence)=[A-Za-z0-9:_%.-]{1,120}"
    r"(?:&(?:outlet|owner|evidence)=[A-Za-z0-9:_%.-]{1,120}){0,2})?$"
    r"|^/setup(?:\?step=(?:organisation|people|mappings|connections|review))?$"
    r"|^/connections/workflow-health(?:\?(?:show=(?:attention|waiting|sent|all)"
    r"(?:&job=" + _UUID + r")?|job=" + _UUID + r"))?$"
)
DEFAULT_RETURN = "/today"


def new_token() -> str:
    return secrets.token_urlsafe(32)


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


def safe_return_path(candidate: str | None) -> str:
    if candidate and RETURN_PATHS.fullmatch(candidate):
        return candidate
    return DEFAULT_RETURN


@dataclass(frozen=True)
class SessionContext:
    session_id: uuid.UUID
    employee_id: uuid.UUID
    #: Hex SHA-256 of the session's *current* token: the only identity the database sees.
    token_hash_hex: str
    display_name: str
    role_label: str
    access_epoch: int
    idle_expires_at: datetime
    absolute_expires_at: datetime
    #: A new token when this request rotated the session (for the web app's cookie only).
    rotated_token: str | None = None
    #: DM-05: ``company`` (an active employee) or ``setup`` (a pending, designated first
    #: administrator who may only claim the installation).
    purpose: str = "company"


@dataclass(frozen=True)
class PendingSignIn:
    binding: str
    state: str
    nonce: str
    code_verifier: str


@dataclass(frozen=True)
class ClaimedSignIn:
    nonce: str
    code_verifier: str
    return_path: str


class SessionStore:
    def __init__(self, engine: AsyncEngine, settings: RuntimeSettings, key: bytes) -> None:
        self.engine = engine
        self.settings = settings
        self._key = key

    # ── sign-in transactions ─────────────────────────────────────────────────
    async def begin_sign_in(self, return_path: str | None) -> tuple[PendingSignIn, str]:
        pending = PendingSignIn(new_token(), new_token(), new_token(), secrets.token_urlsafe(48))
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM datamatic.auth_transaction WHERE expires_at < now()"
                    " - interval '1 hour'"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO datamatic.auth_transaction (binding_hash, state_hash, nonce,"
                    " code_verifier, return_path, expires_at) VALUES (:b, :s, :n, :v, :r,"
                    " now() + make_interval(secs => :ttl))"
                ),
                {
                    "b": digest(pending.binding),
                    "s": digest(pending.state),
                    "n": pending.nonce,
                    "v": pending.code_verifier,
                    "r": safe_return_path(return_path),
                    "ttl": SIGN_IN_TTL_SECONDS,
                },
            )
        return pending, safe_return_path(return_path)

    async def claim_sign_in(self, binding: str, state: str) -> ClaimedSignIn | None:
        """Consume the transaction once. Wrong browser, wrong state, used or expired: None."""
        if not (TOKEN.fullmatch(binding) and TOKEN.fullmatch(state)):
            return None
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "UPDATE datamatic.auth_transaction SET consumed_at = now()"
                        " WHERE binding_hash = :b AND consumed_at IS NULL AND now() < expires_at"
                        " RETURNING state_hash, nonce, code_verifier, return_path"
                    ),
                    {"b": digest(binding)},
                )
            ).first()
            if row is None:
                return None
            # The verifier is single-use: clear it whatever the state comparison says.
            await conn.execute(
                text(
                    "UPDATE datamatic.auth_transaction SET code_verifier = '', nonce = ''"
                    " WHERE binding_hash = :b"
                ),
                {"b": digest(binding)},
            )
        if not hmac.compare_digest(bytes(row.state_hash), digest(state)):
            return None
        return ClaimedSignIn(row.nonce, row.code_verifier, row.return_path)

    # ── sessions ─────────────────────────────────────────────────────────────
    async def create(
        self, employee_id: uuid.UUID, acr: str, auth_time: datetime, purpose: str = "company"
    ) -> str:
        if purpose not in ("company", "setup"):
            raise ValueError("unknown session purpose")
        token = new_token()
        s = self.settings
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO datamatic.session (token_hash, employee_id, auth_acr, auth_time,"
                    " idle_expires_at, absolute_expires_at, purpose) VALUES (:h, :e, :acr, :t,"
                    " now() + make_interval(secs => :idle), now() + make_interval(secs => :abs),"
                    " :purpose)"
                ),
                {
                    "h": digest(token),
                    "e": employee_id,
                    "acr": acr,
                    "t": auth_time,
                    "idle": s.session_idle_seconds,
                    "abs": s.session_absolute_seconds,
                    "purpose": purpose,
                },
            )
        return token

    async def resolve(self, token: str | None) -> SessionContext | None:
        if not token or not TOKEN.fullmatch(token):
            return None
        s = self.settings
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM datamatic.session_lookup(:h)"), {"h": digest(token)}
                )
            ).first()
            if row is None or not row.valid:
                return None
            current_hash: bytes = bytes(row.current_hash)
            rotated: str | None = None
            elapsed = (row.db_now - row.rotated_at).total_seconds()
            if row.matched_current and elapsed >= s.session_rotate_seconds:
                fresh = new_token()
                result = await conn.execute(
                    text(
                        "UPDATE datamatic.session SET previous_token_hash = token_hash,"
                        " previous_valid_until = now() + make_interval(secs => :grace),"
                        " token_hash = :new, rotated_at = now() WHERE id = :id AND token_hash = :old"
                    ),
                    {
                        "grace": s.session_grace_seconds,
                        "new": digest(fresh),
                        "id": row.session_id,
                        "old": current_hash,
                    },
                )
                if result.rowcount == 1:
                    rotated, current_hash = fresh, digest(fresh)
            if (row.db_now - row.last_seen_at).total_seconds() >= 15:
                # Sliding idle expiry, never beyond the absolute limit.
                await conn.execute(
                    text(
                        "UPDATE datamatic.session SET last_seen_at = now(), idle_expires_at ="
                        " least(now() + make_interval(secs => :idle), absolute_expires_at)"
                        " WHERE id = :id AND revoked_at IS NULL"
                    ),
                    {"idle": s.session_idle_seconds, "id": row.session_id},
                )
        return SessionContext(
            session_id=row.session_id,
            employee_id=row.employee_id,
            token_hash_hex=current_hash.hex(),
            display_name=row.display_name,
            role_label=row.role_label,
            access_epoch=row.access_epoch,
            idle_expires_at=row.idle_expires_at,
            absolute_expires_at=row.absolute_expires_at,
            rotated_token=rotated,
            purpose=row.purpose,
        )

    async def revoke(self, ctx: SessionContext, reason: str) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE datamatic.session SET revoked_at = now(), revoke_reason = :r"
                    " WHERE id = :id AND revoked_at IS NULL"
                ),
                {"r": reason, "id": ctx.session_id},
            )

    # ── CSRF: a keyed hash of the session ID, constant across rotation ───────
    def csrf_token(self, ctx: SessionContext) -> str:
        mac = hmac.new(self._key, b"csrf\x00" + ctx.session_id.bytes, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")

    def csrf_ok(self, ctx: SessionContext, presented: str | None) -> bool:
        return bool(presented) and hmac.compare_digest(self.csrf_token(ctx), presented or "")


@asynccontextmanager
async def scoped(engine: AsyncEngine, ctx: SessionContext) -> AsyncIterator[AsyncConnection]:
    """A transaction whose row-level policies see this session's employee, and no one else.

    The setting is transaction-local: it ends with the transaction (commit, rollback or
    cancellation), so a pooled connection never carries it into the next request.
    """
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT set_config('datamatic.session_hash', :h, true)"),
            {"h": ctx.token_hash_hex},
        )
        yield conn


async def audit(
    engine: AsyncEngine,
    *,
    action: str,
    resource_kind: str,
    result: str,
    actor: uuid.UUID | None = None,
    actor_kind: str = "employee",
    scope: uuid.UUID | None = None,
    target: uuid.UUID | None = None,
    reason: str | None = None,
    correlation: str | None = None,
) -> None:
    """A security decision for the audit trail: identifiers and codes only, never content."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "SELECT datamatic.audit_write(:a, :ak, :act, :rk, :sc, :t, :r, :res, :c,"
                " '{}'::jsonb)"
            ),
            {
                "a": actor,
                "ak": actor_kind if actor else "anonymous",
                "act": action,
                "rk": resource_kind,
                "sc": scope,
                "t": target,
                "r": reason,
                "res": result,
                "c": correlation,
            },
        )
