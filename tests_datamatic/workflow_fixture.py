"""Synthetic workflow fixtures for DM-05A: accounts, owners, approvals and time passing.

Test image only, always as the schema owner, always on a disposable database. This is the one
place an approval is made without a person: the row says ``test_fixture`` and counts only
where the policy row allows fixture approvals, which the shipped migration does not. The
application has no route, setting or role that can do either.

    python -m tests_datamatic.workflow_fixture seed '{"max_attempts": 3}'
    python -m tests_datamatic.workflow_fixture run '[{"do": "approve", ...}, {"do": "facts"}]'
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from sqlalchemy import Connection, Engine, text

from tests_datamatic.identity_seed import grant

ALPHA = "wa-sim-alpha"
BETA = "wa-sim-beta"
#: account → (business account node, brand, outlet, accountable owner of the connection)
ACCOUNTS: Mapping[str, tuple[str, str, str, str]] = {
    ALPHA: ("wa-alpha", "b-alpha", "tampines", "wf-owner-a"),
    BETA: ("wa-beta", "b-beta", "woodlands", "wf-owner-b"),
}
#: Extra people. None of them signs in; the viewer and operator are the DM-04 personas.
STAFF: Mapping[str, tuple[tuple[str, str], ...]] = {
    "wf-owner-a": (("today.read", "brand:b-alpha"),),
    "wf-owner-b": (("today.read", "brand:b-beta"),),
    "wf-outlet-a": (("today.read", "outlet:tampines"),),
    "wf-outlet-b": (("today.read", "outlet:woodlands"),),
    "wf-sender": (("whatsapp.message.send", "company:co"),),
    "wf-approver": (("whatsapp.message.approve", "company:co"),),
}
#: Who may watch and who may also replay.
VIEWERS = (
    ("manager-a", "workflow.health.view", "outlet:tampines"),
    ("access-admin", "workflow.health.view", "market:sg"),
    ("access-admin", "workflow.job.replay", "market:sg"),
)
OPERATIONS = ["receive_message", "send_approved_reply", "delivery_status"]
#: Timings a test may shorten; anything else in the policy row is refused here.
TIMINGS = frozenset(
    {
        "max_attempts",
        "retry_base_seconds",
        "retry_max_seconds",
        "lease_seconds",
        "reconcile_seconds",
        "reconcile_max",
        "stale_after_seconds",
    }
)


def _node(conn: Connection, ref: str) -> uuid.UUID:
    kind, key = ref.split(":")
    return conn.execute(  # type: ignore[no-any-return]
        text("SELECT id FROM datamatic.scope_node WHERE kind = :k AND key = :key"),
        {"k": kind, "key": key},
    ).scalar_one()


def _person(conn: Connection, name: str) -> uuid.UUID:
    """A STAFF member by fixture name, or a DM-04 persona by their display name."""
    from tests_datamatic.identity_seed import PEOPLE

    shown = PEOPLE[name].display_name if name in PEOPLE else f"Synthetic {name}"
    return conn.execute(  # type: ignore[no-any-return]
        text("SELECT id FROM datamatic.employee WHERE display_name = :d"), {"d": shown}
    ).scalar_one()


def policy(conn: Connection, *, fixture_approvals: bool = True, **timings: Any) -> None:
    unknown = set(timings) - TIMINGS
    if unknown:
        raise ValueError(f"not a timing: {sorted(unknown)}")
    sets = ", ".join([f"{k} = :{k}" for k in timings] + ["fixture_approvals = :allow"])
    conn.execute(
        text(f"UPDATE datamatic.workflow_policy SET {sets}"),  # noqa: S608 - names checked above
        {**timings, "allow": fixture_approvals},
    )


def seed(conn: Connection, **timings: Any) -> dict[str, str]:
    """Two synthetic accounts, their owners, the people behind an approval, two viewers."""
    policy(conn, **timings)
    account = conn.execute(
        text(
            "INSERT INTO datamatic.scope_node (kind, key, name, channel)"
            " VALUES ('business_account', 'wa-beta', 'WhatsApp Beta', 'whatsapp') RETURNING id"
        )
    ).scalar_one()
    conn.execute(
        text("INSERT INTO datamatic.scope_edge (parent_id, child_id) VALUES (:p, :c)"),
        {"p": _node(conn, "brand:b-beta"), "c": account},
    )
    people: dict[str, uuid.UUID] = {}
    for name, grants in STAFF.items():
        people[name] = conn.execute(
            text(
                "INSERT INTO datamatic.employee (kind, display_name, role_label, status)"
                " VALUES ('employee', :d, 'Synthetic staff', 'active') RETURNING id"
            ),
            {"d": f"Synthetic {name}"},
        ).scalar_one()
        for capability, scope in grants:
            grant(conn, people[name], capability, _node(conn, scope))
    for name, capability, scope in VIEWERS:
        grant(conn, _person(conn, name), capability, _node(conn, scope))
    for outlet, owner in (("tampines", "wf-outlet-a"), ("woodlands", "wf-outlet-b")):
        conn.execute(
            text(
                "INSERT INTO datamatic.scope_owner (node_id, employee_id, reason)"
                " VALUES (:n, :e, 'setup')"
            ),
            {"n": _node(conn, f"outlet:{outlet}"), "e": people[owner]},
        )
    ids: dict[str, str] = {}
    for key, (node, brand, outlet, owner) in ACCOUNTS.items():
        ids[key] = str(
            conn.execute(
                text(
                    "INSERT INTO datamatic.connection (provider, provider_account_id,"
                    " display_name, account_node_id, parent_node_id, owner_id,"
                    " allowed_operations, routing, state, authorised_until)"
                    " VALUES ('whatsapp', :key, :name, :node, :brand, :owner,"
                    " CAST(:ops AS text[]), 'single_outlet', 'ready_local',"
                    " now() + interval '30 days') RETURNING id"
                ),
                {
                    "key": key,
                    "name": f"Simulated {'Alpha' if key == ALPHA else 'Beta'} number",
                    "node": _node(conn, f"business_account:{node}"),
                    "brand": _node(conn, f"brand:{brand}"),
                    "owner": people[owner],
                    "ops": OPERATIONS,
                },
            ).scalar_one()
        )
        conn.execute(
            text("INSERT INTO datamatic.connection_scope (connection_id, node_id) VALUES (:c, :n)"),
            {"c": ids[key], "n": _node(conn, f"outlet:{outlet}")},
        )
    return ids


def approve(
    conn: Connection, *, account: str, external_id: str, minutes: float = 30, queue: bool = True
) -> dict[str, Any]:
    """A fixture approval of the event's current acknowledgement, then the normal enqueue."""
    ack = conn.execute(
        text(
            "UPDATE datamatic.workflow_acknowledgement a SET status = 'approved',"
            " requested_by = :sender, approved_by = :approver, approved_at = now(),"
            " approved_sha256 = datamatic.workflow_digest(a.recipient_ref, a.operation,"
            " a.payload), approval_expires_at = now() + make_interval(secs => :s),"
            " approval_source = 'test_fixture' FROM datamatic.workflow_event e"
            " WHERE e.id = a.event_id AND e.current_revision = a.event_revision"
            " AND e.account_key = :a AND e.external_id = :x RETURNING a.id"
        ),
        {
            "sender": _person(conn, "wf-sender"),
            "approver": _person(conn, "wf-approver"),
            "s": minutes * 60,
            "a": account,
            "x": external_id,
        },
    ).scalar_one()
    if not queue:
        return {"acknowledgement": str(ack)}
    row = conn.execute(
        text(
            "SELECT j.id, j.operation_key FROM datamatic.workflow_enqueue(:a) q"
            " JOIN datamatic.workflow_job j ON j.id = q"
        ),
        {"a": ack},
    )
    found = row.first()
    if found is None:  # the function's own insert is not visible to the same statement
        found = conn.execute(
            text(
                "SELECT id, operation_key FROM datamatic.workflow_job"
                " WHERE acknowledgement_id = :a"
            ),
            {"a": ack},
        ).one()
    return {"job_id": str(found.id), "operation_key": found.operation_key}


