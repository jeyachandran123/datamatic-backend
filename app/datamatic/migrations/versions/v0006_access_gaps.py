"""First roles, live outlet ownership and bounded people lookups.

Revision ID: 0006_access_gaps
Revises: 0005_accountable_owner

DM-05A section 05A.0, additive to 0005.

* **First role.** Datamatic holds no independently verified assignment for someone without live
  access (there is no HR source yet), so a delegated administrator can no longer find, view or
  change such a person: ``assignee_pool`` returns only people with live access somewhere the
  caller may administer. The first role comes from a company administrator, who has the
  directory. Expired access does not count, and nothing tells the caller that someone was
  hidden: no name, count, label or different refusal.
* **No way round it.** ``change_grants`` and ``employee_grants`` (the DM-04 routes, by employee
  ID) now ask ``may_see_person`` like ``change_access`` does, and answer for a hidden person
  exactly as for an unknown ID, expired grants included. Someone who administers nothing is
  told ``not_permitted`` before any lookup, so they cannot learn whether an ID exists.
* **Bounded, audited lookups.** Each purpose allows 60 searches a minute per person
  (``rate_limited`` after that) and writes one audit row per search: who, which purpose, where
  and whether anything was typed. The search text is never stored.
* **Outlet ownership is re-evaluated whenever it is read.** ``org_owner_state`` answers
  ``owner_review`` when the owner is active but no longer has live access covering the record
  (revoked, expired or transferred), without waiting for a write. Activation waits for a new
  owner; nothing is reassigned and history is kept.
* **One connection rule.** ``connection_gate_verdict`` holds the whole decision, optionally for
  one outlet: the connection's owner and the outlet's owner are checked separately.
  ``connection_use_gate`` (what an employee may ask) and the workflow path (0007) both use it.
"""

from __future__ import annotations

from alembic import op

from app.datamatic.migrations.versions import v0002_identity as v2
from app.datamatic.migrations.versions import v0003_onboarding as v3
from app.datamatic.migrations.versions import v0004_owner_picker as v4
from app.datamatic.migrations.versions import v0005_accountable_owner as v5

revision = "0006_access_gaps"
down_revision = "0005_accountable_owner"
branch_labels = None
depends_on = None

RUNTIME = "datamatic_runtime"

#: Searches allowed per person, purpose and minute.
LOOKUPS_PER_MINUTE = 60

TABLES = """
-- How many searches one person made for one purpose in the current minute. Never what they
-- searched for.
CREATE TABLE datamatic.lookup_use (
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    purpose text NOT NULL CHECK (purpose IN ('access_assignee', 'outlet_owner',
        'connection_owner')),
    window_start timestamptz NOT NULL DEFAULT now(),
    used integer NOT NULL DEFAULT 1 CHECK (used >= 1),
    PRIMARY KEY (employee_id, purpose)
);
ALTER TABLE datamatic.lookup_use ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON datamatic.lookup_use FROM PUBLIC, datamatic_runtime;
"""

