"""The workflow role's calls into PostgreSQL. Every rule is in migration 0007.

Each method is one function call in one transaction. A refusal by the database is a fixed
code (:class:`Refused`); an unreachable database is :class:`Unavailable`, which callers must
answer as a failure, never as success.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.datamatic.db import SCHEMA_REVISION, WORKFLOW_ROLE
from app.datamatic.db.engine import (
    CONNECT_TIMEOUT_SECONDS,
    POOL_TIMEOUT_SECONDS,
    database_url,
    read_secret,
)
from app.datamatic.workflow.envelope import (
    DispatchBody,
    Envelope,
    EventBody,
    ReceiptBody,
    body_of,
)
from app.datamatic.workflow.settings import WorkflowSettings

SESSION_OPTIONS = (
    "-c statement_timeout=5000 -c lock_timeout=3000 -c idle_in_transaction_session_timeout=5000"
)
#: Refusals raised by ``datamatic.fail``: the message is the code.
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,60}$")
_REFUSAL_STATES = frozenset({"42501", "55000", "22023", "P0001"})


class Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Unavailable(Exception):
    """The database did not answer or did not commit. Nothing may be acknowledged."""


def create_workflow_engine(settings: WorkflowSettings, name: str) -> AsyncEngine:
    """A small pool as ``datamatic_workflow``. Opens no connection yet."""
    url = database_url(
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
        user=WORKFLOW_ROLE,
        password=read_secret(settings.db_password_file, "workflow database password"),
        driver="psycopg",
    )
    return create_async_engine(
        url,
        pool_size=settings.db_pool_size,
        max_overflow=0,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_recycle=300,
        # The database may restart under a long-lived worker: check before use.
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "application_name": name,
            "options": SESSION_OPTIONS,
        },
    )


def _expires(envelope: Envelope) -> datetime:
    return datetime.fromtimestamp(envelope.expires_at, UTC)


class Store:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def _rows(self, sql: str, params: dict[str, Any] | None = None) -> Sequence[Row[Any]]:
        try:
            async with self.engine.begin() as conn:
                result = await conn.execute(text(sql), params or {})
                rows = result.all()
        except DBAPIError as exc:
            diag = getattr(exc.orig, "diag", None)
            code = str(getattr(diag, "message_primary", "") or "")
            state = str(getattr(exc.orig, "sqlstate", "") or "")
            if state in _REFUSAL_STATES and _CODE.match(code):
                raise Refused(code) from None
            raise Unavailable from None
        except (SQLAlchemyError, OSError):
            raise Unavailable from None
        # Only now has the transaction committed.
        return rows

    async def ready(self) -> bool:
        try:
            rows = await self._rows("SELECT version_num FROM datamatic.alembic_version")
        except (Refused, Unavailable):
            return False
        return [r[0] for r in rows] == [SCHEMA_REVISION]

    async def resolve_account(self, envelope: Envelope) -> int | None:
        rows = await self._rows(
            "SELECT datamatic.wf_resolve_account(:i, :p, :a)",
            {"i": envelope.issuer, "p": envelope.provider, "a": envelope.account},
        )
        revision: int | None = rows[0][0]
        return revision

    async def stage_content(self, envelope: Envelope, external_id: str, body: str) -> str:
        rows = await self._rows(
            "SELECT reference FROM datamatic.wf_stage_content(:i, :d, :x, :p, :a, :e, :b)",
            {
                "i": envelope.issuer,
                "d": envelope.delivery_id,
                "x": _expires(envelope),
                "p": envelope.provider,
                "a": envelope.account,
                "e": external_id,
                "b": body,
            },
        )
        return str(rows[0].reference)

    async def intake(self, envelope: Envelope, correlation: str | None) -> Row[Any]:
        event = body_of(envelope, EventBody)
        rows = await self._rows(
            "SELECT * FROM datamatic.wf_intake(:i, :d, :x, :p, :a, :cr, :e, :r, :k, :o, :s,"
            " CAST(:f AS jsonb), :c, :at, :corr)",
            {
                "i": envelope.issuer,
                "d": envelope.delivery_id,
                "x": _expires(envelope),
                "p": envelope.provider,
                "a": envelope.account,
                "cr": envelope.connection_revision,
                "e": event.external_id,
                "r": event.revision,
                "k": event.kind,
                "o": event.order_ref,
                "s": event.sender_ref,
                "f": json.dumps(event.fields.model_dump(exclude_none=True), sort_keys=True),
                "c": event.content_ref,
                "at": event.occurred_at,
                "corr": correlation,
            },
        )
        return rows[0]

    async def claim(self, worker: str, limit: int) -> Sequence[Row[Any]]:
        return await self._rows(
            "SELECT * FROM datamatic.wf_claim(:w, :n)", {"w": worker, "n": limit}
        )

    async def release(self, worker: str, job: uuid.UUID, attempt: int, code: str) -> str:
        rows = await self._rows(
            "SELECT datamatic.wf_release(:w, :j, :n, :c)",
            {"w": worker, "j": job, "n": attempt, "c": code},
        )
        return str(rows[0][0])

    async def effect_begin(self, envelope: Envelope) -> Row[Any]:
        body = body_of(envelope, DispatchBody)
        rows = await self._rows(
            "SELECT * FROM datamatic.wf_effect_begin(:i, :d, :x, :j, :n, :p, :a, :cr, :h)",
            {
                "i": envelope.issuer,
                "d": envelope.delivery_id,
                "x": _expires(envelope),
                "j": body.job_id,
                "n": body.attempt,
                "p": envelope.provider,
                "a": envelope.account,
                "cr": envelope.connection_revision,
                "h": body.payload_sha256,
            },
        )
        return rows[0]

    async def effect_finish(
        self, issuer: str, job: uuid.UUID, attempt: int, outcome: str, code: str | None
    ) -> str:
        rows = await self._rows(
            "SELECT datamatic.wf_effect_finish(:i, :j, :n, :o, :c)",
            {"i": issuer, "j": job, "n": attempt, "o": outcome, "c": code},
        )
        return str(rows[0][0])

    async def recover(self, worker: str) -> tuple[int, int]:
        rows = await self._rows("SELECT * FROM datamatic.wf_recover(:w)", {"w": worker})
        return int(rows[0].requeued), int(rows[0].uncertain)

    async def reconcile_due(self, worker: str, limit: int) -> Sequence[Row[Any]]:
        return await self._rows(
            "SELECT * FROM datamatic.wf_reconcile_due(:w, :n)", {"w": worker, "n": limit}
        )

    async def operation_key(self, issuer: str, job: uuid.UUID, attempt: int) -> str | None:
        rows = await self._rows(
            "SELECT datamatic.wf_operation_key(:i, :j, :n)", {"i": issuer, "j": job, "n": attempt}
        )
        key: str | None = rows[0][0]
        return key

    async def reconcile_finish(
        self, issuer: str, job: uuid.UUID, attempt: int, finding: str
    ) -> str:
        rows = await self._rows(
            "SELECT datamatic.wf_reconcile_finish(:i, :j, :n, :f)",
            {"i": issuer, "j": job, "n": attempt, "f": finding},
        )
        return str(rows[0][0])

    async def receipt(self, envelope: Envelope) -> Row[Any]:
        body = body_of(envelope, ReceiptBody)
        rows = await self._rows(
            "SELECT * FROM datamatic.wf_receipt(:i, :d, :x, :p, :a, :r, :o, :n, :k, :at)",
            {
                "i": envelope.issuer,
                "d": envelope.delivery_id,
                "x": _expires(envelope),
                "p": envelope.provider,
                "a": envelope.account,
                "r": body.receipt_id,
                "o": body.operation_key,
                "n": body.attempt,
                "k": body.kind,
                "at": body.occurred_at,
            },
        )
        return rows[0]

    async def component(self, worker: str, key: str, up: bool, code: str | None) -> None:
        await self._rows(
            "SELECT datamatic.wf_component(:w, :k, :u, :c)",
            {"w": worker, "k": key, "u": up, "c": code},
        )

    async def stats(self) -> list[tuple[str, str, float]]:
        rows = await self._rows("SELECT name, label, value FROM datamatic.wf_stats()")
        return [(r.name, r.label, float(r.value)) for r in rows]
