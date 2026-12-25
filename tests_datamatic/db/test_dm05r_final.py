"""DM-05R final corrections in PostgreSQL: accountable owners, directory scope, lookups.

New cases, separate from the earlier suites. Every test uses a disposable database, the
onboarding fixtures and the real runtime role (no superuser, no BYPASSRLS), through the API
where an employee would act. Fixture changes an employee cannot make through the API (an extra
synthetic person, a single direct grant, time passing on a grant, a record left over from an
earlier rule) are written by the migrator and say so. No provider is contacted: local checks
use the isolated test credential store.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.db import MIGRATOR_ROLE
from app.datamatic.db.engine import create_runtime_engine
from app.datamatic.db.migrate import run
from app.datamatic.identity.sessions import SessionContext, SessionStore
from app.datamatic.onboarding.catalogue import ROLES
from tests_datamatic import identity_seed
from tests_datamatic.db import test_onboarding as base
from tests_datamatic.db.conftest import engine
from tests_datamatic.db.test_dm05r_owner_picker import (
    FUNCTIONS_SQL,
    chosen,
    credential_choices,
    listed,
    lookup,
    register,
    revoke_all,
    update,
)
from tests_datamatic.db.test_identity import KEY, evidence, settings_for
from tests_datamatic.db.test_onboarding import (
    CORR,
    ISSUER,
    REVOKE,
    SUBJECTS,
    World,
    onboarded,
    person,
    refusal,
)

world = base.world
api = base.api

BASE_URL = "https://dm.test"
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
GA = re.compile(r"^ga_[0-9a-f]{40}$")
OO = re.compile(r"^oo_[0-9a-f]{40}$")
CANDIDATE_FIELDS = {"selection_id", "display_name", "label"}


async def use_gate(world: World, ctx: SessionContext, cid: str, operation: str) -> str:
    rows = await world.call(
        ctx, "SELECT datamatic.connection_use_gate(:id, :op) AS gate", id=cid, op=operation
    )
    return str(rows[0].gate)


def db_state(world: World, cid: str) -> tuple[str, int, bool]:
    row = world.sql(
        "SELECT state, revision, owner_id IS NULL AS ownerless FROM datamatic.connection"
        " WHERE id = :id",
        id=cid,
    ).one()
    return str(row.state), int(row.revision), bool(row.ownerless)


def audit_count(world: World) -> int:
    return int(world.one("SELECT count(*) FROM datamatic.audit_event"))


# ── 1. reproduce the reported defect at 0004, then 0005 on the same record ───────────


async def test_the_reported_clear_defect_at_0004_and_the_0005_rule_on_the_same_record(
    disposable_database: tuple[str, str],
) -> None:
    """Clearing an ineligible owner let a check reach ``ready_local`` (0004). Recorded
    separately: verification, activation and use. Then the same database is upgraded and
    the very same record is refused by every gate."""
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    with migrator.connect() as conn:
        run(conn, "upgrade", "0004_owner_picker")
    with migrator.begin() as conn:
        seeded = identity_seed.seed_onboarding(conn, issuer=ISSUER, subjects=SUBJECTS)
    settings = settings_for(name, pool=4)
    runtime = create_runtime_engine(settings)
    w = World(
        name, migrator, runtime, settings, SessionStore(runtime, settings, KEY), seeded["people"]
    )
    outcome: dict[str, Any] = {}
    try:
        _, admin = await base.claimed(w)
        nodes = await base._org(w, admin)
        company = w.one("SELECT company_id FROM datamatic.installation")
        await base.assign(w, admin, "it-admin", "it_administrator", company)
        await base.assign(w, admin, "manager-a", "outlet_manager", nodes["outlet:tampines"])
        _, it = await w.session("it-admin")
        credential = w.one(
            "SELECT id FROM datamatic.credential_reference WHERE label = 'Test Facebook page"
            " renewed'"
        )
        offered = await w.call(
            it,
            "SELECT * FROM datamatic.connection_owner_candidates('facebook_page', NULL,"
            " 'company', 'co', '{tampines}', '', 25)",
        )
        owner = next(r.selection_id for r in offered if r.display_name == "Synthetic Manager A")
        cid = (
            await w.call(
                it,
                "SELECT datamatic.connection_register('facebook_page', 'fb-test-tampines',"
                " 'Tampines page', 'company', 'co', :o, '{read_comment}', 'single_outlet',"
                " '{tampines}', '{\"\"}', :cred, 'setup', :c) AS id",
                o=owner,
                cred=credential,
                c=CORR,
            )
        )[0].id

        async def verify() -> str:
            started = await w.call(
                it, "SELECT * FROM datamatic.connection_check_start(:id, :c)", id=cid, c=CORR
            )
            finished = await w.call(
                it,
                "SELECT * FROM datamatic.connection_check_finish(:k, 'ok', now() + interval"
                " '30 days', '{}', :c)",
                k=started[0].check_id,
                c=CORR,
            )
            return str(finished[0].state)

        def revision() -> int:
            return int(w.one("SELECT revision FROM datamatic.connection WHERE id = :id", id=cid))

        outcome["first_check"] = await verify()
        grants = list(
            w.sql(
                "SELECT id FROM datamatic.access_grant WHERE employee_id = :e",
                e=w.people["manager-a"],
            ).scalars()
        )
        await w.call(admin, REVOKE, t=w.people["manager-a"], ids=grants, c=CORR)
        outcome["after_revoke_0004"] = w.one(
            "SELECT state FROM datamatic.connection WHERE id = :id", id=cid
        )
        try:
            await w.call(
                it, "SELECT * FROM datamatic.connection_check_start(:id, :c)", id=cid, c=CORR
            )
            outcome["check_with_ineligible_owner"] = "allowed"
        except DBAPIError as exc:
            outcome["check_with_ineligible_owner"] = refusal(exc)
        await w.call(
            it,
            "SELECT datamatic.connection_update(:id, :rev, 'Tampines page', 'company', 'co',"
            " 'clear', NULL, '{read_comment}', 'single_outlet', '{tampines}', '{\"\"}',"
            " 'owner_left', :c)",
            id=cid,
            rev=revision(),
            c=CORR,
        )
        try:
            outcome["verification_after_clear_0004"] = await verify()
        except DBAPIError as exc:
            outcome["verification_after_clear_0004"] = refusal(exc)
        await w.call(
            it,
            "SELECT datamatic.connection_set_state(:id, :rev, 'disabled', 'pause', :c)",
            id=cid,
            rev=revision(),
            c=CORR,
        )
        try:
            await w.call(
                it,
                "SELECT datamatic.connection_set_state(:id, :rev, 'enabled', 'resume', :c)",
                id=cid,
                rev=revision(),
                c=CORR,
            )
            outcome["activation_after_clear_0004"] = "allowed"
        except DBAPIError as exc:
            outcome["activation_after_clear_0004"] = refusal(exc)
        outcome["second_verification_0004"] = await verify()
        use_path = w.one(
            "SELECT count(*) FROM pg_catalog.pg_proc WHERE pronamespace ="
            " 'datamatic'::regnamespace AND proname LIKE 'connection_use%'"
        )
        outcome["use_0004"] = "no operational use path exists" if use_path == 0 else "present"
        # The same record, the same database: upgrade to 0005.
        with migrator.connect() as conn:
            run(conn, "upgrade")
        _, it = await w.session("it-admin")
        listing = {
            r.connection_id: r
            for r in await w.call(it, "SELECT * FROM datamatic.connections_list()")
        }[cid]
        outcome["after_upgrade"] = {
            "stored_state": listing.state,
            "effective_state": listing.effective_state,
            "owner_state": listing.owner_state,
            "use": await use_gate(w, it, str(cid), "read_comment"),
        }
        try:
            await w.call(
                it, "SELECT * FROM datamatic.connection_check_start(:id, :c)", id=cid, c=CORR
            )
            outcome["after_upgrade"]["verification"] = "allowed"
        except DBAPIError as exc:
            outcome["after_upgrade"]["verification"] = refusal(exc)
        await w.call(
            it,
            "SELECT datamatic.connection_set_state(:id, :rev, 'disabled', 'pause', :c)",
            id=cid,
            rev=revision(),
            c=CORR,
        )
        try:
            await w.call(
                it,
                "SELECT datamatic.connection_set_state(:id, :rev, 'enabled', 'resume', :c)",
                id=cid,
                rev=revision(),
                c=CORR,
            )
            outcome["after_upgrade"]["activation"] = "allowed"
        except DBAPIError as exc:
            outcome["after_upgrade"]["activation"] = refusal(exc)
    finally:
        await runtime.dispose()
        migrator.dispose()
    # The defect, reproduced at 0004.
    assert outcome["first_check"] == "ready_local"
    assert outcome["after_revoke_0004"] == "ready_local"
    assert outcome["check_with_ineligible_owner"] == "owner_review"
    assert outcome["verification_after_clear_0004"] == "ready_local"
    assert outcome["activation_after_clear_0004"] == "allowed"
    assert outcome["second_verification_0004"] == "ready_local"
    assert outcome["use_0004"] == "no operational use path exists"
    # The rule at 0005, for the record the old rule left ready without an owner.
    assert outcome["after_upgrade"] == {
        "stored_state": "ready_local",
        "effective_state": "owner_required",
        "owner_state": "missing",
        "use": "owner_required",
        "verification": "owner_required",
        "activation": "owner_required",
    }
    evidence(dm05r_final_reproduction=outcome)


# ── 2. owner states through the API, the runtime role and the database ──────────────


async def test_every_owner_state_blocks_or_allows_exactly_as_the_rule_says(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    cases: dict[str, dict[str, Any]] = {}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            it = p["it"]
            _, it_ctx = await world.session("it-admin")
            choices = await credential_choices(it)
            audits_before = audit_count(world)

            async def verify(cid: str) -> Any:
                return await it.post(f"/connections/{cid}/verify")

            async def state_change(cid: str, state: str) -> Any:
                row = await listed(it, cid)
                return await it.post(
                    f"/connections/{cid}/state",
                    {"expected_revision": row["revision"], "state": state, "reason": "test"},
                )

            async def upd(cid: str, revision: int, **body: Any) -> Any:
                # The connection keeps its allowed operation through every owner change.
                return await update(it, cid, revision, allowed_operations=["read_comment"], **body)

            def code(answer: Any) -> Any:
                return answer.json().get("code") or answer.json().get("outcome")

            # a. A new unassigned draft: allowed to exist, never to be checked or used.
            draft = await register(it, choices, allowed_operations=["read_comment"])
            did = draft.json()["connection_id"]
            row = await listed(it, did)
            status = (await it.get("/status")).json()
            check = await verify(did)
            disabled = await state_change(did, "disabled")
            enabled = await state_change(did, "enabled")
            item = next(
                i
                for s in status["steps"]
                if s["id"] == "connections"
                for i in s["items"]
                if i.get("target") == did
            )
            cases["new_unassigned_draft"] = {
                "api_state": row["state"],
                "owner_state": row["owner_state"],
                "readiness_owner": row["readiness"]["owner"],
                "verify": (check.status_code, code(check)),
                "disable": disabled.status_code,
                "enable": (enabled.status_code, code(enabled)),
                "use": await use_gate(world, it_ctx, did, "read_comment"),
                "db": db_state(world, did),
                "setup_item": (item["state"], item["action"]),
            }
            # The account is freed for the next cases.
            await state_change(did, "revoked")

            # b. Removal from an active record.
            manager_a = chosen(await lookup(it, outlets=["tampines"]), "Synthetic Manager A")
            active = await register(
                it, choices, owner_selection=manager_a, allowed_operations=["read_comment"]
            )
            aid = active.json()["connection_id"]
            ready = await verify(aid)
            usable = await use_gate(world, it_ctx, aid, "read_comment")
            not_allowed = await use_gate(world, it_ctx, aid, "publish_approved_comment_reply")
            before = await listed(it, aid)
            removed = await upd(aid, before["revision"], owner_action="clear")
            after = await listed(it, aid)
            cases["removal_from_active_record"] = {
                "before": (ready.json()["state"], usable, not_allowed),
                "update": removed.status_code,
                "api_state": after["state"],
                "owner_state": after["owner_state"],
                "verify": (lambda a: (a.status_code, code(a)))(await verify(aid)),
                "use": await use_gate(world, it_ctx, aid, "read_comment"),
                "db": db_state(world, aid),
            }

            # c. Invalid owner, then clear (the reported defect).
            former = await p["admin"].post(
                f"/people/{world.people['former-owner']}/access",
                {
                    "action": "assign",
                    "role": "outlet_manager",
                    "scope_kind": "outlet",
                    "scope_key": "tampines",
                    "reason": "setup",
                },
            )
            assert former.status_code == 200, former.text
            pick = chosen(
                await lookup(it, outlets=["tampines"], connection_id=aid), "Synthetic Outlet Owner"
            )
            row = await listed(it, aid)
            set_former = await upd(aid, row["revision"], owner_action="set", owner_selection=pick)
            first = await verify(aid)
            await revoke_all(p["admin"], world, "former-owner")
            invalid = await listed(it, aid)
            cleared = await upd(aid, invalid["revision"], owner_action="clear")
            after_clear = await listed(it, aid)
            cases["invalid_owner_then_clear"] = {
                "assigned": set_former.status_code,
                "first_check": first.json()["state"],
                "after_revocation": (invalid["state"], invalid["owner_state"]),
                "clear": cleared.status_code,
                "after_clear": (after_clear["state"], after_clear["owner_state"]),
                "verify": (lambda a: (a.status_code, code(a)))(await verify(aid)),
                "use": await use_gate(world, it_ctx, aid, "read_comment"),
                "db": db_state(world, aid),
            }

            # d. Valid reassignment and a fresh verification.
            row = await listed(it, aid)
            reassigned = await upd(
                aid,
                row["revision"],
                owner_action="set",
                owner_selection=chosen(
                    await lookup(it, outlets=["tampines"], connection_id=aid), "Synthetic Manager A"
                ),
            )
            pending = await listed(it, aid)
            use_pending = await use_gate(world, it_ctx, aid, "read_comment")
            fresh = await verify(aid)
            cases["valid_reassignment_and_fresh_verification"] = {
                "reassigned": reassigned.status_code,
                "before_check": (pending["state"], pending["owner_state"], use_pending),
                "fresh": (fresh.json()["outcome"], fresh.json()["state"]),
                "use": await use_gate(world, it_ctx, aid, "read_comment"),
                "db": db_state(world, aid),
            }

            # e. Transfer to another eligible owner: readiness is not carried over.
            row = await listed(it, aid)
            transferred = await upd(
                aid,
                row["revision"],
                owner_action="set",
                owner_selection=chosen(
                    await lookup(it, outlets=["tampines"], connection_id=aid),
                    "Synthetic Data Steward",
                ),
            )
            moved = await listed(it, aid)
            cases["transfer"] = {
                "update": transferred.status_code,
                "after": (moved["state"], moved["owner"], moved["owner_state"]),
                "use_before_check": await use_gate(world, it_ctx, aid, "read_comment"),
                "check": (await verify(aid)).json()["state"],
                "use_after_check": await use_gate(world, it_ctx, aid, "read_comment"),
            }

            # f. Grant expiry: time passes, no event (migrator-written: valid_until in the past).
            world.sql(
                "UPDATE datamatic.access_grant SET valid_until = now() - interval '1 second',"
                " valid_from = least(valid_from, now() - interval '1 minute')"
                " WHERE employee_id = :e AND revoked_at IS NULL",
                e=world.people["steward"],
            )
            expired = await listed(it, aid)
            cases["grant_expiry"] = {
                "api": (expired["state"], expired["owner_state"], expired["readiness"]["owner"]),
                "verify": (lambda a: (a.status_code, code(a)))(await verify(aid)),
                "use": await use_gate(world, it_ctx, aid, "read_comment"),
                "db": db_state(world, aid),
            }

            # g. Delayed success: the owner loses access while a slow check runs.
            slow = await it.post(
                "/connections",
                {
                    "provider": "instagram",
                    "provider_account_id": "ig-test-alpha",
                    "display_name": "Alpha Instagram",
                    "parent_kind": "company",
                    "parent_key": "co",
                    "routing": "single_outlet",
                    "outlets": [{"outlet_key": "tampines"}],
                    "owner_selection": chosen(
                        await it.post(
                            "/owner-candidates",
                            {
                                "provider": "instagram",
                                "parent_kind": "company",
                                "parent_key": "co",
                                "outlets": ["tampines"],
                            },
                        ),
                        "Synthetic Manager A",
                    ),
                    "credential_id": (
                        await it.get("/connections/credentials?provider=instagram")
                    ).json()["choices"][0]["credential_id"],
                    "allowed_operations": ["read_comment"],
                    "reason": "setup",
                },
            )
            assert slow.status_code == 200, slow.text
            sid = slow.json()["connection_id"]
            rev_before = db_state(world, sid)[1]
            running = asyncio.create_task(verify(sid))
            await asyncio.sleep(1.0)
            await revoke_all(p["admin"], world, "manager-a")
            late = await running
            denied = world.sql(
                "SELECT count(*) FROM datamatic.audit_event WHERE action ="
                " 'connection.check.finish' AND result = 'denied' AND reason = 'owner_required'"
            ).scalar()
            stale_checks = world.sql(
                "SELECT count(*) FROM datamatic.connection_check WHERE connection_id = :id"
                " AND outcome = 'stale'",
                id=sid,
            ).scalar()
            cases["delayed_success"] = {
                "revision_unchanged_by_revocation": db_state(world, sid)[1] == rev_before,
                "late": (late.json()["outcome"], late.json()["state"]),
                "last_verified_at": (await listed(it, sid))["last_verified_at"],
                "denied_audit": denied,
                "check_recorded_stale": stale_checks,
                "use": await use_gate(world, it_ctx, sid, "read_comment"),
            }

            # h. Revoked stays revoked.
            revoked = await state_change(sid, "revoked")
            row = await listed(it, sid)
            cases["revoked_stays_revoked"] = {
                "revoke": revoked.status_code,
                "owner_state": row["owner_state"],
                "update": (lambda a: (a.status_code, code(a)))(
                    await update(it, sid, row["revision"], owner_action="clear")
                ),
                "enable": (lambda a: (a.status_code, code(a)))(await state_change(sid, "enabled")),
                "use": await use_gate(world, it_ctx, sid, "read_comment"),
            }

            # i. An existing enabled record without an owner (left by the earlier rule;
            # migrator-written): not ready, not usable, not checkable.
            world.sql(
                "UPDATE datamatic.connection SET owner_id = NULL WHERE id = :id AND state ="
                " 'ready_local'",
                id=aid,
            )
            legacy = await listed(it, aid)
            it_status = (await it.get("/status")).json()
            it_item = next(
                i
                for s in it_status["steps"]
                if s["id"] == "connections"
                for i in s["items"]
                if i.get("target") == aid
            )
            # Others see counts only (their step carries no items): the database says
            # owner_required there too, never ready_local.
            _, admin_ctx = await world.session("first-admin")
            counts = {
                r.item: r.value
                for r in await world.call(admin_ctx, "SELECT * FROM datamatic.setup_counts()")
            }
            cases["existing_ready_record_without_owner"] = {
                "db": db_state(world, aid),
                "api": (legacy["state"], legacy["owner_state"], legacy["readiness"]["local_check"]),
                "verify": (lambda a: (a.status_code, code(a)))(await verify(aid)),
                "use": await use_gate(world, it_ctx, aid, "read_comment"),
                "it_item": (it_item["state"], it_item["action"]),
                "counts": {k: v for k, v in counts.items() if k.startswith("connections_")},
            }
            resets = world.sql(
                "SELECT count(*) FROM datamatic.audit_event WHERE action ="
                " 'connection.readiness.reset' AND reason = 'owner_ineligible'"
            ).scalar()
            audits_after = audit_count(world)
            history = set(
                world.sql(
                    "SELECT DISTINCT action FROM datamatic.audit_event WHERE action LIKE"
                    " 'connection.%'"
                ).scalars()
            )
    finally:
        await app_engine.dispose()

    a = cases["new_unassigned_draft"]
    assert (a["api_state"], a["owner_state"], a["readiness_owner"]) == (
        "draft",
        "missing",
        "missing",
    )
    assert a["verify"] == (409, "owner_required")
    assert a["disable"] == 200 and a["enable"] == (409, "owner_required")
    assert a["use"] == "connection_disabled" and a["db"] == ("disabled", a["db"][1], True)
    assert a["setup_item"] == ("incomplete", "Choose an eligible owner")
    b = cases["removal_from_active_record"]
    assert b["before"] == ("ready_local", "usable_local", "operation_not_allowed")
    assert b["update"] == 200 and (b["api_state"], b["owner_state"]) == ("draft", "missing")
    assert b["verify"] == (409, "owner_required") and b["use"] == "owner_required"
    assert b["db"][0] == "draft" and b["db"][2] is True
    cc = cases["invalid_owner_then_clear"]
    assert cc["assigned"] == 200 and cc["first_check"] == "ready_local"
    # Revoking the owner's access took the record out of readiness at once.
    assert cc["after_revocation"] == ("draft", "review")
    assert cc["clear"] == 200 and cc["after_clear"] == ("draft", "missing")
    assert cc["verify"] == (409, "owner_required") and cc["use"] == "owner_required"
    assert cc["db"][0] == "draft" and cc["db"][2] is True
    d = cases["valid_reassignment_and_fresh_verification"]
    assert d["reassigned"] == 200
    assert d["before_check"] == ("draft", "eligible", "not_ready")
    assert d["fresh"] == ("ok", "ready_local") and d["use"] == "usable_local"
    e = cases["transfer"]
    assert e["update"] == 200
    assert e["after"] == ("draft", {"display_name": "Synthetic Data Steward"}, "eligible")
    assert e["use_before_check"] == "not_ready"
    assert e["check"] == "ready_local" and e["use_after_check"] == "usable_local"
    f = cases["grant_expiry"]
    assert f["api"] == ("owner_required", "review", "review")
    assert f["verify"] == (409, "owner_review") and f["use"] == "owner_review"
    assert (
        f["db"][0] == "ready_local"
    ), "no event: the stored state is unchanged, every gate refuses"
    g = cases["delayed_success"]
    assert g["revision_unchanged_by_revocation"] is True
    assert g["late"] == ("owner_required", "draft") and g["last_verified_at"] is None
    assert g["denied_audit"] >= 1 and g["check_recorded_stale"] >= 1
    assert g["use"] == "owner_review"
    h = cases["revoked_stays_revoked"]
    assert h["revoke"] == 200 and h["owner_state"] == "not_required"
    assert h["update"] == (409, "connection_revoked")
    assert h["enable"] == (409, "connection_revoked")
    assert h["use"] == "connection_revoked"
    i = cases["existing_ready_record_without_owner"]
    assert i["db"][0] == "ready_local" and i["db"][2] is True
    assert i["api"] == ("owner_required", "missing", "verified")
    assert i["verify"] == (409, "owner_required") and i["use"] == "owner_required"
    assert i["it_item"] == ("incomplete", "Choose an eligible owner")
    assert i["counts"].get("connections_owner_required", 0) >= 1
    assert "connections_ready_local" not in i["counts"]
    assert resets >= 1
    # History is kept: every change and refusal above added to the audit record.
    assert audits_after > audits_before
    assert {
        "connection.register",
        "connection.update",
        "connection.state",
        "connection.check.start",
        "connection.check.finish",
        "connection.readiness.reset",
    } <= history
    evidence(dm05r_final_owner_states=cases, dm05r_final_readiness_resets=resets)


# ── 3. personas: who finds whom, and nothing more ─────────────────────────────────────


def add_persona(world: World, key: str, name: str, grants: list[tuple[str, str, str]]) -> None:
    """A synthetic person with direct grants (migrator-written: a single capability, which no
    role template gives, or access outside this company's tree)."""
    world.people[key] = world.one(
        "INSERT INTO datamatic.employee (kind, display_name, role_label, status)"
        " VALUES ('employee', :d, 'Synthetic role', 'active') RETURNING id",
        d=name,
    )
    for capability, kind, node_key in grants:
        world.sql(
            "INSERT INTO datamatic.access_grant (employee_id, capability, scope_node_id, reason)"
            " SELECT :e, :cap, id, 'fixture' FROM datamatic.scope_node"
            " WHERE kind = :k AND key = :n",
            e=world.people[key],
            cap=capability,
            k=kind,
            n=node_key,
        )


async def test_personas_see_only_their_purpose_and_scope(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            made = await p["admin"].post(
                f"/people/{world.people['manager-b']}/access",
                {
                    "action": "assign",
                    "role": "delegated_administrator",
                    "scope_kind": "brand",
                    "scope_key": "b-alpha",
                    "reason": "setup",
                },
            )
            assert made.status_code == 200, made.text
            # Another company cannot exist in this installation (one company per database, a
            # unique index); its nearest equivalent is access outside this company's tree.
            world.sql(
                "INSERT INTO datamatic.scope_node (kind, key, name) VALUES"
                " ('brand', 'other-co-brand', 'Other Company Brand')"
            )
            add_persona(
                world,
                "org-only",
                "Synthetic Organisation Manager",
                [
                    ("organisation.manage", "brand", "b-alpha"),
                ],
            )
            add_persona(
                world,
                "grants-only",
                "Synthetic Grant Manager",
                [
                    ("access.grants.manage", "brand", "b-alpha"),
                ],
            )
            add_persona(
                world,
                "people-only",
                "Synthetic People Administrator",
                [
                    ("access.employees.manage", "company", "co"),
                ],
            )
            add_persona(
                world,
                "woodlands-cook",
                "Synthetic Woodlands Cook",
                [
                    ("today.read", "outlet", "woodlands"),
                ],
            )
            add_persona(
                world,
                "elsewhere",
                "Synthetic Elsewhere Person",
                [
                    ("today.read", "brand", "other-co-brand"),
                ],
            )
            for key in ("org-only", "grants-only", "people-only"):
                p[key] = await person(world, c, key)
            p["delegated"] = await person(world, c, "manager-b")
            personas = (
                "admin",
                "people-only",
                "delegated",
                "grants-only",
                "org-only",
                "it",
                "manager",
            )
            matrix: dict[str, dict[str, Any]] = {}
            bodies: dict[str, list[str]] = {}
            next_owners: dict[str, str] = {}
            for key in personas:
                who = p[key]
                own = world.people[
                    (
                        "first-admin"
                        if key == "admin"
                        else {
                            "delegated": "manager-b",
                            "it": "it-admin",
                            "manager": "manager-a",
                        }.get(key, key)
                    )
                ]
                answers = {
                    "directory": await who.get("/people"),
                    "own_access": await who.get(f"/people/{own}/access"),
                    "other_by_id": await who.get(f"/people/{world.people['former-owner']}/access"),
                    "assignees": await who.post("/people/assignees", {"query": "", "limit": 25}),
                    "outlet_owner_tampines": await who.post(
                        "/organisation/nodes/outlet/tampines/owner-candidates", {"query": ""}
                    ),
                    "outlet_owner_woodlands": await who.post(
                        "/organisation/nodes/outlet/woodlands/owner-candidates", {"query": ""}
                    ),
                    "connection_owner": await lookup(who, outlets=["tampines"]),
                }
                matrix[key] = {k: v.status_code for k, v in answers.items()}
                for label in ("assignees", "outlet_owner_tampines", "connection_owner"):
                    if answers[label].status_code == 200:
                        matrix[key][f"{label}_names"] = sorted(
                            x["display_name"] for x in answers[label].json()["candidates"]
                        )
                bodies[key] = [a.text for a in answers.values()]
                status = await who.get("/status")
                if status.status_code == 200:
                    next_owners[key] = {s["id"]: s["next_owner"] for s in status.json()["steps"]}[
                        "connections"
                    ]
            # Search and pagination are scoped before anything is counted.
            g = p["grants-only"]
            searches = {
                q: sorted(
                    x["display_name"]
                    for x in (await g.post("/people/assignees", {"query": q})).json()["candidates"]
                )
                for q in ("woodlands", "elsewhere", "ou", "outlet owner", "synthetic", "manager")
            }
            page = (await g.post("/people/assignees", {"query": "", "limit": 1})).json()
            org_search = (
                await p["org-only"].post(
                    "/organisation/nodes/outlet/tampines/owner-candidates", {"query": "woodlands"}
                )
            ).json()
            # The delegated flow: find, view and change access through a ga_ selection.
            found = (await g.post("/people/assignees", {"query": "manager a"})).json()
            ga = found["candidates"][0]["selection_id"]
            viewed = await g.get(f"/people/{ga}/access")
            inside = await g.post(
                f"/people/{ga}/access",
                {
                    "action": "assign",
                    "role": "area_manager",
                    "scope_kind": "outlet",
                    "scope_key": "jurong-east",
                    "reason": "cover",
                },
            )
            outside = await g.post(
                f"/people/{ga}/access",
                {
                    "action": "assign",
                    "role": "area_manager",
                    "scope_kind": "outlet",
                    "scope_key": "woodlands",
                    "reason": "cover",
                },
            )
            by_id = await g.post(
                f"/people/{world.people['manager-a']}/access",
                {
                    "action": "assign",
                    "role": "area_manager",
                    "scope_kind": "outlet",
                    "scope_key": "tampines",
                    "reason": "cover",
                },
            )
            other_session = await (await person(world, c, "grants-only")).get(
                f"/people/{ga}/access"
            )
            self_ids = [
                x
                for x in (await g.post("/people/assignees", {"query": "grant"})).json()[
                    "candidates"
                ]
            ]
            self_change = await g.post(
                f"/people/{world.people['grants-only']}/access",
                {
                    "action": "assign",
                    "role": "area_manager",
                    "scope_kind": "brand",
                    "scope_key": "b-alpha",
                    "reason": "self",
                },
            )
            # Selections never cross purposes.
            oo = (
                await p["org-only"].post(
                    "/organisation/nodes/outlet/tampines/owner-candidates", {"query": "manager a"}
                )
            ).json()["candidates"][0]["selection_id"]
            os_ = chosen(await lookup(p["it"], outlets=["tampines"]), "Synthetic Manager A")
            tampines_rev = (
                next(
                    n
                    for n in (await p["org-only"].get("/organisation")).json()["nodes"]
                    if n["key"] == "tampines"
                )
            )["revision"]

            async def org_assign(selection: str, rev: int = tampines_rev) -> Any:
                return await p["org-only"].post(
                    "/organisation/nodes/outlet/tampines/owner",
                    {"expected_revision": rev, "owner_selection": selection, "reason": "owner"},
                )

            cross = {
                "ga_as_outlet_owner": await org_assign(ga),
                "os_as_outlet_owner": await org_assign(os_),
                "ga_digits_as_oo": await org_assign("oo_" + ga[3:]),
                "os_digits_as_oo": await org_assign("oo_" + os_[3:]),
                "oo_as_assignee": await g.get(f"/people/{oo}/access"),
                "oo_digits_as_ga": await g.get(f"/people/ga_{oo[3:]}/access"),
                "oo_as_connection_owner": await register(
                    p["it"], await credential_choices(p["it"]), owner_selection=oo
                ),
                "oo_from_another_session": await (await person(world, c, "org-only")).post(
                    "/organisation/nodes/outlet/tampines/owner",
                    {"expected_revision": tampines_rev, "owner_selection": oo, "reason": "owner"},
                ),
            }
            grants_before = world.one(
                "SELECT count(*) FROM datamatic.access_grant WHERE employee_id = :e"
                " AND revoked_at IS NULL",
                e=world.people["manager-a"],
            )
            assigned = await org_assign(oo)
            grants_after = world.one(
                "SELECT count(*) FROM datamatic.access_grant WHERE employee_id = :e"
                " AND revoked_at IS NULL",
                e=world.people["manager-a"],
            )
            organisation = (await p["org-only"].get("/organisation")).json()
            # The runtime role gives the same answers without the API.
            _, grant_ctx = await world.session("grants-only")
            db_directory = await world.call(grant_ctx, "SELECT * FROM datamatic.people_directory()")
            internal: dict[str, str] = {}
            for label, statement in (
                ("assignee_pool", "SELECT * FROM datamatic.assignee_pool()"),
                ("org_owner_pool", "SELECT * FROM datamatic.org_owner_pool(NULL)"),
                ("selection_token", "SELECT datamatic.selection_token('ga', NULL, 'x')"),
                ("may_see_person", "SELECT datamatic.may_see_person(NULL)"),
                ("connection_owner_state", "SELECT datamatic.connection_owner_state(NULL)"),
            ):
                try:
                    await world.call(grant_ctx, statement)
                    internal[label] = "callable"
                except DBAPIError as exc:
                    internal[label] = type(exc.orig).__name__
            try:
                await world.call(
                    grant_ctx,
                    "SELECT * FROM datamatic.employee_access(:t)",
                    t=world.people["woodlands-cook"],
                )
                woodlands_rows = "allowed"
            except DBAPIError as exc:
                woodlands_rows = refusal(exc)
            hidden_rows = await world.call(
                grant_ctx,
                "SELECT * FROM datamatic.employee_access(:t)",
                t=world.people["woodlands-cook"],
            )
            try:
                await world.call(
                    grant_ctx,
                    "SELECT datamatic.change_access(:t, '{}', '{}', NULL, 'outlet_manager',"
                    " '{today.read}', CAST(:s AS uuid[]), NULL, 'setup', :c)",
                    t=world.people["woodlands-cook"],
                    s=[world.one("SELECT id FROM datamatic.scope_node WHERE key = 'tampines'")],
                    c=CORR,
                )
                out_of_scope_save = "allowed"
            except DBAPIError as exc:
                out_of_scope_save = refusal(exc)
    finally:
        await app_engine.dispose()

    in_alpha = ["Synthetic Manager A", "Synthetic Manager B", "Synthetic Organisation Manager"]
    expected_status = {
        # directory, own access, someone else by employee ID, assignee lookup,
        # outlet owner (Tampines, Woodlands), connection owner lookup
        "admin": [200, 200, 200, 200, 200, 200, 403],
        "people-only": [200, 200, 200, 403, 403, 403, 403],
        "delegated": [403, 200, 403, 200, 200, 403, 403],
        "grants-only": [403, 200, 403, 200, 403, 403, 403],
        "org-only": [403, 200, 403, 403, 200, 403, 403],
        "it": [403, 200, 403, 403, 403, 403, 200],
        "manager": [403, 200, 403, 403, 403, 403, 403],
    }
    keys = [
        "directory",
        "own_access",
        "other_by_id",
        "assignees",
        "outlet_owner_tampines",
        "outlet_owner_woodlands",
        "connection_owner",
    ]
    assert {k: [matrix[k][x] for x in keys] for k in personas} == expected_status, matrix
    # Who acts next: a name only for people administrators. Nobody else is given one, and nobody
    # else is told that the role is unassigned when it is only that they may not see who holds it.
    assert next_owners == {
        "admin": "Synthetic IT Administrator",
        "people-only": "Synthetic IT Administrator",
        "delegated": "The IT administrator",
        "grants-only": "The IT administrator",
        "org-only": "The IT administrator",
        "it": "The IT administrator",
    }
    assert matrix["grants-only"]["assignees_names"] == sorted(in_alpha)
    assert matrix["delegated"]["assignees_names"] == sorted(
        [n for n in in_alpha if n != "Synthetic Manager B"] + ["Synthetic Grant Manager"]
    )
    tampines_owners = set(matrix["org-only"]["outlet_owner_tampines_names"])
    assert {"Synthetic Manager A", "Synthetic Organisation Manager"} <= tampines_owners
    for absent in (
        "Synthetic Woodlands Cook",
        "Synthetic Elsewhere Person",
        "Synthetic Outlet Owner",
        "Synthetic Former Manager",
    ):
        assert absent not in tampines_owners
        assert absent not in matrix["grants-only"]["assignees_names"]
    # No employee ID, role, status or count leaves a lookup; out-of-scope names never do.
    for key, texts in bodies.items():
        for index, body in enumerate(texts[3:]):
            if body.startswith('{"candidates"'):
                payload = json.loads(body)
                # The assignee lookup also carries the role templates (catalogue data only).
                roles = {"roles"} if index == 0 else set()
                assert set(payload) == {"candidates", "truncated"} | roles
                if roles:
                    assert {r["key"] for r in payload["roles"]} == set(ROLES)
                assert all(set(x) == CANDIDATE_FIELDS for x in payload["candidates"])
                assert not UUID_TEXT.search(body), key
                for word in ("Elsewhere Person", "Synthetic role", "active"):
                    assert word not in body, (key, word)
                # Woodlands is in a company-wide administrator's scope, nobody else's here.
                if key not in ("admin", "people-only"):
                    assert "Woodlands Cook" not in body, key
    assert searches == {
        "woodlands": [],
        "elsewhere": [],
        "ou": [],
        # DM-05A 05A.0: the Outlet Owner has no access yet, so nobody but a company
        # administrator finds them (0005 offered them to a three-letter search).
        "outlet owner": [],
        "synthetic": sorted(in_alpha),
        "manager": sorted(in_alpha),
    }
    assert (
        len(page["candidates"]) == 1
        and page["truncated"] is True
        and set(page)
        == {
            "candidates",
            "truncated",
            "roles",
        }
    )
    assert org_search == {"candidates": [], "truncated": False}
    assert GA.match(ga) and OO.match(oo)
    assert viewed.status_code == 200, viewed.text
    view = viewed.json()
    assert view["employee"]["employee_id"] == ga and view["employee"]["role_label"] is None
    assert not UUID_TEXT.search(json.dumps(view["employee"]))
    assert {g_["scope_key"] for g_ in view["grants"]} == {"tampines"}
    assert inside.status_code == 200, inside.text
    assert (outside.status_code, outside.json()["code"]) == (403, "not_permitted")
    assert (by_id.status_code, by_id.json()["code"]) == (403, "not_permitted")
    assert (other_session.status_code, other_session.json()["code"]) == (403, "not_permitted")
    assert all(x["display_name"] != "Synthetic Grant Manager" for x in self_ids)
    assert (self_change.status_code, self_change.json()["code"]) == (403, "not_permitted")
    assert {k: (v.status_code, v.json()["code"]) for k, v in cross.items()} == {
        "ga_as_outlet_owner": (422, "invalid_request"),
        "os_as_outlet_owner": (422, "invalid_request"),
        "ga_digits_as_oo": (422, "owner_not_eligible"),
        "os_digits_as_oo": (422, "owner_not_eligible"),
        "oo_as_assignee": (403, "not_permitted"),
        "oo_digits_as_ga": (403, "not_permitted"),
        "oo_as_connection_owner": (422, "invalid_request"),
        "oo_from_another_session": (422, "owner_not_eligible"),
    }
    assert assigned.status_code == 200, assigned.text
    tampines = next(n for n in organisation["nodes"] if n["key"] == "tampines")
    assert tampines["owner"]["display_name"] == "Synthetic Manager A"
    assert set(tampines["owner"]) == {"display_name", "since"}
    assert grants_before == grants_after, "ownership grants nothing"
    assert [(r.is_self, r.display_name) for r in db_directory] == [
        (True, "Synthetic Grant Manager")
    ]
    assert set(internal.values()) == {"InsufficientPrivilege"}, internal
    assert woodlands_rows == "allowed" and hidden_rows == []
    assert out_of_scope_save == "not_found"
    evidence(
        dm05r_final_access_matrix={
            k: dict(zip(keys, v, strict=True)) for k, v in expected_status.items()
        },
        dm05r_final_lookup_names={
            k: {x: v for x, v in matrix[k].items() if x.endswith("_names")} for k in personas
        },
        dm05r_final_searches=searches,
        dm05r_final_cross_purpose={k: v.json()["code"] for k, v in cross.items()},
        dm05r_final_runtime_role={"internal": internal, "out_of_scope_save": out_of_scope_save},
    )


# ── 4. the migration ─────────────────────────────────────────────────────────────────


def test_0005_downgrades_to_the_exact_0004_functions_and_back(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    try:
        with migrator.connect() as conn:
            run(conn, "upgrade", "0004_owner_picker")
            at_0004 = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            up = run(conn, "upgrade", "0005_accountable_owner")
            at_0005 = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            down = run(conn, "downgrade", "0004_owner_picker")
            back = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            again = run(conn, "upgrade", "0005_accountable_owner")
            again_functions = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
    finally:
        migrator.dispose()
    assert up["after"] == again["after"] == "0005_accountable_owner"
    assert down["after"] == "0004_owner_picker"
    assert back == at_0004, "downgrade must restore 0004's functions and grants exactly"
    assert at_0005 != at_0004 and again_functions == at_0005
    evidence(
        dm05r_final_migration={
            "upgrade": up,
            "downgrade": down,
            "re_upgrade": again,
            "functions_0004": len(at_0004),
            "functions_0005": len(at_0005),
            "restored_exactly": back == at_0004,
        }
    )


def test_the_three_selection_formats_are_disjoint() -> None:
    """No purpose's pattern accepts another purpose's ID (the hash also differs by purpose)."""
    samples = {"os": "os_" + "a" * 40, "oo": "oo_" + "a" * 40, "ga": "ga_" + "a" * 40}
    patterns = {"os": re.compile(r"^os_[0-9a-f]{40}$"), "oo": OO, "ga": GA}
    for purpose, pattern in patterns.items():
        assert [k for k, v in samples.items() if pattern.match(v)] == [purpose]
