"""DM-04 in PostgreSQL: migration rehearsal, row-level security with the real runtime role,
sessions, sign-in transactions, grants and audit, phone links and the release recheck.

Every test runs on a disposable database, migrated to head and seeded with the synthetic
organisation in ``tests_datamatic.identity_seed`` (as the migration role, never through a
migration). Reads run as ``datamatic_runtime``: no superuser, no BYPASSRLS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.db import MIGRATOR_ROLE, RUNTIME_ROLE, SCHEMA_REVISION
from app.datamatic.db.engine import create_runtime_engine
from app.datamatic.db.migrate import current_revision, run
from app.datamatic.factory import create_app
from app.datamatic.identity.phone import PhoneLinks, SimulatedPhoneSink
from app.datamatic.identity.routes import Identity
from app.datamatic.identity.sessions import SessionContext, SessionStore, digest, scoped
from app.datamatic.migrations.versions.v0002_identity import RELEASE_GATE_KEY
from app.datamatic.settings import RuntimeSettings
from tests_datamatic import identity_seed
from tests_datamatic.db.conftest import HOST, PASSWORD_FILES, engine

KEY = b"synthetic-identity-key-for-tests-0123456789"
PHONE = "+6590001234"
OTHER_PHONE = "+6590005678"


def evidence(**payload: Any) -> None:
    print("EVIDENCE " + json.dumps(payload, sort_keys=True, default=str))


@dataclass
class World:
    name: str
    migrator: Engine
    runtime: AsyncEngine
    settings: RuntimeSettings
    store: SessionStore
    nodes: dict[str, uuid.UUID]
    people: dict[str, uuid.UUID]
    snapshots: dict[str, str]

    async def session(self, person: str) -> tuple[str, SessionContext]:
        token = await self.store.create(self.people[person], "mfa", datetime.now(UTC))
        ctx = await self.store.resolve(token)
        assert ctx is not None
        return token, ctx

    def sql(self, statement: str, **params: Any) -> Any:
        with self.migrator.begin() as conn:
            return conn.execute(text(statement), params)


def settings_for(database: str, pool: int = 2) -> RuntimeSettings:
    return RuntimeSettings(  # type: ignore[call-arg]
        _env_file=None,
        mode="data",
        db_host=HOST,
        db_name=database,
        db_user=RUNTIME_ROLE,
        db_password_file=PASSWORD_FILES[RUNTIME_ROLE],
        db_pool_size=pool,
    )


@pytest.fixture
async def world(disposable_database: tuple[str, str]) -> AsyncIterator[World]:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    with migrator.connect() as conn:
        run(conn, "upgrade")
    with migrator.begin() as conn:
        seeded = identity_seed.seed_all(conn)
    settings = settings_for(name, pool=3)
    runtime = create_runtime_engine(settings)
    try:
        yield World(
            name,
            migrator,
            runtime,
            settings,
            SessionStore(runtime, settings, KEY),
            seeded["nodes"],
            seeded["people"],
            seeded["snapshots"],
        )
    finally:
        await runtime.dispose()
        migrator.dispose()


# ── migrations ─────────────────────────────────────────────────────────────────


def test_identity_migration_upgrade_repeat_rollback_and_re_upgrade(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    try:
        with migrator.connect() as conn:
            first = run(conn, "upgrade")
            again = run(conn, "upgrade")
            tables = _identity_tables(conn)
            down = run(conn, "downgrade", "0001_baseline")
            after_down = _identity_tables(conn)
            at_baseline = current_revision(conn)
            up = run(conn, "upgrade")
            after_up = _identity_tables(conn)
    finally:
        migrator.dispose()
    assert first["after"] == again["before"] == again["after"] == SCHEMA_REVISION
    assert down["after"] == at_baseline == "0001_baseline" and after_down == []
    assert up["after"] == SCHEMA_REVISION and after_up == tables
    assert "session" in tables and "audit_event" in tables and "phone_link" in tables
    evidence(
        identity_migration={
            "upgrade": first,
            "repeat_upgrade": again,
            "rollback": down,
            "tables_after_rollback": after_down,
            "re_upgrade": up,
            "tables": tables,
        }
    )


def _identity_tables(conn: Any) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            text(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'datamatic'"
                " AND tablename <> 'alembic_version' ORDER BY 1"
            )
        )
    ]


# ── row-level security with the real runtime role ──────────────────────────────

SCOPED_TABLES = (
    "today_snapshot",
    "today_evidence",
    "supplier_record",
    "scope_node",
    "employee",
    "access_grant",
    "audit_event",
    "phone_link",
    "phone_challenge",
)


async def test_the_runtime_role_cannot_bypass_rls_and_every_scoped_table_has_it(
    world: World,
) -> None:
    async with world.runtime.connect() as conn:
        role = (
            await conn.execute(
                text(
                    "SELECT current_user, rolsuper, rolbypassrls FROM pg_catalog.pg_roles"
                    " WHERE rolname = current_user"
                )
            )
        ).one()
        flags = dict(
            (
                await conn.execute(
                    text(
                        "SELECT relname, relrowsecurity FROM pg_catalog.pg_class"
                        " WHERE relnamespace = 'datamatic'::regnamespace AND relkind = 'r'"
                    )
                )
            ).all()
        )
    assert tuple(role) == (RUNTIME_ROLE, False, False)
    assert {t: flags[t] for t in SCOPED_TABLES} == dict.fromkeys(SCOPED_TABLES, True)
    evidence(runtime_role=tuple(role), row_level_security=flags)


COUNTS = {
    "today": "SELECT count(*) FROM datamatic.today_snapshot",
    "evidence": "SELECT count(*) FROM datamatic.today_evidence",
    "suppliers": "SELECT count(*) FROM datamatic.supplier_record",
    "supplier_total": "SELECT coalesce(sum(amount), 0)::text FROM datamatic.supplier_record",
    "supplier_search": (
        "SELECT count(*) FROM datamatic.supplier_record WHERE supplier_name ILIKE '%fresh%'"
    ),
    "nodes": "SELECT count(*) FROM datamatic.scope_node",
    "employees": "SELECT count(*) FROM datamatic.employee",
    "grants": "SELECT count(*) FROM datamatic.access_grant",
    "phone_links": "SELECT count(*) FROM datamatic.phone_link",
    "may_tampines": "SELECT datamatic.may('today.read', (SELECT datamatic.permitted_outlet("
    "'today.read', 'tampines')))",
}


async def _counts(conn: Any) -> dict[str, Any]:
    return {k: (await conn.execute(text(q))).scalar() for k, q in COUNTS.items()}


async def test_missing_or_forged_context_denies_every_private_read(world: World) -> None:
    async with world.runtime.begin() as conn:
        missing = await _counts(conn)
    async with world.runtime.begin() as conn:
        await conn.execute(
            text("SELECT set_config('datamatic.session_hash', :h, true)"), {"h": "ab" * 32}
        )
        forged = await _counts(conn)
    async with world.runtime.begin() as conn:
        await conn.execute(text("SELECT set_config('datamatic.session_hash', 'junk', true)"))
        malformed = await _counts(conn)
    empty = {
        "today": 0,
        "evidence": 0,
        "suppliers": 0,
        "supplier_total": "0",
        "supplier_search": 0,
        "nodes": 0,
        "employees": 0,
        "grants": 0,
        "phone_links": 0,
        "may_tampines": False,
    }
    assert missing == forged == malformed == empty
    evidence(no_context=missing, forged_context=forged, malformed_context=malformed)


async def test_lists_counts_totals_search_and_previews_follow_the_grants(world: World) -> None:
    _, manager = await world.session("manager-a")
    async with scoped(world.runtime, manager) as conn:
        counts = await _counts(conn)
        preview = (
            await conn.execute(
                text(
                    "SELECT supplier_name, reference, amount::text FROM datamatic.supplier_record"
                    " ORDER BY reference LIMIT 5"
                )
            )
        ).all()
        nodes = (await conn.execute(text("SELECT name FROM datamatic.scope_node"))).scalars().all()
        outlets = (
            (await conn.execute(text("SELECT key FROM datamatic.readable_outlets('today.read')")))
            .scalars()
            .all()
        )
    assert counts["today"] == 1 and counts["suppliers"] == 1
    assert counts["supplier_total"] == "412.50" and counts["supplier_search"] == 1
    assert counts["employees"] == 1 and counts["may_tampines"] is True
    assert [tuple(r) for r in preview] == [("Fresh Greens Supply", "PO-T-1001", "412.50")]
    assert nodes == ["Tampines"] and outlets == ["tampines"]
    evidence(manager_a_scoped=counts, supplier_preview=[tuple(r) for r in preview])


async def test_identical_supplier_names_in_two_outlets_never_cross(world: World) -> None:
    _, manager = await world.session("manager-a")
    async with scoped(world.runtime, manager) as conn:
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT reference FROM datamatic.supplier_record"
                        " WHERE supplier_name = 'Fresh Greens Supply'"
                    )
                )
            )
            .scalars()
            .all()
        )
    with world.migrator.connect() as conn:
        everywhere = conn.execute(
            text(
                "SELECT count(*) FROM datamatic.supplier_record"
                " WHERE supplier_name = 'Fresh Greens Supply'"
            )
        ).scalar_one()
    assert everywhere == 2 and rows == ["PO-T-1001"]


async def test_sensitive_columns_are_not_readable_by_the_runtime_role(world: World) -> None:
    _, manager = await world.session("manager-a")
    with pytest.raises(DBAPIError) as caught:
        async with scoped(world.runtime, manager) as conn:
            await conn.execute(text("SELECT bank_reference FROM datamatic.supplier_record"))
    assert caught.value.orig.sqlstate == "42501"  # type: ignore[union-attr]


async def test_denied_and_unknown_outlets_are_indistinguishable(world: World) -> None:
    _, manager = await world.session("manager-a")
    async with scoped(world.runtime, manager) as conn:
        denied = (
            await conn.execute(text("SELECT datamatic.permitted_outlet('today.read', 'orchard')"))
        ).scalar()
        unknown = (
            await conn.execute(
                text("SELECT datamatic.permitted_outlet('today.read', 'no-such-outlet')")
            )
        ).scalar()
        other_snapshot = (
            await conn.execute(
                text("SELECT count(*) FROM datamatic.today_snapshot WHERE snapshot_id = :s"),
                {"s": world.snapshots["jurong-east"]},
            )
        ).scalar()
    assert denied is None and unknown is None and other_snapshot == 0


async def test_connection_reuse_after_commit_rollback_and_cancellation_carries_no_identity(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    with migrator.connect() as conn:
        run(conn, "upgrade")
    with migrator.begin() as conn:
        identity_seed.seed_all(conn)
        manager_id = conn.execute(
            text("SELECT id FROM datamatic.employee WHERE display_name = 'Synthetic Manager A'")
        ).scalar_one()
    single = create_runtime_engine(settings_for(name, pool=1))  # one pooled connection
    store = SessionStore(single, settings_for(name, pool=1), KEY)
    outcomes: dict[str, Any] = {}
    try:
        token = await store.create(manager_id, "mfa", datetime.now(UTC))
        ctx = await store.resolve(token)
        assert ctx is not None

        async def leftover() -> tuple[Any, Any, Any]:
            async with single.connect() as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT pg_backend_pid(), current_setting('datamatic.session_hash',"
                            " true), (SELECT count(*) FROM datamatic.today_snapshot)"
                        )
                    )
                ).one()
                await conn.rollback()
            return tuple(row)

        async with scoped(single, ctx) as conn:
            pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar()
            inside = (
                await conn.execute(text("SELECT count(*) FROM datamatic.today_snapshot"))
            ).scalar()
        outcomes["after_commit"] = await leftover()

        with pytest.raises(RuntimeError):
            async with scoped(single, ctx) as conn:
                await conn.execute(text("SELECT count(*) FROM datamatic.today_snapshot"))
                raise RuntimeError("synthetic failure")
        outcomes["after_rollback"] = await leftover()

        async def slow() -> None:
            async with scoped(single, ctx) as conn:
                await conn.execute(text("SELECT pg_sleep(30)"))

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(slow(), timeout=0.5)
        outcomes["after_cancellation"] = await asyncio.wait_for(leftover(), timeout=10)
    finally:
        await single.dispose()
        migrator.dispose()
    assert inside == 1
    assert outcomes["after_commit"][0] == pid, "the pooled connection was reused"
    for label in ("after_commit", "after_rollback", "after_cancellation"):
        _, setting, visible = outcomes[label]
        assert setting in ("", None) and visible == 0, label
    evidence(
        connection_reuse={k: {"setting": v[1], "visible_rows": v[2]} for k, v in outcomes.items()}
    )


# ── sessions and sign-in transactions ──────────────────────────────────────────


async def test_sessions_rotate_slide_expire_and_revoke(world: World) -> None:
    token, ctx = await world.session("manager-a")
    assert ctx.rotated_token is None
    world.sql(
        "UPDATE datamatic.session SET rotated_at = now() - interval '2 hours' WHERE id = :i",
        i=ctx.session_id,
    )
    rotated = await world.store.resolve(token)
    assert rotated is not None and rotated.rotated_token is not None
    fresh = rotated.rotated_token
    # The old token works during the short grace (concurrent requests), then never again.
    in_grace = await world.store.resolve(token)
    assert in_grace is not None and in_grace.rotated_token is None
    assert await world.store.resolve(fresh) is not None
    world.sql(
        "UPDATE datamatic.session SET previous_valid_until = now() - interval '1 second'"
        " WHERE id = :i",
        i=ctx.session_id,
    )
    assert await world.store.resolve(token) is None
    assert await world.store.resolve(fresh) is not None

    world.sql(
        "UPDATE datamatic.session SET idle_expires_at = now() - interval '1 second'"
        " WHERE id = :i",
        i=ctx.session_id,
    )
    assert await world.store.resolve(fresh) is None, "idle expiry"

    token2, ctx2 = await world.session("manager-a")
    world.sql(
        "UPDATE datamatic.session SET absolute_expires_at = now() - interval '1 second'"
        " WHERE id = :i",
        i=ctx2.session_id,
    )
    assert await world.store.resolve(token2) is None, "absolute expiry"

    token3, ctx3 = await world.session("manager-a")
    await world.store.revoke(ctx3, "logout")
    assert await world.store.resolve(token3) is None, "logout"

    inactive = await world.store.create(world.people["inactive"], "mfa", datetime.now(UTC))
    assert await world.store.resolve(inactive) is None, "disabled employee"
    service = await world.store.create(world.people["n8n"], "mfa", datetime.now(UTC))
    assert await world.store.resolve(service) is None, "service identity"

    with world.migrator.connect() as conn:
        stored = conn.execute(
            text("SELECT token_hash, previous_token_hash FROM datamatic.session")
        ).all()
    hashes = {bytes(h) for row in stored for h in row if h}
    # Only SHA-256 digests are stored, never a token.
    assert all(len(h) == 32 for h in hashes)
    assert {digest(t) for t in (token, fresh, token2, token3)} <= hashes
    assert not any(t.encode() in h for t in (token, fresh) for h in hashes)
    evidence(sessions="rotation, grace, idle, absolute, logout, disabled and service checked")


async def test_sign_in_transactions_are_bound_one_time_and_expire(world: World) -> None:
    pending, _ = await world.store.begin_sign_in("/today?outlet=tampines")
    assert await world.store.claim_sign_in(pending.binding, "x" * 43) is None
    # A wrong state consumed the transaction: the right state can no longer use it.
    assert await world.store.claim_sign_in(pending.binding, pending.state) is None

    pending, path = await world.store.begin_sign_in("https://evil.test/")
    assert path == "/today"
    claimed = await world.store.claim_sign_in(pending.binding, pending.state)
    assert claimed is not None and claimed.code_verifier == pending.code_verifier
    assert await world.store.claim_sign_in(pending.binding, pending.state) is None, "replay"

    pending, _ = await world.store.begin_sign_in(None)
    world.sql("UPDATE datamatic.auth_transaction SET expires_at = now() - interval '1 second'")
    assert await world.store.claim_sign_in(pending.binding, pending.state) is None, "expired"
    with world.migrator.connect() as conn:
        verifiers = conn.execute(
            text(
                "SELECT count(*) FROM datamatic.auth_transaction WHERE consumed_at IS NOT NULL"
                " AND (code_verifier <> '' OR nonce <> '')"
            )
        ).scalar_one()
    assert verifiers == 0


# ── grants and audit ───────────────────────────────────────────────────────────


CHANGE_GRANTS = text(
    "SELECT datamatic.change_grants(CAST(:t AS uuid), CAST(:r AS uuid[]),"
    " CAST(:c AS text[]), CAST(:s AS uuid[]), 'transfer', :corr)"
)


async def _grant_change(
    world: World,
    admin: SessionContext,
    target: str,
    *,
    revoke: list[uuid.UUID],
    add: list[tuple[str, str]],
    correlation: str,
) -> Any:
    async with scoped(world.runtime, admin) as conn:
        return (
            await conn.execute(
                CHANGE_GRANTS,
                {
                    "t": world.people[target],
                    "r": revoke,
                    "c": [c for c, _ in add],
                    "s": [world.nodes[n] for _, n in add],
                    "corr": correlation,
                },
            )
        ).scalar_one()


def _live_grant(world: World, person: str, capability: str, node: str) -> uuid.UUID | None:
    with world.migrator.connect() as conn:
        return conn.execute(  # type: ignore[no-any-return]
            text(
                "SELECT id FROM datamatic.access_grant WHERE employee_id = :e AND capability = :c"
                " AND scope_node_id = :n AND revoked_at IS NULL"
            ),
            {"e": world.people[person], "c": capability, "n": world.nodes[node]},
        ).scalar()


def _sql_refusal(exc: DBAPIError) -> str:
    return str(exc.orig.diag.message_primary)  # type: ignore[union-attr]


async def test_a_transfer_and_its_audit_commit_atomically(world: World) -> None:
    _, admin = await world.session("access-admin")
    tampines = _live_grant(world, "manager-a", "today.read", "outlet:tampines")
    assert tampines is not None
    with world.migrator.connect() as conn:
        epoch_before = conn.execute(
            text("SELECT access_epoch FROM datamatic.employee WHERE id = :e"),
            {"e": world.people["manager-a"]},
        ).scalar_one()

    # A change that fails part-way leaves nothing behind: no revoke, no audit, no epoch.
    with pytest.raises(DBAPIError) as caught:
        await _grant_change(
            world,
            admin,
            "manager-a",
            revoke=[tampines],
            add=[("access.grants.manage", "outlet:jurong-east")],
            correlation="aaaa0000aaaa0000",
        )
    assert _sql_refusal(caught.value) == "not_permitted"
    assert _live_grant(world, "manager-a", "today.read", "outlet:tampines") == tampines

    changed = await _grant_change(
        world,
        admin,
        "manager-a",
        revoke=[tampines],
        add=[("today.read", "outlet:jurong-east")],
        correlation="bbbb1111bbbb1111",
    )
    assert changed == 2
    with world.migrator.connect() as conn:
        audit = conn.execute(
            text(
                "SELECT actor_id, actor_kind, action, resource_kind, scope_node_id, target_id,"
                " reason, result, correlation_id, detail, occurred_at"
                " FROM datamatic.audit_event WHERE correlation_id IN"
                " ('aaaa0000aaaa0000', 'bbbb1111bbbb1111') ORDER BY action"
            )
        ).all()
        epoch_after = conn.execute(
            text("SELECT access_epoch FROM datamatic.employee WHERE id = :e"),
            {"e": world.people["manager-a"]},
        ).scalar_one()
    assert [a.action for a in audit] == ["access.grant.add", "access.grant.revoke"]
    assert {a.correlation_id for a in audit} == {"bbbb1111bbbb1111"}
    for row in audit:
        assert row.actor_id == world.people["access-admin"] and row.actor_kind == "employee"
        assert row.target_id == world.people["manager-a"] and row.result == "changed"
        assert row.reason == "transfer" and row.occurred_at.utcoffset().total_seconds() == 0
        assert set(row.detail) <= {"capability", "grant_id"}
    assert epoch_after == epoch_before + 1
    evidence(
        transfer_audit=[
            {
                "action": a.action,
                "scope": str(a.scope_node_id),
                "result": a.result,
                "reason": a.reason,
                "correlation": a.correlation_id,
                "utc": a.occurred_at.isoformat(),
            }
            for a in audit
        ],
        failed_change_left_nothing=True,
        access_epoch=[epoch_before, epoch_after],
    )


@pytest.mark.parametrize(
    "actor, target, add, refusal",
    [
        ("access-admin", "access-admin", [("today.read", "outlet:tampines")], "self_change"),
        ("manager-a", "manager-b", [("today.read", "outlet:tampines")], "not_permitted"),
        ("access-admin", "manager-a", [("today.read", "company:co")], "not_permitted"),
        ("access-admin", "n8n", [("today.read", "outlet:tampines")], "not_permitted"),
        (
            "access-admin",
            "manager-a",
            [("access.grants.manage", "outlet:tampines")],
            "not_permitted",
        ),
    ],
    ids=[
        "self-escalation",
        "no-authority",
        "outside-admin-scope",
        "service-identity",
        "admin-grant",
    ],
)
async def test_grant_changes_are_refused_without_authority(
    world: World, actor: str, target: str, add: list[tuple[str, str]], refusal: str
) -> None:
    _, ctx = await world.session(actor)
    with pytest.raises(DBAPIError) as caught:
        await _grant_change(world, ctx, target, revoke=[], add=add, correlation="cccc2222cccc2222")
    assert _sql_refusal(caught.value) == refusal


async def test_audit_history_cannot_be_read_or_changed_at_runtime(world: World) -> None:
    _, admin = await world.session("access-admin")
    await _grant_change(
        world,
        admin,
        "manager-b",
        revoke=[],
        add=[("today.read", "outlet:orchard")],
        correlation="dddd3333dddd3333",
    )
    found: dict[str, str] = {}
    for label, statement in {
        "runtime select": "SELECT count(*) FROM datamatic.audit_event",
        "runtime update": "UPDATE datamatic.audit_event SET reason = 'x'",
        "runtime delete": "DELETE FROM datamatic.audit_event",
        "runtime truncate": "TRUNCATE datamatic.audit_event",
    }.items():
        try:
            async with world.runtime.begin() as conn:
                await conn.execute(text(statement))
            found[label] = "allowed"
        except DBAPIError as exc:
            found[label] = exc.orig.sqlstate  # type: ignore[union-attr]
    for label, statement in {
        "migrator update": "UPDATE datamatic.audit_event SET reason = 'x'",
        "migrator delete": "DELETE FROM datamatic.audit_event",
        "migrator truncate": "TRUNCATE datamatic.audit_event",
    }.items():
        try:
            world.sql(statement)
            found[label] = "allowed"
        except DBAPIError as exc:
            found[label] = exc.orig.sqlstate  # type: ignore[union-attr]
    assert found == dict.fromkeys(found, "42501")
    evidence(audit_append_only=found)


# ── phone links: simulator only ────────────────────────────────────────────────


async def test_phone_links_verify_once_expire_lock_and_refuse_conflicts(world: World) -> None:
    sink = SimulatedPhoneSink()
    phones = PhoneLinks(world.runtime, KEY, sink)
    _, a = await world.session("manager-a")
    _, b = await world.session("manager-b")
    outcomes: dict[str, Any] = {}

    assert await phones.start(a, "not a number") is None
    challenge = await phones.start(a, PHONE)
    assert challenge is not None
    code = sink.take(challenge)
    assert code is not None and len(code) == 6
    wrong = "000000" if code != "000000" else "111111"
    outcomes["wrong_code"] = await phones.verify(a, challenge, wrong, correlation=None)
    outcomes["other_employee_uses_challenge"] = await phones.verify(
        b, challenge, code, correlation=None
    )
    outcomes["linked"] = await phones.verify(a, challenge, code, correlation="eeee4444eeee4444")
    outcomes["single_use"] = await phones.verify(a, challenge, code, correlation=None)
    assert await phones.linked_hint(a) == PHONE[-2:]

    expiring = await phones.start(b, OTHER_PHONE)
    assert expiring is not None
    expiring_code = sink.take(expiring)
    world.sql(
        "UPDATE datamatic.phone_challenge SET expires_at = now() - interval '1 second'"
        " WHERE id = :i",
        i=expiring,
    )
    outcomes["expired"] = await phones.verify(b, expiring, expiring_code or "", correlation=None)

    locking = await phones.start(b, OTHER_PHONE)
    assert locking is not None
    locking_code = sink.take(locking) or ""
    bad = "000000" if locking_code != "000000" else "111111"
    attempts = [await phones.verify(b, locking, bad, correlation=None) for _ in range(5)]
    outcomes["attempts"] = attempts
    outcomes["after_limit_even_right_code"] = await phones.verify(
        b, locking, locking_code, correlation=None
    )

    # Manager B proves possession of manager A's linked number: refused, and no one learns why.
    conflict = await phones.start(b, PHONE)
    assert conflict is not None
    outcomes["conflicting_owner"] = await phones.verify(
        b, conflict, sink.take(conflict) or "", correlation="ffff5555ffff5555"
    )

    assert outcomes == {
        "wrong_code": "wrong_code",
        "other_employee_uses_challenge": "refused",
        "linked": "linked",
        "single_use": "used",
        "expired": "expired",
        "attempts": ["wrong_code"] * 4 + ["locked"],
        "after_limit_even_right_code": "locked",
        "conflicting_owner": "refused",
    }
    with world.migrator.connect() as conn:
        stored = conn.execute(text("SELECT phone_hash, phone_hint FROM datamatic.phone_link")).all()
        audit_text = conn.execute(
            text("SELECT string_agg(row_to_json(a)::text, ' ') FROM datamatic.audit_event a")
        ).scalar_one()
    assert [r.phone_hint for r in stored] == ["34"]
    for number in (PHONE, OTHER_PHONE, PHONE[1:], "90001234", "90005678"):
        assert number not in audit_text
        assert all(number.encode() not in bytes(r.phone_hash) for r in stored)
    evidence(phone_simulator=outcomes, delivery="SimulatedPhoneSink (in-process), no SMS")


@pytest.mark.parametrize("reason", ["transfer", "reported_loss", "exited"])
async def test_phone_links_end_on_transfer_reported_loss_and_exit(
    world: World, reason: str
) -> None:
    sink = SimulatedPhoneSink()
    phones = PhoneLinks(world.runtime, KEY, sink)
    manager_token, manager = await world.session("manager-a")
    _, admin = await world.session("access-admin")
    challenge = await phones.start(manager, PHONE)
    assert challenge is not None
    assert (
        await phones.verify(manager, challenge, sink.take(challenge) or "", correlation=None)
        == "linked"
    )
    if reason == "exited":
        async with scoped(world.runtime, admin) as conn:
            await conn.execute(
                text("SELECT datamatic.set_employee_status(:t, 'exited', 'left_company', NULL)"),
                {"t": world.people["manager-a"]},
            )
    elif reason == "reported_loss":
        assert await phones.revoke_own(manager, "reported_loss", correlation=None) == 1
    else:
        assert (
            await phones.revoke_for(admin, world.people["manager-a"], "transfer", correlation=None)
            == 1
        )
    with world.migrator.connect() as conn:
        row = conn.execute(
            text("SELECT revoked_at IS NOT NULL, revoke_reason" " FROM datamatic.phone_link")
        ).one()
    assert tuple(row) == (True, reason)
    if reason == "exited":
        assert await world.store.resolve(manager_token) is None, "exit ends sessions too"


# ── the signed-in API on this database: Today, the release recheck, admin ─────


class NoIssuer:
    """This module's API tests sign people in through the session store directly."""

    def authorization_url(self, **_: str) -> str:
        raise AssertionError("no issuer in database tests")

    async def exchange(self, **_: str) -> Any:
        raise AssertionError("no issuer in database tests")


