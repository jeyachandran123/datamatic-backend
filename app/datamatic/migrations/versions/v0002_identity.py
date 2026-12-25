"""Identity, sessions, hierarchy, grants, phone links, audit and scoped Today records.

Revision ID: 0002_identity
Revises: 0001_baseline

Who can read what is decided in the database as well as in the API. Scoped tables
use row-level security against the *runtime* role, which owns nothing and has no
BYPASSRLS. The employee behind a query is never a parameter the API passes: the
API sets only the keyed hash of the session's token for the current transaction
(``set_config('datamatic.session_hash', ..., true)``), and the policies resolve the
employee from the sessions table, requiring an active, unexpired, unrevoked
session of an active employee. No setting means no employee, which means no rows.

Functions marked SECURITY DEFINER run as the migration role with a fixed
search_path, and only the runtime role may execute them. Grant changes and their
audit records are written by one such function in one transaction. The audit table
accepts inserts and nothing else: a trigger refuses UPDATE, DELETE and TRUNCATE.

Seeds (employees, outlets, synthetic records) are never part of a migration.
"""

from __future__ import annotations

from alembic import op

revision = "0002_identity"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None

RUNTIME = "datamatic_runtime"

#: Advisory lock key of the release gate (see datamatic.release_gate()).
RELEASE_GATE_KEY = 4404_0401

TABLES = """
CREATE TABLE datamatic.scope_node (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL CHECK (kind IN ('company', 'market', 'brand', 'legal_entity',
        'outlet', 'kitchen', 'project', 'business_account')),
    key text NOT NULL CHECK (key ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    channel text CHECK (channel IN ('whatsapp', 'gmail', 'outlook', 'instagram',
        'facebook_page', 'google_business_profile')),
    timezone text,
    currency text CHECK (currency ~ '^[A-Z]{3}$'),
    UNIQUE (kind, key),
    CHECK ((kind = 'business_account') = (channel IS NOT NULL))
);
CREATE TABLE datamatic.scope_edge (
    parent_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    child_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    PRIMARY KEY (parent_id, child_id),
    CHECK (parent_id <> child_id)
);
CREATE TABLE datamatic.employee (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL CHECK (kind IN ('employee', 'service', 'customer', 'supplier')),
    display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 120),
    role_label text NOT NULL CHECK (length(role_label) BETWEEN 1 AND 80),
    status text NOT NULL CHECK (status IN ('active', 'disabled', 'exited')),
    access_epoch bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE datamatic.identity_link (
    issuer text NOT NULL,
    subject text NOT NULL,
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    PRIMARY KEY (issuer, subject)
);
CREATE TABLE datamatic.access_grant (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    capability text NOT NULL CHECK (capability ~ '^[a-z][a-z0-9_]*(\\.[a-z0-9_]+){1,4}$'),
    scope_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    purpose text NOT NULL DEFAULT 'operations',
    fields text[] NOT NULL DEFAULT '{}',
    valid_from timestamptz NOT NULL DEFAULT now(),
    valid_until timestamptz,
    granted_by uuid REFERENCES datamatic.employee (id),
    granted_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    revoked_by uuid REFERENCES datamatic.employee (id),
    CHECK (valid_until IS NULL OR valid_until > valid_from)
);
CREATE INDEX access_grant_live ON datamatic.access_grant (employee_id, capability)
    WHERE revoked_at IS NULL;
CREATE TABLE datamatic.auth_transaction (
    binding_hash bytea PRIMARY KEY,
    state_hash bytea NOT NULL UNIQUE,
    nonce text NOT NULL,
    code_verifier text NOT NULL,
    return_path text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz
);
CREATE TABLE datamatic.session (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    token_hash bytea NOT NULL UNIQUE,
    previous_token_hash bytea UNIQUE,
    previous_valid_until timestamptz,
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    auth_acr text NOT NULL,
    auth_time timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    rotated_at timestamptz NOT NULL DEFAULT now(),
    idle_expires_at timestamptz NOT NULL,
    absolute_expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    revoke_reason text CHECK (revoke_reason IN ('logout', 'disabled', 'exited', 'admin',
        'transfer', 'reported_loss'))
);
CREATE INDEX session_employee ON datamatic.session (employee_id) WHERE revoked_at IS NULL;
CREATE TABLE datamatic.audit_event (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor_id uuid,
    actor_kind text NOT NULL CHECK (actor_kind IN ('employee', 'service', 'anonymous', 'system')),
    action text NOT NULL CHECK (action ~ '^[a-z][a-z0-9_.]{1,80}$'),
    resource_kind text NOT NULL CHECK (resource_kind ~ '^[a-z][a-z0-9_]{1,40}$'),
    scope_node_id uuid,
    target_id uuid,
    reason text CHECK (reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{0,60}$'),
    result text NOT NULL CHECK (result IN ('allowed', 'denied', 'changed', 'failed')),
    correlation_id text CHECK (correlation_id IS NULL OR correlation_id ~ '^[a-f0-9]{8,64}$'),
    detail jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object')
);
CREATE INDEX audit_event_time ON datamatic.audit_event (occurred_at);
CREATE TABLE datamatic.phone_link (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    phone_hash bytea NOT NULL,
    phone_hint text NOT NULL CHECK (phone_hint ~ '^[0-9]{2}$'),
    verified_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    revoke_reason text CHECK (revoke_reason IN ('transfer', 'exited', 'reported_loss',
        'replaced', 'admin'))
);
CREATE UNIQUE INDEX phone_link_one_owner ON datamatic.phone_link (phone_hash)
    WHERE revoked_at IS NULL;
CREATE TABLE datamatic.phone_challenge (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    phone_hash bytea NOT NULL,
    phone_hint text NOT NULL CHECK (phone_hint ~ '^[0-9]{2}$'),
    code_hash bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
    consumed_at timestamptz
);
CREATE TABLE datamatic.today_snapshot (
    snapshot_id text PRIMARY KEY CHECK (snapshot_id ~ '^snap-[a-z0-9-]{1,80}$'),
    outlet_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    trading_date date NOT NULL,
    revision integer NOT NULL CHECK (revision >= 1),
    published_at timestamptz NOT NULL,
    current boolean NOT NULL DEFAULT true,
    today jsonb NOT NULL CHECK (jsonb_typeof(today) = 'object')
);
CREATE UNIQUE INDEX today_snapshot_current
    ON datamatic.today_snapshot (outlet_node_id, trading_date) WHERE current;
CREATE TABLE datamatic.today_evidence (
    snapshot_id text NOT NULL REFERENCES datamatic.today_snapshot (snapshot_id),
    outlet_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    subject text NOT NULL CHECK (subject ~ '^(metric|exception):[a-z0-9_-]{1,64}$'),
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    PRIMARY KEY (snapshot_id, subject)
);
CREATE TABLE datamatic.supplier_record (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    outlet_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    supplier_name text NOT NULL,
    reference text NOT NULL,
    amount numeric(14, 2) NOT NULL,
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    bank_reference text NOT NULL
);
"""

