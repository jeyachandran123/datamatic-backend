"""DM-05R in PostgreSQL: the connection owner picker and the directory it replaces.

New cases, separate from the DM-05 suite. Every test uses a disposable database migrated to
head, the onboarding fixtures and the real runtime role (no superuser, no BYPASSRLS), through
the API where an employee would act. Fixture changes an employee cannot make through the API
(an extra synthetic person, a status change by HR) are written by the migrator and say so.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.db import MIGRATOR_ROLE
from app.datamatic.db.migrate import run
from tests_datamatic.db import test_onboarding as base
from tests_datamatic.db.conftest import engine
from tests_datamatic.db.test_identity import evidence
from tests_datamatic.db.test_onboarding import Person, World, onboarded, person, refusal

world = base.world
api = base.api

BASE_URL = "https://dm.test"
CANDIDATE_FIELDS = {"selection_id", "display_name", "label"}
SELECTION = re.compile(r"^os_[0-9a-f]{40}$")
FORGED = "os_" + "0" * 40


async def lookup(who: Person, **body: Any) -> Any:
    return await who.post(
        "/owner-candidates",
        {
            "provider": "facebook_page",
            "parent_kind": "company",
            "parent_key": "co",
            "outlets": [],
            **body,
        },
    )


def chosen(answer: Any, name: str, label: str | None = None) -> str:
    """The selection ID the picker gave for one name (and label)."""
    for c in answer.json()["candidates"]:
        if c["display_name"] == name and (label is None or c["label"] == label):
            return str(c["selection_id"])
    raise AssertionError(f"{name} not offered: {answer.text}")


async def register(who: Person, choices: dict[str, str], **body: Any) -> Any:
    return await who.post(
        "/connections",
        {
            "provider": "facebook_page",
            "provider_account_id": "fb-test-tampines",
            "display_name": "Tampines page",
            "parent_kind": "company",
            "parent_key": "co",
            "routing": "single_outlet",
            "outlets": [{"outlet_key": "tampines"}],
            "allowed_operations": [],
            "credential_id": choices["Test Facebook page renewed"],
            "reason": "setup",
            **body,
        },
    )


async def update(who: Person, connection_id: str, revision: int, **body: Any) -> Any:
    return await who.post(
        f"/connections/{connection_id}",
        {
            "expected_revision": revision,
            "display_name": "Tampines page",
            "parent_kind": "company",
            "parent_key": "co",
            "routing": "single_outlet",
            "outlets": [{"outlet_key": "tampines"}],
            "allowed_operations": [],
            "reason": "owner_change",
            **body,
        },
    )


async def listed(who: Person, connection_id: str) -> dict[str, Any]:
    rows = (await who.get("/connections")).json()["connections"]
    return dict(next(x for x in rows if x["connection_id"] == connection_id))


async def credential_choices(who: Person) -> dict[str, str]:
    listed_choices = (await who.get("/connections/credentials?provider=facebook_page")).json()
    return {c["label"]: c["credential_id"] for c in listed_choices["choices"]}


async def revoke_all(admin: Person, world: World, name: str, capability: str | None = None) -> None:
    """An administrator revokes someone's grants through the API."""
    access = (await admin.get(f"/people/{world.people[name]}/access")).json()
    ids = [
        g["grant_id"]
        for g in access["grants"]
        if g["live"] and (capability is None or g["capability"] == capability)
    ]
    done = await admin.post(
        f"/people/{world.people[name]}/access",
        {"action": "revoke", "grant_ids": ids, "reason": "role_change"},
    )
    assert done.status_code == 200, done.text


def add_twins(world: World) -> dict[str, uuid.UUID]:
    """Synthetic people who share one name (migrator-written fixture): two whose access is
    Tampines, one Brand Alpha, and a disabled one who must never be offered."""
    twins: dict[str, uuid.UUID] = {}
    for key, node, status in (
        ("twin-1", ("outlet", "tampines"), "active"),
        ("twin-2", ("outlet", "tampines"), "active"),
        ("twin-3", ("brand", "b-alpha"), "active"),
        ("twin-4", ("outlet", "tampines"), "disabled"),
    ):
        twins[key] = world.one(
            "INSERT INTO datamatic.employee (kind, display_name, role_label, status)"
            " VALUES ('employee', 'Synthetic Twin', 'Outlet manager', :s) RETURNING id",
            s=status,
        )
        world.sql(
            "INSERT INTO datamatic.access_grant (employee_id, capability, scope_node_id)"
            " SELECT :e, 'today.read', id FROM datamatic.scope_node WHERE kind = :k AND key = :n",
            e=twins[key],
            k=node[0],
            n=node[1],
        )
    return twins


