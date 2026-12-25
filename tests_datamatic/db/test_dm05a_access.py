"""DM-05A section 05A.0 in PostgreSQL and through the API: first roles, outlet ownership,
scoped empty states and bounded lookups.

New cases, separate from the earlier suites. Every test uses a disposable database, the
onboarding fixtures and the real runtime role, through the API where an employee would act.
Fixture changes an employee cannot make through the API (an extra synthetic person, time
passing) are written by the migrator and say so.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.datamatic.db import MIGRATOR_ROLE
from app.datamatic.db.migrate import run
from app.datamatic.identity.sessions import SessionContext
from app.datamatic.migrations.versions.v0006_access_gaps import LOOKUPS_PER_MINUTE
from tests_datamatic.db import test_onboarding as base
from tests_datamatic.db.conftest import engine
from tests_datamatic.db.test_dm05r_final import add_persona, use_gate
from tests_datamatic.db.test_dm05r_owner_picker import (
    FUNCTIONS_SQL,
    chosen,
    credential_choices,
    lookup,
    register,
    revoke_all,
)
from tests_datamatic.db.test_identity import evidence
from tests_datamatic.db.test_onboarding import CORR, Person, World, onboarded, person, refusal

world = base.world
api = base.api

BASE_URL = "https://dm.test"
NOBODY = str(uuid.UUID(int=7))
HIDDEN = {
    "unassigned": "Synthetic Unassigned Person",
    "outside": "Synthetic Woodlands Cook",
    "expired": "Synthetic Expired Relief",
    "transferred": "Synthetic Transferred Lead",
}


async def give(who: Person, target: Any, scope: str, role: str = "outlet_manager") -> Any:
    kind, key = scope.split(":")
    return await who.post(
        f"/people/{target}/access",
        {
            "action": "assign",
            "role": role,
            "scope_kind": kind,
            "scope_key": key,
            "reason": "setup",
        },
    )


async def delegated(world: World, c: AsyncClient, p: dict[str, Person]) -> Person:
    made = await give(
        p["admin"], world.people["manager-b"], "brand:b-alpha", "delegated_administrator"
    )
    assert made.status_code == 200, made.text
    return await person(world, c, "manager-b")


async def find(who: Person, query: str, limit: int = 25) -> Any:
    return await who.post("/people/assignees", {"query": query, "limit": limit})


def names(answer: Any) -> list[str]:
    return [x["display_name"] for x in answer.json()["candidates"]]


def answer(r: Any) -> tuple[int, Any]:
    """What a caller can observe: the status and the body without its request ID."""
    body = r.json()
    body.pop("request_id", None)
    return r.status_code, body


def expire(world: World, key: str) -> None:
    """Time passes on someone's live access (migrator-written; no event of any kind)."""
    world.sql(
        "UPDATE datamatic.access_grant SET valid_from = least(valid_from, now() - interval"
        " '1 hour'), valid_until = now() - interval '1 second'"
        " WHERE employee_id = :e AND revoked_at IS NULL",
        e=world.people[key],
    )


def token_for(world: World, ctx: SessionContext, employee: uuid.UUID) -> str:
    """The selection a lookup would have given for this person (only the owner may compute it)."""
    with world.migrator.begin() as conn:
        conn.execute(
            text("SELECT set_config('datamatic.session_hash', :h, true)"),
            {"h": ctx.token_hash_hex},
        )
        return str(
            conn.execute(
                text("SELECT datamatic.selection_token('ga', :e, 'grant_assignee')"),
                {"e": employee},
            ).scalar_one()
        )


async def refused(world: World, ctx: SessionContext, statement: str, **params: Any) -> str:
    try:
        await world.call(ctx, statement, **params)
    except DBAPIError as exc:
        return refusal(exc)
    return "allowed"


CHANGE = (
    "SELECT datamatic.change_access(CAST(:t AS uuid), '{}', '{}', NULL, 'outlet_manager',"
    " '{today.read}', CAST(:s AS uuid[]), NULL, 'setup', :c)"
)
CHANGE_DM04 = (
    "SELECT datamatic.change_grants(CAST(:t AS uuid), '{}', '{today.read}',"
    " CAST(:s AS uuid[]), 'setup', :c)"
)


