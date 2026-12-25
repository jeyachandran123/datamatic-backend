"""Synthetic organisation, employees, grants and Today records for DM-04 tests.

Test data only: never a migration, never packaged, never in the runtime image. It is
used by the PostgreSQL tests (on disposable databases) and by the identity journey
(``stack seed``), always as the migration role, which owns the tables and is therefore
not subject to their row-level policies. Every name is invented.

    python -m tests_datamatic.identity_seed export-today --out FILE     (build workspace)
    python -m tests_datamatic.identity_seed seed --issuer URL --subjects FILE  (container)
    python -m tests_datamatic.identity_seed seed --mode onboarding --issuer URL --subjects FILE
    python -m tests_datamatic.identity_seed fixtures samples|today      (after the DM-05 claim)
    python -m tests_datamatic.identity_seed expire-credential --label LABEL   (DM-05 journey)

``seed`` maps the synthetic people below to the issuer's subject identifiers.

DM-05 onboarding mode starts with *no* organisation: people exist (as an HR directory would
supply them) but hold no grant, and the first administrator does not exist at all until the
operator designates them. ``fixtures`` adds the synthetic source lines once the company has
been claimed, and Today records once the wizard has created the outlets they belong to.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, text

#: (kind, key, name, parents, extra)
NODES: tuple[tuple[str, str, str, tuple[str, ...], dict[str, str]], ...] = (
    ("company", "co", "Synthetic Group", (), {}),
    ("market", "sg", "Singapore", ("company:co",), {}),
    ("brand", "b-alpha", "Brand Alpha", ("company:co",), {}),
    ("brand", "b-beta", "Brand Beta", ("company:co",), {}),
    ("legal_entity", "le-1", "Synthetic Entity One", ("company:co",), {}),
    ("kitchen", "ck-1", "Central Kitchen One", ("company:co",), {}),
    (
        "outlet",
        "tampines",
        "Tampines",
        ("market:sg", "brand:b-alpha", "legal_entity:le-1"),
        {"timezone": "Asia/Singapore", "currency": "SGD"},
    ),
    (
        "outlet",
        "jurong-east",
        "Jurong East",
        ("market:sg", "brand:b-alpha", "legal_entity:le-1"),
        {"timezone": "Asia/Singapore", "currency": "SGD"},
    ),
    (
        "outlet",
        "woodlands",
        "Woodlands",
        ("market:sg", "brand:b-beta", "legal_entity:le-1"),
        {"timezone": "Asia/Singapore", "currency": "SGD"},
    ),
    (
        "outlet",
        "orchard",
        "Orchard",
        ("market:sg", "brand:b-beta", "legal_entity:le-1"),
        {"timezone": "Asia/Singapore", "currency": "SGD"},
    ),
    ("business_account", "wa-alpha", "WhatsApp Alpha", ("brand:b-alpha",), {"channel": "whatsapp"}),
)


@dataclass(frozen=True)
class Person:
    display_name: str
    role_label: str
    grants: tuple[tuple[str, str, str], ...] = ()
    kind: str = "employee"
    status: str = "active"
    extra: dict[str, Any] = field(default_factory=dict)


PEOPLE: Mapping[str, Person] = {
    # Tampines only: the transfer journey's manager.
    "manager-a": Person(
        "Synthetic Manager A",
        "Outlet manager",
        (
            ("today.read", "outlet", "tampines"),
            ("purchasing.supplier.read", "outlet", "tampines"),
        ),
    ),
    # Entitled to two outlets with records and one without (the honest empty state).
    "manager-b": Person(
        "Synthetic Manager B",
        "Area manager",
        (
            ("today.read", "outlet", "tampines"),
            ("today.read", "outlet", "jurong-east"),
            ("today.read", "outlet", "woodlands"),
        ),
    ),
    # Grants over the Singapore market; manages employees company-wide. Reads no Today.
    "access-admin": Person(
        "Synthetic Access Administrator",
        "Access administrator",
        (
            ("access.grants.manage", "market", "sg"),
            ("access.employees.manage", "company", "co"),
        ),
    ),
    "inactive": Person(
        "Synthetic Former Manager",
        "Outlet manager",
        (("today.read", "outlet", "tampines"),),
        status="disabled",
    ),
    # A connector identity (n8n): may hold service capabilities, never employee rights.
    "n8n": Person("Synthetic connector", "Service identity", kind="service"),
}

SUPPLIERS = (
    ("tampines", "Fresh Greens Supply", "PO-T-1001", "412.50", "SYN-BANK-T"),
    ("orchard", "Fresh Greens Supply", "PO-O-2001", "980.00", "SYN-BANK-O"),
    ("jurong-east", "Harbour Seafood", "PO-J-3001", "1250.00", "SYN-BANK-J"),
)


# ── DM-05 onboarding ────────────────────────────────────────────────────────────────

#: Pre-provisioned people for the onboarding journey. No grants: setup assigns them.
ONBOARDING_PEOPLE: Mapping[str, Person] = {
    "manager-a": Person("Synthetic Manager A", "Outlet manager"),
    "manager-b": Person("Synthetic Manager B", "Area manager"),
    "it-admin": Person("Synthetic IT Administrator", "IT administrator"),
    "steward": Person("Synthetic Data Steward", "Data steward"),
    "finance": Person("Synthetic Finance Reviewer", "Finance reviewer"),
    # Becomes an outlet owner, then leaves: the "deactivated owner" fixture.
    "former-owner": Person("Synthetic Outlet Owner", "Outlet manager"),
    "inactive": Person("Synthetic Former Manager", "Outlet manager", status="disabled"),
    "n8n": Person("Synthetic connector", "Service identity", kind="service"),
}

#: Only the operator command links this person, never a seed.
DESIGNATED = "first-admin"

#: (provider, provider account id, label, valid for, latency ms, further accounts). Synthetic
#: references to the isolated test store only: there is no secret anywhere, only an opaque
#: handle. The mailbox credential also reaches an account nobody registered (it goes to
#: review, never to an outlet).
TEST_CREDENTIALS: tuple[tuple[str, str, str, str, int, tuple[str, ...]], ...] = (
    ("whatsapp", "wa-test-0001", "Test WhatsApp number", "30 days", 0, ()),
    ("gmail", "buying@example.test", "Test buying mailbox", "30 days", 0, ("ops@example.test",)),
    ("instagram", "ig-test-alpha", "Test Instagram account slow", "30 days", 4000, ()),
    ("facebook_page", "fb-test-tampines", "Test Facebook page", "2 hours", 0, ()),
    ("facebook_page", "fb-test-tampines", "Test Facebook page renewed", "30 days", 0, ()),
    ("google_business_profile", "gbp-test-tampines", "Test Business Profile", "30 days", 0, ()),
)

#: (source, account, code, amount): SGD 100 the first mapping file covers, SGD 40 it does
#: not (coverage stays incomplete until an authorised decision maps it), SGD 12 excluded.
SOURCE_SAMPLES: tuple[tuple[str, str, str, str], ...] = (
    ("pos-synthetic", "main-till", "STORE-TAM", "100.00"),
    ("pos-synthetic", "main-till", "STORE-JUR", "40.00"),
    ("pos-synthetic", "main-till", "STAFF-MEAL", "12.00"),
)


def seed_onboarding(
    conn: Connection, *, issuer: str | None = None, subjects: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """People without grants, their issuer links and synthetic credential references."""
    ids: dict[str, uuid.UUID] = {}
    for name, person in ONBOARDING_PEOPLE.items():
        employee = conn.execute(
            text(
                "INSERT INTO datamatic.employee (kind, display_name, role_label, status)"
                " VALUES (:k, :d, :r, :s) RETURNING id"
            ),
            {
                "k": person.kind,
                "d": person.display_name,
                "r": person.role_label,
                "s": person.status,
            },
        ).scalar_one()
        ids[name] = employee
        if issuer and subjects and name in subjects:
            conn.execute(
                text(
                    "INSERT INTO datamatic.identity_link (issuer, subject, employee_id)"
                    " VALUES (:i, :s, :e)"
                ),
                {"i": issuer, "s": subjects[name], "e": employee},
            )
    for provider, account, label, valid_for, latency, further in TEST_CREDENTIALS:
        handle = f"test-cred:{uuid.uuid4()}"
        conn.execute(
            text(
                "INSERT INTO datamatic.credential_reference (provider, provider_account_id,"
                " store, handle, label) VALUES (:p, :a, 'test', :h, :l)"
            ),
            {"p": provider, "a": account, "h": handle, "l": label},
        )
        conn.execute(
            text(
                "INSERT INTO datamatic.test_credential_store (handle, valid_until, latency_ms,"
                " accounts) VALUES (:h, now() + CAST(:v AS interval), :ms, CAST(:a AS text[]))"
            ),
            {"h": handle, "v": valid_for, "ms": latency, "a": [account, *further]},
        )
    return {"people": ids, "credentials": len(TEST_CREDENTIALS)}


def seed_samples(conn: Connection) -> int:
    """Synthetic source lines for the reconciliation preview, once a company is claimed."""
    company = conn.execute(
        text("SELECT company_id FROM datamatic.installation WHERE origin = 'claimed'")
    ).scalar_one_or_none()
    if company is None:
        raise SystemExit("the installation has not been claimed yet")
    if conn.execute(text("SELECT count(*) FROM datamatic.source_sample")).scalar_one():
        raise SystemExit("the source lines are already seeded")
    for source, account, code, amount in SOURCE_SAMPLES:
        conn.execute(
            text(
                "INSERT INTO datamatic.source_sample (source, account, source_code,"
                " trading_date, amount, currency, company_id) VALUES (:s, :a, :c,"
                " (now() AT TIME ZONE 'Asia/Singapore')::date - 1, CAST(:m AS numeric), 'SGD',"
                " :co)"
            ),
            {"s": source, "a": account, "c": code, "m": amount, "co": company},
        )
    return len(SOURCE_SAMPLES)


def seed_onboarded_today(conn: Connection) -> dict[str, str]:
    """Today records for outlets the wizard created (matched by their scoped code)."""
    nodes: dict[str, uuid.UUID] = {}
    for outlet in OUTLETS_WITH_RECORDS:
        node = conn.execute(
            text("SELECT id FROM datamatic.scope_node WHERE kind = 'outlet' AND key = :k"),
            {"k": outlet},
        ).scalar_one_or_none()
        if node is None:
            raise SystemExit(f"outlet {outlet} has not been created by setup yet")
        nodes[f"outlet:{outlet}"] = node
    if conn.execute(text("SELECT count(*) FROM datamatic.today_snapshot")).scalar_one():
        raise SystemExit("Today records are already seeded")
    return seed_today(conn, nodes, today_days())


def expire_credential(conn: Connection, label: str) -> int:
    """The synthetic credential behind ``label`` stops being valid now (a real transition)."""
    return int(
        conn.execute(
            text(
                "UPDATE datamatic.test_credential_store t SET valid_until = now()"
                " FROM datamatic.credential_reference r"
                " WHERE r.handle = t.handle AND r.label = :l AND r.store = 'test'"
            ),
            {"l": label},
        ).rowcount
    )


def seed_org(conn: Connection) -> dict[str, uuid.UUID]:
    """Nodes and edges. Returns ``kind:key`` → node id."""
    ids: dict[str, uuid.UUID] = {}
    for kind, key, name, parents, extra in NODES:
        node = conn.execute(
            text(
                "INSERT INTO datamatic.scope_node (kind, key, name, channel, timezone, currency)"
                " VALUES (:k, :key, :n, :ch, :tz, :cur) RETURNING id"
            ),
            {
                "k": kind,
                "key": key,
                "n": name,
                "ch": extra.get("channel"),
                "tz": extra.get("timezone"),
                "cur": extra.get("currency"),
            },
        ).scalar_one()
        ids[f"{kind}:{key}"] = node
        for parent in parents:
            conn.execute(
                text("INSERT INTO datamatic.scope_edge (parent_id, child_id) VALUES (:p, :c)"),
                {"p": ids[parent], "c": node},
            )
    return ids


def seed_people(
    conn: Connection,
    nodes: Mapping[str, uuid.UUID],
    *,
    issuer: str | None = None,
    subjects: Mapping[str, str] | None = None,
) -> dict[str, uuid.UUID]:
    """Employees, their grants and (when given) their issuer links. Returns name → id."""
    ids: dict[str, uuid.UUID] = {}
    for name, person in PEOPLE.items():
        employee = conn.execute(
            text(
                "INSERT INTO datamatic.employee (kind, display_name, role_label, status)"
                " VALUES (:k, :d, :r, :s) RETURNING id"
            ),
            {
                "k": person.kind,
                "d": person.display_name,
                "r": person.role_label,
                "s": person.status,
            },
        ).scalar_one()
        ids[name] = employee
        for capability, kind, key in person.grants:
            grant(conn, employee, capability, nodes[f"{kind}:{key}"])
        if issuer and subjects and name in subjects:
            conn.execute(
                text(
                    "INSERT INTO datamatic.identity_link (issuer, subject, employee_id)"
                    " VALUES (:i, :s, :e)"
                ),
                {"i": issuer, "s": subjects[name], "e": employee},
            )
    return ids


def grant(conn: Connection, employee: uuid.UUID, capability: str, node: uuid.UUID) -> uuid.UUID:
    return conn.execute(  # type: ignore[no-any-return]
        text(
            "INSERT INTO datamatic.access_grant (employee_id, capability, scope_node_id,"
            " valid_from) VALUES (:e, :c, :n, now() - interval '1 minute') RETURNING id"
        ),
        {"e": employee, "c": capability, "n": node},
    ).scalar_one()


def seed_suppliers(conn: Connection, nodes: Mapping[str, uuid.UUID]) -> None:
    for outlet, name, reference, amount, bank in SUPPLIERS:
        conn.execute(
            text(
                "INSERT INTO datamatic.supplier_record (outlet_node_id, supplier_name, reference,"
                " amount, currency, bank_reference) VALUES (:o, :n, :r, :a, 'SGD', :b)"
            ),
            {"o": nodes[f"outlet:{outlet}"], "n": name, "r": reference, "a": amount, "b": bank},
        )


#: Outlets with Today records. Woodlands is granted to manager B but has none: the
#: honest empty state.
OUTLETS_WITH_RECORDS = ("tampines", "jurong-east")


def export_today() -> dict[str, Any]:
    """Today and evidence from the DM-03 synthetic builder, as plain JSON.

    Runs where ``preview_datamatic`` exists (the build workspace). The test image never
    contains the preview harness, so the run directory carries this file into the test
    container instead (read-only), keeping DM-03's rule that no image holds the harness.
    """
    from preview_datamatic.fixtures import built

    days: dict[str, Any] = {}
    for outlet in OUTLETS_WITH_RECORDS:
        day = built(outlet)
        ref = day.today.snapshot
        assert ref is not None
        days[outlet] = {
            "snapshot_id": ref.snapshot_id,
            "revision": ref.revision,
            "published_at": ref.published_at.isoformat(),
            "trading_date": day.today.scope.trading_date.isoformat(),
            "today": day.today.model_dump(mode="json"),
            "evidence": {k: v.model_dump(mode="json") for k, v in day.evidence.items()},
        }
    return days


#: Read at import: the active tests clear every DATAMATIC_* variable before each test.
SEED_TODAY = os.environ.get("DATAMATIC_SEED_TODAY")


def today_days() -> dict[str, Any]:
    """The exported days: from ``DATAMATIC_SEED_TODAY`` in the container, else built here."""
    path = SEED_TODAY
    if path:
        loaded: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
        return loaded
    return export_today()


def seed_today(
    conn: Connection, nodes: Mapping[str, uuid.UUID], days: Mapping[str, Any]
) -> dict[str, str]:
    """Today and evidence rows. Returns outlet → snapshot id."""
    snapshots: dict[str, str] = {}
    for outlet, day in days.items():
        conn.execute(
            text(
                "INSERT INTO datamatic.today_snapshot (snapshot_id, outlet_node_id, trading_date,"
                " revision, published_at, current, today) VALUES (:s, :o, CAST(:d AS date), :r,"
                " CAST(:p AS timestamptz), true, CAST(:t AS jsonb))"
            ),
            {
                "s": day["snapshot_id"],
                "o": nodes[f"outlet:{outlet}"],
                "d": day["trading_date"],
                "r": day["revision"],
                "p": day["published_at"],
                "t": json.dumps(day["today"]),
            },
        )
        for subject, document in day["evidence"].items():
            conn.execute(
                text(
                    "INSERT INTO datamatic.today_evidence (snapshot_id, outlet_node_id, subject,"
                    " document) VALUES (:s, :o, :j, CAST(:d AS jsonb))"
                ),
                {
                    "s": day["snapshot_id"],
                    "o": nodes[f"outlet:{outlet}"],
                    "j": subject,
                    "d": json.dumps(document),
                },
            )
        snapshots[outlet] = day["snapshot_id"]
    return snapshots


def seed_all(
    conn: Connection, *, issuer: str | None = None, subjects: Mapping[str, str] | None = None
) -> dict[str, Any]:
    nodes = seed_org(conn)
    people = seed_people(conn, nodes, issuer=issuer, subjects=subjects)
    seed_suppliers(conn, nodes)
    snapshots = seed_today(conn, nodes, today_days())
    return {"nodes": nodes, "people": people, "snapshots": snapshots}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests_datamatic.identity_seed")
    sub = parser.add_subparsers(dest="command", required=True)
    export = sub.add_parser("export-today", help="host: write the synthetic Today records")
    export.add_argument("--out", type=Path, required=True)
    seed = sub.add_parser("seed", help="test container: seed the run's database")
    seed.add_argument("--issuer", required=True)
    seed.add_argument("--subjects", type=Path, required=True)
    seed.add_argument("--mode", choices=["identity", "onboarding"], default="identity")
    fixtures = sub.add_parser("fixtures", help="test container: DM-05 fixtures after setup")
    fixtures.add_argument("what", choices=["samples", "today"])
    expire = sub.add_parser("expire-credential", help="test container: DM-05 expiry")
    expire.add_argument("--label", required=True)
    args = parser.parse_args(argv)
    if args.command == "export-today":
        args.out.write_text(json.dumps(export_today(), sort_keys=True), encoding="utf-8")
        print(json.dumps({"wrote": args.out.name, "outlets": list(OUTLETS_WITH_RECORDS)}))
        return 0
    from tests_datamatic.db.conftest import MIGRATOR_ROLE, engine

    if args.command in ("fixtures", "expire-credential"):
        eng = engine(MIGRATOR_ROLE)
        try:
            with eng.begin() as conn:
                if args.command == "expire-credential":
                    result: dict[str, Any] = {"expired": expire_credential(conn, args.label)}
                elif args.what == "samples":
                    result = {"source_lines": seed_samples(conn)}
                else:
                    result = {"snapshots": seed_onboarded_today(conn)}
        finally:
            eng.dispose()
        print(json.dumps(result, sort_keys=True))
        return 0

    subjects = json.loads(args.subjects.read_text(encoding="utf-8"))
    known = set(PEOPLE) | set(ONBOARDING_PEOPLE) | {DESIGNATED}
    if not set(subjects) <= known:
        raise SystemExit("unknown synthetic person in the subject map")
    # Each mode links only its own people; the designated administrator is never seeded.
    mode_people = PEOPLE if args.mode == "identity" else ONBOARDING_PEOPLE
    subjects = {k: v for k, v in subjects.items() if k in mode_people}

    eng = engine(MIGRATOR_ROLE)
    try:
        with eng.begin() as conn:
            if conn.execute(text("SELECT count(*) FROM datamatic.employee")).scalar_one():
                raise SystemExit("this run's database is already seeded")
            if args.mode == "onboarding":
                done = seed_onboarding(conn, issuer=args.issuer, subjects=subjects)
                out = {"people": done["people"], "snapshots": {}}
            else:
                out = seed_all(conn, issuer=args.issuer, subjects=subjects)
    finally:
        eng.dispose()
    print(
        json.dumps(
            {
                "seeded_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "people": {name: str(i) for name, i in out["people"].items()},
                "snapshots": out["snapshots"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
