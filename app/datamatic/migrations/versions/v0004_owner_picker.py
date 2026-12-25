"""Owner picker: connection administrators name an owner without reading the people directory.

Revision ID: 0004_owner_picker
Revises: 0003_onboarding

DM-05R correction, additive to 0003.

* **Directory.** ``people_directory`` answers only those who administer people or access
  (``access.employees.manage`` at company level, ``access.grants.manage``) or the
  organisation (``organisation.manage``). Everyone else gets their own row and nothing more.
  Administering a connection is no longer a reason to read the directory.
* **Owner picker.** ``connection_owner_candidates`` validates the caller's connection
  capability over the proposed parent (and, for an existing connection, over the account),
  that every proposed outlet sits under that parent, and then lists the active employees who
  hold a live grant covering the connection's scope: each routed outlet, or the parent when
  nothing is routed. A candidate is an opaque selection ID and a display name. When two
  candidates share a name, a label (the place their access covers, then a number) tells them
  apart. No employee ID, role, status, flag or total leaves the function; a lookup returns at
  most ``limit + 1`` rows so the caller can say "more" without a count.
* **Selection IDs** are keyed hashes of the session, the candidate and the scope binding
  (provider, connection, parent, outlets) under a per-installation secret the runtime role
  cannot read. An ID from another session, another connection or an earlier scope matches no
  one.
* **Assignment.** ``connection_register`` and ``connection_update`` take a selection ID (and
  update an explicit keep / clear / set action) instead of an employee ID. They recheck the
  actor's authority and recompute the eligible set inside the same transaction, lock the
  candidate's employee row and grants, and refuse with one code, ``owner_not_eligible``,
  whatever the reason (unknown, restricted, disabled, out of scope, forged or stale). The
  transaction keeps the previous owner on any refusal.
* **Review.** An owner who stops being eligible (disabled, access revoked, scope moved) is
  never replaced automatically: ``connections_list`` flags ``owner_review`` and local checks
  and enabling are refused with ``owner_review`` until an eligible owner is assigned or the
  owner is cleared. Ownership grants nothing.
"""

from __future__ import annotations

from alembic import op

from app.datamatic.migrations.versions import v0003_onboarding as v3

revision = "0004_owner_picker"
down_revision = "0003_onboarding"
branch_labels = None
depends_on = None

RUNTIME = "datamatic_runtime"

TABLES = """
CREATE TABLE datamatic.owner_selection_key (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    secret bytea NOT NULL CHECK (length(secret) >= 32)
);
-- Four version-4 UUIDs from the server's strong random source: 488 random bits.
INSERT INTO datamatic.owner_selection_key (secret) VALUES (
    uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid())
    || uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid()));
ALTER TABLE datamatic.owner_selection_key ENABLE ROW LEVEL SECURITY;
"""

LIVE = (
    "g.revoked_at IS NULL AND g.valid_from <= now()"
    " AND (g.valid_until IS NULL OR now() < g.valid_until)"
)

