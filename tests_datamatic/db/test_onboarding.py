"""DM-05 in PostgreSQL: the first administrator, people and access, organisation, source
mappings and company connections, with the real runtime role (no superuser, no BYPASSRLS).

Every test uses a disposable database, migrated to head and seeded with the onboarding
fixtures in ``tests_datamatic.identity_seed`` (people without grants, no organisation, and
synthetic credential references). The first administrator is designated by the operator
command's own function, exactly as the stack does it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as clock
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.db import MIGRATOR_ROLE, SCHEMA_REVISION, operator
from app.datamatic.db.engine import create_runtime_engine
from app.datamatic.db.migrate import current_revision, run
from app.datamatic.factory import create_app
from app.datamatic.identity.phone import PhoneLinks, SimulatedPhoneSink
from app.datamatic.identity.routes import Identity
from app.datamatic.identity.sessions import SessionContext, SessionStore, digest, scoped
from app.datamatic.onboarding.catalogue import ROLES
from app.datamatic.onboarding.credentials import TestCredentialAdapter
from app.datamatic.onboarding.trading import trading_date
from app.datamatic.settings import RuntimeSettings
from tests_datamatic import identity_seed
from tests_datamatic.db.conftest import engine
from tests_datamatic.db.test_identity import KEY, NoIssuer, evidence, settings_for

ISSUER = "https://issuer.test/realms/synthetic"
SUBJECTS = {name: f"subject-{name}" for name in (*identity_seed.ONBOARDING_PEOPLE, "first-admin")}
CORR = "0123abcd"
CLAIM = text(
    "SELECT datamatic.claim_installation('co', 'Synthetic Group', 'Asia/Singapore', 'SGD', :c)"
)


def refusal(exc: BaseException) -> str:
    assert isinstance(exc, DBAPIError), exc
    return str(exc.orig.diag.message_primary)  # type: ignore[union-attr]


@dataclass
class World:
    name: str
    migrator: Engine
    runtime: AsyncEngine
    settings: RuntimeSettings
    store: SessionStore
    people: dict[str, uuid.UUID]

    def sql(self, statement: str, **params: Any) -> Any:
        with self.migrator.begin() as conn:
            return conn.execute(text(statement), params)

    def one(self, statement: str, **params: Any) -> Any:
        return self.sql(statement, **params).scalar()

    def designate(self, person: str = "first-admin", minutes: int = 30) -> dict[str, Any]:
        with self.migrator.begin() as conn:
            done = operator.designate(
                conn,
                issuer=ISSUER,
                subject=SUBJECTS[person],
                display_name="Synthetic First Admin",
                minutes=minutes,
            )
        self.people[person] = self.one(
            "SELECT employee_id FROM datamatic.identity_link WHERE subject = :s",
            s=SUBJECTS[person],
        )
        return done

    async def token(self, person: str, *, acr: str = "mfa", purpose: str = "company") -> str:
        return await self.store.create(self.people[person], acr, datetime.now(UTC), purpose)

    async def session(self, person: str, **kw: str) -> tuple[str, SessionContext]:
        token = await self.token(person, **kw)
        ctx = await self.store.resolve(token)
        assert ctx is not None, person
        return token, ctx

    def raw(self, token: str, person: str) -> SessionContext:
        """A context for a token the store would refuse: the database must refuse it too."""
        now = datetime.now(UTC)
        return SessionContext(
            uuid.uuid4(), self.people[person], digest(token).hex(), "x", "x", 0, now, now
        )

    async def call(self, ctx: SessionContext, statement: str, **params: Any) -> Any:
        async with scoped(self.runtime, ctx) as conn:
            return (await conn.execute(text(statement), params)).all()


async def _world(name: str) -> World:
    migrator = engine(MIGRATOR_ROLE, name)
    with migrator.connect() as conn:
        run(conn, "upgrade")
    with migrator.begin() as conn:
        seeded = identity_seed.seed_onboarding(conn, issuer=ISSUER, subjects=SUBJECTS)
    settings = settings_for(name, pool=4)
    runtime = create_runtime_engine(settings)
    return World(
        name, migrator, runtime, settings, SessionStore(runtime, settings, KEY), seeded["people"]
    )


@pytest.fixture
async def world(disposable_database: tuple[str, str]) -> AsyncIterator[World]:
    w = await _world(disposable_database[0])
    try:
        yield w
    finally:
        await w.runtime.dispose()
        w.migrator.dispose()


async def claimed(world: World) -> tuple[str, SessionContext]:
    """Designate and claim; returns the first administrator's (now company) session."""
    world.designate()
    token, ctx = await world.session("first-admin", purpose="setup")
    await world.call(
        ctx,
        "SELECT datamatic.claim_installation('co', 'Synthetic Group',"
        " 'Asia/Singapore', 'SGD', :c)",
        c=CORR,
    )
    company = await world.store.resolve(token)
    assert company is not None and company.purpose == "company"
    return token, company


# ── the operator designation ─────────────────────────────────────────────────────


async def test_the_operator_designates_one_exact_identity_for_a_short_time(world: World) -> None:
    for minutes in (4, 241):
        with pytest.raises(operator.OperatorRefusal) as refused:
            world.designate(minutes=minutes)
        assert refused.value.code == "ttl_out_of_range"
    with world.migrator.begin() as conn, pytest.raises(operator.OperatorRefusal) as bad:
        operator.designate(conn, issuer="http://x.test", subject="s", display_name="d", minutes=30)
    assert bad.value.code == "invalid_issuer"
    # An existing, active person can never be promoted by designation.
    with world.migrator.begin() as conn, pytest.raises(operator.OperatorRefusal) as linked:
        operator.designate(
            conn, issuer=ISSUER, subject=SUBJECTS["it-admin"], display_name="x", minutes=30
        )
    assert linked.value.code == "subject_already_linked"
    first = world.designate()
    again = world.designate()
    assert first["subject_hint"] == again["subject_hint"] and SUBJECTS["first-admin"] not in (
        json.dumps(first) + json.dumps(again)
    )
    assert again["replaced"] == 1
    live = world.one(
        "SELECT count(*) FROM datamatic.admin_designation WHERE consumed_at IS NULL"
        " AND revoked_at IS NULL"
    )
    pending = world.one(
        "SELECT status FROM datamatic.employee WHERE id = :e", e=world.people["first-admin"]
    )
    assert live == 1 and pending == "pending"
    assert world.one(
        "SELECT datamatic.designation_live(:i, :s)", i=ISSUER, s=SUBJECTS["first-admin"]
    )
    assert not world.one("SELECT datamatic.designation_live(:i, :s)", i=ISSUER, s="someone-else")
    assert not world.one(
        "SELECT datamatic.designation_live(:i, :s)",
        i="https://other.test",
        s=SUBJECTS["first-admin"],
    )
    with world.migrator.begin() as conn:
        assert operator.revoke(conn) == {"revoked": 1}
    assert not world.one(
        "SELECT datamatic.designation_live(:i, :s)", i=ISSUER, s=SUBJECTS["first-admin"]
    )
    audits = world.sql(
        "SELECT action, actor_kind FROM datamatic.audit_event WHERE resource_kind = 'designation'"
        " ORDER BY occurred_at"
    ).all()
    assert {a.actor_kind for a in audits} == {"system"} and len(audits) == 4
    evidence(dm05_designation={"designations": 2, "replaced": 1, "revoked": 1, "audits": 4})


