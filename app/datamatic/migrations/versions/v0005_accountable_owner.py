"""Accountable owners and purpose-bound people lookups.

Revision ID: 0005_accountable_owner
Revises: 0004_owner_picker

DM-05R final corrections, additive to 0004.

* **An operational connection always has an eligible owner.** ``connection_owner_state``
  answers ``eligible``, ``missing`` or ``review`` (assigned but no longer active, or their live
  access no longer covers the whole scope). Only ``eligible`` lets a local check start, a
  delayed result be applied, a disabled connection be enabled or the use gate answer
  ``usable_local``. A connection without one may exist only as a draft, a record that needs
  mapping, a disabled record or a revoked one. Clearing an owner never restores readiness: the
  edit already returns the record to draft and the next check is refused.
* **Readiness that is no longer true is not shown as ready.** ``connections_list`` and
  ``setup_counts`` report a ``ready_local`` record whose owner is not eligible as
  ``owner_required``. Revoking the owner's grant resets such a record to draft at once (new
  revision, so a check still in flight goes stale) and audits it. Expiry needs no event: every
  gate reads the owner's state when it is asked.
* **The use gate.** ``connection_use_gate`` is the one question an operational path asks before
  using a connection. No such path exists before the provider adapters (DM-05B/C); the gate
  exists so they have one rule to call.
* **The directory.** ``organisation.manage`` and ``access.grants.manage`` no longer open the
  people directory. Only company-scoped ``access.employees.manage`` does; everyone else sees
  their own row.
* **Outlet owners** are chosen from ``org_owner_candidates``: active employees whose live access
  covers the outlet or project, as ``oo_`` selection IDs bound to the session and the record.
  ``org_assign_owner`` takes a selection ID instead of an employee ID and refuses anything else
  with ``owner_not_eligible``.
* **Delegated grant administration** finds people with ``access_assignees``: active employees
  (never the caller) who hold live access somewhere the caller may administer grants, plus,
  only by a search of three or more characters, active employees with no live access at all.
  Out-of-scope people are not returned, counted or matched. IDs are ``ga_`` selections bound
  to the session and that purpose; ``employee_access`` and ``change_access`` refuse a person
  the caller can neither read in the directory nor find this way.
* Selection IDs from one purpose name nobody in another: the purpose is part of what is hashed.
"""

from __future__ import annotations

from alembic import op

from app.datamatic.migrations.versions import v0003_onboarding as v3
from app.datamatic.migrations.versions import v0004_owner_picker as v4

revision = "0005_accountable_owner"
down_revision = "0004_owner_picker"
branch_labels = None
depends_on = None

RUNTIME = "datamatic_runtime"

LIVE = v4.LIVE

KIND_ORDER = "ARRAY['outlet', 'kitchen', 'project', 'brand', 'legal_entity', 'market', 'company']"