FUNCTIONS = r"""
-- ── who may read the people directory ──────────────────────────────────────────────

CREATE FUNCTION datamatic.may_read_directory() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT datamatic.may('access.employees.manage', datamatic.company_node())
        OR datamatic.holds_anywhere('access.grants.manage')
        OR datamatic.holds_anywhere('organisation.manage')
$$;

CREATE OR REPLACE FUNCTION datamatic.people_directory()
RETURNS TABLE (employee_id uuid, display_name text, role_label text, status text,
    is_self boolean, is_administrator boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT e.id, e.display_name, e.role_label, e.status, e.id = datamatic.current_employee(),
        EXISTS (SELECT 1 FROM datamatic.access_grant g WHERE g.employee_id = e.id
            AND datamatic.is_admin_capability(g.capability) AND g.revoked_at IS NULL
            AND g.valid_from <= now() AND (g.valid_until IS NULL OR now() < g.valid_until)
            AND g.scope_node_id = datamatic.company_node())
    FROM datamatic.employee e
    WHERE e.kind = 'employee'
      -- Administering a connection is not a reason to read the directory: the owner picker
      -- answers that question without it. Everyone may see their own row.
      AND (datamatic.may_read_directory() OR e.id = datamatic.current_employee())
    ORDER BY e.display_name
$$;

-- ── the owner picker ──────────────────────────────────────────────────────────────────

-- The proposed outlets as nodes: each must exist and sit under the parent. Refused (like
-- connection_apply_scope) without saying which.
CREATE FUNCTION datamatic.owner_scope_nodes(p_parent uuid, p_outlets text[])
RETURNS uuid[]
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    resolved uuid[];
BEGIN
    IF coalesce(array_length(p_outlets, 1), 0) > 20 THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    SELECT coalesce(array_agg(DISTINCT n.id), '{}') INTO resolved
    FROM datamatic.scope_node n
    WHERE n.kind = 'outlet' AND n.key = ANY (coalesce(p_outlets, '{}'))
      AND datamatic.covers(p_parent, n.id);
    IF cardinality(resolved) <> (SELECT count(DISTINCT x) FROM unnest(coalesce(p_outlets, '{}')) x)
    THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    RETURN resolved;
END
$$;

-- Active employees with a live grant covering every node the connection serves: each
-- routed outlet, or the parent when nothing is routed. ``place`` names the most specific
-- node of their access that covers the first of them (the duplicate-name label).
CREATE FUNCTION datamatic.owner_pool(p_parent uuid, p_nodes uuid[])
RETURNS TABLE (employee_id uuid, display_name text, place text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    WITH need AS (
        SELECT unnest(CASE WHEN cardinality(coalesce(p_nodes, '{}')) > 0 THEN p_nodes
            ELSE ARRAY[p_parent] END) AS node
    )
    SELECT e.id, e.display_name,
        (SELECT n.name FROM datamatic.access_grant g
            JOIN datamatic.scope_node n ON n.id = g.scope_node_id
            WHERE g.employee_id = e.id AND {live}
              AND datamatic.covers(g.scope_node_id, (SELECT min(node::text)::uuid FROM need))
            ORDER BY array_position(ARRAY['outlet', 'kitchen', 'project', 'brand',
                'legal_entity', 'market', 'company'], n.kind), n.name
            LIMIT 1)
    FROM datamatic.employee e
    WHERE e.kind = 'employee' AND e.status = 'active'
      AND EXISTS (SELECT 1 FROM need)
      AND NOT EXISTS (SELECT 1 FROM need WHERE NOT EXISTS (
          SELECT 1 FROM datamatic.access_grant g
          WHERE g.employee_id = e.id AND {live}
            AND datamatic.covers(g.scope_node_id, need.node)))
$$;

-- What a selection ID is bound to besides the session and the candidate.
CREATE FUNCTION datamatic.owner_binding(p_provider text, p_connection uuid, p_parent uuid,
    p_nodes uuid[])
RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT p_provider || '|' || coalesce(p_connection::text, 'new') || '|' || p_parent::text
        || '|' || coalesce(array_to_string(ARRAY(SELECT x::text FROM unnest(p_nodes) x
            ORDER BY 1), ','), '')
$$;

CREATE FUNCTION datamatic.owner_selection(p_employee uuid, p_binding text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT 'os_' || left(encode(sha256(k.secret || sha256(k.secret || convert_to(
        encode(datamatic.session_hash(), 'hex') || '|' || p_employee::text || '|'
        || p_binding, 'UTF8'))), 'hex'), 40)
    FROM datamatic.owner_selection_key k
    WHERE datamatic.session_hash() IS NOT NULL
$$;

CREATE FUNCTION datamatic.connection_owner_candidates(p_provider text, p_connection uuid,
    p_parent_kind text, p_parent_key text, p_outlets text[], p_query text, p_limit integer)
RETURNS TABLE (selection_id text, display_name text, label text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    cap text := datamatic.connection_capability(p_provider);
    c datamatic.connection;
    parent uuid;
    nodes uuid[];
    binding text;
    q text := lower(btrim(coalesce(p_query, '')));
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF p_connection IS NOT NULL THEN
        SELECT * INTO c FROM datamatic.connection WHERE id = p_connection;
        IF c.id IS NULL OR c.provider IS DISTINCT FROM p_provider OR c.state = 'revoked'
            OR NOT datamatic.may(cap, c.account_node_id) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
    END IF;
    SELECT id INTO parent FROM datamatic.scope_node
        WHERE kind = p_parent_kind AND key = p_parent_key AND kind IN ('company', 'brand');
    IF cap IS NULL OR parent IS NULL OR NOT datamatic.may(cap, parent) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 25 OR length(q) > 60 THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    nodes := datamatic.owner_scope_nodes(parent, p_outlets);
    binding := datamatic.owner_binding(p_provider, p_connection, parent, nodes);
    RETURN QUERY
    WITH pool AS (
        SELECT o.employee_id AS id, o.display_name AS name, coalesce(o.place, '') AS place,
            datamatic.owner_selection(o.employee_id, binding) AS sel
        FROM datamatic.owner_pool(parent, nodes) o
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

-- The one employee a selection ID names in this session for this binding, rechecked and
-- held (employee row and live grants locked) until the transaction ends. One refusal for
-- every reason.
CREATE FUNCTION datamatic.owner_resolve(p_selection text, p_binding text, p_parent uuid,
    p_nodes uuid[])
RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    chosen uuid;
BEGIN
    IF p_selection IS NULL OR p_selection !~ '^os_[0-9a-f]{40}$' THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    SELECT o.employee_id INTO chosen FROM datamatic.owner_pool(p_parent, p_nodes) o
        WHERE datamatic.owner_selection(o.employee_id, p_binding) = p_selection;
    IF chosen IS NULL THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    PERFORM 1 FROM datamatic.employee WHERE id = chosen AND status = 'active' FOR SHARE;
    IF NOT FOUND THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    PERFORM 1 FROM datamatic.access_grant g WHERE g.employee_id = chosen AND {live}
        FOR SHARE;
    -- Recomputed after the locks: a change that committed meanwhile is seen now.
    IF NOT EXISTS (SELECT 1 FROM datamatic.owner_pool(p_parent, p_nodes) o
        WHERE o.employee_id = chosen) THEN
        PERFORM datamatic.fail('owner_not_eligible', '22023');
    END IF;
    RETURN chosen;
END
$$;

-- Whether a connection's current owner (if any) is still eligible for its current scope.
CREATE FUNCTION datamatic.connection_owner_ok(p_connection uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT c.owner_id IS NULL OR EXISTS (
        SELECT 1 FROM datamatic.owner_pool(c.parent_node_id, ARRAY(
            SELECT s.node_id FROM datamatic.connection_scope s
            WHERE s.connection_id = c.id)) o
        WHERE o.employee_id = c.owner_id)
    FROM datamatic.connection c WHERE c.id = p_connection
$$;

-- ── assignment ─────────────────────────────────────────────────────────────────────────

CREATE FUNCTION datamatic.connection_register(p_provider text, p_account_id text,
    p_display_name text, p_parent_kind text, p_parent_key text, p_owner_selection text,
    p_operations text[], p_routing text, p_outlets text[], p_route_keys text[],
    p_credential uuid, p_reason text, p_correlation text)
RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    cap text := datamatic.connection_capability(p_provider);
    parent uuid;
    nodes uuid[];
    owner uuid;
    account uuid;
    new_id uuid;
    ready boolean;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT id INTO parent FROM datamatic.scope_node
        WHERE kind = p_parent_kind AND key = p_parent_key AND kind IN ('company', 'brand');
    IF cap IS NULL OR parent IS NULL OR NOT datamatic.may(cap, parent) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF p_routing NOT IN ('single_outlet', 'brand', 'explicit')
        OR NOT (coalesce(p_operations, '{}') <@ datamatic.provider_operations(p_provider)) THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    nodes := datamatic.owner_scope_nodes(parent, p_outlets);
    IF p_owner_selection IS NOT NULL THEN
        owner := datamatic.owner_resolve(p_owner_selection,
            datamatic.owner_binding(p_provider, NULL, parent, nodes), parent, nodes);
    END IF;
    IF p_credential IS NOT NULL AND NOT EXISTS (SELECT 1 FROM datamatic.credential_reference r
        WHERE r.id = p_credential AND r.provider = p_provider
          AND r.provider_account_id = p_account_id AND r.revoked_at IS NULL) THEN
        PERFORM datamatic.fail('credential_not_approved', '22023');
    END IF;
    IF EXISTS (SELECT 1 FROM datamatic.connection c WHERE c.provider = p_provider
        AND c.provider_account_id = p_account_id AND c.state <> 'revoked') THEN
        PERFORM datamatic.fail('conflict', '23505');
    END IF;
    INSERT INTO datamatic.scope_node (kind, key, name, channel)
        VALUES ('business_account', 'acct-' || substr(md5(gen_random_uuid()::text), 1, 12),
            p_display_name, p_provider)
        RETURNING id INTO account;
    INSERT INTO datamatic.scope_edge (parent_id, child_id) VALUES (parent, account);
    INSERT INTO datamatic.connection (provider, provider_account_id, display_name,
        account_node_id, parent_node_id, owner_id, allowed_operations, routing, state,
        credential_ref_id, created_by)
    VALUES (p_provider, p_account_id, p_display_name, account, parent, owner,
        coalesce(p_operations, '{}'), p_routing, 'draft', p_credential, actor)
    RETURNING id INTO new_id;
    PERFORM datamatic.connection_apply_scope(new_id, parent, p_outlets, p_route_keys);
    ready := datamatic.connection_scope_ready(new_id);
    IF NOT ready THEN
        UPDATE datamatic.connection SET state = 'needs_mapping' WHERE id = new_id;
        INSERT INTO datamatic.connection_review (provider, provider_account_id, found_via,
            reason, scope_id) VALUES (p_provider, p_account_id, new_id, 'ambiguous_scope',
            parent) ON CONFLICT DO NOTHING;
    END IF;
    PERFORM datamatic.audit_write(actor, 'employee', 'connection.register', 'connection',
        account, new_id, p_reason, 'changed', p_correlation,
        jsonb_build_object('provider', p_provider, 'state',
            CASE WHEN ready THEN 'draft' ELSE 'needs_mapping' END,
            'owner', CASE WHEN owner IS NULL THEN 'none' ELSE 'assigned' END));
    RETURN new_id;
END
$$;

CREATE FUNCTION datamatic.connection_update(p_id uuid, p_expected_revision integer,
    p_display_name text, p_parent_kind text, p_parent_key text, p_owner_action text,
    p_owner_selection text, p_operations text[], p_routing text, p_outlets text[],
    p_route_keys text[], p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    c datamatic.connection;
    parent uuid;
    nodes uuid[];
    owner uuid;
    ready boolean;
    next_state text;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    c := datamatic.connection_locked(p_id, p_expected_revision);
    SELECT id INTO parent FROM datamatic.scope_node
        WHERE kind = p_parent_kind AND key = p_parent_key AND kind IN ('company', 'brand');
    -- Reassigning an account needs authority over where it goes as well as where it was.
    IF parent IS NULL OR NOT datamatic.may(datamatic.connection_capability(c.provider), parent)
    THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF p_routing NOT IN ('single_outlet', 'brand', 'explicit')
        OR NOT (coalesce(p_operations, '{}') <@ datamatic.provider_operations(c.provider))
        OR p_owner_action IS NULL OR p_owner_action NOT IN ('keep', 'clear', 'set')
        OR (p_owner_action <> 'set' AND p_owner_selection IS NOT NULL) THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    nodes := datamatic.owner_scope_nodes(parent, p_outlets);
    owner := CASE p_owner_action WHEN 'keep' THEN c.owner_id ELSE NULL END;
    IF p_owner_action = 'set' THEN
        owner := datamatic.owner_resolve(p_owner_selection,
            datamatic.owner_binding(c.provider, c.id, parent, nodes), parent, nodes);
    END IF;
    IF parent <> c.parent_node_id THEN
        DELETE FROM datamatic.scope_edge WHERE child_id = c.account_node_id;
        INSERT INTO datamatic.scope_edge (parent_id, child_id) VALUES (parent, c.account_node_id);
    END IF;
    UPDATE datamatic.connection SET display_name = p_display_name, parent_node_id = parent,
        owner_id = owner, allowed_operations = coalesce(p_operations, '{}'),
        routing = p_routing WHERE id = c.id;
    PERFORM datamatic.connection_apply_scope(c.id, parent, p_outlets, p_route_keys);
    ready := datamatic.connection_scope_ready(c.id);
    -- A change of scope needs a fresh local check before it is ready again.
    next_state := CASE WHEN c.state = 'disabled' THEN 'disabled'
        WHEN NOT ready THEN 'needs_mapping' ELSE 'draft' END;
    UPDATE datamatic.connection SET state = next_state, revision = revision + 1,
        updated_at = now() WHERE id = c.id;
    IF NOT ready THEN
        INSERT INTO datamatic.connection_review (provider, provider_account_id, found_via,
            reason, scope_id) VALUES (c.provider, c.provider_account_id, c.id,
            'ambiguous_scope', parent) ON CONFLICT DO NOTHING;
    ELSE
        UPDATE datamatic.connection_review SET resolved_at = now(), resolved_by = actor,
            resolution = 'scope_mapped' WHERE found_via = c.id AND reason = 'ambiguous_scope'
            AND resolved_at IS NULL;
    END IF;
    PERFORM datamatic.audit_write(actor, 'employee', 'connection.update', 'connection',
        c.account_node_id, c.id, p_reason, 'changed', p_correlation,
        jsonb_build_object('state', next_state, 'revision', c.revision + 1,
            'owner', CASE WHEN owner IS NOT DISTINCT FROM c.owner_id THEN 'kept'
                WHEN owner IS NULL THEN 'cleared' ELSE 'assigned' END));
    RETURN c.revision + 1;
END
$$;

-- ── activation waits for an eligible owner ─────────────────────────────────────────────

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
    IF p_state = 'enabled' AND NOT datamatic.connection_owner_ok(c.id) THEN
        PERFORM datamatic.fail('owner_review', '55000');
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
    IF NOT datamatic.connection_owner_ok(c.id) THEN
        PERFORM datamatic.fail('owner_review', '55000');
    END IF;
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

-- ── the registry: an owner's name and whether it needs review, never their ID ──────────

CREATE FUNCTION datamatic.connections_list()
RETURNS TABLE (connection_id uuid, provider text, provider_account_id text,
    display_name text, parent_kind text, parent_key text, owner_name text,
    owner_review boolean, allowed_operations text[], routing text, outlets text[],
    route_keys text[], state text, effective_state text, revision integer,
    credential_label text, authorised_until timestamptz, last_verified_at timestamptz,
    last_sync_at timestamptz, provider_verified_at timestamptz, failure_reason text,
    updated_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT c.id, c.provider, c.provider_account_id, c.display_name, p.kind, p.key,
        o.display_name,
        c.state <> 'revoked' AND NOT coalesce(datamatic.connection_owner_ok(c.id), false),
        c.allowed_operations, c.routing,
        coalesce((SELECT array_agg(n.key ORDER BY n.key) FROM datamatic.connection_scope s
            JOIN datamatic.scope_node n ON n.id = s.node_id WHERE s.connection_id = c.id), '{}'),
        coalesce((SELECT array_agg(coalesce(s.route_key, '') ORDER BY n.key)
            FROM datamatic.connection_scope s JOIN datamatic.scope_node n ON n.id = s.node_id
            WHERE s.connection_id = c.id), '{}'),
        c.state,
        CASE WHEN c.state = 'ready_local' AND c.authorised_until IS NOT NULL
            AND c.authorised_until <= now() THEN 'needs_reauth' ELSE c.state END,
        c.revision, r.label, c.authorised_until, c.last_verified_at, c.last_sync_at,
        c.provider_verified_at,
        CASE WHEN c.state = 'ready_local' AND c.authorised_until IS NOT NULL
            AND c.authorised_until <= now() THEN 'authorisation_expired'
            ELSE c.failure_reason END,
        c.updated_at
    FROM datamatic.connection c
    JOIN datamatic.scope_node p ON p.id = c.parent_node_id
    LEFT JOIN datamatic.employee o ON o.id = c.owner_id
    LEFT JOIN datamatic.credential_reference r ON r.id = c.credential_ref_id
    WHERE datamatic.may(datamatic.connection_capability(c.provider), c.account_node_id)
    ORDER BY c.state = 'revoked', c.provider, c.display_name
$$;
""".replace(
    "{live}", LIVE
)