FUNCTIONS = (
    r"""
-- ── bounded, audited people lookups ─────────────────────────────────────────────────

CREATE FUNCTION datamatic.lookup_note(p_purpose text, p_scope uuid, p_query text) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    n integer;
BEGIN
    INSERT INTO datamatic.lookup_use AS u (employee_id, purpose) VALUES (actor, p_purpose)
    ON CONFLICT (employee_id, purpose) DO UPDATE SET
        used = CASE WHEN u.window_start <= now() - interval '1 minute' THEN 1
            ELSE u.used + 1 END,
        window_start = CASE WHEN u.window_start <= now() - interval '1 minute' THEN now()
            ELSE u.window_start END
    RETURNING used INTO n;
    IF n > {limit} THEN
        PERFORM datamatic.fail('rate_limited', '54000');
    END IF;
    -- The text itself is never written: only whether anything was typed.
    PERFORM datamatic.audit_write(actor, 'employee', 'people.lookup', 'employee', p_scope, NULL,
        p_purpose, 'allowed', NULL,
        jsonb_build_object('typed', length(btrim(coalesce(p_query, ''))) > 0));
END
$$;

-- Who the caller may administer access for without the directory: active employees (never the
-- caller) with live access somewhere the caller may administer grants. Someone with no live
-- access there, including no access anywhere, is not found: their first role comes from a
-- company administrator.
CREATE OR REPLACE FUNCTION datamatic.assignee_pool()
RETURNS TABLE (employee_id uuid, display_name text, place text, is_administrator boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT e.id, e.display_name,
        (SELECT n.name FROM datamatic.access_grant g
            JOIN datamatic.scope_node n ON n.id = g.scope_node_id
            WHERE g.employee_id = e.id AND {live}
              AND datamatic.may('access.grants.manage', g.scope_node_id)
            ORDER BY array_position({kinds}, n.kind), n.name LIMIT 1),
        EXISTS (SELECT 1 FROM datamatic.access_grant g WHERE g.employee_id = e.id
            AND datamatic.is_admin_capability(g.capability) AND {live}
            AND g.scope_node_id = datamatic.company_node())
    FROM datamatic.employee e
    WHERE e.kind = 'employee' AND e.status = 'active'
      AND e.id <> datamatic.current_employee()
      AND datamatic.holds_anywhere('access.grants.manage')
      AND EXISTS (SELECT 1 FROM datamatic.access_grant g WHERE g.employee_id = e.id
          AND {live} AND datamatic.may('access.grants.manage', g.scope_node_id))
$$;

CREATE OR REPLACE FUNCTION datamatic.access_assignees(p_query text, p_limit integer)
RETURNS TABLE (selection_id text, display_name text, label text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    q text := lower(btrim(coalesce(p_query, '')));
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF NOT datamatic.holds_anywhere('access.grants.manage') THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 25 OR length(q) > 60 THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    PERFORM datamatic.lookup_note('access_assignee', NULL, q);
    RETURN QUERY
    WITH pool AS (
        -- The scope rule comes first: the search, the duplicate-name labels, the order and
        -- the limit only ever see people the caller administers.
        SELECT a.employee_id AS id, a.display_name AS name, a.place AS place,
            datamatic.selection_token('ga', a.employee_id, 'grant_assignee') AS sel
        FROM datamatic.assignee_pool() a
        WHERE q = '' OR strpos(lower(a.display_name), q) > 0
    ), named AS (
        SELECT pool.*,
            count(*) OVER (PARTITION BY lower(pool.name)) AS same_name,
            count(*) OVER (PARTITION BY lower(pool.name), pool.place) AS same_place,
            row_number() OVER (PARTITION BY lower(pool.name), pool.place ORDER BY pool.id) AS nth
        FROM pool
    )
    SELECT n.sel, n.name,
        CASE WHEN n.same_name = 1 THEN NULL
            WHEN n.same_place = 1 THEN n.place
            ELSE n.place || ' · ' || n.nth END
    FROM named n
    ORDER BY lower(n.name), n.place, n.nth
    LIMIT p_limit + 1;
END
$$;

-- ── outlet and project ownership, evaluated when it is read ─────────────────────────────

CREATE OR REPLACE FUNCTION datamatic.org_owner_state(p_node uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN n.kind NOT IN ('outlet', 'project') THEN 'not_required'
        WHEN o.id IS NULL THEN 'missing'
        WHEN e.status <> 'active' THEN 'owner_inactive'
        -- Active, but their live access no longer covers this record: revoked, expired or
        -- moved elsewhere. They stay on record until an authorised person chooses another.
        WHEN NOT EXISTS (SELECT 1 FROM datamatic.org_owner_pool(n.id) p
            WHERE p.employee_id = o.employee_id) THEN 'owner_review'
        ELSE 'assigned' END
    FROM datamatic.scope_node n
    LEFT JOIN datamatic.scope_owner o ON o.node_id = n.id AND o.ended_at IS NULL
    LEFT JOIN datamatic.employee e ON e.id = o.employee_id
    WHERE n.id = p_node
$$;

-- ── one connection rule ───────────────────────────────────────────────────────────────

-- Whether this operation may use this connection now, and for which outlet when one is
-- named. Two owners answer for two things, so each is checked on its own: the connection's
-- owner for the account, the outlet's owner for the outlet. Never called directly.
CREATE FUNCTION datamatic.connection_gate_verdict(p_id uuid, p_operation text, p_outlet uuid)
RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    c datamatic.connection;
    owner_state text;
BEGIN
    SELECT * INTO c FROM datamatic.connection WHERE id = p_id;
    IF c.id IS NULL THEN
        RETURN 'connection_unknown';
    END IF;
    IF c.state = 'revoked' THEN
        RETURN 'connection_revoked';
    END IF;
    IF c.state = 'disabled' THEN
        RETURN 'connection_disabled';
    END IF;
    owner_state := datamatic.connection_owner_state(c.id);
    IF owner_state = 'missing' THEN
        RETURN 'owner_required';
    END IF;
    IF owner_state <> 'eligible' THEN
        RETURN 'owner_review';
    END IF;
    IF c.state <> 'ready_local' THEN
        RETURN 'not_ready';
    END IF;
    IF c.authorised_until IS NOT NULL AND c.authorised_until <= now() THEN
        RETURN 'authorisation_expired';
    END IF;
    IF p_operation IS NULL OR NOT (p_operation = ANY (c.allowed_operations)) THEN
        RETURN 'operation_not_allowed';
    END IF;
    IF p_outlet IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM datamatic.connection_scope s
            WHERE s.connection_id = c.id AND s.node_id = p_outlet) THEN
            RETURN 'outlet_not_routed';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM datamatic.scope_node n
            WHERE n.id = p_outlet AND n.kind = 'outlet' AND n.status = 'active') THEN
            RETURN 'outlet_inactive';
        END IF;
        owner_state := datamatic.org_owner_state(p_outlet);
        IF owner_state = 'missing' THEN
            RETURN 'outlet_owner_required';
        END IF;
        IF owner_state <> 'assigned' THEN
            RETURN 'outlet_owner_review';
        END IF;
    END IF;
    RETURN 'usable_local';
END
$$;

CREATE OR REPLACE FUNCTION datamatic.connection_use_gate(p_id uuid, p_operation text)
RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    c datamatic.connection;
BEGIN
    IF datamatic.current_employee() IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT * INTO c FROM datamatic.connection WHERE id = p_id;
    IF c.id IS NULL
        OR NOT datamatic.may(datamatic.connection_capability(c.provider), c.account_node_id) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    RETURN datamatic.connection_gate_verdict(c.id, p_operation, NULL);
END
$$;
""".replace(
        "{live}", v4.LIVE
    )
    .replace("{kinds}", v5.KIND_ORDER)
    .replace("{limit}", str(LOOKUPS_PER_MINUTE))
)