FUNCTIONS = r"""
-- ── the directory: people administration only ──────────────────────────────────────

CREATE OR REPLACE FUNCTION datamatic.may_read_directory() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    -- Managing the organisation or delegated grants is not a reason to read everyone: the
    -- purpose-bound lookups below answer those questions within their own scope.
    SELECT datamatic.may('access.employees.manage', datamatic.company_node())
$$;

-- A selection ID for one purpose: keyed hash of the purpose, the session, the person and what
-- the purpose binds it to. The runtime role never sees the key.
CREATE FUNCTION datamatic.selection_token(p_purpose text, p_employee uuid, p_binding text)
RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT p_purpose || '_' || left(encode(sha256(k.secret || sha256(k.secret || convert_to(
        p_purpose || '|' || encode(datamatic.session_hash(), 'hex') || '|' || p_employee::text
        || '|' || p_binding, 'UTF8'))), 'hex'), 40)
    FROM datamatic.owner_selection_key k
    WHERE datamatic.session_hash() IS NOT NULL
$$;

-- ── connection owners: one rule ──────────────────────────────────────────────────────

CREATE FUNCTION datamatic.connection_owner_state(p_connection uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT CASE WHEN c.owner_id IS NULL THEN 'missing'
        WHEN EXISTS (
            SELECT 1 FROM datamatic.owner_pool(c.parent_node_id, ARRAY(
                SELECT s.node_id FROM datamatic.connection_scope s
                WHERE s.connection_id = c.id)) o
            WHERE o.employee_id = c.owner_id) THEN 'eligible'
        ELSE 'review' END
    FROM datamatic.connection c WHERE c.id = p_connection
$$;

CREATE OR REPLACE FUNCTION datamatic.connection_owner_ok(p_connection uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    -- No owner is not an acceptable owner.
    SELECT datamatic.connection_owner_state(p_connection) = 'eligible'
$$;

-- Refuses unless the connection has an eligible owner: one code for none, one for review.
CREATE FUNCTION datamatic.connection_require_owner(p_connection uuid) RETURNS void
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    owner_state text := datamatic.connection_owner_state(p_connection);
BEGIN
    IF owner_state IS DISTINCT FROM 'eligible' THEN
        PERFORM datamatic.fail(CASE WHEN owner_state = 'missing' THEN 'owner_required'
            ELSE 'owner_review' END, '55000');
    END IF;
END
$$;

CREATE OR REPLACE FUNCTION datamatic.connection_set_state(p_id uuid,
    p_expected_revision integer, p_state text, p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    c datamatic.connection;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    c := datamatic.connection_locked(p_id, p_expected_revision);
    IF p_state NOT IN ('disabled', 'enabled', 'revoked')
        OR (p_state = 'enabled' AND c.state <> 'disabled') THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    IF p_state = 'enabled' THEN
        PERFORM datamatic.connection_require_owner(c.id);
    END IF;
    IF p_state = 'revoked' THEN
        -- Immediate: the binding ends, the credential reference is detached, and the new
        -- revision makes any result still in flight for the old one stale.
        UPDATE datamatic.connection SET state = 'revoked', credential_ref_id = NULL,
            authorised_until = NULL, failure_reason = 'revoked', revision = revision + 1,
            updated_at = now() WHERE id = c.id;
        UPDATE datamatic.connection_check SET finished_at = now(), outcome = 'stale'
            WHERE connection_id = c.id AND finished_at IS NULL;
    ELSIF p_state = 'disabled' THEN
        UPDATE datamatic.connection SET state = 'disabled', revision = revision + 1,
            updated_at = now() WHERE id = c.id;
    ELSE
        UPDATE datamatic.connection SET state = CASE WHEN datamatic.connection_scope_ready(c.id)
            THEN 'draft' ELSE 'needs_mapping' END, revision = revision + 1, updated_at = now()
            WHERE id = c.id;
    END IF;
    PERFORM datamatic.audit_write(actor, 'employee', 'connection.state', 'connection',
        c.account_node_id, c.id, p_reason, 'changed', p_correlation,
        jsonb_build_object('state', p_state, 'revision', c.revision + 1));
    RETURN c.revision + 1;
END
$$;

CREATE OR REPLACE FUNCTION datamatic.connection_check_start(p_id uuid, p_correlation text)
RETURNS TABLE (check_id uuid, check_revision integer, handle text, store text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    c datamatic.connection;
    r datamatic.credential_reference;
    new_id uuid;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    c := datamatic.connection_locked(p_id, NULL);
    IF c.state IN ('disabled', 'needs_mapping') THEN
        PERFORM datamatic.fail('not_ready_for_check', '55000');
    END IF;
    PERFORM datamatic.connection_require_owner(c.id);
    SELECT * INTO r FROM datamatic.credential_reference WHERE id = c.credential_ref_id
        AND revoked_at IS NULL;
    IF r.id IS NULL THEN
        PERFORM datamatic.fail('credential_missing', '55000');
    END IF;
    INSERT INTO datamatic.connection_check (connection_id, revision, started_by)
        VALUES (c.id, c.revision, actor) RETURNING id INTO new_id;
    PERFORM datamatic.audit_write(actor, 'employee', 'connection.check.start', 'connection',
        c.account_node_id, c.id, 'local_check', 'allowed', p_correlation,
        jsonb_build_object('revision', c.revision));
    RETURN QUERY SELECT new_id, c.revision, r.handle, r.store;
END
$$;

CREATE OR REPLACE FUNCTION datamatic.connection_check_finish(p_check uuid, p_outcome text,
    p_valid_until timestamptz, p_accounts text[], p_correlation text)
RETURNS TABLE (outcome text, state text, connection_revision integer)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    k datamatic.connection_check;
    c datamatic.connection;
    acct text;
    next_state text;
    owner_state text;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF p_outcome NOT IN ('ok', 'expired', 'failed', 'unavailable') THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    SELECT * INTO k FROM datamatic.connection_check WHERE id = p_check FOR UPDATE;
    IF k.id IS NULL OR k.started_by <> actor THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    SELECT * INTO c FROM datamatic.connection WHERE id = k.connection_id FOR UPDATE;
    -- Access is rechecked when the result arrives, not only when the check started.
    IF NOT datamatic.may(datamatic.connection_capability(c.provider), c.account_node_id) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF k.finished_at IS NOT NULL OR c.revision <> k.revision
        OR c.state IN ('revoked', 'disabled') THEN
        -- A result for an older revision (or after revocation) changes nothing.
        UPDATE datamatic.connection_check SET finished_at = coalesce(finished_at, now()),
            outcome = 'stale' WHERE id = k.id;
        PERFORM datamatic.audit_write(actor, 'employee', 'connection.check.finish',
            'connection', c.account_node_id, c.id, 'stale_result', 'denied', p_correlation,
            jsonb_build_object('check_revision', k.revision, 'revision', c.revision));
        RETURN QUERY SELECT 'stale'::text, c.state, c.revision;
        RETURN;
    END IF;
    -- So is the owner: one whose access lapsed while the check ran makes the result moot.
    -- Nothing is applied, and the record keeps its state (never ready without an owner).
    owner_state := datamatic.connection_owner_state(c.id);
    IF owner_state <> 'eligible' THEN
        UPDATE datamatic.connection_check SET finished_at = now(), outcome = 'stale'
            WHERE id = k.id;
        PERFORM datamatic.audit_write(actor, 'employee', 'connection.check.finish',
            'connection', c.account_node_id, c.id, 'owner_required', 'denied', p_correlation,
            jsonb_build_object('check_revision', k.revision, 'owner', owner_state));
        RETURN QUERY SELECT 'owner_required'::text, c.state, c.revision;
        RETURN;
    END IF;
    next_state := CASE p_outcome
        WHEN 'ok' THEN CASE WHEN datamatic.connection_scope_ready(c.id) THEN 'ready_local'
            ELSE 'needs_mapping' END
        WHEN 'expired' THEN 'needs_reauth'
        ELSE c.state END;
    UPDATE datamatic.connection SET state = next_state,
        authorised_until = CASE WHEN p_outcome = 'ok' THEN p_valid_until
            ELSE authorised_until END,
        last_verified_at = CASE WHEN p_outcome = 'ok' THEN now() ELSE last_verified_at END,
        failure_reason = CASE WHEN p_outcome = 'ok' THEN NULL
            WHEN p_outcome = 'expired' THEN 'authorisation_expired'
            WHEN p_outcome = 'unavailable' THEN 'credential_store_unavailable'
            ELSE 'local_check_failed' END,
        revision = revision + 1, updated_at = now() WHERE id = c.id;
    UPDATE datamatic.connection_check SET finished_at = now(), outcome = p_outcome
        WHERE id = k.id;
    -- Accounts the credential reaches that nobody registered go to review, never to an outlet.
    FOREACH acct IN ARRAY coalesce(p_accounts, '{}') LOOP
        IF acct <> c.provider_account_id AND NOT EXISTS (SELECT 1 FROM datamatic.connection x
            WHERE x.provider = c.provider AND x.provider_account_id = acct
              AND x.state <> 'revoked') THEN
            INSERT INTO datamatic.connection_review (provider, provider_account_id, found_via,
                reason, scope_id) VALUES (c.provider, acct, c.id, 'unknown_account',
                c.parent_node_id) ON CONFLICT DO NOTHING;
        END IF;
    END LOOP;
    PERFORM datamatic.audit_write(actor, 'employee', 'connection.check.finish', 'connection',
        c.account_node_id, c.id, 'local_check', 'changed', p_correlation,
        jsonb_build_object('outcome', p_outcome, 'state', next_state));
    RETURN QUERY SELECT p_outcome, next_state, c.revision + 1;
END
$$;

-- What an operational path asks before it uses a connection. ``usable_local`` means every
-- local gate passed; live provider operations still arrive with the adapters (DM-05B/C).
CREATE FUNCTION datamatic.connection_use_gate(p_id uuid, p_operation text) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    c datamatic.connection;
    owner_state text;
BEGIN
    IF datamatic.current_employee() IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT * INTO c FROM datamatic.connection WHERE id = p_id;
    IF c.id IS NULL
        OR NOT datamatic.may(datamatic.connection_capability(c.provider), c.account_node_id) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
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
    RETURN 'usable_local';
END
$$;

-- ── the registry: readiness that is no longer true is not shown as ready ───────────────

CREATE FUNCTION datamatic.connections_list()
RETURNS TABLE (connection_id uuid, provider text, provider_account_id text,
    display_name text, parent_kind text, parent_key text, owner_name text,
    owner_state text, allowed_operations text[], routing text, outlets text[],
    route_keys text[], state text, effective_state text, revision integer,
    credential_label text, authorised_until timestamptz, last_verified_at timestamptz,
    last_sync_at timestamptz, provider_verified_at timestamptz, failure_reason text,
    updated_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT c.id, c.provider, c.provider_account_id, c.display_name, p.kind, p.key,
        o.display_name,
        CASE WHEN c.state = 'revoked' THEN 'not_required' ELSE w.owner_state END,
        c.allowed_operations, c.routing,
        coalesce((SELECT array_agg(n.key ORDER BY n.key) FROM datamatic.connection_scope s
            JOIN datamatic.scope_node n ON n.id = s.node_id WHERE s.connection_id = c.id), '{}'),
        coalesce((SELECT array_agg(coalesce(s.route_key, '') ORDER BY n.key)
            FROM datamatic.connection_scope s JOIN datamatic.scope_node n ON n.id = s.node_id
            WHERE s.connection_id = c.id), '{}'),
        c.state,
        CASE WHEN c.state = 'ready_local' AND w.owner_state <> 'eligible' THEN 'owner_required'
            WHEN c.state = 'ready_local' AND c.authorised_until IS NOT NULL
            AND c.authorised_until <= now() THEN 'needs_reauth' ELSE c.state END,
        c.revision, r.label, c.authorised_until, c.last_verified_at, c.last_sync_at,
        c.provider_verified_at,
        CASE WHEN c.state = 'ready_local' AND w.owner_state <> 'eligible' THEN NULL
            WHEN c.state = 'ready_local' AND c.authorised_until IS NOT NULL
            AND c.authorised_until <= now() THEN 'authorisation_expired'
            ELSE c.failure_reason END,
        c.updated_at
    FROM datamatic.connection c
    JOIN datamatic.scope_node p ON p.id = c.parent_node_id
    CROSS JOIN LATERAL (SELECT datamatic.connection_owner_state(c.id) AS owner_state) w
    LEFT JOIN datamatic.employee o ON o.id = c.owner_id
    LEFT JOIN datamatic.credential_reference r ON r.id = c.credential_ref_id
    WHERE datamatic.may(datamatic.connection_capability(c.provider), c.account_node_id)
    ORDER BY c.state = 'revoked', c.provider, c.display_name
$$;

CREATE OR REPLACE FUNCTION datamatic.setup_counts()
RETURNS TABLE (item text, value integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT 'connections_' || CASE WHEN c.state = 'ready_local'
            AND datamatic.connection_owner_state(c.id) <> 'eligible' THEN 'owner_required'
            ELSE c.state END, count(*)::integer FROM datamatic.connection c
    WHERE datamatic.may('access.employees.manage', datamatic.company_node())
    GROUP BY 1
    UNION ALL
    SELECT 'capability_' || replace(g.capability, '.', '_'), count(DISTINCT g.employee_id)::integer
    FROM datamatic.access_grant g JOIN datamatic.employee e ON e.id = g.employee_id
    WHERE datamatic.may('access.employees.manage', datamatic.company_node())
      AND g.revoked_at IS NULL AND g.valid_from <= now()
      AND (g.valid_until IS NULL OR now() < g.valid_until) AND e.status = 'active'
      AND g.capability IN ('whatsapp.connection.manage', 'mail.mailbox.manage',
        'instagram.account.manage', 'social.source.manage', 'mapping.review',
        'mapping.metadata.read', 'mapping.reconcile.view', 'access.administrators.manage', 'organisation.manage')
    GROUP BY g.capability
$$;

-- ── outlet and project owners: a purpose-bound picker ──────────────────────────────────

-- Active employees whose live access covers the record. ``place`` is the most specific node of
-- that access (the duplicate-name label).
CREATE FUNCTION datamatic.org_owner_pool(p_node uuid)
RETURNS TABLE (employee_id uuid, display_name text, place text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT e.id, e.display_name,
        (SELECT n.name FROM datamatic.access_grant g
            JOIN datamatic.scope_node n ON n.id = g.scope_node_id
            WHERE g.employee_id = e.id AND {live} AND datamatic.covers(g.scope_node_id, p_node)
            ORDER BY array_position({kinds}, n.kind), n.name LIMIT 1)
    FROM datamatic.employee e
    WHERE e.kind = 'employee' AND e.status = 'active'
      AND EXISTS (SELECT 1 FROM datamatic.access_grant g
          WHERE g.employee_id = e.id AND {live} AND datamatic.covers(g.scope_node_id, p_node))
$$;

CREATE FUNCTION datamatic.org_owner_candidates(p_kind text, p_key text, p_query text,
    p_limit integer)
RETURNS TABLE (selection_id text, display_name text, label text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    node uuid;
    q text := lower(btrim(coalesce(p_query, '')));
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT id INTO node FROM datamatic.scope_node
        WHERE kind = p_kind AND key = p_key AND kind IN ('outlet', 'project');
    IF node IS NULL OR NOT datamatic.may('organisation.manage', node) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 25 OR length(q) > 60 THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    RETURN QUERY
    WITH pool AS (
        SELECT o.employee_id AS id, o.display_name AS name, coalesce(o.place, '') AS place,
            datamatic.selection_token('oo', o.employee_id, 'org_owner|' || node::text) AS sel
        FROM datamatic.org_owner_pool(node) o
        WHERE q = '' OR strpos(lower(o.display_name), q) > 0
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

CREATE FUNCTION datamatic.org_assign_owner(p_kind text, p_key text, p_expected_revision integer,
    p_owner_selection text, p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    n record;
    chosen uuid;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT * INTO n FROM datamatic.scope_node WHERE kind = p_kind AND key = p_key
        FOR NO KEY UPDATE;
    IF n.id IS NULL OR n.kind NOT IN ('outlet', 'project')
        OR NOT datamatic.may('organisation.manage', n.id) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF n.revision <> p_expected_revision THEN
        PERFORM datamatic.fail('stale', '40001');
    END IF;
    -- One refusal for every reason: unknown, out of scope, inactive, forged, from another
    -- session, record or purpose.
    IF p_owner_selection IS NULL OR p_owner_selection !~ '^oo_[0-9a-f]{40}$' THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    SELECT o.employee_id INTO chosen FROM datamatic.org_owner_pool(n.id) o
        WHERE datamatic.selection_token('oo', o.employee_id, 'org_owner|' || n.id::text)
            = p_owner_selection;
    IF chosen IS NULL THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    PERFORM 1 FROM datamatic.employee WHERE id = chosen AND status = 'active' FOR SHARE;
    IF NOT FOUND THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    PERFORM 1 FROM datamatic.access_grant g WHERE g.employee_id = chosen AND {live}
        FOR SHARE;
    IF NOT EXISTS (SELECT 1 FROM datamatic.org_owner_pool(n.id) o WHERE o.employee_id = chosen)
    THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    UPDATE datamatic.scope_owner SET ended_at = now(), ended_by = actor
        WHERE node_id = n.id AND ended_at IS NULL;
    -- Ownership is accountability. It grants nothing: reporting rights stay as they were.
    INSERT INTO datamatic.scope_owner (node_id, employee_id, assigned_by, reason)
        VALUES (n.id, chosen, actor, p_reason);
    INSERT INTO datamatic.scope_node_history (node_id, revision, previous, changed_by, reason)
        VALUES (n.id, n.revision, datamatic.node_snapshot(n.id), actor, p_reason);
    UPDATE datamatic.scope_node SET revision = revision + 1, updated_at = now() WHERE id = n.id;
    PERFORM datamatic.audit_write(actor, 'employee', 'organisation.owner.assign', 'scope_node',
        n.id, chosen, p_reason, 'changed', p_correlation, '{}'::jsonb);
    RETURN n.revision + 1;
END
$$;

CREATE OR REPLACE FUNCTION datamatic.org_nodes()
RETURNS TABLE (node_id uuid, kind text, key text, name text, parents text[], timezone text,
    currency text, trading_day_cutoff time, opens_on date, status text, revision integer,
    owner_id uuid, owner_name text, owner_since timestamptz, ownership text,
    updated_at timestamptz, may_manage boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    -- Organisation administrators, mapping reviewers and stewards see the records they cover.
    -- Connection administrators and delegated grant administrators see only the company,
    -- markets, brands and outlets they can route to or grant at (names and codes, never
    -- owners): structure, not business content.
    SELECT n.id, n.kind, n.key, n.name, datamatic.node_parents(n.id), n.timezone, n.currency,
        n.trading_day_cutoff, n.opens_on, n.status, n.revision,
        CASE WHEN full_view THEN o.employee_id END, CASE WHEN full_view THEN e.display_name END,
        CASE WHEN full_view THEN o.assigned_at END,
        CASE WHEN full_view THEN datamatic.org_owner_state(n.id) ELSE 'not_required' END,
        n.updated_at, datamatic.may('organisation.manage', n.id)
    FROM datamatic.scope_node n
    LEFT JOIN datamatic.scope_owner o ON o.node_id = n.id AND o.ended_at IS NULL
    LEFT JOIN datamatic.employee e ON e.id = o.employee_id
    CROSS JOIN LATERAL (SELECT datamatic.may('organisation.manage', n.id)
        OR datamatic.may('mapping.review', n.id)
        OR datamatic.may('mapping.metadata.read', n.id) AS full_view) v
    WHERE n.kind <> 'business_account'
      AND (full_view OR (n.kind IN ('company', 'market', 'brand', 'outlet') AND (
        datamatic.may('whatsapp.connection.manage', n.id)
        OR datamatic.may('mail.mailbox.manage', n.id)
        OR datamatic.may('instagram.account.manage', n.id)
        OR datamatic.may('social.source.manage', n.id)
        OR datamatic.may('access.grants.manage', n.id))))
    ORDER BY array_position(ARRAY['company', 'market', 'brand', 'legal_entity', 'outlet',
        'kitchen', 'project'], n.kind), n.name, n.key
$$;

-- ── delegated grant administration: a scoped assignee lookup ───────────────────────────

-- Who the caller may administer access for without the directory: active employees (never
-- the caller) with live access somewhere the caller may administer grants (``place`` names
-- the most specific such node), and active employees with no live access at all (``place``
-- NULL: nobody's scope yet, so only a typed search finds them).
CREATE FUNCTION datamatic.assignee_pool()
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
      AND (EXISTS (SELECT 1 FROM datamatic.access_grant g WHERE g.employee_id = e.id
              AND {live} AND datamatic.may('access.grants.manage', g.scope_node_id))
          OR NOT EXISTS (SELECT 1 FROM datamatic.access_grant g WHERE g.employee_id = e.id
              AND {live}))
$$;

CREATE FUNCTION datamatic.access_assignees(p_query text, p_limit integer)
RETURNS TABLE (selection_id text, display_name text, label text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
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
    RETURN QUERY
    WITH pool AS (
        SELECT a.employee_id AS id, a.display_name AS name,
            coalesce(a.place, 'No access yet') AS place,
            datamatic.selection_token('ga', a.employee_id, 'grant_assignee') AS sel
        FROM datamatic.assignee_pool() a
        WHERE (a.place IS NOT NULL AND (q = '' OR strpos(lower(a.display_name), q) > 0))
           OR (a.place IS NULL AND length(q) >= 3 AND strpos(lower(a.display_name), q) > 0)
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

-- The one person a ``ga_`` selection names in this session, if the caller may still find them.
CREATE FUNCTION datamatic.assignee_resolve(p_selection text)
RETURNS TABLE (employee_id uuid, display_name text, is_administrator boolean)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
    IF datamatic.current_employee() IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF p_selection IS NULL OR p_selection !~ '^ga_[0-9a-f]{40}$'
        OR NOT datamatic.holds_anywhere('access.grants.manage') THEN
        PERFORM datamatic.fail('not_found', '42501');
    END IF;
    RETURN QUERY SELECT a.employee_id, a.display_name, a.is_administrator
        FROM datamatic.assignee_pool() a
        WHERE datamatic.selection_token('ga', a.employee_id, 'grant_assignee') = p_selection;
    IF NOT FOUND THEN
        PERFORM datamatic.fail('not_found', '42501');
    END IF;
END
$$;

-- Whether the caller may see this person's access at all: themselves, the directory, or the
-- scoped lookup.
CREATE FUNCTION datamatic.may_see_person(p_target uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT p_target = datamatic.current_employee() OR datamatic.may_read_directory()
        OR EXISTS (SELECT 1 FROM datamatic.assignee_pool() a WHERE a.employee_id = p_target)
$$;

CREATE OR REPLACE FUNCTION datamatic.employee_access(p_target uuid)
RETURNS TABLE (grant_id uuid, capability text, scope_kind text, scope_key text,
    scope_name text, role text, reason text, granted_by_name text, granted_at timestamptz,
    valid_from timestamptz, valid_until timestamptz, live boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT g.id, g.capability, n.kind, n.key, n.name, g.role, g.reason,
        coalesce(b.display_name, CASE WHEN g.reason = 'first_administrator'
            THEN 'Setup claim' END),
        g.granted_at, g.valid_from, g.valid_until,
        g.valid_from <= now() AND (g.valid_until IS NULL OR now() < g.valid_until)
    FROM datamatic.access_grant g
    JOIN datamatic.scope_node n ON n.id = g.scope_node_id
    LEFT JOIN datamatic.employee b ON b.id = g.granted_by
    WHERE g.employee_id = p_target AND g.revoked_at IS NULL
      AND (g.valid_until IS NULL OR g.valid_until > now() - interval '30 days')
      AND datamatic.may_see_person(p_target)
      AND (datamatic.may_administer_grant(g.capability, g.scope_node_id)
        OR (p_target = datamatic.current_employee()))
    ORDER BY g.role NULLS LAST, g.capability, n.key
$$;

CREATE OR REPLACE FUNCTION datamatic.change_access(p_target uuid, p_revoke uuid[], p_expire uuid[],
    p_expire_at timestamptz, p_role text, p_add_capability text[], p_add_scope uuid[],
    p_add_until timestamptz, p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    t record;
    g record;
    cx record;
    changed integer := 0;
    i integer;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF p_target = actor THEN
        PERFORM datamatic.fail('self_change', '42501');
    END IF;
    -- NO KEY UPDATE: a concurrent grant change that only references this person (revoked_by,
    -- granted_by) is not blocked; the last-administrator guard serialises what matters.
    SELECT id, kind, status INTO t FROM datamatic.employee WHERE id = p_target
        FOR NO KEY UPDATE;
    -- Someone the caller can neither read in the directory nor find in their scope does not
    -- exist for them: the same answer as an unknown ID.
    IF t.id IS NULL OR t.kind <> 'employee' OR NOT datamatic.may_see_person(p_target) THEN
        PERFORM datamatic.fail('not_found', '42501');
    END IF;
    IF coalesce(array_length(p_add_capability, 1), 0)
        <> coalesce(array_length(p_add_scope, 1), 0)
        OR (p_add_until IS NOT NULL AND p_add_until <= now())
        OR (p_expire_at IS NOT NULL AND p_expire_at <= now()) THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    FOR g IN SELECT * FROM datamatic.access_grant
        WHERE id = ANY (coalesce(p_revoke, '{}')) AND employee_id = p_target
          AND revoked_at IS NULL FOR UPDATE
    LOOP
        IF NOT datamatic.may_administer_grant(g.capability, g.scope_node_id) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
        UPDATE datamatic.access_grant SET revoked_at = now(), revoked_by = actor WHERE id = g.id;
        PERFORM datamatic.audit_write(actor, 'employee', 'access.grant.revoke', 'grant',
            g.scope_node_id, p_target, p_reason, 'changed', p_correlation,
            jsonb_build_object('capability', g.capability, 'grant_id', g.id));
        changed := changed + 1;
    END LOOP;
    IF coalesce(array_length(p_revoke, 1), 0) > changed THEN
        PERFORM datamatic.fail('not_found', '42501');
    END IF;
    FOR g IN SELECT * FROM datamatic.access_grant
        WHERE id = ANY (coalesce(p_expire, '{}')) AND employee_id = p_target
          AND revoked_at IS NULL FOR UPDATE
    LOOP
        IF NOT datamatic.may_administer_grant(g.capability, g.scope_node_id) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
        IF p_expire_at IS NULL OR p_expire_at <= g.valid_from THEN
            PERFORM datamatic.fail('invalid_request', '22023');
        END IF;
        UPDATE datamatic.access_grant SET valid_until = p_expire_at WHERE id = g.id;
        PERFORM datamatic.audit_write(actor, 'employee', 'access.grant.expire', 'grant',
            g.scope_node_id, p_target, p_reason, 'changed', p_correlation,
            jsonb_build_object('capability', g.capability, 'grant_id', g.id));
        changed := changed + 1;
    END LOOP;
    FOR i IN 1 .. coalesce(array_length(p_add_capability, 1), 0) LOOP
        IF t.status <> 'active' THEN
            PERFORM datamatic.fail('target_inactive', '22023');
        END IF;
        IF NOT datamatic.may_administer_grant(p_add_capability[i], p_add_scope[i]) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
        INSERT INTO datamatic.access_grant (employee_id, capability, scope_node_id, granted_by,
            valid_until, role, reason)
            VALUES (p_target, p_add_capability[i], p_add_scope[i], actor, p_add_until, p_role,
                p_reason);
        PERFORM datamatic.audit_write(actor, 'employee', 'access.grant.add', 'grant',
            p_add_scope[i], p_target, p_reason, 'changed', p_correlation,
            jsonb_build_object('capability', p_add_capability[i], 'role', p_role));
        changed := changed + 1;
    END LOOP;
    IF changed = 0 THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    UPDATE datamatic.employee SET access_epoch = access_epoch + 1, updated_at = now()
        WHERE id = p_target;
    -- A connection this person owns is no longer ready once they stop being eligible: it goes
    -- back to draft (a new revision, so a check in flight goes stale) and waits for an owner.
    FOR cx IN SELECT c.id, c.account_node_id, c.revision FROM datamatic.connection c
        WHERE c.owner_id = p_target AND c.state = 'ready_local' FOR UPDATE
    LOOP
        IF datamatic.connection_owner_state(cx.id) <> 'eligible' THEN
            UPDATE datamatic.connection SET state = 'draft', revision = revision + 1,
                updated_at = now() WHERE id = cx.id;
            UPDATE datamatic.connection_check SET finished_at = now(), outcome = 'stale'
                WHERE connection_id = cx.id AND finished_at IS NULL;
            PERFORM datamatic.audit_write(actor, 'employee', 'connection.readiness.reset',
                'connection', cx.account_node_id, cx.id, 'owner_ineligible', 'changed',
                p_correlation, jsonb_build_object('revision', cx.revision + 1));
        END IF;
    END LOOP;
    RETURN changed;
END
$$;
""".replace(
    "{live}", LIVE
).replace(
    "{kinds}", KIND_ORDER
)