@pytest.fixture
def api(world: World, tmp_path: Path) -> Iterator[tuple[Any, AsyncEngine]]:
    settings = world.settings.model_copy(update={"db_pool_size": 3})
    holder: dict[str, AsyncEngine] = {}

    def identity(_: RuntimeSettings, readiness: Any) -> Identity:
        holder["engine"] = readiness.engine
        return Identity(
            engine=readiness.engine,
            sessions=SessionStore(readiness.engine, settings, KEY),
            oidc=NoIssuer(),  # type: ignore[arg-type]
            phone=PhoneLinks(readiness.engine, KEY, SimulatedPhoneSink()),
            issuer="https://issuer.test",
        )

    settings = settings.model_copy(update={"identity": "oidc"})
    # create_app configures Datamatic's loggers (stderr, no propagation); put them back
    # afterwards so later tests that capture log records still see them.
    logger = logging.getLogger("datamatic")
    saved = (list(logger.handlers), logger.propagate, logger.level)
    app = create_app(settings, identity_factory=identity)
    try:
        yield app, holder["engine"]
    finally:
        logger.handlers[:] = saved[0]
        logger.propagate, logger.level = saved[1], saved[2]


def http(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://datamatic.test")


async def test_today_and_evidence_through_the_permission_path(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    token, _ = await world.session("manager-a")
    headers = {"X-Datamatic-Session": token}
    try:
        async with http(app) as c:
            outlets = await c.get("/api/v1/outlets", headers=headers)
            today = await c.get("/api/v1/today?outlet_id=tampines", headers=headers)
            denied = await c.get("/api/v1/today?outlet_id=orchard", headers=headers)
            unknown = await c.get("/api/v1/today?outlet_id=no-such-outlet", headers=headers)
            body = today.json()
            subject = next(iter(_subjects(world, "tampines")))
            ev = await c.get(
                "/api/v1/today/evidence",
                headers=headers,
                params={
                    "outlet_id": "tampines",
                    "trading_date": body["scope"]["trading_date"],
                    "snapshot_id": body["snapshot"]["snapshot_id"],
                    "subject": subject,
                },
            )
            cross = await c.get(
                "/api/v1/today/evidence",
                headers=headers,
                params={
                    "outlet_id": "tampines",
                    "trading_date": body["scope"]["trading_date"],
                    "snapshot_id": world.snapshots["jurong-east"],
                    "subject": subject,
                },
            )
            me = await c.get("/api/v1/me", headers=headers)
    finally:
        await app_engine.dispose()
    assert [o["outlet_id"] for o in outlets.json()["outlets"]] == ["tampines"]
    assert today.status_code == 200 and body["scope"]["outlet_id"] == "tampines"
    assert today.headers["cache-control"] == "no-store, private"
    assert today.headers["x-datamatic-access-version"].isdigit()
    assert (denied.status_code, denied.json()["code"]) == (403, "scope_not_available")
    assert (unknown.status_code, unknown.json()["code"]) == (403, "scope_not_available")
    assert {k: v for k, v in denied.json().items() if k != "request_id"} == {
        k: v for k, v in unknown.json().items() if k != "request_id"
    }
    assert "orchard" not in denied.text.lower()
    assert ev.status_code == 200 and ev.json()["subject"] == subject
    assert (cross.status_code, cross.json()["code"]) == (409, "snapshot_mismatch")
    assert "Jurong" not in cross.text
    me_body = me.json()
    assert set(me_body) == {
        "employee",
        "capabilities",
        "scopes",
        "outlets",
        "access_version",
        "csrf_token",
        "session",
        # DM-05 (contract 1.3.0, additive): which kind of session this is.
        "session_kind",
    }
    assert me_body["session_kind"] == "company"
    assert me_body["capabilities"] == ["purchasing.supplier.read", "today.read"]
    assert token not in me.text and str(world.people["manager-a"]) not in me.text
    evidence(
        signed_in_reads={
            "outlets": [o["outlet_id"] for o in outlets.json()["outlets"]],
            "today": today.status_code,
            "denied": denied.json()["code"],
            "unknown": unknown.json()["code"],
            "evidence": ev.status_code,
            "cross_snapshot": cross.json()["code"],
        }
    )


def _subjects(world: World, outlet: str) -> list[str]:
    with world.migrator.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT subject FROM datamatic.today_evidence WHERE snapshot_id = :s"
                    " ORDER BY subject"
                ),
                {"s": world.snapshots[outlet]},
            ).scalars()
        )