#: Things that happen to people, accounts and approvals while work is waiting.
CHANGES: Mapping[str, str] = {
    "revoke_sender": "UPDATE datamatic.access_grant SET revoked_at = now() WHERE revoked_at IS"
    " NULL AND employee_id = (SELECT id FROM datamatic.employee WHERE display_name ="
    " 'Synthetic wf-sender')",
    "restore_sender": "INSERT INTO datamatic.access_grant (employee_id, capability,"
    " scope_node_id, valid_from) SELECT e.id, 'whatsapp.message.send', n.id,"
    " now() - interval '1 minute' FROM datamatic.employee e, datamatic.scope_node n"
    " WHERE e.display_name = 'Synthetic wf-sender' AND n.kind = 'company'",
    "transfer_owner": "UPDATE datamatic.access_grant g SET scope_node_id = (SELECT id FROM"
    " datamatic.scope_node WHERE kind = 'brand' AND key = 'b-beta') WHERE g.employee_id ="
    " (SELECT id FROM datamatic.employee WHERE display_name = 'Synthetic wf-owner-a')",
    "return_owner": "UPDATE datamatic.access_grant g SET scope_node_id = (SELECT id FROM"
    " datamatic.scope_node WHERE kind = 'brand' AND key = 'b-alpha') WHERE g.employee_id ="
    " (SELECT id FROM datamatic.employee WHERE display_name = 'Synthetic wf-owner-a')",
    "revoke_outlet_owner": "UPDATE datamatic.access_grant SET valid_until = now() WHERE"
    " employee_id = (SELECT id FROM datamatic.employee WHERE display_name ="
    " 'Synthetic wf-outlet-a')",
    "restore_outlet_owner": "UPDATE datamatic.access_grant SET valid_until = NULL WHERE"
    " employee_id = (SELECT id FROM datamatic.employee WHERE display_name ="
    " 'Synthetic wf-outlet-a')",
    "no_owner": "UPDATE datamatic.connection SET owner_id = NULL, revision = revision + 1"
    " WHERE provider_account_id = 'wa-sim-alpha'",
    "owner_again": "UPDATE datamatic.connection SET owner_id = (SELECT id FROM"
    " datamatic.employee WHERE display_name = 'Synthetic wf-owner-a'), revision = revision + 1"
    " WHERE provider_account_id = 'wa-sim-alpha'",
    "disable_connection": "UPDATE datamatic.connection SET state = 'disabled', revision ="
    " revision + 1 WHERE provider_account_id = 'wa-sim-alpha' AND state = 'ready_local'",
    "enable_connection": "UPDATE datamatic.connection SET state = 'ready_local', revision ="
    " revision + 1 WHERE provider_account_id = 'wa-sim-alpha' AND state = 'disabled'",
    "revoke_connection": "UPDATE datamatic.connection SET state = 'revoked', revision ="
    " revision + 1 WHERE provider_account_id = 'wa-sim-alpha' AND state <> 'revoked'",
    "expire_approvals": "UPDATE datamatic.workflow_acknowledgement SET approval_expires_at ="
    " now() - interval '1 second' WHERE status = 'approved'",
    "revoke_approvals": "UPDATE datamatic.workflow_acknowledgement SET status = 'revoked'"
    " WHERE status = 'approved'",
    "retry_now": "UPDATE datamatic.workflow_job SET next_attempt_at = now()"
    " WHERE state = 'queued'",
    "age_sign_ins": "UPDATE datamatic.session SET auth_time = now() - interval '16 minutes'"
    " WHERE revoked_at IS NULL",
    "refuse_fixtures": "UPDATE datamatic.workflow_policy SET fixture_approvals = false",
}