#: Functions this revision creates (the runtime role may call those not internal).
NEW_FUNCTIONS = (
    "may_read_directory()",
    "owner_scope_nodes(uuid, text[])",
    "owner_pool(uuid, uuid[])",
    "owner_binding(text, uuid, uuid, uuid[])",
    "owner_selection(uuid, text)",
    "connection_owner_candidates(text, uuid, text, text, text[], text, integer)",
    "owner_resolve(text, text, uuid, uuid[])",
    "connection_owner_ok(uuid)",
    "connection_register(text, text, text, text, text, text, text[], text, text[], text[],"
    " uuid, text, text)",
    "connection_update(uuid, integer, text, text, text, text, text, text[], text, text[],"
    " text[], text, text)",
    "connections_list()",
)

#: Internal helpers the runtime role never calls directly.
INTERNAL_FUNCTIONS = (
    "owner_scope_nodes(uuid, text[])",
    "owner_pool(uuid, uuid[])",
    "owner_binding(text, uuid, uuid, uuid[])",
    "owner_selection(uuid, text)",
    "owner_resolve(text, text, uuid, uuid[])",
    "connection_owner_ok(uuid)",
)

#: The 0003 functions this revision replaces with a new signature or result.
REPLACED_0003 = (
    "connection_register(text, text, text, text, text, uuid, text[], text, text[], text[],"
    " uuid, text, text)",
    "connection_update(uuid, integer, text, text, text, uuid, text[], text, text[], text[],"
    " text, text)",
    "connections_list()",
)