async def test_a_pending_identity_may_only_set_up(world: World) -> None:
    world.designate()
    setup_token, setup = await world.session("first-admin", purpose="setup")
    assert setup.purpose == "setup"
    # A company session for a pending person is never valid.
    company_token = await world.token("first-admin")
    assert await world.store.resolve(company_token) is None
    # A setup session has no employee identity for any policy: no business read, no grant.
    rows = await world.call(setup, "SELECT datamatic.current_employee() AS e")
    assert rows[0].e is None
    assert (await world.call(setup, "SELECT count(*) AS n FROM datamatic.scope_node"))[0].n == 0
    with pytest.raises(DBAPIError) as change:
        await world.call(
            setup,
            "SELECT datamatic.change_access(:t, '{}', '{}', NULL, NULL, '{}', '{}', NULL,"
            " 'x', :c)",
            t=world.people["it-admin"],
            c=CORR,
        )
    assert refusal(change.value) == "not_authenticated"
    # Someone who is not designated cannot hold a setup session at all.
    other = await world.token("it-admin", purpose="setup")
    assert await world.store.resolve(other) is None
    assert setup_token


async def test_the_claim_refuses_the_wrong_person_weak_mfa_expiry_and_revocation(
    world: World,
) -> None:
    world.designate()
    outcomes: dict[str, str] = {}
    # A company session of a different, active person.
    _, other = await world.session("it-admin")
    with pytest.raises(DBAPIError) as e:
        await world.call(other, str(CLAIM.text), c=CORR)
    outcomes["other_person"] = refusal(e.value)
    # The right person without a second factor.
    weak = await world.token("first-admin", acr="pwd", purpose="setup")
    with pytest.raises(DBAPIError) as e:
        await world.call(world.raw(weak, "first-admin"), str(CLAIM.text), c=CORR)
    outcomes["weak_mfa"] = refusal(e.value)
    # Expired designation: the session stops resolving, and the claim refuses it too.
    token = await world.token("first-admin", purpose="setup")
    world.sql(
        "UPDATE datamatic.admin_designation SET created_at = now() - interval '2 hours',"
        " expires_at = now() - interval '1 minute' WHERE consumed_at IS NULL"
        " AND revoked_at IS NULL"
    )
    assert await world.store.resolve(token) is None
    with pytest.raises(DBAPIError) as e:
        await world.call(world.raw(token, "first-admin"), str(CLAIM.text), c=CORR)
    outcomes["expired"] = refusal(e.value)
    # Revoked: the operator ends the setup sessions with it...
    world.designate()
    token = await world.token("first-admin", purpose="setup")
    with world.migrator.begin() as conn:
        operator.revoke(conn)
    with pytest.raises(DBAPIError) as e:
        await world.call(world.raw(token, "first-admin"), str(CLAIM.text), c=CORR)
    outcomes["revoked_session"] = refusal(e.value)
    # ...and a fresh setup session after revocation finds no valid designation.
    fresh = await world.token("first-admin", purpose="setup")
    with pytest.raises(DBAPIError) as e:
        await world.call(world.raw(fresh, "first-admin"), str(CLAIM.text), c=CORR)
    outcomes["revoked_designation"] = refusal(e.value)
    assert outcomes == {
        "other_person": "not_authenticated",
        "weak_mfa": "mfa_required",
        "expired": "designation_expired",
        "revoked_session": "not_authenticated",
        "revoked_designation": "designation_invalid",
    }
    assert world.one("SELECT count(*) FROM datamatic.installation") == 0
    assert world.one("SELECT count(*) FROM datamatic.access_grant") == 0
    evidence(dm05_claim_refusals=outcomes)


async def patient_claim(world: World, ctx: SessionContext) -> Any:
    """A claim that waits (up to 10 s, test only) while the test holds both claimants back."""
    async with scoped(world.runtime, ctx) as conn:
        await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        await conn.execute(text("SET LOCAL statement_timeout = '15s'"))
        return (await conn.execute(CLAIM, {"c": CORR})).all()


async def test_two_claimants_race_on_two_connections_and_exactly_one_wins(world: World) -> None:
    world.designate()
    _, a = await world.session("first-admin", purpose="setup")
    _, b = await world.session("first-admin", purpose="setup")
    # Hold the designation so both claims are in flight together, then let them go.
    with world.migrator.connect() as holder:
        holder.execute(
            text("SELECT id FROM datamatic.admin_designation WHERE consumed_at IS NULL FOR UPDATE")
        )
        tasks = [asyncio.create_task(patient_claim(world, ctx)) for ctx in (a, b)]
        for _ in range(100):
            waiting = world.one(
                # The first waiter waits on the holder's transaction ID; the second queues
                # behind it on the row's tuple lock. Neither lock names a database.
                "SELECT count(*) FROM pg_catalog.pg_locks WHERE NOT granted"
                " AND locktype IN ('transactionid', 'tuple')"
            )
            if waiting >= 2:
                break
            await asyncio.sleep(0.05)
        assert waiting >= 2, "both claims should be waiting on the designation"
        holder.rollback()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    wins = [r for r in results if not isinstance(r, BaseException)]
    losses = [refusal(r) for r in results if isinstance(r, BaseException)]
    assert len(wins) == 1 and losses == ["already_claimed"]
    assert world.one("SELECT count(*) FROM datamatic.installation") == 1
    holders = world.sql(
        "SELECT DISTINCT employee_id FROM datamatic.access_grant WHERE revoked_at IS NULL"
    ).all()
    assert [h.employee_id for h in holders] == [world.people["first-admin"]]
    claims = world.one(
        "SELECT count(*) FROM datamatic.audit_event WHERE action = 'setup.claim'"
        " AND result = 'changed'"
    )
    capabilities = sorted(
        r.capability for r in world.sql("SELECT capability FROM datamatic.access_grant").all()
    )
    assert claims == 1
    # Administrative scope only: nothing that reads Today, messages or financial records.
    assert capabilities == sorted(ROLES["administrator"].capabilities)
    evidence(dm05_claim_race={"winners": 1, "losers": losses, "grants": capabilities})