#: Functions this revision creates (the runtime role may call those not internal).
NEW_FUNCTIONS = (
    "selection_token(text, uuid, text)",
    "connection_owner_state(uuid)",
    "connection_require_owner(uuid)",
    "connection_use_gate(uuid, text)",
    "connections_list()",
    "org_owner_pool(uuid)",
    "org_owner_candidates(text, text, text, integer)",
    "org_assign_owner(text, text, integer, text, text, text)",
    "assignee_pool()",
    "access_assignees(text, integer)",
    "assignee_resolve(text)",
    "may_see_person(uuid)",
)

#: Internal helpers the runtime role never calls directly.
INTERNAL_FUNCTIONS = (
    "selection_token(text, uuid, text)",
    "connection_owner_state(uuid)",
    "connection_require_owner(uuid)",
    "org_owner_pool(uuid)",
    "assignee_pool()",
    "may_see_person(uuid)",
)

#: Functions this revision drops and recreates with a new signature or result:
#: (signature dropped, revision whose definition the downgrade restores).
REPLACED = (
    ("connections_list()", "0004"),
    ("org_assign_owner(text, text, integer, uuid, text, text)", "0003"),
)

#: Functions redefined in place (same signature and result) and where their previous text is.
REDEFINED = (
    ("may_read_directory", "0004"),
    ("connection_owner_ok", "0004"),
    ("connection_set_state", "0004"),
    ("connection_check_start", "0004"),
    ("connection_check_finish", "0003"),
    ("setup_counts", "0003"),
    ("org_nodes", "0003"),
    ("employee_access", "0003"),
    ("change_access", "0003"),
)