FUNCTIONS = f"""
CREATE FUNCTION datamatic.session_hash() RETURNS bytea
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE WHEN current_setting('datamatic.session_hash', true) ~ '^[0-9a-f]{{64}}$'
        THEN decode(current_setting('datamatic.session_hash', true), 'hex') END
$$;

CREATE FUNCTION datamatic.current_employee() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT s.employee_id
    FROM datamatic.session s JOIN datamatic.employee e ON e.id = s.employee_id
    WHERE s.token_hash = datamatic.session_hash()
      AND s.revoked_at IS NULL
      AND now() < s.idle_expires_at AND now() < s.absolute_expires_at
      AND e.status = 'active' AND e.kind = 'employee'
$$;

CREATE FUNCTION datamatic.covers(ancestor uuid, node uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    WITH RECURSIVE up(id, depth) AS (
        SELECT node, 0
        UNION
        SELECT e.parent_id, up.depth + 1 FROM datamatic.scope_edge e
        JOIN up ON e.child_id = up.id WHERE up.depth < 16
    )
    SELECT ancestor IS NOT NULL AND EXISTS (SELECT 1 FROM up WHERE up.id = ancestor)
$$;

CREATE FUNCTION datamatic.may(wanted text, node uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM datamatic.access_grant g
        WHERE g.employee_id = datamatic.current_employee()
          AND g.capability = wanted
          AND g.revoked_at IS NULL
          AND g.valid_from <= now() AND (g.valid_until IS NULL OR now() < g.valid_until)
          AND datamatic.covers(g.scope_node_id, node)
    )
$$;

CREATE FUNCTION datamatic.release_gate() RETURNS void
LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
    SELECT pg_advisory_xact_lock_shared({RELEASE_GATE_KEY}::bigint)
$$;

CREATE FUNCTION datamatic.resolve_identity(iss text, sub text)
RETURNS TABLE (employee_id uuid, status text, kind text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT e.id, e.status, e.kind FROM datamatic.identity_link l
    JOIN datamatic.employee e ON e.id = l.employee_id
    WHERE l.issuer = iss AND l.subject = sub
$$;

-- One session, by the hash of the token the caller presented: the current token, or the
-- previous one during the short grace after rotation. Validity is decided here, on the
-- database clock: unrevoked, unexpired (idle and absolute) and an active employee.
CREATE FUNCTION datamatic.session_state(h bytea)
RETURNS TABLE (session_id uuid, employee_id uuid, valid boolean, matched_current boolean,
    db_now timestamptz, rotated_at timestamptz, last_seen_at timestamptz,
    idle_expires_at timestamptz, absolute_expires_at timestamptz, current_hash bytea,
    display_name text, role_label text, access_epoch bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT s.id, s.employee_id,
        s.revoked_at IS NULL AND now() < s.idle_expires_at AND now() < s.absolute_expires_at
            AND e.status = 'active' AND e.kind = 'employee'
            AND (s.token_hash = h OR (s.previous_token_hash = h
                AND now() < coalesce(s.previous_valid_until, '-infinity'))),
        s.token_hash = h, now(), s.rotated_at, s.last_seen_at, s.idle_expires_at,
        s.absolute_expires_at, s.token_hash, e.display_name, e.role_label, e.access_epoch
    FROM datamatic.session s JOIN datamatic.employee e ON e.id = s.employee_id
    WHERE h IS NOT NULL AND (s.token_hash = h OR s.previous_token_hash = h)
$$;

CREATE FUNCTION datamatic.audit_write(
    p_actor uuid, p_actor_kind text, p_action text, p_resource_kind text, p_scope uuid,
    p_target uuid, p_reason text, p_result text, p_correlation text, p_detail jsonb
) RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    INSERT INTO datamatic.audit_event (actor_id, actor_kind, action, resource_kind,
        scope_node_id, target_id, reason, result, correlation_id, detail)
    VALUES (p_actor, p_actor_kind, p_action, p_resource_kind, p_scope, p_target, p_reason,
        p_result, p_correlation, coalesce(p_detail, '{{}}'::jsonb))
$$;

-- Grant changes: authorised by the caller's own session, never by a parameter. Every
-- change, the access epoch bump and its audit record commit together or not at all.
CREATE FUNCTION datamatic.change_grants(
    p_target uuid, p_revoke uuid[], p_add_capability text[], p_add_scope uuid[],
    p_reason text, p_correlation text
) RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    target_kind text;
    g record;
    changed integer := 0;
    i integer;
BEGIN
    IF actor IS NULL THEN
        RAISE EXCEPTION 'not_authenticated' USING ERRCODE = '28000';
    END IF;
    IF p_target = actor THEN
        RAISE EXCEPTION 'self_change' USING ERRCODE = '42501';
    END IF;
    SELECT kind INTO target_kind FROM datamatic.employee WHERE id = p_target FOR UPDATE;
    IF target_kind IS NULL THEN
        RAISE EXCEPTION 'not_found' USING ERRCODE = '42501';
    END IF;
    IF coalesce(array_length(p_add_capability, 1), 0)
        <> coalesce(array_length(p_add_scope, 1), 0) THEN
        RAISE EXCEPTION 'invalid_request' USING ERRCODE = '22023';
    END IF;
    FOR g IN SELECT * FROM datamatic.access_grant
        WHERE id = ANY (coalesce(p_revoke, '{{}}')) AND employee_id = p_target
          AND revoked_at IS NULL FOR UPDATE
    LOOP
        IF NOT datamatic.may('access.grants.manage', g.scope_node_id) THEN
            RAISE EXCEPTION 'not_permitted' USING ERRCODE = '42501';
        END IF;
        UPDATE datamatic.access_grant SET revoked_at = now(), revoked_by = actor
            WHERE id = g.id;
        PERFORM datamatic.audit_write(actor, 'employee', 'access.grant.revoke', 'grant',
            g.scope_node_id, p_target, p_reason, 'changed', p_correlation,
            jsonb_build_object('capability', g.capability, 'grant_id', g.id));
        changed := changed + 1;
    END LOOP;
    IF coalesce(array_length(p_revoke, 1), 0) > changed THEN
        RAISE EXCEPTION 'not_found' USING ERRCODE = '42501';
    END IF;
    FOR i IN 1 .. coalesce(array_length(p_add_capability, 1), 0) LOOP
        IF NOT datamatic.may('access.grants.manage', p_add_scope[i]) THEN
            RAISE EXCEPTION 'not_permitted' USING ERRCODE = '42501';
        END IF;
        -- Only employees hold reporting or business grants. Service identities,
        -- customers and suppliers never do.
        IF target_kind <> 'employee' THEN
            RAISE EXCEPTION 'not_permitted' USING ERRCODE = '42501';
        END IF;
        -- Administering access is granted by a separate, higher process (DM-05).
        IF p_add_capability[i] LIKE 'access.%' THEN
            RAISE EXCEPTION 'not_permitted' USING ERRCODE = '42501';
        END IF;
        INSERT INTO datamatic.access_grant (employee_id, capability, scope_node_id, granted_by)
            VALUES (p_target, p_add_capability[i], p_add_scope[i], actor);
        PERFORM datamatic.audit_write(actor, 'employee', 'access.grant.add', 'grant',
            p_add_scope[i], p_target, p_reason, 'changed', p_correlation,
            jsonb_build_object('capability', p_add_capability[i]));
        changed := changed + 1;
    END LOOP;
    IF changed = 0 THEN
        RAISE EXCEPTION 'invalid_request' USING ERRCODE = '22023';
    END IF;
    UPDATE datamatic.employee SET access_epoch = access_epoch + 1, updated_at = now()
        WHERE id = p_target;
    RETURN changed;
END
$$;

-- Disable or mark an employee as exited: their sessions end and, on exit, their verified
-- phone numbers are released, in the same transaction as the audit record.
CREATE FUNCTION datamatic.set_employee_status(
    p_target uuid, p_status text, p_reason text, p_correlation text
) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    company uuid;
BEGIN
    IF actor IS NULL THEN
        RAISE EXCEPTION 'not_authenticated' USING ERRCODE = '28000';
    END IF;
    IF p_target = actor THEN
        RAISE EXCEPTION 'self_change' USING ERRCODE = '42501';
    END IF;
    IF p_status NOT IN ('active', 'disabled', 'exited') THEN
        RAISE EXCEPTION 'invalid_request' USING ERRCODE = '22023';
    END IF;
    SELECT id INTO company FROM datamatic.scope_node WHERE kind = 'company' LIMIT 1;
    IF NOT datamatic.may('access.employees.manage', company) THEN
        RAISE EXCEPTION 'not_permitted' USING ERRCODE = '42501';
    END IF;
    UPDATE datamatic.employee SET status = p_status, access_epoch = access_epoch + 1,
        updated_at = now() WHERE id = p_target;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'not_found' USING ERRCODE = '42501';
    END IF;
    IF p_status <> 'active' THEN
        UPDATE datamatic.session SET revoked_at = now(), revoke_reason = p_status
            WHERE employee_id = p_target AND revoked_at IS NULL;
    END IF;
    IF p_status = 'exited' THEN
        UPDATE datamatic.phone_link SET revoked_at = now(), revoke_reason = 'exited'
            WHERE employee_id = p_target AND revoked_at IS NULL;
    END IF;
    PERFORM datamatic.audit_write(actor, 'employee', 'access.employee.status', 'employee',
        company, p_target, p_reason, 'changed', p_correlation,
        jsonb_build_object('status', p_status));
END
$$;

-- An administrator ends an employee's verified phone links (transfer, exit, reported loss).
CREATE FUNCTION datamatic.revoke_phone_links(p_target uuid, p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    company uuid;
    ended integer;
BEGIN
    IF actor IS NULL THEN
        RAISE EXCEPTION 'not_authenticated' USING ERRCODE = '28000';
    END IF;
    SELECT id INTO company FROM datamatic.scope_node WHERE kind = 'company' LIMIT 1;
    IF NOT datamatic.may('access.employees.manage', company) THEN
        RAISE EXCEPTION 'not_permitted' USING ERRCODE = '42501';
    END IF;
    IF p_reason NOT IN ('transfer', 'exited', 'reported_loss', 'admin') THEN
        RAISE EXCEPTION 'invalid_request' USING ERRCODE = '22023';
    END IF;
    UPDATE datamatic.phone_link SET revoked_at = now(), revoke_reason = p_reason
        WHERE employee_id = p_target AND revoked_at IS NULL;
    GET DIAGNOSTICS ended = ROW_COUNT;
    PERFORM datamatic.audit_write(actor, 'employee', 'phone.link.revoke', 'phone_link',
        company, p_target, p_reason, 'changed', p_correlation,
        jsonb_build_object('links_ended', ended));
    RETURN ended;
END
$$;

-- Outlets the caller may read Today for, by key. Nothing about other outlets.
CREATE FUNCTION datamatic.readable_outlets(wanted text)
RETURNS TABLE (node_id uuid, key text, name text, timezone text, currency text, market text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT o.id, o.key, o.name, o.timezone, o.currency,
        (SELECT m.name FROM datamatic.scope_node m WHERE m.kind = 'market'
            AND datamatic.covers(m.id, o.id) LIMIT 1)
    FROM datamatic.scope_node o
    WHERE o.kind = 'outlet' AND datamatic.may(wanted, o.id)
    ORDER BY o.name
$$;

-- The node of an outlet key, only if the caller may read it: unknown and not-permitted
-- give the same NULL.
CREATE FUNCTION datamatic.permitted_outlet(wanted text, outlet_key text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT o.id FROM datamatic.scope_node o
    WHERE o.kind = 'outlet' AND o.key = outlet_key AND datamatic.may(wanted, o.id)
$$;

-- An administrator's view of one employee: metadata only, never business content.
CREATE FUNCTION datamatic.employee_grants(p_target uuid)
RETURNS TABLE (grant_id uuid, capability text, scope_kind text, scope_key text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
BEGIN
    RETURN QUERY
        SELECT g.id, g.capability, n.kind, n.key FROM datamatic.access_grant g
        JOIN datamatic.scope_node n ON n.id = g.scope_node_id
        WHERE g.employee_id = p_target AND g.revoked_at IS NULL
          AND datamatic.may('access.grants.manage', g.scope_node_id)
        ORDER BY g.capability, n.key;
END
$$;

-- Whether a verified number (by its keyed hash) is live for someone else. Asked only after
-- the caller proved possession of the number with a one-time code.
CREATE FUNCTION datamatic.phone_taken(p bytea) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT EXISTS (SELECT 1 FROM datamatic.phone_link l WHERE l.phone_hash = p
        AND l.revoked_at IS NULL
        AND l.employee_id IS DISTINCT FROM datamatic.current_employee())
$$;

CREATE FUNCTION datamatic.node_by_key(p_kind text, p_key text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT n.id FROM datamatic.scope_node n WHERE n.kind = p_kind AND n.key = p_key
      AND datamatic.may('access.grants.manage', n.id)
$$;

CREATE FUNCTION datamatic.refuse_audit_change() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'audit history is append-only' USING ERRCODE = '42501';
END
$$;
"""  # noqa: S608 - interpolates one integer constant, never input

