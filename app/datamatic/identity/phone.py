"""Verified phone linking, delivered through a local simulator only.

A phone number is never stored or logged: the database keeps a keyed hash (HMAC
with the identity key) and the last two digits as a hint. A challenge is a
six-digit code, likewise kept only as a keyed hash, valid for ten minutes, for a
limited number of attempts, and usable once. A number already linked to another
active employee is refused with the same answer as any other failure, so the
answer never reveals who owns it. Links end on transfer, exit, reported loss or
replacement, and every change is audited without the number.

Release 1 sends no SMS and no WhatsApp message: ``SimulatedPhoneSink`` keeps codes
in process memory for the test that asked for them, and nothing else can deliver.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass, field
from typing import Literal, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.identity.sessions import SessionContext, scoped

E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")
CHALLENGE_TTL_SECONDS = 600
MAX_ATTEMPTS = 5
RevokeReason = Literal["transfer", "exited", "reported_loss", "replaced", "admin"]
Outcome = Literal["linked", "refused", "expired", "locked", "used", "wrong_code"]


class PhoneSink(Protocol):
    async def deliver(self, challenge_id: uuid.UUID, code: str) -> None: ...


@dataclass
class SimulatedPhoneSink:
    """The only delivery path in Release 1: an in-memory outbox for tests. Never logged."""

    outbox: dict[uuid.UUID, str] = field(default_factory=dict)

    async def deliver(self, challenge_id: uuid.UUID, code: str) -> None:
        self.outbox[challenge_id] = code

    def take(self, challenge_id: uuid.UUID) -> str | None:
        return self.outbox.pop(challenge_id, None)


def normalise(number: str) -> str | None:
    compact = re.sub(r"[\s().-]", "", number or "")
    return compact if E164.fullmatch(compact) else None


class PhoneLinks:
    def __init__(self, engine: AsyncEngine, key: bytes, sink: PhoneSink) -> None:
        self.engine = engine
        self._key = key
        self.sink = sink

    def _phone_hash(self, e164: str) -> bytes:
        return hmac.new(self._key, b"phone\x00" + e164.encode("ascii"), hashlib.sha256).digest()

    def _code_hash(self, challenge_id: uuid.UUID, code: str) -> bytes:
        message = b"code\x00" + challenge_id.bytes + code.encode("ascii")
        return hmac.new(self._key, message, hashlib.sha256).digest()

    async def start(self, ctx: SessionContext, number: str) -> uuid.UUID | None:
        """Start verifying a number for the signed-in employee. None: refused."""
        e164 = normalise(number)
        if e164 is None:
            return None
        challenge_id = uuid.uuid4()
        code = f"{secrets.randbelow(1_000_000):06d}"
        async with scoped(self.engine, ctx) as conn:
            employee = (await conn.execute(text("SELECT datamatic.current_employee()"))).scalar()
            if employee is None:
                return None
            await conn.execute(
                text(
                    "INSERT INTO datamatic.phone_challenge (id, employee_id, phone_hash,"
                    " phone_hint, code_hash, expires_at, max_attempts) VALUES (:id, :e, :p,"
                    " :hint, :c, now() + make_interval(secs => :ttl), :max)"
                ),
                {
                    "id": challenge_id,
                    "e": employee,
                    "p": self._phone_hash(e164),
                    "hint": e164[-2:],
                    "c": self._code_hash(challenge_id, code),
                    "ttl": CHALLENGE_TTL_SECONDS,
                    "max": MAX_ATTEMPTS,
                },
            )
        await self.sink.deliver(challenge_id, code)
        return challenge_id

    async def verify(
        self, ctx: SessionContext, challenge_id: uuid.UUID, code: str, *, correlation: str | None
    ) -> Outcome:
        async with scoped(self.engine, ctx) as conn:
            employee = (await conn.execute(text("SELECT datamatic.current_employee()"))).scalar()
            row = (
                await conn.execute(
                    text(
                        "SELECT employee_id, phone_hash, phone_hint, code_hash, attempts,"
                        " max_attempts, consumed_at IS NOT NULL AS used, now() >= expires_at"
                        " AS expired FROM datamatic.phone_challenge WHERE id = :id FOR UPDATE"
                    ),
                    {"id": challenge_id},
                )
            ).first()
            if row is None or employee is None or row.employee_id != employee:
                return "refused"
            if row.used:
                return "used"
            if row.expired:
                return "expired"
            if row.attempts >= row.max_attempts:
                return "locked"
            await conn.execute(
                text("UPDATE datamatic.phone_challenge SET attempts = attempts + 1 WHERE id = :id"),
                {"id": challenge_id},
            )
            good = bool(re.fullmatch(r"[0-9]{6}", code or "")) and hmac.compare_digest(
                bytes(row.code_hash), self._code_hash(challenge_id, code)
            )
            if not good:
                return "locked" if row.attempts + 1 >= row.max_attempts else "wrong_code"
            await conn.execute(
                text("UPDATE datamatic.phone_challenge SET consumed_at = now() WHERE id = :id"),
                {"id": challenge_id},
            )
            # Row-level security hides other employees' links; ownership is asked of one
            # database function, which answers yes or no and nothing else.
            taken = (
                await conn.execute(
                    text("SELECT datamatic.phone_taken(:p)"), {"p": bytes(row.phone_hash)}
                )
            ).scalar()
            if taken:
                # Linked to someone else: the same refusal as anything else, and audited.
                await conn.execute(
                    text(
                        "SELECT datamatic.audit_write(:e, 'employee', 'phone.link.verify',"
                        " 'phone_link', NULL, NULL, 'conflicting_owner', 'denied', :c, '{}')"
                    ),
                    {"e": employee, "c": correlation},
                )
                return "refused"
            await conn.execute(
                text(
                    "UPDATE datamatic.phone_link SET revoked_at = now(), revoke_reason ="
                    " 'replaced' WHERE employee_id = :e AND revoked_at IS NULL"
                ),
                {"e": employee},
            )
            # One live link per employee: any earlier one (this number included) was ended above.
            await conn.execute(
                text(
                    "INSERT INTO datamatic.phone_link (employee_id, phone_hash, phone_hint)"
                    " VALUES (:e, :p, :hint)"
                ),
                {"e": employee, "p": bytes(row.phone_hash), "hint": row.phone_hint},
            )
            await conn.execute(
                text(
                    "SELECT datamatic.audit_write(:e, 'employee', 'phone.link.verify',"
                    " 'phone_link', NULL, :e, NULL, 'changed', :c, '{}')"
                ),
                {"e": employee, "c": correlation},
            )
        return "linked"

    async def revoke_own(
        self, ctx: SessionContext, reason: RevokeReason, *, correlation: str | None
    ) -> int:
        """Reported loss (or other end) by the employee themself. Returns links ended."""
        async with scoped(self.engine, ctx) as conn:
            employee = (await conn.execute(text("SELECT datamatic.current_employee()"))).scalar()
            if employee is None:
                return 0
            result = await conn.execute(
                text(
                    "UPDATE datamatic.phone_link SET revoked_at = now(), revoke_reason = :r"
                    " WHERE employee_id = :e AND revoked_at IS NULL"
                ),
                {"r": reason, "e": employee},
            )
            await conn.execute(
                text(
                    "SELECT datamatic.audit_write(:e, 'employee', 'phone.link.revoke',"
                    " 'phone_link', NULL, :e, :r, 'changed', :c, '{}')"
                ),
                {"e": employee, "r": reason, "c": correlation},
            )
            return int(result.rowcount or 0)

    async def revoke_for(
        self,
        admin: SessionContext,
        target: uuid.UUID,
        reason: RevokeReason,
        *,
        correlation: str | None,
    ) -> int:
        """An administrator ends another employee's links (transfer, exit, reported loss)."""
        async with scoped(self.engine, admin) as conn:
            return int(
                (
                    await conn.execute(
                        text("SELECT datamatic.revoke_phone_links(:t, :r, :c)"),
                        {"t": target, "r": reason, "c": correlation},
                    )
                ).scalar_one()
            )

    async def linked_hint(self, ctx: SessionContext) -> str | None:
        async with scoped(self.engine, ctx) as conn:
            return (
                await conn.execute(
                    text(
                        "SELECT phone_hint FROM datamatic.phone_link WHERE employee_id ="
                        " datamatic.current_employee() AND revoked_at IS NULL"
                    )
                )
            ).scalar()