async def test_a_failure_before_commit_leaves_nothing_and_the_claim_recovers(
    world: World,
) -> None:
    world.designate()
    _, ctx = await world.session("first-admin", purpose="setup")

    class Injected(Exception):
        pass

    with pytest.raises(Injected):
        async with scoped(world.runtime, ctx) as conn:
            await conn.execute(CLAIM, {"c": CORR})
            raise Injected
    state = {
        "installation": world.one("SELECT count(*) FROM datamatic.installation"),
        "grants": world.one("SELECT count(*) FROM datamatic.access_grant"),
        "status": world.one(
            "SELECT status FROM datamatic.employee WHERE id = :e", e=world.people["first-admin"]
        ),
        "consumed": world.one(
            "SELECT count(*) FROM datamatic.admin_designation WHERE consumed_at IS NOT NULL"
        ),
        "claim_audits": world.one(
            "SELECT count(*) FROM datamatic.audit_event WHERE action = 'setup.claim'"
        ),
        "company": world.one("SELECT count(*) FROM datamatic.scope_node"),
    }
    assert state == {
        "installation": 0,
        "grants": 0,
        "status": "pending",
        "consumed": 0,
        "claim_audits": 0,
        "company": 0,
    }
    # The same session can claim cleanly afterwards.
    await world.call(ctx, str(CLAIM.text), c=CORR)
    assert world.one("SELECT origin FROM datamatic.installation") == "claimed"
    evidence(dm05_injected_failure={"after_failure": state, "recovered": True})


async def test_reuse_and_reopening_after_restart_are_refused(world: World) -> None:
    token, company = await claimed(world)
    # The claiming session is now a company session: it cannot claim again.
    with pytest.raises(DBAPIError) as again:
        await world.call(company, str(CLAIM.text), c=CORR)
    # A new setup session for the (now active) administrator is never valid.
    setup = await world.token("first-admin", purpose="setup")
    assert await world.store.resolve(setup) is None
    # "Restart": a new engine and store; the installation stays claimed.
    await world.runtime.dispose()
    world.runtime = create_runtime_engine(world.settings)
    world.store = SessionStore(world.runtime, world.settings, KEY)
    resumed = await world.store.resolve(token)
    with world.migrator.begin() as conn, pytest.raises(operator.OperatorRefusal) as reopen:
        operator.designate(
            conn, issuer=ISSUER, subject="subject-new-admin", display_name="x", minutes=30
        )
    assert refusal(again.value) == "not_authenticated"
    assert resumed is not None and resumed.purpose == "company"
    assert reopen.value.code == "already_installed"
    assert world.one("SELECT count(*) FROM datamatic.admin_designation") == 1
    evidence(dm05_reuse={"reclaim": "not_authenticated", "reopen": reopen.value.code})