POLICIES = """
ALTER TABLE datamatic.today_snapshot ENABLE ROW LEVEL SECURITY;
CREATE POLICY today_snapshot_read ON datamatic.today_snapshot FOR SELECT TO datamatic_runtime
    USING (datamatic.may('today.read', outlet_node_id));
ALTER TABLE datamatic.today_evidence ENABLE ROW LEVEL SECURITY;
CREATE POLICY today_evidence_read ON datamatic.today_evidence FOR SELECT TO datamatic_runtime
    USING (datamatic.may('today.read', outlet_node_id));
ALTER TABLE datamatic.supplier_record ENABLE ROW LEVEL SECURITY;
CREATE POLICY supplier_record_read ON datamatic.supplier_record FOR SELECT TO datamatic_runtime
    USING (datamatic.may('purchasing.supplier.read', outlet_node_id));
ALTER TABLE datamatic.scope_node ENABLE ROW LEVEL SECURITY;
CREATE POLICY scope_node_read ON datamatic.scope_node FOR SELECT TO datamatic_runtime
    USING (EXISTS (SELECT 1 FROM datamatic.access_grant g
        WHERE g.employee_id = datamatic.current_employee() AND g.revoked_at IS NULL
          AND datamatic.covers(g.scope_node_id, scope_node.id)));
ALTER TABLE datamatic.employee ENABLE ROW LEVEL SECURITY;
CREATE POLICY employee_self ON datamatic.employee FOR SELECT TO datamatic_runtime
    USING (id = datamatic.current_employee());
ALTER TABLE datamatic.access_grant ENABLE ROW LEVEL SECURITY;
CREATE POLICY access_grant_self ON datamatic.access_grant FOR SELECT TO datamatic_runtime
    USING (employee_id = datamatic.current_employee());
ALTER TABLE datamatic.phone_link ENABLE ROW LEVEL SECURITY;
CREATE POLICY phone_link_own ON datamatic.phone_link FOR ALL TO datamatic_runtime
    USING (employee_id = datamatic.current_employee())
    WITH CHECK (employee_id = datamatic.current_employee());
ALTER TABLE datamatic.phone_challenge ENABLE ROW LEVEL SECURITY;
CREATE POLICY phone_challenge_own ON datamatic.phone_challenge FOR ALL TO datamatic_runtime
    USING (employee_id = datamatic.current_employee())
    WITH CHECK (employee_id = datamatic.current_employee());
ALTER TABLE datamatic.audit_event ENABLE ROW LEVEL SECURITY;
CREATE POLICY audit_event_insert ON datamatic.audit_event FOR INSERT TO datamatic_runtime
    WITH CHECK (true);
CREATE TRIGGER audit_event_append_only BEFORE UPDATE OR DELETE ON datamatic.audit_event
    FOR EACH ROW EXECUTE FUNCTION datamatic.refuse_audit_change();
CREATE TRIGGER audit_event_no_truncate BEFORE TRUNCATE ON datamatic.audit_event
    FOR EACH STATEMENT EXECUTE FUNCTION datamatic.refuse_audit_change();
"""