_SOURCES = {"0002": v2.FUNCTIONS, "0003": v3.FUNCTIONS, "0004": v4.FUNCTIONS, "0005": v5.FUNCTIONS}


def definition(source: str, name: str) -> str:
    """The exact text of one function in an earlier revision, as ``CREATE OR REPLACE``."""
    text = _SOURCES[source]
    for head in (
        f"CREATE FUNCTION datamatic.{name}(",
        f"CREATE OR REPLACE FUNCTION datamatic.{name}(",
    ):
        if head in text:
            start = text.index(head)
            break
    else:  # pragma: no cover - guarded by the migration test
        raise KeyError(f"{name} not in {source}")
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    return text[start:end].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def _changed(source: str, name: str, *changes: tuple[str, str]) -> str:
    """An earlier definition with exact, single replacements: a drifted source fails here."""
    body = definition(source, name)
    for old, new in changes:
        if body.count(old) != 1:
            raise ValueError(f"{name} in {source} no longer matches")
        body = body.replace(old, new)
    return body


def variants() -> str:
    """Four earlier functions, each with one added rule."""
    volatile = ("LANGUAGE plpgsql STABLE", "LANGUAGE plpgsql VOLATILE")
    query = "    RETURN QUERY\n    WITH pool AS ("
    return "\n".join(
        (
            _changed(
                "0005",
                "org_owner_candidates",
                volatile,
                (query, f"    PERFORM datamatic.lookup_note('outlet_owner', node, q);\n{query}"),
            ),
            _changed(
                "0004",
                "connection_owner_candidates",
                volatile,
                (
                    query,
                    f"    PERFORM datamatic.lookup_note('connection_owner', parent, q);\n{query}",
                ),
            ),
            # By employee ID: a hidden person and an unknown ID get the same answer.
            _changed(
                "0002",
                "employee_grants",
                (
                    "WHERE g.employee_id = p_target AND g.revoked_at IS NULL",
                    "WHERE g.employee_id = p_target AND datamatic.may_see_person(p_target)"
                    " AND g.revoked_at IS NULL",
                ),
            ),
            _changed(
                "0002",
                "change_grants",
                (
                    "    SELECT kind INTO target_kind",
                    "    IF NOT datamatic.holds_anywhere('access.grants.manage') THEN\n"
                    "        PERFORM datamatic.fail('not_permitted', '42501');\n"
                    "    END IF;\n"
                    "    SELECT kind INTO target_kind",
                ),
                (
                    "    IF target_kind IS NULL THEN",
                    "    IF target_kind IS NULL OR (target_kind = 'employee'"
                    " AND NOT datamatic.may_see_person(p_target)) THEN",
                ),
            ),
        )
    )


#: Functions this revision creates. All internal: the runtime role reaches them only through
#: the functions that call them.
INTERNAL_FUNCTIONS = (
    "lookup_note(text, uuid, text)",
    "connection_gate_verdict(uuid, text, uuid)",
)

#: Functions redefined in place (same signature and result) and where their previous text is.
REDEFINED = (
    ("assignee_pool", "0005"),
    ("access_assignees", "0005"),
    ("org_owner_candidates", "0005"),
    ("connection_use_gate", "0005"),
    ("connection_owner_candidates", "0004"),
    ("org_owner_state", "0003"),
    ("change_grants", "0002"),
    ("employee_grants", "0002"),
)


def upgrade() -> None:
    internal = ", ".join(f"datamatic.{f}" for f in INTERNAL_FUNCTIONS)
    op.execute(TABLES)
    op.execute(FUNCTIONS)
    op.execute(variants())
    op.execute(f"REVOKE ALL ON FUNCTION {internal} FROM PUBLIC, {RUNTIME};")
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0006 access gaps)'")


def downgrade() -> None:
    op.execute("\n".join(definition(source, name) for name, source in REDEFINED))
    op.execute("DROP FUNCTION " + ", ".join(f"datamatic.{f}" for f in INTERNAL_FUNCTIONS) + ";")
    op.execute("DROP TABLE datamatic.lookup_use;")
    op.execute(
        "COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0005 accountable owner)'"
    )