async def test_an_outlet_without_records_is_an_honest_empty_state(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    token, _ = await world.session("manager-b")
    try:
        async with http(app) as c:
            outlets = await c.get("/api/v1/outlets", headers={"X-Datamatic-Session": token})
            empty = await c.get(
                "/api/v1/today?outlet_id=woodlands", headers={"X-Datamatic-Session": token}
            )
    finally:
        await app_engine.dispose()
    assert [o["outlet_id"] for o in outlets.json()["outlets"]] == [
        "jurong-east",
        "tampines",
        "woodlands",
    ]
    assert (empty.status_code, empty.json()["code"]) == (404, "no_briefing")


async def _waiting_on_gate(world: World) -> bool:
    with world.migrator.connect() as conn:
        return bool(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype = 'advisory'"
                    " AND objid = :k AND NOT granted"
                ),
                {"k": RELEASE_GATE_KEY},
            ).scalar_one()
        )


async def test_a_read_paused_before_release_rechecks_current_access(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    """04-F steps 2-3 at the API: the transfer commits while a Tampines read is paused."""
    app, app_engine = api
    token, _ = await world.session("manager-a")
    _, admin = await world.session("access-admin")
    timeline: list[tuple[str, str]] = []

    def mark(event: str) -> None:
        timeline.append((datetime.now(UTC).isoformat(timespec="milliseconds"), event))

    gate = world.migrator.connect()
    try:
        gate.execute(text("SELECT pg_advisory_lock(:k)"), {"k": RELEASE_GATE_KEY})
        mark("release gate held (test)")
        async with http(app) as c:
            read = asyncio.create_task(
                c.get("/api/v1/today?outlet_id=tampines", headers={"X-Datamatic-Session": token})
            )
            for _ in range(100):
                if await _waiting_on_gate(world):
                    break
                await asyncio.sleep(0.05)
            assert await _waiting_on_gate(world), "the read never reached the release gate"
            mark("Tampines read retrieved; waiting at the release gate")
            tampines = _live_grant(world, "manager-a", "today.read", "outlet:tampines")
            assert tampines is not None
            await _grant_change(
                world,
                admin,
                "manager-a",
                revoke=[tampines],
                add=[("today.read", "outlet:jurong-east")],
                correlation="abcd6666abcd6666",
            )
            mark("transfer committed: Tampines revoked, Jurong East granted, audited")
            gate.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": RELEASE_GATE_KEY})
            gate.commit()
            mark("release gate opened")
            response = await asyncio.wait_for(read, timeout=30)
            mark(f"paused read answered {response.status_code}")
            after = await c.get("/api/v1/outlets", headers={"X-Datamatic-Session": token})
            je = await c.get(
                "/api/v1/today?outlet_id=jurong-east", headers={"X-Datamatic-Session": token}
            )
    finally:
        gate.close()
        await app_engine.dispose()
    assert (response.status_code, response.json()["code"]) == (403, "scope_not_available")
    for marker in ("Tampines", 'tampines"', "snap-", "net_sales", "performance"):
        assert marker not in response.text, marker
    assert [o["outlet_id"] for o in after.json()["outlets"]] == ["jurong-east"]
    assert je.status_code == 200 and je.json()["scope"]["outlet_id"] == "jurong-east"
    evidence(release_recheck_timeline=timeline, paused_response_bytes=len(response.content))


async def test_admin_changes_need_csrf_and_respect_scope(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    token, _ = await world.session("access-admin")
    headers = {"X-Datamatic-Session": token}
    target = world.people["manager-b"]
    try:
        async with http(app) as c:
            me = (await c.get("/api/v1/me", headers=headers)).json()
            body = {
                "revoke": [],
                "add": [
                    {"capability": "today.read", "scope_kind": "outlet", "scope_key": "orchard"}
                ],
                "reason": "cover_shift",
            }
            no_csrf = await c.post(
                f"/api/v1/admin/employees/{target}/grants", headers=headers, json=body
            )
            wrong_csrf = await c.post(
                f"/api/v1/admin/employees/{target}/grants",
                headers={**headers, "X-Datamatic-CSRF": "x" * 43},
                json=body,
            )
            ok = await c.post(
                f"/api/v1/admin/employees/{target}/grants",
                headers={**headers, "X-Datamatic-CSRF": me["csrf_token"]},
                json=body,
            )
            own = await c.post(
                f"/api/v1/admin/employees/{world.people['access-admin']}/grants",
                headers={**headers, "X-Datamatic-CSRF": me["csrf_token"]},
                json=body,
            )
            unknown_cap = await c.post(
                f"/api/v1/admin/employees/{target}/grants",
                headers={**headers, "X-Datamatic-CSRF": me["csrf_token"]},
                json={
                    **body,
                    "add": [
                        {"capability": "made.up", "scope_kind": "outlet", "scope_key": "orchard"}
                    ],
                },
            )
            listing = await c.get(f"/api/v1/admin/employees/{target}/grants", headers=headers)
            today = await c.get("/api/v1/today?outlet_id=orchard", headers=headers)
            sign_out_no_csrf = await c.post("/api/v1/auth/sign-out", headers=headers)
            sign_out = await c.post(
                "/api/v1/auth/sign-out",
                headers={**headers, "X-Datamatic-CSRF": me["csrf_token"]},
            )
            after = await c.get("/api/v1/me", headers=headers)
    finally:
        await app_engine.dispose()
    assert (no_csrf.status_code, no_csrf.json()["code"]) == (403, "csrf_failed")
    assert (wrong_csrf.status_code, wrong_csrf.json()["code"]) == (403, "csrf_failed")
    assert ok.status_code == 200 and ok.json()["changed"] == 1
    assert (own.status_code, own.json()["code"]) == (403, "not_permitted")
    assert (unknown_cap.status_code, unknown_cap.json()["code"]) == (422, "invalid_request")
    assert {g["scope_key"] for g in listing.json()["grants"]} >= {"orchard"}
    # Administering access is not reading business content.
    assert (today.status_code, today.json()["code"]) == (403, "scope_not_available")
    assert (sign_out_no_csrf.status_code, sign_out_no_csrf.json()["code"]) == (403, "csrf_failed")
    assert sign_out.status_code == 200
    assert (after.status_code, after.json()["code"]) == (401, "session_ended")


async def test_disabling_an_employee_ends_their_sessions(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    manager, _ = await world.session("manager-b")
    admin, _ = await world.session("access-admin")
    try:
        async with http(app) as c:
            csrf = (await c.get("/api/v1/me", headers={"X-Datamatic-Session": admin})).json()[
                "csrf_token"
            ]
            before = await c.get("/api/v1/outlets", headers={"X-Datamatic-Session": manager})
            disabled = await c.post(
                f"/api/v1/admin/employees/{world.people['manager-b']}/status",
                headers={"X-Datamatic-Session": admin, "X-Datamatic-CSRF": csrf},
                json={"status": "disabled", "reason": "account_disabled"},
            )
            after = await c.get("/api/v1/outlets", headers={"X-Datamatic-Session": manager})
    finally:
        await app_engine.dispose()
    assert before.status_code == 200 and disabled.status_code == 200
    assert (after.status_code, after.json()["code"]) == (401, "session_ended")