_SOURCES = {"0003": v3.FUNCTIONS, "0004": v4.FUNCTIONS}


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
    body = text[start:end]
    return body.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def privileges() -> str:
    granted = ", ".join(f"datamatic.{f}" for f in NEW_FUNCTIONS if f not in INTERNAL_FUNCTIONS)
    internal = ", ".join(f"datamatic.{f}" for f in INTERNAL_FUNCTIONS)
    return f"""
REVOKE ALL ON FUNCTION {granted}, {internal} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {granted} TO {RUNTIME};
REVOKE ALL ON FUNCTION {internal} FROM {RUNTIME};
"""


def restore() -> str:
    """Downgrade SQL: the previous definitions and their grants, verbatim."""
    replaced = "\n".join(definition(src, sig.split("(", 1)[0]) for sig, src in REPLACED)
    redefined = "\n".join(definition(src, name) for name, src in REDEFINED)
    assert REPLACED[0][0] in v4.NEW_FUNCTIONS, "0004 signatures drifted"
    assert REPLACED[1][0] in v3.NEW_FUNCTIONS, "0003 signatures drifted"
    signatures = ", ".join(f"datamatic.{sig}" for sig, _ in REPLACED)
    return f"""
{replaced}
{redefined}
REVOKE ALL ON FUNCTION {signatures} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {signatures} TO {RUNTIME};
"""


def upgrade() -> None:
    dropped = ", ".join(f"datamatic.{sig}" for sig, _ in REPLACED)
    op.execute(f"DROP FUNCTION {dropped};")
    op.execute(FUNCTIONS)
    op.execute(privileges())
    op.execute(
        "COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0005 accountable owner)'"
    )


def downgrade() -> None:
    # New functions first (connections_list and org_assign_owner are recreated by restore()).
    functions = ", ".join(f"datamatic.{f}" for f in NEW_FUNCTIONS)
    op.execute(f"DROP FUNCTION {functions};")
    op.execute(restore())
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0004 owner picker)'")
