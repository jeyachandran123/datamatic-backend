"""Operator steps for the first administrator. Never run by the API; no web route reaches them.

``designate-admin`` names one exact issuer and subject, for a short time, as the person who
may claim an empty installation. It creates that person as a *pending* employee linked to
that identity. A pending employee can do nothing but set up: they hold no grant until the
claim, which is one database transaction (``datamatic.claim_installation``).

The command refuses, and changes nothing, when:

* the installation is already claimed or was upgraded from a populated database;
* the database already holds a company, business records or any live administrator grant;
* the subject is already linked to an employee (no promotion of an existing account);
* the time limit is outside 5 to 240 minutes.

A new designation replaces (revokes) any earlier unused one. ``revoke-designation`` revokes
the live one. Both run as the migration role under one advisory lock, write an audit record
with the actor ``system`` and print JSON without the subject (only a short hash of it).
"""

from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Connection, text

#: One lock for every operator step: two operators cannot designate concurrently.
LOCK_KEY = 0x44_4D_30_35  # "DM05"
MIN_MINUTES = 5
MAX_MINUTES = 240


class OperatorRefusal(Exception):
    """A refusal with a fixed code; the code is safe to print."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def subject_hint(issuer: str, subject: str) -> str:
    """A short, stable, non-reversible label for logs and the operator's terminal."""
    return hashlib.sha256(f"{issuer}\n{subject}".encode()).hexdigest()[:12]


def _populated(conn: Connection) -> str | None:
    checks = (
        ("already_installed", "SELECT EXISTS (SELECT 1 FROM datamatic.installation)"),
        (
            "company_exists",
            "SELECT EXISTS (SELECT 1 FROM datamatic.scope_node WHERE kind = 'company')",
        ),
        ("business_records", "SELECT EXISTS (SELECT 1 FROM datamatic.today_snapshot)"),
        (
            "administrator_exists",
            "SELECT EXISTS (SELECT 1 FROM datamatic.access_grant g"
            " WHERE datamatic.is_admin_capability(g.capability) AND g.revoked_at IS NULL)",
        ),
    )
    for code, sql in checks:
        if conn.execute(text(sql)).scalar_one():
            return code
    return None


def _valid_issuer(issuer: str) -> bool:
    """An exact https issuer URL with a host, no credentials, query or fragment."""
    if not 12 <= len(issuer) <= 300 or any(c.isspace() for c in issuer):
        return False
    try:
        parts = urlsplit(issuer)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and "@" not in parts.netloc
        and not parts.query
        and not parts.fragment
    )


def designate(
    conn: Connection, *, issuer: str, subject: str, display_name: str, minutes: int
) -> dict[str, Any]:
    """Designate one identity for a short time. ``conn`` is in a transaction (migrator)."""
    if not MIN_MINUTES <= minutes <= MAX_MINUTES:
        raise OperatorRefusal("ttl_out_of_range")
    if not _valid_issuer(issuer):
        raise OperatorRefusal("invalid_issuer")
    if not 1 <= len(subject) <= 200 or not 1 <= len(display_name) <= 120:
        raise OperatorRefusal("invalid_request")
    conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
    reason = _populated(conn)
    if reason:
        raise OperatorRefusal(reason)
    linked = conn.execute(
        text(
            "SELECT e.status FROM datamatic.identity_link l"
            " JOIN datamatic.employee e ON e.id = l.employee_id"
            " WHERE l.issuer = :i AND l.subject = :s"
        ),
        {"i": issuer, "s": subject},
    ).first()
    if linked is not None and linked.status != "pending":
        raise OperatorRefusal("subject_already_linked")
    revoked = _revoke_live(conn, reason="replaced")
    employee: Any
    if linked is None:
        employee = conn.execute(
            text(
                "INSERT INTO datamatic.employee (kind, display_name, role_label, status)"
                " VALUES ('employee', :d, 'First administrator (pending)', 'pending')"
                " RETURNING id"
            ),
            {"d": display_name},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO datamatic.identity_link (issuer, subject, employee_id)"
                " VALUES (:i, :s, :e)"
            ),
            {"i": issuer, "s": subject, "e": employee},
        )
    else:
        employee = conn.execute(
            text(
                "SELECT l.employee_id FROM datamatic.identity_link l"
                " WHERE l.issuer = :i AND l.subject = :s"
            ),
            {"i": issuer, "s": subject},
        ).scalar_one()
    row = conn.execute(
        text(
            "INSERT INTO datamatic.admin_designation (issuer, subject, employee_id, expires_at)"
            " VALUES (:i, :s, :e, now() + make_interval(mins => :m))"
            " RETURNING id, expires_at"
        ),
        {"i": issuer, "s": subject, "e": employee, "m": minutes},
    ).one()
    _audit(conn, "setup.designate", row.id, "first_administrator_designated")
    return {
        "designation": str(row.id),
        "subject_hint": subject_hint(issuer, subject),
        "expires_at": row.expires_at.isoformat(timespec="seconds"),
        "replaced": revoked,
    }


def revoke(conn: Connection) -> dict[str, Any]:
    conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
    revoked = _revoke_live(conn, reason="operator_revoked")
    return {"revoked": revoked}


def _revoke_live(conn: Connection, *, reason: str) -> int:
    rows = conn.execute(
        text(
            "UPDATE datamatic.admin_designation SET revoked_at = now()"
            " WHERE consumed_at IS NULL AND revoked_at IS NULL RETURNING id, employee_id"
        )
    ).all()
    for row in rows:
        # Any setup session that designation allowed ends now, not at its own expiry.
        conn.execute(
            text(
                "UPDATE datamatic.session SET revoked_at = now(), revoke_reason = 'admin'"
                " WHERE employee_id = :e AND purpose = 'setup' AND revoked_at IS NULL"
            ),
            {"e": row.employee_id},
        )
        _audit(conn, "setup.designation_revoke", row.id, reason)
    return len(rows)


def _audit(conn: Connection, action: str, target: Any, reason: str) -> None:
    conn.execute(
        text(
            "SELECT datamatic.audit_write(NULL, 'system', :a, 'designation', NULL, :t, :r,"
            " 'changed', NULL, '{}'::jsonb)"
        ),
        {"a": action, "t": target, "r": reason},
    )