#: The 0003 functions this revision redefines in place (same signature and result).
REDEFINED_0003 = ("people_directory", "connection_set_state", "connection_check_start")


def privileges() -> str:
    granted = ", ".join(f"datamatic.{f}" for f in NEW_FUNCTIONS if f not in INTERNAL_FUNCTIONS)
    internal = ", ".join(f"datamatic.{f}" for f in INTERNAL_FUNCTIONS)
    return f"""
REVOKE ALL ON datamatic.owner_selection_key FROM PUBLIC, {RUNTIME};
REVOKE ALL ON FUNCTION {granted}, {internal} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {granted} TO {RUNTIME};
REVOKE ALL ON FUNCTION {internal} FROM {RUNTIME};
"""


def definition_0003(name: str) -> str:
    """The exact 0003 text of one function (``CREATE FUNCTION`` ... ``$$;``)."""
    start = v3.FUNCTIONS.index(f"CREATE FUNCTION datamatic.{name}(")
    end = v3.FUNCTIONS.index("\n$$;\n", start) + len("\n$$;\n")
    return v3.FUNCTIONS[start:end]


def restore_0003() -> str:
    """Downgrade SQL: the 0003 definitions and their grants, verbatim."""
    replaced = [f.split("(", 1)[0] for f in REPLACED_0003]
    recreated = "\n".join(definition_0003(n) for n in replaced)
    redefined = "\n".join(
        definition_0003(n).replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
        for n in REDEFINED_0003
    )
    assert set(REPLACED_0003) <= set(v3.NEW_FUNCTIONS), "0003 signatures drifted"
    signatures = ", ".join(f"datamatic.{f}" for f in REPLACED_0003)
    return f"""
{recreated}
{redefined}
REVOKE ALL ON FUNCTION {signatures} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {signatures} TO {RUNTIME};
"""


def upgrade() -> None:
    dropped = ", ".join(f"datamatic.{f}" for f in REPLACED_0003)
    op.execute(TABLES)
    op.execute(f"DROP FUNCTION {dropped};")
    op.execute(FUNCTIONS)
    op.execute(privileges())
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0004 owner picker)'")


def downgrade() -> None:
    functions = ", ".join(f"datamatic.{f}" for f in NEW_FUNCTIONS)
    op.execute(f"DROP FUNCTION {functions};")
    op.execute("DROP TABLE datamatic.owner_selection_key;")
    op.execute(restore_0003())
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0003 onboarding)'")