def change(conn: Connection, name: str) -> int:
    return conn.execute(text(CHANGES[name])).rowcount


def facts(conn: Connection) -> dict[str, Any]:
    """Counts and states only: what the ledger holds, for a test to assert on."""

    def rows(sql: str) -> list[dict[str, Any]]:
        return [dict(r._mapping) for r in conn.execute(text(sql))]

    one = conn.execute(
        text(
            "SELECT (SELECT count(*) FROM datamatic.workflow_event) AS events,"
            " (SELECT count(*) FROM datamatic.workflow_event_revision) AS revisions,"
            " (SELECT coalesce(sum(duplicates), 0) FROM datamatic.workflow_event) AS duplicates,"
            " (SELECT count(*) FROM datamatic.workflow_acknowledgement) AS acknowledgements,"
            " (SELECT count(*) FROM datamatic.workflow_attempt) AS attempts,"
            " (SELECT count(*) FROM datamatic.workflow_receipt) AS receipts,"
            " (SELECT count(*) FROM datamatic.workflow_replay_request) AS replays,"
            " (SELECT count(*) FROM datamatic.workflow_event WHERE business_state <> 'open')"
            " AS closed_events"
        )
    ).one()
    return {
        **{k: int(v) for k, v in one._mapping.items()},
        "jobs": rows(
            "SELECT j.id::text AS job_id, j.operation_key, j.state, j.reason, j.attempts,"
            " j.cycle_attempts, j.version, e.account_key AS account, e.external_id"
            " FROM datamatic.workflow_job j JOIN datamatic.workflow_event e ON e.id = j.event_id"
            " ORDER BY j.created_at"
        ),
        "history": rows(
            "SELECT a.job_id::text AS job_id, a.number, a.cause, a.outcome, a.reason,"
            " a.effect_at IS NOT NULL AS effect FROM datamatic.workflow_attempt a"
            " ORDER BY a.started_at, a.number"
        ),
        "reviews": rows(
            "SELECT direction, reason, account_key AS account, external_id, seen"
            " FROM datamatic.workflow_quarantine ORDER BY first_at"
        ),
        "components": rows("SELECT key, state, code FROM datamatic.workflow_component"),
        "audit": rows(
            "SELECT action, result, reason, count(*) AS n FROM datamatic.audit_event"
            " WHERE action LIKE 'workflow.%' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
        ),
    }