# ── who sees what ────────────────────────────────────────────────────────────────


async def test_connection_administrators_pick_owners_without_the_directory(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            # A delegated administrator (grants and organisation, Brand Alpha). Since the DM-05R
            # final corrections neither right opens the company directory.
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
            p["people_admin"] = await person(world, c, "manager-b")
            twins = add_twins(world)
            matrix: dict[str, dict[str, int]] = {}
            for name in ("it", "admin", "people_admin", "manager", "steward", "finance"):
                who = p[name]
                matrix[name] = {
                    "directory": (await who.get("/people")).status_code,
                    "others_access": (
                        await who.get(f"/people/{world.people['former-owner']}/access")
                    ).status_code,
                    "owner_lookup": (await lookup(who)).status_code,
                    "connections": (await who.get("/connections")).status_code,
                }
            admin_directory = (await p["admin"].get("/people")).json()
            company = await lookup(p["it"])
            tampines = await lookup(p["it"], outlets=["tampines"])
            twin_answer = await lookup(p["it"], outlets=["tampines"], query="TWIN")
            bounded = await lookup(p["it"], outlets=["tampines"], limit=2)
            too_many = await lookup(p["it"], limit=26)
            long_query = await lookup(p["it"], query="x" * 61)
            refused = {
                "outlet_outside_parent": await lookup(
                    p["it"], parent_kind="brand", parent_key="b-beta", outlets=["tampines"]
                ),
                "unknown_outlet": await lookup(p["it"], outlets=["nowhere"]),
                "unknown_brand": await lookup(p["it"], parent_kind="brand", parent_key="b-gamma"),
                "other_company": await lookup(p["it"], parent_key="other-co"),
                "unknown_connection": await lookup(p["it"], connection_id=str(uuid.uuid4())),
            }
            no_csrf = await c.post(
                "/api/v1/setup/owner-candidates",
                headers={"X-Datamatic-Session": p["it"].token},
                json={"provider": "facebook_page", "parent_kind": "company", "parent_key": "co"},
            )
            # The database answers the same way to the runtime role, whatever the API does.
            _, it_ctx = await world.session("it-admin")
            own_rows = await world.call(it_ctx, "SELECT count(*) AS n FROM datamatic.employee")
            directory_rows = await world.call(it_ctx, "SELECT * FROM datamatic.people_directory()")
            internal: dict[str, str] = {}
            for label, statement in (
                ("owner_pool", "SELECT * FROM datamatic.owner_pool(NULL, '{}')"),
                ("owner_selection", "SELECT datamatic.owner_selection(NULL, 'x')"),
                ("owner_selection_key", "SELECT count(*) FROM datamatic.owner_selection_key"),
                ("connection_owner_ok", "SELECT datamatic.connection_owner_ok(NULL)"),
            ):
                try:
                    await world.call(it_ctx, statement)
                    internal[label] = "callable"
                except DBAPIError as exc:
                    internal[label] = type(exc.orig).__name__
            async with world.runtime.connect() as conn:
                with pytest.raises(DBAPIError) as sessionless:
                    await conn.execute(
                        text(
                            "SELECT * FROM datamatic.connection_owner_candidates('facebook_page',"
                            " NULL, 'company', 'co', '{}', '', 10)"
                        )
                    )
    finally:
        await app_engine.dispose()

    assert matrix == {
        "it": {"directory": 403, "others_access": 403, "owner_lookup": 200, "connections": 200},
        "admin": {"directory": 200, "others_access": 200, "owner_lookup": 403, "connections": 403},
        "people_admin": {
            "directory": 403,
            "others_access": 403,
            "owner_lookup": 403,
            "connections": 403,
        },
        "manager": {
            "directory": 403,
            "others_access": 403,
            "owner_lookup": 403,
            "connections": 403,
        },
        "steward": {
            "directory": 403,
            "others_access": 403,
            "owner_lookup": 403,
            "connections": 403,
        },
        "finance": {
            "directory": 403,
            "others_access": 403,
            "owner_lookup": 403,
            "connections": 403,
        },
    }
    # Full directory access is preserved for those separately authorised.
    assert {k for x in admin_directory["people"] for k in x} == {
        "employee_id",
        "display_name",
        "role_label",
        "status",
        "is_self",
        "is_administrator",
    }
    assert len(admin_directory["people"]) >= 10
    # The picker: selection IDs and names, a label only for a shared name, never more.
    for answer in (company, tampines, twin_answer, bounded):
        assert answer.status_code == 200, answer.text
        assert set(answer.json()) == {"candidates", "truncated"}
        for candidate in answer.json()["candidates"]:
            assert set(candidate) == CANDIDATE_FIELDS
            assert SELECTION.match(candidate["selection_id"])
        body = answer.text
        for employee in (*world.people.values(), *twins.values()):
            assert str(employee) not in body
        for word in ("IT administrator", "Outlet manager", "active", "is_administrator", "role"):
            assert word not in body
    names = {x["display_name"] for x in company.json()["candidates"]}
    assert names == {
        "Synthetic First Admin",
        "Synthetic IT Administrator",
        "Synthetic Data Steward",
        "Synthetic Finance Reviewer",
    }
    at_tampines = {x["display_name"] for x in tampines.json()["candidates"]}
    assert at_tampines >= names | {"Synthetic Manager A", "Synthetic Manager B", "Synthetic Twin"}
    assert "Synthetic Outlet Owner" not in at_tampines and "Synthetic Former Manager" not in (
        at_tampines
    )
    twin_labels = sorted(x["label"] for x in twin_answer.json()["candidates"])
    assert twin_labels == ["Brand Alpha", "Tampines · 1", "Tampines · 2"]
    assert all(
        x["label"] is None
        for x in tampines.json()["candidates"]
        if x["display_name"] != "Synthetic Twin"
    )
    assert len(bounded.json()["candidates"]) == 2 and bounded.json()["truncated"] is True
    assert company.json()["truncated"] is False
    assert too_many.status_code == long_query.status_code == 422
    assert {k: (v.status_code, v.json()["code"]) for k, v in refused.items()} == {
        k: (403, "not_permitted") for k in refused
    }
    assert (no_csrf.status_code, no_csrf.json()["code"]) == (403, "csrf_failed")
    assert own_rows[0].n == 1
    assert [(r.is_self, r.display_name) for r in directory_rows] == [
        (True, "Synthetic IT Administrator")
    ]
    assert set(internal.values()) == {"InsufficientPrivilege"}, internal
    assert refusal(sessionless.value) == "not_authenticated"
    evidence(
        dm05r_access_matrix=matrix,
        dm05r_picker={
            "response_fields": sorted(company.json()),
            "candidate_fields": sorted(CANDIDATE_FIELDS),
            "company_scope": len(names),
            "tampines_scope": len(at_tampines),
            "duplicate_labels": twin_labels,
            "bounded": {"returned": 2, "truncated": True},
            "refused": {k: v.json()["code"] for k, v in refused.items()},
            "runtime_role": {"employee_rows": own_rows[0].n, "internal": internal},
        },
    )


# ── assignment ───────────────────────────────────────────────────────────────────


async def test_assignment_rechecks_actor_and_candidate_and_keeps_the_owner_on_failure(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            it = p["it"]
            choices = await credential_choices(it)
            # Former owner gets Tampines access so they are offered, then HR disables them.
            made = await p["admin"].post(
                f"/people/{world.people['former-owner']}/access",
                {
                    "action": "assign",
                    "role": "outlet_manager",
                    "scope_kind": "outlet",
                    "scope_key": "tampines",
                    "reason": "setup",
                },
            )
            assert made.status_code == 200, made.text
            offered = await lookup(it, outlets=["tampines"])
            manager_a = chosen(offered, "Synthetic Manager A")
            former = chosen(offered, "Synthetic Outlet Owner")
            # Eligible in both scopes: only the binding can refuse it after a scope change.
            it_new = chosen(offered, "Synthetic IT Administrator")
            other_session = await person(world, c, "it-admin")
            grants_before = world.one(
                "SELECT count(*) FROM datamatic.access_grant WHERE employee_id = :e",
                e=world.people["manager-a"],
            )
            attempts = {
                "forged": await register(it, choices, owner_selection=FORGED),
                "other_session": await register(other_session, choices, owner_selection=manager_a),
                "scope_changed": await register(
                    it,
                    choices,
                    owner_selection=it_new,
                    outlets=[{"outlet_key": "jurong-east"}],
                ),
                "outside_scope": await register(
                    it, choices, owner_selection=manager_a, routing="explicit", outlets=[]
                ),
            }
            world.sql(
                "UPDATE datamatic.employee SET status = 'disabled' WHERE id = :e",
                e=world.people["former-owner"],
            )  # HR change, migrator-written
            attempts["disabled_candidate"] = await register(it, choices, owner_selection=former)
            malformed = await register(it, choices, owner_selection="not-a-selection")
            before_success = world.one("SELECT count(*) FROM datamatic.connection")
            saved = await register(it, choices, owner_selection=manager_a)
            assert saved.status_code == 200, saved.text
            cid = saved.json()["connection_id"]
            first = await listed(it, cid)
            # Existing connection: a new-connection selection does not fit it.
            existing = await lookup(it, outlets=["tampines"], connection_id=cid)
            it_admin = chosen(existing, "Synthetic IT Administrator")
            rev = first["revision"]
            update_attempts = {
                "new_connection_selection": await update(
                    it, cid, rev, owner_action="set", owner_selection=manager_a
                ),
                "forged": await update(it, cid, rev, owner_action="set", owner_selection=FORGED),
                "stale_revision": await update(
                    it, cid, rev - 1, owner_action="set", owner_selection=it_admin
                ),
            }
            selection_without_set = await update(
                it, cid, rev, owner_action="keep", owner_selection=it_admin
            )
            after_failures = await listed(it, cid)
            kept = await update(it, cid, rev, owner_action="keep")
            rev = kept.json()["revision"]
            reassigned = await update(it, cid, rev, owner_action="set", owner_selection=it_admin)
            after_set = await listed(it, cid)
            cleared = await update(it, cid, reassigned.json()["revision"], owner_action="clear")
            after_clear = await listed(it, cid)
            # Lost permission between lookup and save.
            again = chosen(
                await lookup(it, outlets=["tampines"], connection_id=cid),
                "Synthetic IT Administrator",
            )
            await revoke_all(p["admin"], world, "it-admin", "social.source.manage")
            lost = await update(
                it, cid, after_clear["revision"], owner_action="set", owner_selection=again
            )
            manager_connections = await p["manager"].get("/connections")
            grants_after = world.one(
                "SELECT count(*) FROM datamatic.access_grant WHERE employee_id = :e",
                e=world.people["manager-a"],
            )
            audits = world.sql(
                "SELECT action, result, reason, detail::text AS detail FROM datamatic.audit_event"
                " WHERE action LIKE 'connection.%' ORDER BY occurred_at"
            ).all()
            texts = [
                a.text
                for a in (*attempts.values(), *update_attempts.values(), saved, kept, reassigned)
            ]
    finally:
        await app_engine.dispose()

    assert {k: (v.status_code, v.json()["code"]) for k, v in attempts.items()} == {
        k: (422, "owner_not_eligible") for k in attempts
    }
    assert malformed.status_code == 422
    assert before_success == 0, "no refused registration may leave a connection behind"
    assert first["owner"] == {"display_name": "Synthetic Manager A"}
    assert first["owner_state"] == "eligible"
    assert {k: (v.status_code, v.json()["code"]) for k, v in update_attempts.items()} == {
        "new_connection_selection": (422, "owner_not_eligible"),
        "forged": (422, "owner_not_eligible"),
        "stale_revision": (409, "stale"),
    }
    assert (selection_without_set.status_code, selection_without_set.json()["code"]) == (
        422,
        "invalid_request",
    )
    # The original assignment and revision survive every refusal.
    assert after_failures["owner"] == first["owner"]
    assert after_failures["revision"] == first["revision"]
    assert kept.status_code == 200 and reassigned.status_code == 200, (kept.text, reassigned.text)
    assert after_set["owner"] == {"display_name": "Synthetic IT Administrator"}
    assert cleared.status_code == 200 and after_clear["owner"] is None
    assert (lost.status_code, lost.json()["code"]) == (403, "not_permitted")
    # Ownership grants nothing.
    assert grants_before == grants_after and manager_connections.status_code == 403
    owner_details = [json.loads(a.detail).get("owner") for a in audits if a.result == "changed"]
    assert owner_details[:1] == ["assigned"] and "cleared" in owner_details
    denied = [(a.action, a.reason) for a in audits if a.result == "denied"]
    assert ("connection.register", "owner_not_eligible") in denied
    assert ("connection.update", "owner_not_eligible") in denied
    for employee in world.people.values():
        assert all(str(employee) not in t for t in texts)
        assert all(str(employee) not in (a.detail or "") for a in audits)
    evidence(
        dm05r_assignment={
            "refused": {k: v.json()["code"] for k, v in attempts.items()},
            "update_refused": {k: v.json()["code"] for k, v in update_attempts.items()},
            "owner_after_refusals": after_failures["owner"],
            "reassigned": after_set["owner"],
            "lost_permission": lost.json()["code"],
            "owner_audits": owner_details,
        }
    )


async def test_an_owner_who_becomes_ineligible_blocks_activation_until_an_eligible_owner(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            it = p["it"]
            choices = await credential_choices(it)
            saved = await register(
                it,
                choices,
                owner_selection=chosen(
                    await lookup(it, outlets=["tampines"]), "Synthetic Manager A"
                ),
            )
            cid = saved.json()["connection_id"]
            checked = await it.post(f"/connections/{cid}/verify")
            await revoke_all(p["admin"], world, "manager-a")
            flagged = await listed(it, cid)
            verify = await it.post(f"/connections/{cid}/verify")
            disabled = await it.post(
                f"/connections/{cid}/state",
                {"expected_revision": flagged["revision"], "state": "disabled", "reason": "pause"},
            )
            enable = await it.post(
                f"/connections/{cid}/state",
                {
                    "expected_revision": disabled.json()["revision"],
                    "state": "enabled",
                    "reason": "resume",
                },
            )
            status = (await it.get("/status")).json()
            item = next(
                i
                for s in status["steps"]
                if s["id"] == "connections"
                for i in s["items"]
                if i.get("target") == cid
            )
            cleared = await update(it, cid, disabled.json()["revision"], owner_action="clear")
            after = await listed(it, cid)
            # DM-05R final corrections: clearing never restores readiness or activation.
            enable_cleared = await it.post(
                f"/connections/{cid}/state",
                {"expected_revision": after["revision"], "state": "enabled", "reason": "resume"},
            )
            eligible = chosen(
                await lookup(it, outlets=["tampines"], connection_id=cid),
                "Synthetic IT Administrator",
            )
            assigned = await update(
                it, cid, after["revision"], owner_action="set", owner_selection=eligible
            )
            enabled = await it.post(
                f"/connections/{cid}/state",
                {
                    "expected_revision": assigned.json()["revision"],
                    "state": "enabled",
                    "reason": "resume",
                },
            )
            verified = await it.post(f"/connections/{cid}/verify")
    finally:
        await app_engine.dispose()
    assert checked.json()["state"] == "ready_local"
    # Never replaced automatically: the name stays, flagged for review, and the revocation
    # took the record out of readiness at once.
    assert flagged["owner"] == {"display_name": "Synthetic Manager A"}
    assert flagged["owner_state"] == "review" and flagged["state"] == "draft"
    assert flagged["readiness"]["owner"] == "review"
    assert (verify.status_code, verify.json()["code"]) == (409, "owner_review")
    assert disabled.status_code == 200
    assert (enable.status_code, enable.json()["code"]) == (409, "owner_review")
    assert (item["state"], item["action"]) == ("blocked", "Choose an eligible owner")
    assert cleared.status_code == 200 and after["owner"] is None
    assert after["owner_state"] == "missing" and after["state"] == "disabled"
    assert (enable_cleared.status_code, enable_cleared.json()["code"]) == (409, "owner_required")
    assert assigned.status_code == 200, assigned.text
    assert enabled.status_code == 200 and verified.json()["outcome"] == "ok"
    assert verified.json()["state"] == "ready_local"
    evidence(
        dm05r_owner_review={
            "flagged": flagged["owner_state"],
            "verify": verify.json()["code"],
            "enable": enable.json()["code"],
            "setup_item": item["state"],
            "enable_after_clear": enable_cleared.json()["code"],
            "after_eligible_owner": verified.json()["state"],
        }
    )


# ── the migration ────────────────────────────────────────────────────────────────

FUNCTIONS_SQL = text(
    "SELECT p.oid::regprocedure::text AS signature, pg_get_functiondef(p.oid) AS body,"
    " ARRAY(SELECT a::text FROM unnest(coalesce(p.proacl, '{}')) a ORDER BY 1) AS acl"
    " FROM pg_catalog.pg_proc p WHERE p.pronamespace = 'datamatic'::regnamespace ORDER BY 1"
)


def test_0004_downgrades_to_the_exact_0003_functions_and_back(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    try:
        with migrator.connect() as conn:
            run(conn, "upgrade", "0003_onboarding")
            at_0003 = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            up = run(conn, "upgrade", "0004_owner_picker")
            at_0004 = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            down = run(conn, "downgrade", "0003_onboarding")
            back = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            key_table = conn.execute(
                text("SELECT to_regclass('datamatic.owner_selection_key') IS NOT NULL")
            ).scalar()
            again = run(conn, "upgrade", "0004_owner_picker")
    finally:
        migrator.dispose()
    assert up["after"] == again["after"] == "0004_owner_picker"
    assert down["after"] == "0003_onboarding"
    assert back == at_0003, "downgrade must restore 0003's functions and grants exactly"
    assert at_0004 != at_0003 and key_table is False
    evidence(
        dm05r_migration={
            "upgrade": up,
            "downgrade": down,
            "re_upgrade": again,
            "functions_0003": len(at_0003),
            "functions_0004": len(at_0004),
            "restored_exactly": back == at_0003,
        }
    )