PRIVILEGES = f"""
REVOKE ALL ON ALL TABLES IN SCHEMA datamatic FROM {RUNTIME};
GRANT SELECT ON datamatic.today_snapshot, datamatic.today_evidence, datamatic.scope_node,
    datamatic.scope_edge, datamatic.employee, datamatic.access_grant TO {RUNTIME};
GRANT SELECT (id, outlet_node_id, supplier_name, reference, amount, currency)
    ON datamatic.supplier_record TO {RUNTIME};
GRANT SELECT, INSERT, UPDATE, DELETE ON datamatic.auth_transaction TO {RUNTIME};
GRANT SELECT, INSERT, UPDATE ON datamatic.session TO {RUNTIME};
GRANT SELECT, INSERT, UPDATE ON datamatic.phone_link, datamatic.phone_challenge TO {RUNTIME};
GRANT INSERT ON datamatic.audit_event TO {RUNTIME};
GRANT SELECT ON datamatic.alembic_version TO {RUNTIME};
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA datamatic FROM PUBLIC;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA datamatic TO {RUNTIME};
REVOKE EXECUTE ON FUNCTION datamatic.refuse_audit_change() FROM {RUNTIME};
"""


def upgrade() -> None:
    op.execute(TABLES)
    op.execute(FUNCTIONS)
    op.execute(POLICIES)
    op.execute(PRIVILEGES)
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0002 identity)'")


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE datamatic.today_evidence, datamatic.today_snapshot,
            datamatic.supplier_record, datamatic.phone_challenge, datamatic.phone_link,
            datamatic.audit_event, datamatic.session, datamatic.auth_transaction,
            datamatic.access_grant, datamatic.identity_link, datamatic.employee,
            datamatic.scope_edge, datamatic.scope_node CASCADE;
        DROP FUNCTION datamatic.session_hash(), datamatic.current_employee(),
            datamatic.covers(uuid, uuid), datamatic.may(text, uuid), datamatic.release_gate(),
            datamatic.resolve_identity(text, text), datamatic.session_state(bytea),
            datamatic.audit_write(uuid, text, text, text, uuid, uuid, text, text, text, jsonb),
            datamatic.change_grants(uuid, uuid[], text[], uuid[], text, text),
            datamatic.set_employee_status(uuid, text, text, text),
            datamatic.revoke_phone_links(uuid, text, text),
            datamatic.readable_outlets(text), datamatic.permitted_outlet(text, text),
            datamatic.employee_grants(uuid), datamatic.node_by_key(text, text),
            datamatic.phone_taken(bytea),
            datamatic.refuse_audit_change();
        COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (baseline 0001)';
        """
    )