# ── 1. the first role ────────────────────────────────────────────────────────────────


async def test_a_hidden_person_looks_exactly_like_no_one(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    seen: dict[str, Any] = {}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            add_persona(world, "unassigned", HIDDEN["unassigned"], [])
            add_persona(
                world, "outside", HIDDEN["outside"], [("today.read", "outlet", "woodlands")]
            )
            add_persona(world, "expired", HIDDEN["expired"], [("today.read", "outlet", "tampines")])
            expire(world, "expired")
            add_persona(world, "transferred", HIDDEN["transferred"], [])
            # Transferred through the API: Tampines first, then moved to Woodlands.
            moved = world.people["transferred"]
            assert (await give(p["admin"], moved, "outlet:tampines")).status_code == 200
            await revoke_all(p["admin"], world, "transferred")
            assert (await give(p["admin"], moved, "outlet:woodlands")).status_code == 200
            # Three people share a name: one in scope, one outside it, one unassigned.
            add_persona(
                world, "same-in", "Synthetic Same Name", [("today.read", "outlet", "tampines")]
            )
            add_persona(
                world, "same-out", "Synthetic Same Name", [("today.read", "outlet", "woodlands")]
            )
            add_persona(world, "same-none", "Synthetic Same Name", [])
            add_persona(
                world,
                "combined",
                "Synthetic Combined Roles",
                [
                    ("today.read", "outlet", "jurong-east"),
                    ("today.read", "outlet", "woodlands"),
                ],
            )
            d = await delegated(world, c, p)
            _, ctx = await world.session("manager-b")

            everyone = await find(d, "")
            seen["listed"] = names(everyone)
            seen["short_search"] = names(await find(d, "syn"))
            seen["paged"] = (await find(d, "", 2)).json()
            nobody = answer(await find(d, "nobody has this name"))
            for key, name in HIDDEN.items():
                for query in (name[:13], name[10:14], name.lower(), name):
                    if query.strip().lower() in "synthetic combined roles same name manager a":
                        continue
                    got = answer(await find(d, query))
                    assert got == nobody, (key, query)
            seen["no_match"] = nobody
            same = (await find(d, "same name")).json()["candidates"]

            # Direct routes by employee ID, by a selection the lookup never gave, and by SQL.
            outlet = world.one("SELECT id FROM datamatic.scope_node WHERE key = 'tampines'")
            token, admin_headers = d.token, {
                "X-Datamatic-Session": d.token,
                "X-Datamatic-CSRF": d.csrf,
            }
            assert token
            direct: dict[str, Any] = {}
            for key in ("nobody", *HIDDEN):
                target = NOBODY if key == "nobody" else str(world.people[key])
                hidden_ga = (
                    "ga_" + "0" * 40
                    if key == "nobody"
                    else token_for(world, ctx, world.people[key])
                )
                ga_owner = Person(c, d.token, d.csrf)
                url = f"/api/v1/admin/employees/{target}/grants"
                direct[key] = {
                    "view_by_id": answer(await d.get(f"/people/{target}/access")),
                    "assign_by_id": answer(await give(d, target, "outlet:tampines")),
                    "view_by_selection": answer(await ga_owner.get(f"/people/{hidden_ga}/access")),
                    "assign_by_selection": answer(
                        await give(ga_owner, hidden_ga, "outlet:tampines")
                    ),
                    "older_route_list": answer(await c.get(url, headers=admin_headers)),
                    "older_route_assign": answer(
                        await c.post(
                            url,
                            headers=admin_headers,
                            json={
                                "revoke": [],
                                "add": [
                                    {
                                        "capability": "today.read",
                                        "scope_kind": "outlet",
                                        "scope_key": "tampines",
                                    }
                                ],
                                "reason": "cover_shift",
                            },
                        )
                    ),
                    "sql_change_access": await refused(
                        world, ctx, CHANGE, t=target, s=[outlet], c=CORR
                    ),
                    "sql_change_grants": await refused(
                        world, ctx, CHANGE_DM04, t=target, s=[outlet], c=CORR
                    ),
                    "sql_access_rows": len(
                        await world.call(
                            ctx,
                            "SELECT * FROM datamatic.employee_access(CAST(:t AS uuid))",
                            t=target,
                        )
                    ),
                }
            # The older route still works inside the scope, for someone they can see.
            inside_older = await c.post(
                f"/api/v1/admin/employees/{world.people['same-in']}/grants",
                headers=admin_headers,
                json={
                    "revoke": [],
                    "add": [
                        {
                            "capability": "today.read",
                            "scope_kind": "outlet",
                            "scope_key": "jurong-east",
                        }
                    ],
                    "reason": "cover_shift",
                },
            )
            combined = next(
                x["selection_id"]
                for x in (await find(d, "combined")).json()["candidates"]
                if x["display_name"] == "Synthetic Combined Roles"
            )
            view = (await d.get(f"/people/{combined}/access")).json()

            # A company administrator gives the first role; only then is the person found.
            first = await give(p["admin"], world.people["unassigned"], "outlet:tampines")
            found_after = names(await find(d, "unassigned"))
            live_before = world.one(
                "SELECT count(*) FROM datamatic.access_grant WHERE employee_id = :e",
                e=world.people["outside"],
            )
            text_kept = world.sql(
                "SELECT count(*) FROM datamatic.audit_event WHERE action = 'people.lookup'"
                " AND (detail::text ~* 'unassigned|cook|same|nobody' OR detail ? 'query')"
            ).scalar()
            audited = world.sql(
                "SELECT count(*) AS n, bool_and(actor_id = :a) AS mine,"
                " array_agg(DISTINCT reason) AS reasons, array_agg(DISTINCT detail::text) AS d"
                " FROM datamatic.audit_event WHERE action = 'people.lookup'",
                a=world.people["manager-b"],
            ).one()
    finally:
        await app_engine.dispose()

    visible = ["Synthetic Combined Roles", "Synthetic Manager A", "Synthetic Same Name"]
    assert seen["listed"] == visible, seen["listed"]
    assert seen["short_search"] == visible
    assert len(seen["paged"]["candidates"]) == 2 and seen["paged"]["truncated"] is True
    assert seen["no_match"][0] == 200 and seen["no_match"][1]["candidates"] == []
    # A hidden namesake leaves no trace: one row, and no label that would hint at a second.
    assert [(x["display_name"], x["label"]) for x in same] == [("Synthetic Same Name", None)]
    # Every direct route answers for a hidden person exactly as for an ID that does not exist.
    for key in HIDDEN:
        assert direct[key] == direct["nobody"], key
    nobody_direct = direct["nobody"]
    for route in ("view_by_id", "assign_by_id", "view_by_selection", "assign_by_selection"):
        assert nobody_direct[route][0] == 403, route
    assert nobody_direct["older_route_assign"][0] == 403
    assert nobody_direct["older_route_list"] == (200, {"grants": []})
    assert nobody_direct["sql_change_access"] == nobody_direct["sql_change_grants"] == "not_found"
    assert nobody_direct["sql_access_rows"] == 0
    assert live_before == 1, "nothing was written for a hidden person"
    assert inside_older.status_code == 200, inside_older.text
    # Someone with roles inside and outside the scope shows only the part inside it.
    assert {g["scope_key"] for g in view["grants"]} == {"jurong-east"}
    assert "Woodlands" not in json.dumps(view)
    assert first.status_code == 200 and found_after == ["Synthetic Unassigned Person"]
    assert text_kept == 0 and audited.n >= 10 and audited.mine is True
    assert audited.reasons == ["access_assignee"]
    assert set(audited.d) == {'{"typed": true}', '{"typed": false}'}
    evidence(
        dm05a_first_role={
            "listed": seen["listed"],
            "hidden_equals_no_match": sorted(HIDDEN),
            "direct_routes": sorted(nobody_direct),
            "first_role_by_company_administrator": first.status_code,
            "lookup_audit_rows": audited.n,
            "search_text_in_audit": text_kept,
        }
    )


async def test_a_selection_dies_with_the_scope_or_the_authority_behind_it(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    cases: dict[str, Any] = {}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            add_persona(
                world, "jurong", "Synthetic Jurong Lead", [("today.read", "outlet", "jurong-east")]
            )
            d = await delegated(world, c, p)

            async def pick(name: str) -> str:
                rows = (await find(d, name)).json()["candidates"]
                return str(next(x["selection_id"] for x in rows))

            manager = await pick("manager a")
            before = await d.get(f"/people/{manager}/access")
            # The person is transferred out after the lookup: the same selection is refused.
            await revoke_all(p["admin"], world, "manager-a")
            assert (
                await give(p["admin"], world.people["manager-a"], "outlet:woodlands")
            ).status_code == 200
            cases["transferred"] = (
                before.status_code,
                answer(await d.get(f"/people/{manager}/access"))[0],
                answer(await give(d, manager, "outlet:tampines"))[0],
                names(await find(d, "manager a")),
            )
            # Expiry needs no write by anyone.
            jurong = await pick("jurong lead")
            expire(world, "jurong")
            cases["expired"] = (
                answer(await give(d, jurong, "outlet:tampines"))[0],
                names(await find(d, "jurong lead")),
            )
            # The administrator loses the delegated right between the lookup and the save.
            assert (
                await give(p["admin"], world.people["jurong"], "outlet:tampines")
            ).status_code == 200
            again = await pick("jurong lead")
            grants_before = world.one("SELECT count(*) FROM datamatic.access_grant")
            await revoke_all(p["admin"], world, "manager-b", "access.grants.manage")
            cases["authority_lost"] = (
                answer(await give(d, again, "outlet:tampines"))[0],
                answer(await find(d, "jurong lead"))[0],
                world.one("SELECT count(*) FROM datamatic.access_grant") - grants_before,
            )
    finally:
        await app_engine.dispose()
    assert cases == {
        "transferred": (200, 403, 403, []),
        "expired": (403, []),
        "authority_lost": (403, 403, 0),
    }
    evidence(dm05a_stale_selections=cases)


async def test_lookups_are_bounded_per_person_and_purpose(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            d = await delegated(world, c, p)
            statuses = [(await find(d, "man")).status_code for _ in range(LOOKUPS_PER_MINUTE + 2)]
            last = await find(d, "man")
            other_purpose = await d.post(
                "/organisation/nodes/outlet/tampines/owner-candidates", {"query": ""}
            )
            other_person = await find(p["admin"], "man")
            # A minute later (migrator-written clock) the window starts again.
            world.sql(
                "UPDATE datamatic.lookup_use SET window_start = now() - interval '61 seconds'"
                " WHERE employee_id = :e",
                e=world.people["manager-b"],
            )
            later = await find(d, "man")
            _, ctx = await world.session("manager-b")
            try:
                await world.call(ctx, "SELECT * FROM datamatic.lookup_use")
                table = "readable"
            except DBAPIError as exc:
                table = type(exc.orig).__name__
            columns = list(
                world.sql(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema ="
                    " 'datamatic' AND table_name = 'lookup_use' ORDER BY 1"
                ).scalars()
            )
    finally:
        await app_engine.dispose()
    assert statuses == [200] * LOOKUPS_PER_MINUTE + [429] * 2
    assert last.json()["code"] == "rate_limited"
    assert other_purpose.status_code == other_person.status_code == later.status_code == 200
    assert table == "InsufficientPrivilege"
    assert columns == ["employee_id", "purpose", "used", "window_start"]
    evidence(dm05a_lookup_limit={"per_minute": LOOKUPS_PER_MINUTE, "then": 429, "columns": columns})


# ── 2. outlet ownership, evaluated live ───────────────────────────────────────────────


async def test_outlet_ownership_is_re_evaluated_without_a_write(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    cases: dict[str, Any] = {}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            admin = p["admin"]

            async def outlet() -> dict[str, Any]:
                nodes = (await admin.get("/organisation")).json()["nodes"]
                return dict(next(n for n in nodes if n["key"] == "tampines"))

            async def own(name: str) -> Any:
                n = await outlet()
                offered = await admin.post(
                    "/organisation/nodes/outlet/tampines/owner-candidates",
                    {"query": name, "limit": 25},
                )
                return await admin.post(
                    "/organisation/nodes/outlet/tampines/owner",
                    {
                        "expected_revision": n["revision"],
                        "owner_selection": chosen(offered, name),
                        "reason": "outlet_owner",
                    },
                )

            async def status(value: str) -> Any:
                n = await outlet()
                return await admin.post(
                    "/organisation/nodes/outlet/tampines",
                    {
                        "expected_revision": n["revision"],
                        "name": n["name"],
                        "timezone": n["timezone"],
                        "currency": n["currency"],
                        "trading_day_cutoff": n["trading_day_cutoff"],
                        "status": value,
                        "reason": "test",
                    },
                )

            async def look() -> dict[str, Any]:
                n = await outlet()
                steps = (await admin.get("/status")).json()["steps"]
                item = next(
                    i for s in steps for i in s["items"] if i["id"] == "node-outlet-tampines"
                )
                offered = await admin.post(
                    "/organisation/nodes/outlet/tampines/owner-candidates", {"query": ""}
                )
                return {
                    "ownership": (n["ownership"], n["ownership_review"]),
                    "status": n["status"],
                    "owner": n["owner"]["display_name"],
                    "revision": n["revision"],
                    "item": (item["state"], item["action"]),
                    "review_words": item["detail"].startswith("Needs owner review"),
                    "offered": n["owner"]["display_name"]
                    in [x["display_name"] for x in offered.json()["candidates"]],
                }

            def owner_rows() -> int:
                return int(
                    world.one(
                        "SELECT count(*) FROM datamatic.scope_owner o JOIN datamatic.scope_node n"
                        " ON n.id = o.node_id WHERE n.key = 'tampines'"
                    )
                )

            assert (await own("Synthetic Manager A")).status_code == 200
            assert (await status("active")).status_code == 200
            cases["eligible"] = await look()
            rows = owner_rows()

            # a. Expiry: time passes, nobody writes anything.
            expire(world, "manager-a")
            cases["expired"] = await look()
            # b. Owner-dependent action: re-activation waits for a new owner.
            assert (await status("inactive")).status_code == 200
            again = await status("active")
            cases["activation_refused"] = (again.status_code, again.json()["code"])
            assert owner_rows() == rows, "nothing was assigned silently"
            # c. The authorised corrective action, then activation works.
            await give(admin, world.people["manager-a"], "outlet:tampines")
            assert (await own("Synthetic Data Steward")).status_code == 200
            assert (await status("active")).status_code == 200
            cases["reassigned"] = await look()

            # d. Revocation.
            await revoke_all(admin, world, "steward")
            cases["revoked"] = await look()
            # e. Transfer to another outlet.
            assert (await own("Synthetic Manager A")).status_code == 200
            await revoke_all(admin, world, "manager-a")
            await give(admin, world.people["manager-a"], "outlet:woodlands")
            cases["transferred"] = await look()
            # f. Disabled.
            await give(admin, world.people["manager-a"], "outlet:tampines")
            cases["access_restored"] = await look()
            disabled = await c.post(
                f"/api/v1/admin/employees/{world.people['manager-a']}/status",
                headers={"X-Datamatic-Session": admin.token, "X-Datamatic-CSRF": admin.csrf},
                json={"status": "disabled", "reason": "account_disabled"},
            )
            assert disabled.status_code == 200, disabled.text
            cases["disabled"] = await look()
            history = (await admin.get("/organisation/nodes/outlet/tampines/owners")).json()
    finally:
        await app_engine.dispose()

    good = {"ownership": ("assigned", None), "item": ("saved", None), "offered": True}
    ended = {
        "ownership": ("owner_inactive", "access_ended"),
        "item": ("blocked", "Assign a new owner"),
        "review_words": True,
        "offered": False,
        "status": "active",
    }
    for case, want in {
        "eligible": good,
        "expired": ended,
        "reassigned": good,
        "revoked": ended,
        "transferred": ended,
        "access_restored": good,
        "disabled": {**ended, "ownership": ("owner_inactive", "inactive")},
    }.items():
        assert {k: cases[case][k] for k in want} == want, (case, cases[case])
    # Re-evaluation wrote nothing: the revision moved only when someone saved a change.
    assert cases["expired"]["revision"] == cases["eligible"]["revision"]
    assert cases["activation_refused"] == (409, "ownership_unresolved")
    assert [h["owner"] for h in history["entries"]] == [
        "Synthetic Manager A",
        "Synthetic Data Steward",
        "Synthetic Manager A",
    ]
    evidence(dm05a_outlet_ownership=cases)


async def test_the_connection_owner_and_the_outlet_owner_are_checked_separately(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    matrix: dict[str, tuple[str, str]] = {}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            p = await onboarded(world, c)
            admin, it = p["admin"], p["it"]
            _, it_ctx = await world.session("it-admin")
            # The outlet's owner is Manager A; the connection's owner is the data steward.
            node = next(
                n
                for n in (await admin.get("/organisation")).json()["nodes"]
                if n["key"] == "tampines"
            )
            offered = await admin.post(
                "/organisation/nodes/outlet/tampines/owner-candidates", {"query": "manager a"}
            )
            made = await admin.post(
                "/organisation/nodes/outlet/tampines/owner",
                {
                    "expected_revision": node["revision"],
                    "owner_selection": chosen(offered, "Synthetic Manager A"),
                    "reason": "outlet_owner",
                },
            )
            active = await admin.post(
                "/organisation/nodes/outlet/tampines",
                {
                    "expected_revision": made.json()["revision"],
                    "name": node["name"],
                    "timezone": node["timezone"],
                    "currency": node["currency"],
                    "trading_day_cutoff": node["trading_day_cutoff"],
                    "status": "active",
                    "reason": "go_live",
                },
            )
            assert active.status_code == 200, active.text
            saved = await register(
                it,
                await credential_choices(it),
                owner_selection=chosen(
                    await lookup(it, outlets=["tampines"]), "Synthetic Data Steward"
                ),
                allowed_operations=["read_comment"],
            )
            cid = saved.json()["connection_id"]
            assert (await it.post(f"/connections/{cid}/verify")).json()["state"] == "ready_local"
            tampines = world.one("SELECT id FROM datamatic.scope_node WHERE key = 'tampines'")
            woodlands = world.one("SELECT id FROM datamatic.scope_node WHERE key = 'woodlands'")

            async def ask(outlet: Any = tampines) -> tuple[str, str]:
                verdict = world.one(
                    "SELECT datamatic.connection_gate_verdict(CAST(:c AS uuid), 'read_comment',"
                    " CAST(:o AS uuid))",
                    c=cid,
                    o=outlet,
                )
                return await use_gate(world, it_ctx, cid, "read_comment"), verdict

            matrix["both_eligible"] = await ask()
            matrix["another_outlet"] = await ask(woodlands)
            expire(world, "manager-a")
            matrix["outlet_owner_lapsed"] = await ask()
            expire(world, "steward")
            matrix["both_lapsed"] = await ask()
            await give(admin, world.people["manager-a"], "outlet:tampines")
            matrix["connection_owner_lapsed"] = await ask()
            direct = await refused(
                world,
                it_ctx,
                "SELECT datamatic.connection_gate_verdict(CAST(:c AS uuid), 'read_comment', NULL)",
                c=cid,
            )
    except AssertionError:
        raise
    finally:
        await app_engine.dispose()
    assert matrix == {
        # (the connection alone, this operation for one outlet)
        "both_eligible": ("usable_local", "usable_local"),
        "another_outlet": ("usable_local", "outlet_not_routed"),
        "outlet_owner_lapsed": ("usable_local", "outlet_owner_review"),
        "both_lapsed": ("owner_review", "owner_review"),
        "connection_owner_lapsed": ("owner_review", "owner_review"),
    }
    assert "permission denied" in direct
    evidence(dm05a_two_owners=matrix)


# ── 3. what an empty organisation means to whom ───────────────────────────────────────


async def test_empty_states_never_claim_more_than_the_viewer_can_know(
    world: World, api: tuple[Any, AsyncEngine]
) -> None:
    app, app_engine = api
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as c:
            # Truly empty: the first administrator manages the whole company, so it is a fact.
            world.designate()
            token, setup_ctx = await world.session("first-admin", purpose="setup")
            setup = Person(c, token, world.store.csrf_token(setup_ctx))
            claimed = await setup.post(
                "/claim",
                {
                    "company_key": "co",
                    "company_name": "Synthetic Group",
                    "timezone": "Asia/Singapore",
                    "currency": "SGD",
                    "confirm": True,
                },
            )
            assert claimed.status_code == 200, claimed.text
            _, admin_ctx = await base.claimed_context(world, token)
            admin = Person(c, token, world.store.csrf_token(admin_ctx))

            async def structure(who: Person) -> dict[str, tuple[str, str, Any]]:
                steps = (await who.get("/status")).json()["steps"]
                org = next(s for s in steps if s["id"] == "organisation")
                return {
                    i["id"].removeprefix("structure-"): (i["state"], i["detail"], i["action"])
                    for i in org["items"]
                    if i["id"].startswith("structure-")
                } | {"summary": ("", org["summary"], None)}

            empty = await structure(admin)
            await base._org(world, admin_ctx)
            whole = await structure(admin)
            # Outside scope: a brand's organisation manager, while a market does exist.
            add_persona(
                world,
                "brand-org",
                "Synthetic Brand Organiser",
                [("organisation.manage", "brand", "b-beta")],
            )
            restricted = await structure(await person(world, c, "brand-org"))
    finally:
        await app_engine.dispose()
    assert empty["market"] == ("incomplete", "No market has been saved yet.", "Add a market")
    assert set(empty) == {"market", "brand", "legal_entity", "outlet", "summary"}
    assert set(whole) == {"summary"}
    assert restricted["market"] == (
        "not_applicable",
        "No markets are visible in your current scope.",
        None,
    )
    assert restricted["legal_entity"][1] == "No legal entities are visible in your current scope."
    assert set(restricted) == {"market", "legal_entity", "summary"}
    assert "saved yet" not in json.dumps(restricted)
    evidence(
        dm05a_empty_states={"truly_empty": empty["market"][1], "outside": restricted["market"][1]}
    )


# ── 4. the migration ─────────────────────────────────────────────────────────────────


def test_0006_downgrades_to_the_exact_0005_functions_and_back(
    disposable_database: tuple[str, str],
) -> None:
    name, _ = disposable_database
    migrator = engine(MIGRATOR_ROLE, name)
    tables = text(
        "SELECT c.relname, c.relkind, c.relrowsecurity, c.relacl::text FROM pg_catalog.pg_class c"
        " WHERE c.relnamespace = 'datamatic'::regnamespace ORDER BY 1"
    )
    try:
        with migrator.connect() as conn:
            run(conn, "upgrade", "0005_accountable_owner")
            before = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            tables_before = [tuple(r) for r in conn.execute(tables).all()]
            up = run(conn, "upgrade", "0006_access_gaps")
            at_0006 = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            down = run(conn, "downgrade", "0005_accountable_owner")
            back = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
            tables_back = [tuple(r) for r in conn.execute(tables).all()]
            run(conn, "upgrade", "0006_access_gaps")
            again = [tuple(r) for r in conn.execute(FUNCTIONS_SQL).all()]
    finally:
        migrator.dispose()
    assert up["after"] == "0006_access_gaps" and down["after"] == "0005_accountable_owner"
    assert back == before, "downgrade must restore 0005's functions and grants exactly"
    assert tables_back == tables_before
    assert at_0006 != before and again == at_0006
    evidence(
        dm05a_migration_0006={
            "functions_0005": len(before),
            "functions_0006": len(at_0006),
            "restored_exactly": True,
        }
    )