def test_a_populated_dm04_database_upgrades_without_a_new_administrator(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    counts_sql = (
        "SELECT (SELECT count(*) FROM datamatic.employee) AS employees,"
        " (SELECT count(*) FROM datamatic.access_grant) AS grants,"
        " (SELECT count(*) FROM datamatic.today_snapshot) AS snapshots,"
        " (SELECT count(*) FROM datamatic.today_evidence) AS evidence,"
        " (SELECT count(*) FROM datamatic.scope_node) AS nodes,"
        " (SELECT count(*) FROM datamatic.supplier_record) AS suppliers"
    )
    try:
        with migrator.connect() as conn:
            at_dm04 = run(conn, "upgrade", "0002_identity")
        with migrator.begin() as conn:
            identity_seed.seed_all(conn)
            before = dict(conn.execute(text(counts_sql)).one()._mapping)
        with migrator.connect() as conn:
            up = run(conn, "upgrade")
        with migrator.begin() as conn:
            after = dict(conn.execute(text(counts_sql)).one()._mapping)
            origin = conn.execute(text("SELECT origin FROM datamatic.installation")).scalar()
            statuses = (
                conn.execute(text("SELECT DISTINCT status FROM datamatic.scope_node"))
                .scalars()
                .all()
            )
        with migrator.begin() as conn, pytest.raises(operator.OperatorRefusal) as refused:
            operator.designate(
                conn, issuer=ISSUER, subject="subject-intruder", display_name="x", minutes=30
            )
        with migrator.connect() as conn:
            down = run(conn, "downgrade", "0002_identity")
        with migrator.begin() as conn:
            after_down = dict(conn.execute(text(counts_sql)).one()._mapping)
        with migrator.connect() as conn:
            re_up = run(conn, "upgrade")
            revision = current_revision(conn)
        with migrator.begin() as conn:
            after_re_up = dict(conn.execute(text(counts_sql)).one()._mapping)
            origin_again = conn.execute(text("SELECT origin FROM datamatic.installation")).scalar()
    finally:
        migrator.dispose()
    assert at_dm04["after"] == "0002_identity" and up["after"] == SCHEMA_REVISION
    assert before == after == after_down == after_re_up
    assert origin == origin_again == "upgraded" and statuses == ["active"]
    assert refused.value.code == "already_installed"
    assert down["after"] == "0002_identity" and revision == SCHEMA_REVISION
    evidence(
        dm05_populated_upgrade={
            "from": at_dm04,
            "upgrade": up,
            "downgrade": down,
            "re_upgrade": re_up,
            "counts": before,
            "origin": origin,
            "designation": refused.value.code,
        }
    )


def test_an_empty_database_upgrades_downgrades_and_re_upgrades(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    tables_sql = (
        "SELECT count(*) FROM pg_catalog.pg_tables WHERE schemaname = 'datamatic'"
        " AND tablename IN ('installation', 'admin_designation', 'connection', 'source_mapping')"
    )
    try:
        with migrator.connect() as conn:
            up = run(conn, "upgrade")
            with_tables = conn.execute(text(tables_sql)).scalar()
            down = run(conn, "downgrade", "0002_identity")
            without = conn.execute(text(tables_sql)).scalar()
            again = run(conn, "upgrade")
            installs = conn.execute(text("SELECT count(*) FROM datamatic.installation")).scalar()
    finally:
        migrator.dispose()
    assert up["after"] == again["after"] == SCHEMA_REVISION and down["after"] == "0002_identity"
    assert (with_tables, without, installs) == (4, 0, 0)
    evidence(dm05_empty_migration={"upgrade": up, "downgrade": down, "re_upgrade": again})


# ── people and access ────────────────────────────────────────────────────────────


ASSIGN = (
    "SELECT datamatic.change_access(:t, '{}', '{}', NULL, :role, CAST(:caps AS text[]),"
    " CAST(:scopes AS uuid[]), NULL, 'setup', :c) AS n"
)
REVOKE = (
    "SELECT datamatic.change_access(:t, CAST(:ids AS uuid[]), '{}', NULL, NULL, '{}', '{}',"
    " NULL, 'setup', :c) AS n"
)


async def assign(world: World, ctx: SessionContext, person: str, role: str, node: uuid.UUID) -> int:
    caps = list(ROLES[role].capabilities)
    rows = await world.call(
        ctx, ASSIGN, t=world.people[person], role=role, caps=caps, scopes=[node] * len(caps), c=CORR
    )
    return int(rows[0].n)


def admin_grants(world: World, person: str) -> list[uuid.UUID]:
    return list(
        world.sql(
            "SELECT id FROM datamatic.access_grant WHERE employee_id = :e AND revoked_at IS NULL"
            " AND capability IN ('access.administrators.manage', 'access.employees.manage')",
            e=world.people[person],
        ).scalars()
    )


async def test_the_last_administrator_survives_concurrent_removals(world: World) -> None:
    _, admin = await claimed(world)
    company = world.one("SELECT company_id FROM datamatic.installation")
    assert await assign(world, admin, "manager-b", "administrator", company) == 6
    _, second = await world.session("manager-b")
    first_ids = admin_grants(world, "first-admin")
    second_ids = admin_grants(world, "manager-b")
    # Each removes the other, both before either commits.
    failure: BaseException | None = None
    try:
        async with scoped(world.runtime, admin) as c1:
            await c1.execute(
                text(REVOKE), {"t": world.people["manager-b"], "ids": second_ids, "c": CORR}
            )
            try:
                async with scoped(world.runtime, second) as c2:
                    await c2.execute(
                        text(REVOKE),
                        {"t": world.people["first-admin"], "ids": first_ids, "c": CORR},
                    )
            except DBAPIError as exc:  # the second commit
                failure = exc
    except DBAPIError as exc:  # or the first, if the second won the lock
        failure = exc
    assert failure is not None and refusal(failure) == "last_administrator"
    remaining = world.one(
        "SELECT count(DISTINCT employee_id) FROM datamatic.access_grant g"
        " WHERE datamatic.is_admin_capability(g.capability) AND g.revoked_at IS NULL"
    )
    assert remaining == 1
    # Disabling the last administrator is refused by the database whoever tries it.
    last = "first-admin" if admin_grants(world, "first-admin") else "manager-b"
    with pytest.raises(DBAPIError) as disable:
        world.sql(
            "UPDATE datamatic.employee SET status = 'disabled' WHERE id = :e", e=world.people[last]
        )
    assert refusal(disable.value) == "last_administrator"
    evidence(dm05_last_administrator={"concurrent": "last_administrator", "remaining": 1})


async def _org(world: World, admin: SessionContext) -> dict[str, uuid.UUID]:
    """Market, brands, entity and the three pilot-shaped outlets, created through setup."""
    plan = [
        ("market", "sg", "Singapore", ["company:co"], None, None, None),
        ("brand", "b-alpha", "Brand Alpha", ["company:co"], None, None, None),
        ("brand", "b-beta", "Brand Beta", ["company:co"], None, None, None),
        ("legal_entity", "le-1", "Synthetic Entity One", ["company:co"], None, "SGD", None),
        (
            "outlet",
            "tampines",
            "Tampines",
            ["market:sg", "brand:b-alpha", "legal_entity:le-1"],
            "Asia/Singapore",
            "SGD",
            clock(4, 0),
        ),
        (
            "outlet",
            "jurong-east",
            "Jurong East",
            ["market:sg", "brand:b-alpha", "legal_entity:le-1"],
            "Asia/Singapore",
            "SGD",
            clock(4, 0),
        ),
        (
            "outlet",
            "woodlands",
            "Woodlands",
            ["market:sg", "brand:b-beta", "legal_entity:le-1"],
            "Asia/Singapore",
            "SGD",
            clock(4, 0),
        ),
        # A project shares the outlet's name in another scope (codes are scoped, names are not).
        (
            "project",
            "pj-tampines-2",
            "Tampines",
            ["market:sg", "brand:b-alpha"],
            "Asia/Singapore",
            "SGD",
            None,
        ),
    ]
    ids: dict[str, uuid.UUID] = {}
    for kind, key, name, parents, tz, cur, cutoff in plan:
        rows = await world.call(
            admin,
            "SELECT * FROM datamatic.org_create_node(:k, :key, :n, CAST(:p AS text[]), :tz,"
            " :cur, :cut, :opens, 'initial_setup', :c)",
            opens=date(2027, 3, 1) if kind == "project" else None,
            k=kind,
            key=key,
            n=name,
            p=parents,
            tz=tz,
            cur=cur,
            cut=cutoff,
            c=CORR,
        )
        ids[f"{kind}:{key}"] = rows[0].node_id
    return ids


async def test_grants_stay_within_delegated_scope_and_never_self_escalate(world: World) -> None:
    _, admin = await claimed(world)
    nodes = await _org(world, admin)
    assert await assign(
        world, admin, "manager-b", "delegated_administrator", nodes["brand:b-alpha"]
    )
    _, delegate = await world.session("manager-b")
    outcomes: dict[str, str] = {}
    # DM-05A 05A.0: a first role comes from a company administrator. Until then a delegated
    # administrator gets the answer an unknown person gets.
    try:
        await assign(world, delegate, "manager-a", "outlet_manager", nodes["outlet:tampines"])
        outcomes["first_role"] = "allowed"
    except DBAPIError as exc:
        outcomes["first_role"] = refusal(exc)
    assert await assign(world, admin, "manager-a", "outlet_manager", nodes["outlet:jurong-east"])
    cases = {
        "self": ("manager-b", "outlet_manager", "outlet:tampines"),
        "administrator_role": ("manager-a", "administrator", None),
        "other_brand": ("manager-a", "outlet_manager", "outlet:woodlands"),
        "inside_scope": ("manager-a", "outlet_manager", "outlet:tampines"),
    }
    company = world.one("SELECT company_id FROM datamatic.installation")
    for case, (person, role, node) in cases.items():
        try:
            await assign(world, delegate, person, role, nodes[node] if node else company)
            outcomes[case] = "allowed"
        except DBAPIError as exc:
            outcomes[case] = refusal(exc)
    assert outcomes == {
        "first_role": "not_found",
        "self": "self_change",
        "administrator_role": "not_permitted",
        "other_brand": "not_permitted",
        "inside_scope": "allowed",
    }
    # An unknown scope (another company's code) does not resolve to a node at all.
    rows = await world.call(delegate, "SELECT datamatic.node_for_admin('outlet', 'elsewhere') AS n")
    assert rows[0].n is None
    # Effective access explains itself: role, scope and who granted it.
    access = await world.call(
        admin, "SELECT * FROM datamatic.employee_access(:e)", e=world.people["manager-a"]
    )
    assert {(a.capability, a.scope_key) for a in access} == {
        ("today.read", "tampines"),
        ("purchasing.supplier.read", "tampines"),
        ("today.read", "jurong-east"),
        ("purchasing.supplier.read", "jurong-east"),
    }
    evidence(dm05_delegation=outcomes)


# ── organisation ─────────────────────────────────────────────────────────────────


async def test_the_organisation_validates_parentage_ownership_and_history(world: World) -> None:
    _, admin = await claimed(world)
    nodes = await _org(world, admin)
    results: dict[str, Any] = {}

    async def attempt(name: str, statement: str, **params: Any) -> Any:
        try:
            rows = await world.call(admin, statement, **params)
            results[name] = "ok"
            return rows
        except DBAPIError as exc:
            results[name] = refusal(exc)
            return None

    create = (
        "SELECT * FROM datamatic.org_create_node(:k, :key, :n, CAST(:p AS text[]), :tz, :cur,"
        " :cut, NULL, 'initial_setup', :c)"
    )
    retry = await attempt(
        "identical_retry",
        create,
        k="outlet",
        key="tampines",
        n="Tampines",
        p=["market:sg", "brand:b-alpha", "legal_entity:le-1"],
        tz="Asia/Singapore",
        cur="SGD",
        cut=clock(4, 0),
        c=CORR,
    )
    await attempt(
        "conflicting_retry",
        create,
        k="outlet",
        key="tampines",
        n="Tampines Two",
        p=["market:sg", "brand:b-alpha", "legal_entity:le-1"],
        tz="Asia/Singapore",
        cur="SGD",
        cut=clock(4, 0),
        c=CORR,
    )
    await attempt(
        "outlet_under_company",
        create,
        k="outlet",
        key="orchard",
        n="Orchard",
        p=["company:co"],
        tz="Asia/Singapore",
        cur="SGD",
        cut=None,
        c=CORR,
    )
    await attempt(
        "bad_timezone",
        create,
        k="outlet",
        key="orchard",
        n="Orchard",
        p=["market:sg", "brand:b-beta", "legal_entity:le-1"],
        tz="Mars/Olympus",
        cur="SGD",
        cut=None,
        c=CORR,
    )
    update = (
        "SELECT datamatic.org_update_node(:k, :key, :rev, :n, 'Asia/Singapore', 'SGD',"
        " CAST('04:00' AS time), NULL, :st, :r, :c) AS revision"
    )
    owner = "SELECT datamatic.org_assign_owner('outlet', 'woodlands', :rev, :e, :r, :c) AS revision"
    # DM-05R final corrections: an owner comes from the purpose-bound picker for the record,
    # among people whose access covers it, as a selection ID (never an employee ID).
    for person_name in ("former-owner", "manager-b"):
        await assign(world, admin, person_name, "outlet_manager", nodes["outlet:woodlands"])
    offered = {
        r.display_name: r.selection_id
        for r in await world.call(
            admin,
            "SELECT * FROM datamatic.org_owner_candidates('outlet', 'woodlands', '', 25)",
        )
    }
    rev = world.one("SELECT revision FROM datamatic.scope_node WHERE key = 'woodlands'")
    await attempt(
        "activate_without_owner",
        update,
        k="outlet",
        key="woodlands",
        rev=rev,
        n="Woodlands",
        st="active",
        r="go_live",
        c=CORR,
    )
    assigned = await attempt(
        "assign_owner",
        owner,
        rev=rev,
        e=offered["Synthetic Outlet Owner"],
        r="outlet_owner",
        c=CORR,
    )
    rev = assigned[0].revision if assigned else rev
    await attempt(
        "stale_update",
        update,
        k="outlet",
        key="woodlands",
        rev=rev - 1,
        n="Woodlands",
        st="active",
        r="go_live",
        c=CORR,
    )
    activated = await attempt(
        "activate_with_owner",
        update,
        k="outlet",
        key="woodlands",
        rev=rev,
        n="Woodlands",
        st="active",
        r="go_live",
        c=CORR,
    )
    # The owner leaves: nothing is reassigned, and the outlet is flagged, not hidden.
    world.sql(
        "UPDATE datamatic.employee SET status = 'disabled' WHERE id = :e",
        e=world.people["former-owner"],
    )
    listing = await world.call(admin, "SELECT * FROM datamatic.org_nodes()")
    woodlands = next(n for n in listing if n.key == "woodlands")
    rev = activated[0].revision if activated else rev
    await attempt(
        "inactive_owner",
        owner,
        rev=rev,
        e=offered["Synthetic Outlet Owner"],
        r="outlet_owner",
        c=CORR,
    )
    await attempt(
        "owner_change",
        owner,
        rev=rev,
        e=offered["Synthetic Manager B"],
        r="owner_left",
        c=CORR,
    )
    history = await world.call(
        admin, "SELECT * FROM datamatic.org_owner_history('outlet', 'woodlands')"
    )
    names = {n.name for n in listing if n.name == "Tampines"}
    assert results == {
        "identical_retry": "ok",
        "conflicting_retry": "conflict",
        "outlet_under_company": "invalid_parentage",
        "bad_timezone": "invalid_timezone",
        "activate_without_owner": "ownership_unresolved",
        "assign_owner": "ok",
        "stale_update": "stale",
        "activate_with_owner": "ok",
        "inactive_owner": "owner_not_eligible",
        "owner_change": "ok",
    }
    assert retry is not None and retry[0].created is False
    assert woodlands.ownership == "owner_inactive" and woodlands.owner_name == (
        "Synthetic Outlet Owner"
    )
    assert len(history) == 2 and history[-1].ended_at is not None or history[0].ended_at
    # The same name in two scopes (an outlet and a project) is allowed: codes are scoped.
    assert names == {"Tampines"} and len([n for n in listing if n.name == "Tampines"]) == 2
    node_history = world.one(
        "SELECT count(*) FROM datamatic.scope_node_history WHERE node_id = :n",
        n=nodes["outlet:woodlands"],
    )
    assert node_history >= 2
    # Instants are UTC; the trading date comes from each outlet's zone and cutoff.
    at = datetime(2026, 12, 23, 19, 30, tzinfo=UTC)  # 03:30 on the 24th in Singapore
    db_date = world.one(
        "SELECT datamatic.trading_date(timezone, trading_day_cutoff, :at)"
        " FROM datamatic.scope_node WHERE key = 'tampines'",
        at=at,
    )
    assert db_date == trading_date(at, "Asia/Singapore", clock(4, 0)) == at.date()
    evidence(dm05_organisation={"results": results, "owner_history": len(history)})


# ── the API: mappings, connections and role limits ───────────────────────────────


@pytest.fixture
def api(world: World, tmp_path: Path) -> Iterator[tuple[Any, AsyncEngine]]:
    settings = world.settings.model_copy(update={"db_pool_size": 4, "identity": "oidc"})
    holder: dict[str, AsyncEngine] = {}

    def identity(_: RuntimeSettings, readiness: Any) -> Identity:
        holder["engine"] = readiness.engine
        return Identity(
            engine=readiness.engine,
            sessions=SessionStore(readiness.engine, settings, KEY),
            oidc=NoIssuer(),  # type: ignore[arg-type]
            phone=PhoneLinks(readiness.engine, KEY, SimulatedPhoneSink()),
            issuer=ISSUER,
            credentials=TestCredentialAdapter(readiness.engine),
        )

    logger = logging.getLogger("datamatic")
    saved = (list(logger.handlers), logger.propagate, logger.level)
    app = create_app(settings, identity_factory=identity)
    try:
        yield app, holder["engine"]
    finally:
        logger.handlers[:] = saved[0]
        logger.propagate, logger.level = saved[1], saved[2]


class Person:
    def __init__(self, client: AsyncClient, token: str, csrf: str) -> None:
        self.client, self.token, self.csrf = client, token, csrf

    async def get(self, path: str) -> Any:
        return await self.client.get(
            f"/api/v1/setup{path}", headers={"X-Datamatic-Session": self.token}
        )

    async def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        return await self.client.post(
            f"/api/v1/setup{path}",
            headers={"X-Datamatic-Session": self.token, "X-Datamatic-CSRF": self.csrf},
            json=body or {},
        )


async def person(world: World, client: AsyncClient, name: str) -> Person:
    token, ctx = await world.session(name)
    return Person(client, token, world.store.csrf_token(ctx))


async def onboarded(world: World, client: AsyncClient) -> dict[str, Person]:
    """Claim through the API, build the organisation and assign the journey's roles."""
    world.designate()
    token, setup_ctx = await world.session("first-admin", purpose="setup")
    setup = Person(client, token, world.store.csrf_token(setup_ctx))
    status = (await setup.get("/status")).json()
    assert status["viewer"] == "setup" and status["claimed"] is False
    no_csrf = await client.post(
        "/api/v1/setup/claim",
        headers={"X-Datamatic-Session": token},
        json={
            "company_key": "co",
            "company_name": "Synthetic Group",
            "timezone": "Asia/Singapore",
            "currency": "SGD",
            "confirm": True,
        },
    )
    assert (no_csrf.status_code, no_csrf.json()["code"]) == (403, "csrf_failed")
    done = await setup.post(
        "/claim",
        {
            "company_key": "co",
            "company_name": "Synthetic Group",
            "timezone": "Asia/Singapore",
            "currency": "SGD",
            "confirm": True,
        },
    )
    assert done.status_code == 200, done.text
    _, admin_ctx = await claimed_context(world, token)
    admin = Person(client, token, world.store.csrf_token(admin_ctx))
    await _org(world, admin_ctx)
    company = world.one("SELECT company_id FROM datamatic.installation")
    for name, role in (
        ("it-admin", "it_administrator"),
        ("steward", "data_steward"),
        ("finance", "finance_reviewer"),
    ):
        changed = await admin.post(
            f"/people/{world.people[name]}/access",
            {
                "action": "assign",
                "role": role,
                "scope_kind": "company",
                "scope_key": "co",
                "reason": "setup",
            },
        )
        assert changed.status_code == 200, (name, changed.text)
    changed = await admin.post(
        f"/people/{world.people['manager-a']}/access",
        {
            "action": "assign",
            "role": "outlet_manager",
            "scope_kind": "outlet",
            "scope_key": "tampines",
            "reason": "setup",
        },
    )
    assert changed.status_code == 200, changed.text
    assert company is not None
    return {
        "admin": admin,
        "it": await person(world, client, "it-admin"),
        "steward": await person(world, client, "steward"),
        "finance": await person(world, client, "finance"),
        "manager": await person(world, client, "manager-a"),
    }


async def claimed_context(world: World, token: str) -> tuple[str, SessionContext]:
    ctx = await world.store.resolve(token)
    assert ctx is not None and ctx.purpose == "company"
    return token, ctx


MAPPING_FILE = (
    "source_code,destination_kind,destination_key,effective_from,effective_to,exclude_reason\n"
    "STORE-TAM,outlet,tampines,2026-01-01,,\n"
    "STAFF-MEAL,,,2026-01-01,,staff_meal\n"
    "STORE-ORC,outlet,orchard,2026-01-01,,\n"
    "STORE-DUP,outlet,tampines,2026-01-01,,\n"
    "STORE-DUP,outlet,jurong-east,2026-01-01,,\n"
    "STORE-NEW,,,2026-01-01,,\n"
    "STORE-BAD,outlet,tampines,2026-13-01,,\n"
)


async def test_mappings_preview_confirm_and_reconcile_without_touching_today(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://dm.test") as c:
            p = await onboarded(world, c)
            with world.migrator.begin() as conn:
                identity_seed.seed_samples(conn)
                identity_seed.seed_onboarded_today(conn)
            today_before = world.one("SELECT count(*) FROM datamatic.today_snapshot")
            batch_body = {"source": "pos-synthetic", "account": "main-till", "csv": MAPPING_FILE}
            formula = await p["steward"].post(
                "/mappings/batches",
                {**batch_body, "csv": MAPPING_FILE + "=cmd,outlet,tampines,2026-01-01,,\n"},
            )
            not_csv = await p["steward"].post("/mappings/batches", {**batch_body, "csv": "a,b\n"})
            preview = await p["steward"].post("/mappings/batches", batch_body)
            assert preview.status_code == 200, preview.text
            pv = preview.json()
            mappings_after_preview = world.one("SELECT count(*) FROM datamatic.source_mapping")
            before_confirm = (
                await p["finance"].get(
                    "/mappings/reconciliation?source=pos-synthetic&account=main-till"
                )
            ).json()
            confirmed = await p["steward"].post(
                f"/mappings/batches/{pv['batch_id']}/confirm",
                {"digest": pv["digest"], "reason": "initial_mapping"},
            )
            first = (
                await p["finance"].get(
                    "/mappings/reconciliation?source=pos-synthetic&account=main-till"
                )
            ).json()
            listing = (await p["steward"].get("/mappings")).json()
            revision = listing["sources"][0]["revision"]
            stale = await p["steward"].post(
                "/mappings/decisions",
                {
                    "source": "pos-synthetic",
                    "account": "main-till",
                    "source_code": "STORE-JUR",
                    "destination_kind": "outlet",
                    "destination_key": "jurong-east",
                    "effective_from": "2026-01-01",
                    "expected_revision": revision - 1,
                    "reason": "map_outlet",
                },
            )
            decided = await p["steward"].post(
                "/mappings/decisions",
                {
                    "source": "pos-synthetic",
                    "account": "main-till",
                    "source_code": "STORE-JUR",
                    "destination_kind": "outlet",
                    "destination_key": "jurong-east",
                    "effective_from": "2026-01-01",
                    "expected_revision": revision,
                    "reason": "map_outlet",
                },
            )
            second = (
                await p["finance"].get(
                    "/mappings/reconciliation?source=pos-synthetic&account=main-till"
                )
            ).json()
            replay = await p["steward"].post(
                f"/mappings/batches/{pv['batch_id']}/confirm",
                {"digest": pv["digest"], "reason": "initial_mapping"},
            )
            third = (
                await p["finance"].get(
                    "/mappings/reconciliation?source=pos-synthetic&account=main-till"
                )
            ).json()
            steward_amounts = await p["steward"].get(
                "/mappings/reconciliation?source=pos-synthetic&account=main-till"
            )
            it_mappings = await p["it"].get("/mappings")
            finance_listing = (await p["finance"].get("/mappings")).json()
            manager_decides = await p["manager"].post(
                "/mappings/decisions",
                {
                    "source": "pos-synthetic",
                    "account": "main-till",
                    "source_code": "STORE-NEW",
                    "destination_kind": "outlet",
                    "destination_key": "tampines",
                    "effective_from": "2026-01-01",
                    "expected_revision": revision + 1,
                    "reason": "map_outlet",
                },
            )
            today_after = world.one("SELECT count(*) FROM datamatic.today_snapshot")
    finally:
        await app_engine.dispose()
    by_code: dict[str, set[str]] = {}
    for row in pv["rows"]:
        by_code.setdefault(row["source_code"], set()).add(row["status"])
    # A formula-like cell is reported on its row as invalid data; it is never evaluated.
    assert formula.status_code == 200, formula.text
    assert any(
        r["status"] == "invalid" and r["reason"] == "formula_like_value"
        for r in formula.json()["rows"]
    )
    assert not_csv.status_code == 422 and not_csv.json()["code"] == "unexpected_header"
    assert by_code["STORE-TAM"] == {"mapped"} and by_code["STAFF-MEAL"] == {"excluded"}
    assert by_code["STORE-ORC"] == {"invalid"} and by_code["STORE-DUP"] == {"ambiguous"}
    assert by_code["STORE-NEW"] == {"unmapped"} and by_code["STORE-BAD"] == {"invalid"}
    assert mappings_after_preview == 0  # a preview writes no mapping
    assert before_confirm["coverage"] == "incomplete"
    assert confirmed.status_code == 200 and confirmed.json()["outcome"] == "confirmed"
    assert (first["lines"][0]["eligible"], first["lines"][0]["unmapped"]) == ("100.00", "40.00")
    assert first["coverage"] == "incomplete"
    assert (stale.status_code, stale.json()["code"]) == (409, "stale")
    assert decided.status_code == 200, decided.text
    assert (second["lines"][0]["eligible"], second["coverage"]) == ("140.00", "complete")
    assert replay.status_code == 200 and replay.json()["outcome"] == "already_confirmed"
    assert third["lines"][0]["eligible"] == "140.00"
    assert (steward_amounts.status_code, steward_amounts.json()["code"]) == (403, "not_permitted")
    assert it_mappings.status_code == 403
    # Finance sees the source (to open its reconciliation) and no code or mapping.
    assert [(s["source"], s["mappings"], s["open_codes"]) for s in finance_listing["sources"]] == [
        ("pos-synthetic", [], [])
    ]
    assert finance_listing["may_read_metadata"] is False
    assert finance_listing["may_view_amounts"] is True
    assert listing["may_read_metadata"] is True
    assert manager_decides.status_code == 403
    assert today_before == today_after == 2
    evidence(
        dm05_mapping={
            "summary": pv["summary"],
            "first": first["lines"][0],
            "after_decision": second["lines"][0],
            "replay": replay.json()["outcome"],
            "today_snapshots": [today_before, today_after],
        }
    )


async def test_connections_check_expire_renew_and_ignore_a_delayed_result(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://dm.test") as c:
            p = await onboarded(world, c)
            choices = {}
            for provider in ("gmail", "facebook_page", "instagram"):
                listed = (await p["it"].get(f"/connections/credentials?provider={provider}")).json()
                for choice in listed["choices"]:
                    choices[choice["label"]] = choice["credential_id"]

            async def register(**body: Any) -> Any:
                return await p["it"].post(
                    "/connections",
                    {
                        "parent_kind": "company",
                        "parent_key": "co",
                        "allowed_operations": [],
                        "outlets": [],
                        "reason": "setup",
                        **body,
                    },
                )

            async def owner_for(provider: str, outlets: list[str], name: str) -> str:
                # DM-05R final corrections: an operational connection needs an eligible owner.
                offered = await p["it"].post(
                    "/owner-candidates",
                    {
                        "provider": provider,
                        "parent_kind": "company",
                        "parent_key": "co",
                        "outlets": outlets,
                    },
                )
                return str(
                    next(
                        x["selection_id"]
                        for x in offered.json()["candidates"]
                        if x["display_name"] == name
                    )
                )

            mailbox = await register(
                provider="gmail",
                provider_account_id="buying@example.test",
                display_name="Buying mailbox",
                routing="explicit",
                outlets=[
                    {"outlet_key": "tampines", "route_key": "buying-tampines"},
                    {"outlet_key": "jurong-east", "route_key": "buying-jurong"},
                ],
                allowed_operations=["read_thread"],
                owner_selection=await owner_for(
                    "gmail", ["tampines", "jurong-east"], "Synthetic Data Steward"
                ),
                credential_id=choices["Test buying mailbox"],
            )
            duplicate = await register(
                provider="gmail",
                provider_account_id="buying@example.test",
                display_name="Another",
                routing="single_outlet",
                outlets=[{"outlet_key": "woodlands"}],
                credential_id=choices["Test buying mailbox"],
            )
            # DM-05R: the owner comes from the picker for this scope, never an employee ID.
            offered = await p["it"].post(
                "/owner-candidates",
                {
                    "provider": "facebook_page",
                    "parent_kind": "company",
                    "parent_key": "co",
                    "outlets": ["tampines"],
                },
            )
            owner = next(
                x["selection_id"]
                for x in offered.json()["candidates"]
                if x["display_name"] == "Synthetic Manager A"
            )
            page = await register(
                provider="facebook_page",
                provider_account_id="fb-test-tampines",
                display_name="Tampines page",
                routing="single_outlet",
                outlets=[{"outlet_key": "tampines"}],
                owner_selection=owner,
                credential_id=choices["Test Facebook page"],
            )
            slow = await register(
                provider="instagram",
                provider_account_id="ig-test-alpha",
                display_name="Alpha Instagram",
                routing="single_outlet",
                outlets=[{"outlet_key": "tampines"}],
                owner_selection=await owner_for("instagram", ["tampines"], "Synthetic Manager A"),
                credential_id=choices["Test Instagram account slow"],
            )
            assert mailbox.status_code == page.status_code == slow.status_code == 200, (
                mailbox.text,
                page.text,
                slow.text,
            )
            mail_id = mailbox.json()["connection_id"]
            page_id = page.json()["connection_id"]
            slow_id = slow.json()["connection_id"]
            listed = (await p["it"].get("/connections")).json()
            never = {x["connection_id"]: x["sync_label"] for x in listed["connections"]}
            mail_ok = await p["it"].post(f"/connections/{mail_id}/verify")
            page_ok = await p["it"].post(f"/connections/{page_id}/verify")
            with world.migrator.begin() as conn:
                assert identity_seed.expire_credential(conn, "Test Facebook page") == 1
            page_expired = await p["it"].post(f"/connections/{page_id}/verify")
            revision = page_expired.json()["revision"]
            renewed = await p["it"].post(
                f"/connections/{page_id}/reauthorise",
                {
                    "expected_revision": revision,
                    "credential_id": choices["Test Facebook page renewed"],
                    "reason": "renewed",
                },
            )
            page_again = await p["it"].post(f"/connections/{page_id}/verify")
            # The delayed result: a 4 s check is overtaken by a revocation.
            revision = (await p["it"].get("/connections")).json()["connections"]
            slow_revision = next(x for x in revision if x["connection_id"] == slow_id)["revision"]
            check = asyncio.create_task(p["it"].post(f"/connections/{slow_id}/verify"))
            await asyncio.sleep(1.0)
            revoked = await p["it"].post(
                f"/connections/{slow_id}/state",
                {"expected_revision": slow_revision, "state": "revoked", "reason": "lost_access"},
            )
            late = await check
            after = {
                x["connection_id"]: x
                for x in (await p["it"].get("/connections")).json()["connections"]
            }
            again = await p["it"].post(f"/connections/{slow_id}/verify")
            reviews = (await p["it"].get("/connections")).json()["reviews"]
            manager_list = await p["manager"].get("/connections")
            manager_verify = await p["manager"].post(f"/connections/{mail_id}/verify")
            steward_list = await p["steward"].get("/connections")
            it_today = await c.get(
                "/api/v1/today?outlet_id=tampines", headers={"X-Datamatic-Session": p["it"].token}
            )
            texts = [
                json.dumps(x.json())
                for x in (mailbox, page, slow, mail_ok, page_ok, page_expired, renewed, late)
            ]
            audits = world.sql("SELECT detail::text FROM datamatic.audit_event").scalars().all()
    finally:
        await app_engine.dispose()
    assert (duplicate.status_code, duplicate.json()["code"]) == (409, "conflict")
    assert set(never.values()) == {"Never synced"}
    assert mail_ok.json()["outcome"] == "ok" and mail_ok.json()["state"] == "ready_local"
    assert page_ok.json()["outcome"] == "ok"
    assert (page_expired.json()["outcome"], page_expired.json()["state"]) == (
        "expired",
        "needs_reauth",
    )
    assert renewed.status_code == 200
    assert (page_again.json()["outcome"], page_again.json()["state"]) == ("ok", "ready_local")
    assert revoked.status_code == 200
    assert late.json()["outcome"] == "stale" and after[slow_id]["state"] == "revoked"
    assert after[slow_id]["last_verified_at"] is None
    assert (again.status_code, again.json()["code"]) == (409, "connection_revoked")
    assert [(r["provider_account_id"], r["reason"]) for r in reviews] == [
        ("ops@example.test", "unknown_account")
    ]
    # Owning an account grants nothing; administering connections reads no business content.
    assert manager_list.status_code == 403 and manager_verify.status_code == 403
    assert steward_list.status_code == 403
    assert (it_today.status_code, it_today.json()["code"]) == (403, "scope_not_available")
    assert all("test-cred:" not in t for t in texts)
    assert all("test-cred:" not in a for a in audits)
    evidence(
        dm05_connections={
            "duplicate": duplicate.json()["code"],
            "expiry": page_expired.json()["state"],
            "renewal": page_again.json()["state"],
            "delayed": late.json()["outcome"],
            "after_delayed": after[slow_id]["state"],
            "review": reviews[0]["reason"],
        }
    )


async def test_setup_status_follows_each_persons_access(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://dm.test") as c:
            p = await onboarded(world, c)
            answers = {name: await x.get("/status") for name, x in p.items()}
            views = {k: v.json() for k, v in answers.items() if v.status_code == 200}
            no_session = await c.get("/api/v1/setup/status")
            # DM-05R: the IT administrator names an owner through the picker, so reads neither
            # the directory nor anyone else's access; their own access stays readable.
            it_directory = await p["it"].get("/people")
            it_other = await p["it"].get(f"/people/{world.people['manager-a']}/access")
            it_own = await p["it"].get(f"/people/{world.people['it-admin']}/access")
            admin_other = await p["admin"].get(f"/people/{world.people['manager-a']}/access")
    finally:
        await app_engine.dispose()
    assert views["admin"]["viewer"] == "administrator" and views["admin"]["claimed"] is True
    assert views["it"]["viewer"] == "contributor"
    states = {s["id"]: s["state"] for s in views["it"]["steps"]}
    assert states["people"] == "not_yours" and states["organisation"] == "not_yours"
    # A manager holds no setup capability, so Setup is not theirs to see at all.
    manager = answers["manager"]
    assert (manager.status_code, manager.json()["code"]) == (403, "not_permitted")
    assert no_session.status_code == 401
    assert (it_directory.status_code, it_directory.json()["code"]) == (403, "not_permitted")
    assert (it_other.status_code, it_other.json()["code"]) == (403, "not_permitted")
    assert it_own.status_code == 200 and it_own.json()["grants"]
    assert admin_other.status_code == 200 and admin_other.json()["grants"]
    evidence(dm05_status={k: v["viewer"] for k, v in views.items()})


# ── row-level security and privileges on the new tables ─────────────────────────


async def test_the_runtime_role_reads_no_onboarding_row_without_a_session(world: World) -> None:
    await claimed(world)
    hidden = ("admin_designation", "test_credential_store", "credential_reference", "installation")
    refused: dict[str, str] = {}
    async with world.runtime.connect() as conn:
        for table in hidden:
            try:
                await conn.execute(text(f"SELECT count(*) FROM datamatic.{table}"))  # noqa: S608
                refused[table] = "readable"
            except DBAPIError as exc:
                refused[table] = type(exc.orig).__name__
            await conn.rollback()
        visible = {}
        for table in ("scope_owner", "mapping_source", "source_mapping", "connection"):
            visible[table] = (
                await conn.execute(text(f"SELECT count(*) FROM datamatic.{table}"))  # noqa: S608
            ).scalar()
            await conn.rollback()
        rls = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n"
                    " ON n.oid = c.relnamespace WHERE n.nspname = 'datamatic'"
                    " AND c.relkind = 'r' AND NOT c.relrowsecurity"
                    " AND c.relname = ANY (:t)"
                ),
                {"t": list(identity_seed_tables())},
            )
        ).scalar()
    assert set(refused.values()) == {"InsufficientPrivilege"}
    assert set(visible.values()) == {0}
    assert rls == 0
    evidence(dm05_rls={"refused": refused, "visible_without_session": visible})


def identity_seed_tables() -> tuple[str, ...]:
    from app.datamatic.migrations.versions.v0003_onboarding import NEW_TABLES

    return NEW_TABLES


async def test_a_revoked_session_mid_setup_cannot_change_anything(world: World) -> None:
    token, admin = await claimed(world)
    await world.store.revoke(admin, "logout")
    with pytest.raises(DBAPIError) as e:
        await world.call(
            admin,
            "SELECT * FROM datamatic.org_create_node('market', 'sg', 'Singapore',"
            " ARRAY['company:co'], NULL, NULL, NULL, NULL, 'initial_setup', :c)",
            c=CORR,
        )
    assert refusal(e.value) == "not_authenticated"
    assert await world.store.resolve(token) is None
    assert world.one("SELECT count(*) FROM datamatic.scope_node") == 1  # the company only