def approve_while_held(engine: Engine, *, seconds: float, **spec: Any) -> dict[str, Any]:
    """Queue an approved answer while its connection row is locked, as a long admin change would.

    The worker can claim the job, but the last check before sending waits for the lock. That is
    the one moment in which a worker can die after the claim and before anything was sent.
    """
    with engine.connect() as holder:
        holder.execute(
            text(
                "SELECT 1 FROM datamatic.connection WHERE provider_account_id = :a"
                " AND state <> 'revoked' FOR NO KEY UPDATE"
            ),
            {"a": spec["account"]},
        )
        with engine.begin() as conn:
            queued = approve(conn, **spec)
        until = time.monotonic() + min(seconds, 60)
        claimed = False
        while time.monotonic() < until:
            if not claimed:
                with engine.begin() as conn:
                    state = conn.execute(
                        text("SELECT state FROM datamatic.workflow_job WHERE id = :j"),
                        {"j": queued["job_id"]},
                    ).scalar_one()
                claimed = state == "leased"
                if claimed:  # the launcher kills the worker on this line
                    print(json.dumps({"claimed": True}), flush=True)
            time.sleep(0.05)
        holder.rollback()
    return {**queued, "claimed_while_held": claimed}


def _step(conn: Connection, step: dict[str, Any]) -> Any:
    do = str(step.pop("do"))
    calls: dict[str, Callable[..., Any]] = {"approve": approve, "policy": policy, "facts": facts}
    if do in calls:
        return calls[do](conn, **step)
    if do == "receipt_state":
        return [
            dict(r._mapping)
            for r in conn.execute(
                text(
                    "SELECT kind, applied, note, connection_verdict"
                    " FROM datamatic.workflow_receipt ORDER BY received_at"
                )
            )
        ]
    return {do: change(conn, do)}


def _run(engine: Engine, steps: list[dict[str, Any]]) -> list[Any]:
    """One transaction for each step, as separate events would be."""
    results: list[Any] = []
    for step in steps:
        if step.get("do") == "approve_while_held":
            held = {k: v for k, v in step.items() if k != "do"}
            results.append(approve_while_held(engine, **held))
            continue
        with engine.begin() as conn:
            results.append(_step(conn, dict(step)))
    return results


def main(argv: list[str]) -> int:
    from app.datamatic.db import DATABASE, MIGRATOR_ROLE
    from app.datamatic.db.__main__ import engine_for

    command, spec = argv[0], json.loads(argv[1]) if len(argv) > 1 else {}
    database = os.environ.get("DATAMATIC_DB_NAME", DATABASE)
    engine = engine_for(MIGRATOR_ROLE, "DATAMATIC_MIGRATOR_PASSWORD_FILE", database)
    try:
        if command == "seed":
            with engine.begin() as conn:
                result: Any = seed(conn, **spec)
        elif command == "run":
            result = _run(engine, spec)
        elif command == "console":  # one line of steps in, one line of results out
            for line in sys.stdin:
                try:
                    said: dict[str, Any] = {"results": _run(engine, json.loads(line))}
                except Exception as error:  # noqa: BLE001 - named to the caller, who decides
                    said = {"error": type(error).__name__}
                print(json.dumps(said, default=str), flush=True)
            return 0
        else:
            print(__doc__)
            return 2
    finally:
        engine.dispose()
    print(json.dumps({"results": result}, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
