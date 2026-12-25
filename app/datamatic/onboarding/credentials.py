"""Resolve a connection's credential reference for a local check. Never a secret value.

The registry stores opaque references to the designated credential store. Release 1 has no
production store wired in, so:

* ``NoCredentialStore`` (the default) answers every check with ``unavailable``;
* ``TestCredentialAdapter`` (``DATAMATIC_CREDENTIAL_STORE=test``, refused in production)
  resolves *synthetic* references only, from an isolated table the runtime role cannot read
  except through one function. A synthetic reference says until when it is valid, which
  accounts it reaches and how long the lookup takes (so a delayed result can be exercised).

A check never returns, logs or traces the reference itself.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.identity.sessions import SessionContext, scoped

Outcome = Literal["ok", "expired", "failed", "unavailable"]


@dataclass(frozen=True)
class CheckResult:
    outcome: Outcome
    valid_until: datetime | None = None
    accounts: tuple[str, ...] = ()


class CredentialAdapter(Protocol):
    async def check(self, ctx: SessionContext, handle: str, store: str) -> CheckResult: ...


class NoCredentialStore:
    async def check(self, ctx: SessionContext, handle: str, store: str) -> CheckResult:
        return CheckResult("unavailable")


class TestCredentialAdapter:
    __test__ = False  # not a pytest class

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def check(self, ctx: SessionContext, handle: str, store: str) -> CheckResult:
        if store != "test":
            return CheckResult("unavailable")
        async with scoped(self.engine, ctx) as conn:
            row = (
                await conn.execute(
                    text("SELECT *, now() AS db_now FROM datamatic.test_credential_lookup(:h)"),
                    {"h": handle},
                )
            ).first()
        if row is None:
            return CheckResult("failed")
        # Outside any transaction: a slow lookup never holds a lock another request needs.
        if row.latency_ms:
            await asyncio.sleep(row.latency_ms / 1000)
        if row.valid_until <= row.db_now:
            return CheckResult("expired", row.valid_until, tuple(row.accounts or ()))
        return CheckResult("ok", row.valid_until, tuple(row.accounts or ()))


def adapter_for(store: str, engine: AsyncEngine) -> CredentialAdapter:
    return TestCredentialAdapter(engine) if store == "test" else NoCredentialStore()
