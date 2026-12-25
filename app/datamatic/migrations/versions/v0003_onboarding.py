"""Onboarding: first administrator, organisation and owners, source mappings, connections.

Revision ID: 0003_onboarding
Revises: 0002_identity

Additive to 0002: every DM-04 table, function and policy keeps its meaning, so a populated
DM-04 database upgrades in place and the DM-04 API still runs against this schema.

* **First administrator.** An operator designates one exact issuer and subject outside the
  web runtime (``python -m app.datamatic.db designate-admin``). That creates a *pending*
  employee who may hold a *setup* session only after normal company sign-in with MFA. The
  claim (``claim_installation``) is one transaction: the singleton ``installation`` row (its
  primary key is the concurrency guarantee), the company, the administrator's grants, the
  consumed designation and the audit record commit together or not at all. A database that
  already had a company when this migration ran is marked ``upgraded``: it is set up, and
  nothing here can award it a new administrator.
* **Last administrator.** A deferred constraint trigger refuses any commit that would leave a
  claimed installation without an active employee holding an unexpiring company-level
  administration grant. It locks the installation row, so two concurrent removals serialise.
* **Organisation.** Scope nodes gain a status, a revision, a trading-day cutoff and an opening
  date; every change keeps the previous values in ``scope_node_history``. Owners are a
  separate history (``scope_owner``) and grant nothing.
* **Mappings.** A preview stores a batch (never a mapping). Confirmation applies the batch once,
  rechecks access and refuses a stale base revision.
* **Connections.** A registry of company channel accounts that holds opaque credential
  references only (the handle is never readable by the runtime role). A local check is bound
  to the connection's revision, so a delayed result for an older revision changes nothing.

Writes go through SECURITY DEFINER functions that authorise against the caller's own
session and write their audit record in the same transaction. Reads of the new scoped tables
are subject to row-level security for the runtime role.
"""

from __future__ import annotations

from alembic import op

revision = "0003_onboarding"
down_revision = "0002_identity"
branch_labels = None
depends_on = None

RUNTIME = "datamatic_runtime"

PROVIDERS = (
    "'whatsapp', 'gmail', 'outlook', 'instagram', 'facebook_page', 'google_business_profile'"
)

TABLES = f"""
ALTER TABLE datamatic.employee DROP CONSTRAINT employee_status_check;
ALTER TABLE datamatic.employee ADD CONSTRAINT employee_status_check
    CHECK (status IN ('active', 'disabled', 'exited', 'pending'));
ALTER TABLE datamatic.session ADD COLUMN purpose text NOT NULL DEFAULT 'company'
    CHECK (purpose IN ('company', 'setup'));
ALTER TABLE datamatic.access_grant
    ADD COLUMN role text CHECK (role IS NULL OR role ~ '^[a-z][a-z0-9_]{{0,40}}$'),
    ADD COLUMN reason text CHECK (reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{{0,60}}$');

ALTER TABLE datamatic.scope_node
    ADD COLUMN status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('draft', 'active', 'inactive')),
    ADD COLUMN trading_day_cutoff time,
    ADD COLUMN opens_on date,
    ADD COLUMN revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
    ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();
CREATE UNIQUE INDEX scope_node_one_company ON datamatic.scope_node ((true))
    WHERE kind = 'company';

CREATE TABLE datamatic.installation (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    origin text NOT NULL CHECK (origin IN ('claimed', 'upgraded')),
    company_id uuid REFERENCES datamatic.scope_node (id),
    claimed_by uuid REFERENCES datamatic.employee (id),
    designation_id uuid,
    claimed_at timestamptz NOT NULL DEFAULT now()
);
-- A database that already has a company is already set up.
INSERT INTO datamatic.installation (origin, company_id)
    SELECT 'upgraded', id FROM datamatic.scope_node WHERE kind = 'company';

CREATE TABLE datamatic.admin_designation (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    issuer text NOT NULL CHECK (length(issuer) BETWEEN 8 AND 300),
    subject text NOT NULL CHECK (length(subject) BETWEEN 1 AND 200),
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    revoked_at timestamptz,
    CHECK (expires_at > created_at AND expires_at <= created_at + interval '4 hours')
);
CREATE UNIQUE INDEX admin_designation_one_live ON datamatic.admin_designation ((true))
    WHERE consumed_at IS NULL AND revoked_at IS NULL;

CREATE TABLE datamatic.scope_node_history (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    revision integer NOT NULL,
    previous jsonb NOT NULL CHECK (jsonb_typeof(previous) = 'object'),
    changed_by uuid REFERENCES datamatic.employee (id),
    changed_at timestamptz NOT NULL DEFAULT now(),
    reason text NOT NULL CHECK (reason ~ '^[a-z][a-z0-9_]{{0,60}}$')
);

CREATE TABLE datamatic.scope_owner (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    employee_id uuid NOT NULL REFERENCES datamatic.employee (id),
    assigned_by uuid REFERENCES datamatic.employee (id),
    assigned_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    ended_by uuid REFERENCES datamatic.employee (id),
    reason text NOT NULL CHECK (reason ~ '^[a-z][a-z0-9_]{{0,60}}$')
);
CREATE UNIQUE INDEX scope_owner_current ON datamatic.scope_owner (node_id)
    WHERE ended_at IS NULL;

CREATE TABLE datamatic.mapping_source (
    source text NOT NULL CHECK (source ~ '^[a-z0-9][a-z0-9-]{{0,40}}$'),
    account text NOT NULL CHECK (account ~ '^[a-z0-9][a-z0-9-]{{0,62}}$'),
    company_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
    reviewer_id uuid REFERENCES datamatic.employee (id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, account)
);
CREATE TABLE datamatic.source_mapping (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source text NOT NULL,
    account text NOT NULL,
    source_code text NOT NULL CHECK (source_code ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{{0,63}}$'),
    decision text NOT NULL CHECK (decision IN ('mapped', 'excluded')),
    destination_id uuid REFERENCES datamatic.scope_node (id),
    scope_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    effective_from date NOT NULL,
    effective_to date,
    exclude_reason text CHECK (exclude_reason IS NULL
        OR exclude_reason ~ '^[a-z][a-z0-9_]{{0,40}}$'),
    revision integer NOT NULL,
    decided_by uuid NOT NULL REFERENCES datamatic.employee (id),
    decided_at timestamptz NOT NULL DEFAULT now(),
    reason text NOT NULL CHECK (reason ~ '^[a-z][a-z0-9_]{{0,60}}$'),
    batch_id uuid,
    superseded_at timestamptz,
    FOREIGN KEY (source, account) REFERENCES datamatic.mapping_source (source, account),
    CHECK ((decision = 'mapped') = (destination_id IS NOT NULL)),
    CHECK ((decision = 'excluded') = (exclude_reason IS NOT NULL)),
    CHECK (effective_to IS NULL OR effective_to >= effective_from)
);
CREATE INDEX source_mapping_live ON datamatic.source_mapping (source, account, source_code)
    WHERE superseded_at IS NULL;
CREATE TABLE datamatic.mapping_batch (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source text NOT NULL,
    account text NOT NULL,
    created_by uuid NOT NULL REFERENCES datamatic.employee (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    base_revision integer NOT NULL,
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{{64}}$'),
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    summary jsonb NOT NULL CHECK (jsonb_typeof(summary) = 'object'),
    confirmed_at timestamptz,
    confirmed_by uuid REFERENCES datamatic.employee (id),
    applied integer,
    FOREIGN KEY (source, account) REFERENCES datamatic.mapping_source (source, account)
);
-- Synthetic source lines for the reconciliation preview. Seeded by tests only; never by a
-- migration. A preview reads them; nothing here writes Today or any published figure.
CREATE TABLE datamatic.source_sample (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source text NOT NULL,
    account text NOT NULL,
    source_code text NOT NULL,
    trading_date date NOT NULL,
    amount numeric(14, 2) NOT NULL,
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{{3}}$'),
    company_id uuid NOT NULL REFERENCES datamatic.scope_node (id)
);

CREATE TABLE datamatic.credential_reference (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    provider_account_id text NOT NULL
        CHECK (provider_account_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:@-]{{0,127}}$'),
    store text NOT NULL CHECK (store IN ('test')),
    handle text NOT NULL UNIQUE CHECK (handle ~ '^test-cred:[a-z0-9-]{{8,80}}$'),
    label text NOT NULL CHECK (label ~ '^[A-Za-z0-9 ._-]{{1,60}}$'),
    approved_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
-- The isolated test adapter's store (development only): what a synthetic handle resolves to.
CREATE TABLE datamatic.test_credential_store (
    handle text PRIMARY KEY,
    valid_until timestamptz NOT NULL,
    latency_ms integer NOT NULL DEFAULT 0 CHECK (latency_ms BETWEEN 0 AND 10000),
    accounts text[] NOT NULL DEFAULT '{{}}'
);
CREATE TABLE datamatic.connection (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    provider_account_id text NOT NULL
        CHECK (provider_account_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:@-]{{0,127}}$'),
    display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 120),
    account_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    parent_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    owner_id uuid REFERENCES datamatic.employee (id),
    allowed_operations text[] NOT NULL DEFAULT '{{}}',
    routing text NOT NULL CHECK (routing IN ('single_outlet', 'brand', 'explicit')),
    state text NOT NULL CHECK (state IN ('draft', 'needs_mapping', 'ready_local',
        'needs_reauth', 'disabled', 'revoked')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
    credential_ref_id uuid REFERENCES datamatic.credential_reference (id),
    authorised_until timestamptz,
    last_verified_at timestamptz,
    last_sync_at timestamptz,
    provider_verified_at timestamptz,
    failure_reason text CHECK (failure_reason IS NULL
        OR failure_reason ~ '^[a-z][a-z0-9_]{{0,40}}$'),
    created_by uuid REFERENCES datamatic.employee (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX connection_one_live ON datamatic.connection (provider, provider_account_id)
    WHERE state <> 'revoked';
CREATE TABLE datamatic.connection_scope (
    connection_id uuid NOT NULL REFERENCES datamatic.connection (id),
    node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    route_key text CHECK (route_key IS NULL OR route_key ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{{0,63}}$'),
    PRIMARY KEY (connection_id, node_id)
);
CREATE TABLE datamatic.connection_check (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    connection_id uuid NOT NULL REFERENCES datamatic.connection (id),
    revision integer NOT NULL,
    started_by uuid NOT NULL REFERENCES datamatic.employee (id),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    outcome text CHECK (outcome IN ('ok', 'expired', 'failed', 'stale', 'unavailable'))
);
CREATE TABLE datamatic.connection_review (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    provider_account_id text NOT NULL,
    found_via uuid REFERENCES datamatic.connection (id),
    reason text NOT NULL CHECK (reason IN ('unknown_account', 'ambiguous_scope')),
    scope_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    found_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    resolved_by uuid REFERENCES datamatic.employee (id),
    resolution text CHECK (resolution IS NULL OR resolution ~ '^[a-z][a-z0-9_]{{0,60}}$')
);
CREATE UNIQUE INDEX connection_review_open
    ON datamatic.connection_review (provider, provider_account_id, reason)
    WHERE resolved_at IS NULL;
"""  # noqa: S608 - interpolates fixed provider constants, never input

# Every function below runs with a fixed search_path. Errors are fixed codes (the message is
# the code), never values; the API maps them to its own fixed answers.
FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION datamatic.current_employee() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT s.employee_id
    FROM datamatic.session s JOIN datamatic.employee e ON e.id = s.employee_id
    WHERE s.token_hash = datamatic.session_hash()
      AND s.revoked_at IS NULL AND s.purpose = 'company'
      AND now() < s.idle_expires_at AND now() < s.absolute_expires_at
      AND e.status = 'active' AND e.kind = 'employee'
$$;

CREATE FUNCTION datamatic.company_node() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT coalesce((SELECT company_id FROM datamatic.installation),
        (SELECT id FROM datamatic.scope_node WHERE kind = 'company'))
$$;

CREATE FUNCTION datamatic.designation_live(iss text, sub text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT NOT EXISTS (SELECT 1 FROM datamatic.installation) AND EXISTS (
        SELECT 1 FROM datamatic.admin_designation d
        JOIN datamatic.employee e ON e.id = d.employee_id
        JOIN datamatic.identity_link l ON l.employee_id = e.id
            AND l.issuer = d.issuer AND l.subject = d.subject
        WHERE d.issuer = iss AND d.subject = sub AND d.consumed_at IS NULL
          AND d.revoked_at IS NULL AND now() < d.expires_at
          AND e.status = 'pending' AND e.kind = 'employee')
$$;

-- Like session_state (0002), plus the session's purpose. A setup session is valid only while
-- its employee is pending and their designation is still live.
CREATE FUNCTION datamatic.session_lookup(h bytea)
RETURNS TABLE (session_id uuid, employee_id uuid, valid boolean, matched_current boolean,
    db_now timestamptz, rotated_at timestamptz, last_seen_at timestamptz,
    idle_expires_at timestamptz, absolute_expires_at timestamptz, current_hash bytea,
    display_name text, role_label text, access_epoch bigint, purpose text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT s.id, s.employee_id,
        s.revoked_at IS NULL AND now() < s.idle_expires_at AND now() < s.absolute_expires_at
            AND e.kind = 'employee'
            AND ((s.purpose = 'company' AND e.status = 'active')
                OR (s.purpose = 'setup' AND e.status = 'pending' AND EXISTS (
                    SELECT 1 FROM datamatic.identity_link l
                    WHERE l.employee_id = e.id AND datamatic.designation_live(l.issuer, l.subject))))
            AND (s.token_hash = h OR (s.previous_token_hash = h
                AND now() < coalesce(s.previous_valid_until, '-infinity'))),
        s.token_hash = h, now(), s.rotated_at, s.last_seen_at, s.idle_expires_at,
        s.absolute_expires_at, s.token_hash, e.display_name, e.role_label, e.access_epoch,
        s.purpose
    FROM datamatic.session s JOIN datamatic.employee e ON e.id = s.employee_id
    WHERE h IS NOT NULL AND (s.token_hash = h OR s.previous_token_hash = h)
$$;

CREATE FUNCTION datamatic.is_admin_capability(c text) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT c IN ('access.administrators.manage', 'access.employees.manage')
$$;

CREATE FUNCTION datamatic.guard_last_administrator() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    company uuid;
    remaining integer;
BEGIN
    -- The lock serialises concurrent removals: the second waits, then counts again.
    SELECT company_id INTO company FROM datamatic.installation FOR UPDATE;
    IF company IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT count(DISTINCT g.employee_id) INTO remaining
    FROM datamatic.access_grant g JOIN datamatic.employee e ON e.id = g.employee_id
    WHERE datamatic.is_admin_capability(g.capability) AND g.scope_node_id = company
      AND g.revoked_at IS NULL AND g.valid_until IS NULL AND g.valid_from <= now()
      AND e.status = 'active' AND e.kind = 'employee';
    IF remaining = 0 THEN
        RAISE EXCEPTION 'last_administrator' USING ERRCODE = '42501';
    END IF;
    RETURN NULL;
END
$$;

CREATE FUNCTION datamatic.trading_date(p_timezone text, p_cutoff time, p_at timestamptz)
RETURNS date
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT ((p_at AT TIME ZONE p_timezone) - coalesce(p_cutoff, time '00:00')::interval)::date
$$;

CREATE FUNCTION datamatic.valid_timezone(p_timezone text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT p_timezone IS NOT NULL
        AND EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names WHERE name = p_timezone)
$$;

CREATE FUNCTION datamatic.fail(code text, state text DEFAULT 'P0001') RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION USING MESSAGE = code, ERRCODE = state;
END
$$;

-- ── the first administrator ──────────────────────────────────────────────────────

CREATE FUNCTION datamatic.claim_installation(p_company_key text, p_company_name text,
    p_timezone text, p_currency text, p_correlation text)
RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    s record;
    d record;
    company uuid;
    cap text;
BEGIN
    SELECT se.id AS session_id, se.employee_id, se.auth_acr INTO s
    FROM datamatic.session se JOIN datamatic.employee e ON e.id = se.employee_id
    WHERE se.token_hash = datamatic.session_hash() AND se.revoked_at IS NULL
      AND se.purpose = 'setup' AND now() < se.idle_expires_at
      AND now() < se.absolute_expires_at AND e.kind = 'employee' AND e.status = 'pending';
    IF s.session_id IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF s.auth_acr <> 'mfa' THEN
        PERFORM datamatic.fail('mfa_required', '28000');
    END IF;
    -- The designation is locked first: a second claimant waits here, then sees it used.
    SELECT ad.* INTO d FROM datamatic.admin_designation ad
    JOIN datamatic.identity_link l ON l.employee_id = ad.employee_id
        AND l.issuer = ad.issuer AND l.subject = ad.subject
    WHERE ad.employee_id = s.employee_id
    ORDER BY ad.created_at DESC LIMIT 1 FOR UPDATE OF ad;
    IF EXISTS (SELECT 1 FROM datamatic.installation) THEN
        PERFORM datamatic.fail('already_claimed', '23505');
    END IF;
    IF d.id IS NULL OR d.revoked_at IS NOT NULL OR d.consumed_at IS NOT NULL THEN
        PERFORM datamatic.fail('designation_invalid', '42501');
    END IF;
    IF d.expires_at <= now() THEN
        PERFORM datamatic.fail('designation_expired', '42501');
    END IF;
    IF NOT datamatic.valid_timezone(p_timezone) OR p_currency !~ '^[A-Z]{3}$' THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    BEGIN
        INSERT INTO datamatic.scope_node (kind, key, name, timezone, currency, status)
            VALUES ('company', p_company_key, p_company_name, p_timezone, p_currency, 'active')
            RETURNING id INTO company;
        INSERT INTO datamatic.installation (origin, company_id, claimed_by, designation_id)
            VALUES ('claimed', company, s.employee_id, d.id);
    EXCEPTION WHEN unique_violation THEN
        PERFORM datamatic.fail('already_claimed', '23505');
    END;
    UPDATE datamatic.admin_designation SET consumed_at = now() WHERE id = d.id;
    UPDATE datamatic.employee SET status = 'active', access_epoch = access_epoch + 1,
        updated_at = now() WHERE id = s.employee_id;
    -- Administrative scope only: no business reading of any kind.
    FOREACH cap IN ARRAY ARRAY['access.administrators.manage', 'access.employees.manage',
        'access.grants.manage', 'organisation.manage', 'mapping.review',
        'audit.metadata.read']
    LOOP
        INSERT INTO datamatic.access_grant (employee_id, capability, scope_node_id, granted_by,
            role, reason) VALUES (s.employee_id, cap, company, NULL, 'administrator',
            'first_administrator');
    END LOOP;
    UPDATE datamatic.session SET purpose = 'company' WHERE id = s.session_id;
    PERFORM datamatic.audit_write(s.employee_id, 'employee', 'setup.claim', 'installation',
        company, s.employee_id, 'first_administrator', 'changed', p_correlation,
        jsonb_build_object('designation_id', d.id));
    RETURN company;
END
$$;

CREATE FUNCTION datamatic.setup_state()
RETURNS TABLE (claimed boolean, origin text, company_key text, company_name text,
    company_timezone text, company_currency text, claimed_at timestamptz, viewer_pending boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT i.singleton IS NOT NULL, i.origin, c.key, c.name, c.timezone, c.currency,
        i.claimed_at,
        EXISTS (SELECT 1 FROM datamatic.session se JOIN datamatic.employee e
            ON e.id = se.employee_id WHERE se.token_hash = datamatic.session_hash()
            AND se.purpose = 'setup' AND se.revoked_at IS NULL AND e.status = 'pending')
    FROM (SELECT 1) one
    LEFT JOIN datamatic.installation i ON true
    LEFT JOIN datamatic.scope_node c ON c.id = i.company_id
        AND (datamatic.current_employee() IS NOT NULL)
$$;

-- ── organisation ─────────────────────────────────────────────────────────────────

CREATE FUNCTION datamatic.node_snapshot(p_node uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT jsonb_build_object('name', n.name, 'timezone', n.timezone, 'currency', n.currency,
        'trading_day_cutoff', n.trading_day_cutoff, 'opens_on', n.opens_on, 'status', n.status,
        'revision', n.revision)
    FROM datamatic.scope_node n WHERE n.id = p_node
$$;

CREATE FUNCTION datamatic.node_parents(p_node uuid) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT coalesce(array_agg(p.kind || ':' || p.key ORDER BY p.kind, p.key), '{}')
    FROM datamatic.scope_edge e JOIN datamatic.scope_node p ON p.id = e.parent_id
    WHERE e.child_id = p_node
$$;

CREATE FUNCTION datamatic.org_create_node(p_kind text, p_key text, p_name text,
    p_parents text[], p_timezone text, p_currency text, p_cutoff time, p_opens_on date,
    p_reason text, p_correlation text)
RETURNS TABLE (node_id uuid, created boolean, node_revision integer)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    company uuid := (SELECT company_id FROM datamatic.installation);
    ref text;
    pid uuid;
    parent_ids uuid[] := '{}';
    parent_kinds text[] := '{}';
    want text[];
    existing record;
    new_id uuid;
    sorted_parents text[];
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF company IS NULL OR p_kind NOT IN ('market', 'brand', 'legal_entity', 'outlet',
        'kitchen', 'project') THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    FOREACH ref IN ARRAY coalesce(p_parents, '{}') LOOP
        SELECT id INTO pid FROM datamatic.scope_node
            WHERE kind = split_part(ref, ':', 1) AND key = split_part(ref, ':', 2);
        -- An unknown parent and one outside the caller's scope get the same answer.
        IF pid IS NULL OR NOT datamatic.may('organisation.manage', pid) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
        IF pid = ANY (parent_ids) THEN
            PERFORM datamatic.fail('invalid_parentage', '22023');
        END IF;
        parent_ids := parent_ids || pid;
        parent_kinds := parent_kinds || split_part(ref, ':', 1);
    END LOOP;
    want := CASE p_kind
        WHEN 'outlet' THEN ARRAY['brand', 'legal_entity', 'market']
        WHEN 'kitchen' THEN ARRAY['legal_entity']
        WHEN 'project' THEN ARRAY['brand', 'market']
        ELSE ARRAY['company'] END;
    IF (SELECT array_agg(k ORDER BY k) FROM unnest(parent_kinds) k) IS DISTINCT FROM want THEN
        PERFORM datamatic.fail('invalid_parentage', '22023');
    END IF;
    IF p_kind IN ('outlet', 'project') AND NOT datamatic.valid_timezone(p_timezone) THEN
        PERFORM datamatic.fail('invalid_timezone', '22023');
    END IF;
    IF p_timezone IS NOT NULL AND NOT datamatic.valid_timezone(p_timezone) THEN
        PERFORM datamatic.fail('invalid_timezone', '22023');
    END IF;
    IF (p_kind = 'outlet' AND (p_currency IS NULL OR p_cutoff IS NULL))
        OR (p_kind = 'project' AND p_opens_on IS NULL)
        OR (p_kind <> 'project' AND p_opens_on IS NOT NULL)
        OR (p_kind <> 'outlet' AND p_cutoff IS NOT NULL)
        OR (p_currency IS NOT NULL AND p_currency !~ '^[A-Z]{3}$') THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    SELECT n.id, n.name, n.timezone, n.currency, n.trading_day_cutoff, n.opens_on, n.revision
        INTO existing FROM datamatic.scope_node n WHERE n.kind = p_kind AND n.key = p_key;
    sorted_parents := (SELECT coalesce(array_agg(r ORDER BY r), '{}') FROM unnest(p_parents) r);
    IF existing.id IS NOT NULL THEN
        -- A retry of the same save is answered with the saved node; anything else conflicts.
        IF NOT datamatic.may('organisation.manage', existing.id) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
        IF existing.name = p_name AND existing.timezone IS NOT DISTINCT FROM p_timezone
            AND existing.currency IS NOT DISTINCT FROM p_currency
            AND existing.trading_day_cutoff IS NOT DISTINCT FROM p_cutoff
            AND existing.opens_on IS NOT DISTINCT FROM p_opens_on
            AND datamatic.node_parents(existing.id) = sorted_parents THEN
            RETURN QUERY SELECT existing.id, false, existing.revision;
            RETURN;
        END IF;
        PERFORM datamatic.fail('conflict', '23505');
    END IF;
    INSERT INTO datamatic.scope_node (kind, key, name, timezone, currency, trading_day_cutoff,
        opens_on, status)
    VALUES (p_kind, p_key, p_name, p_timezone, p_currency, p_cutoff, p_opens_on,
        CASE WHEN p_kind IN ('outlet', 'project') THEN 'draft' ELSE 'active' END)
    RETURNING id INTO new_id;
    INSERT INTO datamatic.scope_edge (parent_id, child_id)
        SELECT unnest(parent_ids), new_id;
    PERFORM datamatic.audit_write(actor, 'employee', 'organisation.node.create',
        'scope_node', new_id, new_id, p_reason, 'changed', p_correlation,
        jsonb_build_object('kind', p_kind));
    RETURN QUERY SELECT new_id, true, 1;
END
$$;

CREATE FUNCTION datamatic.org_owner_state(p_node uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN n.kind NOT IN ('outlet', 'project') THEN 'not_required'
        WHEN o.id IS NULL THEN 'missing'
        WHEN e.status <> 'active' THEN 'owner_inactive'
        ELSE 'assigned' END
    FROM datamatic.scope_node n
    LEFT JOIN datamatic.scope_owner o ON o.node_id = n.id AND o.ended_at IS NULL
    LEFT JOIN datamatic.employee e ON e.id = o.employee_id
    WHERE n.id = p_node
$$;

CREATE FUNCTION datamatic.org_update_node(p_kind text, p_key text, p_expected_revision integer,
    p_name text, p_timezone text, p_currency text, p_cutoff time, p_opens_on date,
    p_status text, p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    n record;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT * INTO n FROM datamatic.scope_node WHERE kind = p_kind AND key = p_key
        FOR NO KEY UPDATE;
    IF n.id IS NULL OR n.kind = 'business_account'
        OR NOT datamatic.may('organisation.manage', n.id) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF n.revision <> p_expected_revision THEN
        PERFORM datamatic.fail('stale', '40001');
    END IF;
    IF p_status NOT IN ('draft', 'active', 'inactive')
        OR (p_status = 'draft' AND n.status <> 'draft')
        OR (n.kind = 'company' AND p_status <> 'active')
        OR (p_timezone IS NOT NULL AND NOT datamatic.valid_timezone(p_timezone))
        OR (n.kind IN ('outlet', 'project') AND p_timezone IS NULL)
        OR (n.kind = 'outlet' AND (p_currency IS NULL OR p_cutoff IS NULL))
        OR (n.kind = 'project' AND p_opens_on IS NULL)
        OR (n.kind <> 'project' AND p_opens_on IS NOT NULL)
        OR (n.kind <> 'outlet' AND p_cutoff IS NOT NULL)
        OR (p_currency IS NOT NULL AND p_currency !~ '^[A-Z]{3}$') THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    IF p_status = 'active' AND n.status <> 'active'
        AND datamatic.org_owner_state(n.id) NOT IN ('assigned', 'not_required') THEN
        -- Activation needs an accountable, active owner. Nothing is reassigned silently.
        PERFORM datamatic.fail('ownership_unresolved', '23514');
    END IF;
    INSERT INTO datamatic.scope_node_history (node_id, revision, previous, changed_by, reason)
        VALUES (n.id, n.revision, datamatic.node_snapshot(n.id), actor, p_reason);
    UPDATE datamatic.scope_node SET name = p_name, timezone = p_timezone,
        currency = p_currency, trading_day_cutoff = p_cutoff, opens_on = p_opens_on,
        status = p_status, revision = revision + 1, updated_at = now()
        WHERE id = n.id;
    PERFORM datamatic.audit_write(actor, 'employee', 'organisation.node.update', 'scope_node',
        n.id, n.id, p_reason, 'changed', p_correlation,
        jsonb_build_object('status', p_status, 'revision', n.revision + 1));
    RETURN n.revision + 1;
END
$$;

CREATE FUNCTION datamatic.org_assign_owner(p_kind text, p_key text, p_expected_revision integer,
    p_employee uuid, p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    n record;
    owner_ok boolean;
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
    SELECT status = 'active' AND kind = 'employee' INTO owner_ok
        FROM datamatic.employee WHERE id = p_employee;
    IF owner_ok IS NOT TRUE THEN
        PERFORM datamatic.fail('owner_inactive', '22023');
    END IF;
    UPDATE datamatic.scope_owner SET ended_at = now(), ended_by = actor
        WHERE node_id = n.id AND ended_at IS NULL;
    -- Ownership is accountability. It grants nothing: reporting rights stay as they were.
    INSERT INTO datamatic.scope_owner (node_id, employee_id, assigned_by, reason)
        VALUES (n.id, p_employee, actor, p_reason);
    INSERT INTO datamatic.scope_node_history (node_id, revision, previous, changed_by, reason)
        VALUES (n.id, n.revision, datamatic.node_snapshot(n.id), actor, p_reason);
    UPDATE datamatic.scope_node SET revision = revision + 1, updated_at = now() WHERE id = n.id;
    PERFORM datamatic.audit_write(actor, 'employee', 'organisation.owner.assign', 'scope_node',
        n.id, p_employee, p_reason, 'changed', p_correlation, '{}'::jsonb);
    RETURN n.revision + 1;
END
$$;

CREATE FUNCTION datamatic.org_nodes()
RETURNS TABLE (node_id uuid, kind text, key text, name text, parents text[], timezone text,
    currency text, trading_day_cutoff time, opens_on date, status text, revision integer,
    owner_id uuid, owner_name text, owner_since timestamptz, ownership text,
    updated_at timestamptz, may_manage boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    -- Organisation administrators, mapping reviewers and stewards see the records they cover.
    -- Connection administrators see only the company, markets, brands and outlets a connection
    -- can route to (names and codes, never owners): structure, not business content.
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
        OR datamatic.may('social.source.manage', n.id))))
    ORDER BY array_position(ARRAY['company', 'market', 'brand', 'legal_entity', 'outlet',
        'kitchen', 'project'], n.kind), n.name, n.key
$$;

CREATE FUNCTION datamatic.org_owner_history(p_kind text, p_key text)
RETURNS TABLE (owner_name text, assigned_at timestamptz, ended_at timestamptz, reason text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT e.display_name, o.assigned_at, o.ended_at, o.reason
    FROM datamatic.scope_node n JOIN datamatic.scope_owner o ON o.node_id = n.id
    JOIN datamatic.employee e ON e.id = o.employee_id
    WHERE n.kind = p_kind AND n.key = p_key AND datamatic.may('organisation.manage', n.id)
    ORDER BY o.assigned_at DESC
$$;

-- ── people and access ────────────────────────────────────────────────────────────

CREATE FUNCTION datamatic.holds_anywhere(wanted text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT EXISTS (SELECT 1 FROM datamatic.access_grant g
        WHERE g.employee_id = datamatic.current_employee() AND g.capability = wanted
          AND g.revoked_at IS NULL AND g.valid_from <= now()
          AND (g.valid_until IS NULL OR now() < g.valid_until))
$$;

CREATE FUNCTION datamatic.people_directory()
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
      AND (datamatic.may('access.employees.manage', datamatic.company_node())
        OR datamatic.holds_anywhere('access.grants.manage')
        OR datamatic.holds_anywhere('organisation.manage')
        OR datamatic.holds_anywhere('whatsapp.connection.manage')
        OR datamatic.holds_anywhere('mail.mailbox.manage')
        OR datamatic.holds_anywhere('instagram.account.manage')
        OR datamatic.holds_anywhere('social.source.manage'))
    ORDER BY e.display_name
$$;

CREATE FUNCTION datamatic.may_administer_grant(p_capability text, p_scope uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT CASE WHEN p_capability LIKE 'access.%'
        THEN datamatic.may('access.administrators.manage', datamatic.company_node())
            AND p_scope = datamatic.company_node()
            OR (p_capability = 'access.grants.manage'
                AND datamatic.may('access.administrators.manage', datamatic.company_node()))
        ELSE datamatic.may('access.grants.manage', p_scope) END
$$;

CREATE FUNCTION datamatic.employee_access(p_target uuid)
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
      AND (datamatic.may_administer_grant(g.capability, g.scope_node_id)
        OR (p_target = datamatic.current_employee()))
    ORDER BY g.role NULLS LAST, g.capability, n.key
$$;

CREATE FUNCTION datamatic.change_access(p_target uuid, p_revoke uuid[], p_expire uuid[],
    p_expire_at timestamptz, p_role text, p_add_capability text[], p_add_scope uuid[],
    p_add_until timestamptz, p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    t record;
    g record;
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
    IF t.id IS NULL OR t.kind <> 'employee' THEN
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
    RETURN changed;
END
$$;

CREATE FUNCTION datamatic.node_for_admin(p_kind text, p_key text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT n.id FROM datamatic.scope_node n WHERE n.kind = p_kind AND n.key = p_key
      AND (datamatic.may('access.grants.manage', n.id)
        OR (n.kind = 'company'
            AND datamatic.may('access.administrators.manage', n.id)))
$$;

-- ── source mappings ──────────────────────────────────────────────────────────────

CREATE FUNCTION datamatic.mapping_destinations()
RETURNS TABLE (node_id uuid, kind text, key text, name text, status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT n.id, n.kind, n.key, n.name, n.status FROM datamatic.scope_node n
    WHERE n.kind IN ('outlet', 'kitchen', 'project') AND datamatic.may('mapping.review', n.id)
$$;

CREATE FUNCTION datamatic.mapping_sources()
RETURNS TABLE (source text, account text, revision integer, reviewer_name text,
    updated_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    -- The source's name, revision and reviewer: enough for a finance reviewer to open its
    -- reconciliation. Codes and mappings stay behind mapping_current and mapping_open_codes.
    SELECT s.source, s.account, s.revision, e.display_name, s.updated_at
    FROM datamatic.mapping_source s LEFT JOIN datamatic.employee e ON e.id = s.reviewer_id
    WHERE datamatic.holds_anywhere('mapping.review')
       OR datamatic.holds_anywhere('mapping.metadata.read')
       OR datamatic.may('mapping.reconcile.view', datamatic.company_node())
    UNION
    SELECT DISTINCT x.source, x.account, 0, NULL::text, NULL::timestamptz
    FROM datamatic.source_sample x
    WHERE NOT EXISTS (SELECT 1 FROM datamatic.mapping_source s
        WHERE s.source = x.source AND s.account = x.account)
      AND (datamatic.holds_anywhere('mapping.review')
        OR datamatic.holds_anywhere('mapping.metadata.read')
        OR datamatic.may('mapping.reconcile.view', datamatic.company_node()))
    ORDER BY 1, 2
$$;

CREATE FUNCTION datamatic.mapping_current(p_source text, p_account text)
RETURNS TABLE (mapping_id uuid, source_code text, decision text, destination_kind text,
    destination_key text, destination_name text, effective_from date, effective_to date,
    exclude_reason text, revision integer, decided_by_name text, decided_at timestamptz,
    reason text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT m.id, m.source_code, m.decision, d.kind, d.key, d.name, m.effective_from,
        m.effective_to, m.exclude_reason, m.revision, e.display_name, m.decided_at, m.reason
    FROM datamatic.source_mapping m
    LEFT JOIN datamatic.scope_node d ON d.id = m.destination_id
    LEFT JOIN datamatic.employee e ON e.id = m.decided_by
    WHERE m.source = p_source AND m.account = p_account AND m.superseded_at IS NULL
      AND (datamatic.may('mapping.review', m.scope_id)
        OR datamatic.may('mapping.metadata.read', m.scope_id))
    ORDER BY m.source_code, m.effective_from
$$;

CREATE FUNCTION datamatic.mapping_open_codes(p_source text, p_account text)
RETURNS TABLE (source_code text, first_seen date, last_seen date, line_count integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT x.source_code, min(x.trading_date), max(x.trading_date), count(*)::integer
    FROM datamatic.source_sample x
    WHERE x.source = p_source AND x.account = p_account
      AND (datamatic.holds_anywhere('mapping.review')
        OR datamatic.holds_anywhere('mapping.metadata.read'))
      AND NOT EXISTS (SELECT 1 FROM datamatic.source_mapping m
        WHERE m.source = x.source AND m.account = x.account AND m.source_code = x.source_code
          AND m.superseded_at IS NULL AND m.effective_from <= x.trading_date
          AND (m.effective_to IS NULL OR x.trading_date <= m.effective_to))
    GROUP BY x.source_code ORDER BY x.source_code
$$;

CREATE FUNCTION datamatic.mapping_preview_store(p_source text, p_account text, p_rows jsonb,
    p_summary jsonb, p_digest text, p_correlation text)
RETURNS TABLE (batch_id uuid, base_revision integer, reviewer_name text,
    expires_at timestamptz)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    company uuid := (SELECT company_id FROM datamatic.installation);
    src record;
    new_id uuid;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF company IS NULL OR NOT datamatic.holds_anywhere('mapping.review') THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    INSERT INTO datamatic.mapping_source (source, account, company_id, reviewer_id)
        VALUES (p_source, p_account, company, actor)
        ON CONFLICT (source, account) DO NOTHING;
    SELECT s.revision, coalesce(e.display_name, '') AS reviewer INTO src
        FROM datamatic.mapping_source s LEFT JOIN datamatic.employee e ON e.id = s.reviewer_id
        WHERE s.source = p_source AND s.account = p_account;
    INSERT INTO datamatic.mapping_batch (source, account, created_by, expires_at,
        base_revision, digest, rows, summary)
        VALUES (p_source, p_account, actor, now() + interval '30 minutes', src.revision,
            p_digest, p_rows, p_summary)
        RETURNING id INTO new_id;
    PERFORM datamatic.audit_write(actor, 'employee', 'mapping.preview', 'mapping_batch',
        company, new_id, 'preview', 'allowed', p_correlation,
        jsonb_build_object('rows', jsonb_array_length(p_rows)));
    RETURN QUERY SELECT new_id, src.revision, src.reviewer,
        (SELECT b.expires_at FROM datamatic.mapping_batch b WHERE b.id = new_id);
END
$$;

CREATE FUNCTION datamatic.mapping_confirm(p_batch uuid, p_digest text, p_reason text,
    p_correlation text)
RETURNS TABLE (outcome text, applied integer, mapping_revision integer)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    b record;
    src record;
    r jsonb;
    dest uuid;
    company uuid := (SELECT company_id FROM datamatic.installation);
    n integer := 0;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT * INTO b FROM datamatic.mapping_batch WHERE id = p_batch FOR UPDATE;
    IF b.id IS NULL OR b.created_by <> actor THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF b.digest <> p_digest THEN
        PERFORM datamatic.fail('stale', '40001');
    END IF;
    SELECT * INTO src FROM datamatic.mapping_source
        WHERE source = b.source AND account = b.account FOR UPDATE;
    IF b.confirmed_at IS NOT NULL THEN
        -- Replaying a confirmation changes nothing and says so.
        RETURN QUERY SELECT 'already_confirmed'::text, coalesce(b.applied, 0), src.revision;
        RETURN;
    END IF;
    IF b.expires_at <= now() THEN
        PERFORM datamatic.fail('preview_expired', '40001');
    END IF;
    IF src.revision <> b.base_revision THEN
        PERFORM datamatic.fail('stale', '40001');
    END IF;
    FOR r IN SELECT * FROM jsonb_array_elements(b.rows) LOOP
        -- Only rows the preview marked for applying: an unchanged mapping is not rewritten.
        IF r->>'status' NOT IN ('mapped', 'excluded')
            OR (r->>'apply')::boolean IS NOT TRUE THEN
            CONTINUE;
        END IF;
        dest := NULL;
        IF r->>'status' = 'mapped' THEN
            SELECT id INTO dest FROM datamatic.scope_node
                WHERE kind = r->>'destination_kind' AND key = r->>'destination_key';
            -- Access is checked again now, not only when the preview was made.
            IF dest IS NULL OR NOT datamatic.may('mapping.review', dest) THEN
                PERFORM datamatic.fail('not_permitted', '42501');
            END IF;
        ELSIF NOT datamatic.may('mapping.review', company) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
        IF EXISTS (SELECT 1 FROM datamatic.source_mapping m WHERE m.source = b.source
            AND m.account = b.account AND m.source_code = r->>'source_code'
            AND m.superseded_at IS NULL
            AND daterange(m.effective_from, m.effective_to, '[]')
                && daterange((r->>'effective_from')::date, (r->>'effective_to')::date, '[]')) THEN
            PERFORM datamatic.fail('conflict', '23505');
        END IF;
        INSERT INTO datamatic.source_mapping (source, account, source_code, decision,
            destination_id, scope_id, effective_from, effective_to, exclude_reason, revision,
            decided_by, reason, batch_id)
        VALUES (b.source, b.account, r->>'source_code', r->>'status', dest,
            coalesce(dest, company), (r->>'effective_from')::date,
            (r->>'effective_to')::date, r->>'exclude_reason', src.revision + 1, actor,
            p_reason, b.id);
        n := n + 1;
    END LOOP;
    UPDATE datamatic.mapping_source SET revision = revision + 1, updated_at = now()
        WHERE source = b.source AND account = b.account;
    UPDATE datamatic.mapping_batch SET confirmed_at = now(), confirmed_by = actor, applied = n
        WHERE id = b.id;
    PERFORM datamatic.audit_write(actor, 'employee', 'mapping.confirm', 'mapping_batch',
        company, b.id, p_reason, 'changed', p_correlation, jsonb_build_object('applied', n));
    RETURN QUERY SELECT 'confirmed'::text, n, src.revision + 1;
END
$$;

CREATE FUNCTION datamatic.mapping_decide(p_source text, p_account text, p_code text,
    p_dest_kind text, p_dest_key text, p_effective_from date, p_expected_revision integer,
    p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    src record;
    dest uuid;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT id INTO dest FROM datamatic.scope_node
        WHERE kind = p_dest_kind AND key = p_dest_key AND kind IN ('outlet', 'kitchen', 'project');
    IF dest IS NULL OR NOT datamatic.may('mapping.review', dest) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF p_code !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$' THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    SELECT * INTO src FROM datamatic.mapping_source
        WHERE source = p_source AND account = p_account FOR UPDATE;
    IF src.source IS NULL THEN
        PERFORM datamatic.fail('not_found', '42501');
    END IF;
    IF src.revision <> p_expected_revision THEN
        PERFORM datamatic.fail('stale', '40001');
    END IF;
    IF EXISTS (SELECT 1 FROM datamatic.source_mapping m WHERE m.source = p_source
        AND m.account = p_account AND m.source_code = p_code AND m.superseded_at IS NULL
        AND (m.effective_to IS NULL OR m.effective_to >= p_effective_from)) THEN
        PERFORM datamatic.fail('conflict', '23505');
    END IF;
    INSERT INTO datamatic.source_mapping (source, account, source_code, decision,
        destination_id, scope_id, effective_from, revision, decided_by, reason)
    VALUES (p_source, p_account, p_code, 'mapped', dest, dest, p_effective_from,
        src.revision + 1, actor, p_reason);
    UPDATE datamatic.mapping_source SET revision = revision + 1, updated_at = now()
        WHERE source = p_source AND account = p_account;
    PERFORM datamatic.audit_write(actor, 'employee', 'mapping.decide', 'source_mapping',
        dest, NULL, p_reason, 'changed', p_correlation, '{}'::jsonb);
    RETURN src.revision + 1;
END
$$;

CREATE FUNCTION datamatic.mapping_reconciliation(p_source text, p_account text)
RETURNS TABLE (currency text, eligible numeric, unmapped numeric, excluded numeric,
    eligible_lines integer, unmapped_lines integer, excluded_lines integer,
    mapping_revision integer)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
#variable_conflict use_column
BEGIN
    IF NOT datamatic.may('mapping.reconcile.view', datamatic.company_node()) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    RETURN QUERY
    WITH lines AS (
        SELECT x.amount, x.currency,
            (SELECT m.decision FROM datamatic.source_mapping m
             WHERE m.source = x.source AND m.account = x.account
               AND m.source_code = x.source_code AND m.superseded_at IS NULL
               AND m.effective_from <= x.trading_date
               AND (m.effective_to IS NULL OR x.trading_date <= m.effective_to)
             LIMIT 1) AS decision
        FROM datamatic.source_sample x
        WHERE x.source = p_source AND x.account = p_account
    )
    SELECT l.currency,
        coalesce(sum(l.amount) FILTER (WHERE l.decision = 'mapped'), 0)::numeric,
        coalesce(sum(l.amount) FILTER (WHERE l.decision IS NULL), 0)::numeric,
        coalesce(sum(l.amount) FILTER (WHERE l.decision = 'excluded'), 0)::numeric,
        (count(*) FILTER (WHERE l.decision = 'mapped'))::integer,
        (count(*) FILTER (WHERE l.decision IS NULL))::integer,
        (count(*) FILTER (WHERE l.decision = 'excluded'))::integer,
        coalesce((SELECT s.revision FROM datamatic.mapping_source s
            WHERE s.source = p_source AND s.account = p_account), 0)
    FROM lines l GROUP BY l.currency ORDER BY l.currency;
END
$$;

-- ── connections ──────────────────────────────────────────────────────────────────

CREATE FUNCTION datamatic.connection_capability(p_provider text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE p_provider
        WHEN 'whatsapp' THEN 'whatsapp.connection.manage'
        WHEN 'gmail' THEN 'mail.mailbox.manage'
        WHEN 'outlook' THEN 'mail.mailbox.manage'
        WHEN 'instagram' THEN 'instagram.account.manage'
        WHEN 'facebook_page' THEN 'social.source.manage'
        WHEN 'google_business_profile' THEN 'social.source.manage' END
$$;

CREATE FUNCTION datamatic.provider_operations(p_provider text) RETURNS text[]
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE p_provider
        WHEN 'whatsapp' THEN ARRAY['receive_message', 'receive_attachment',
            'send_approved_template', 'send_approved_reply', 'delivery_status']
        WHEN 'gmail' THEN ARRAY['read_thread', 'read_attachment', 'send_approved_reply']
        WHEN 'outlook' THEN ARRAY['read_thread', 'read_attachment', 'send_approved_reply']
        WHEN 'instagram' THEN ARRAY['read_direct_message', 'read_comment', 'read_mention',
            'send_approved_private_reply', 'publish_approved_comment_reply']
        WHEN 'facebook_page' THEN ARRAY['read_comment', 'read_recommendation',
            'publish_approved_comment_reply']
        WHEN 'google_business_profile' THEN ARRAY['read_review',
            'publish_approved_review_reply'] END
$$;

-- Whether a connection's scope routes deterministically. Never a default outlet.
CREATE FUNCTION datamatic.connection_scope_ready(p_connection uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT CASE c.routing
        WHEN 'single_outlet' THEN (SELECT count(*) FROM datamatic.connection_scope s
            WHERE s.connection_id = c.id) = 1
        WHEN 'brand' THEN (SELECT count(*) FROM datamatic.connection_scope s
            WHERE s.connection_id = c.id) = 0
            AND (SELECT kind FROM datamatic.scope_node WHERE id = c.parent_node_id) = 'brand'
        WHEN 'explicit' THEN (SELECT count(*) >= 2 AND count(*) = count(s.route_key)
            AND count(DISTINCT s.route_key) = count(*)
            FROM datamatic.connection_scope s WHERE s.connection_id = c.id)
        END
    FROM datamatic.connection c WHERE c.id = p_connection
$$;

CREATE FUNCTION datamatic.connection_apply_scope(p_connection uuid, p_parent uuid,
    p_outlets text[], p_route_keys text[])
RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    i integer;
    o uuid;
BEGIN
    IF coalesce(array_length(p_outlets, 1), 0) <> coalesce(array_length(p_route_keys, 1), 0) THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    DELETE FROM datamatic.connection_scope WHERE connection_id = p_connection;
    FOR i IN 1 .. coalesce(array_length(p_outlets, 1), 0) LOOP
        SELECT id INTO o FROM datamatic.scope_node WHERE kind = 'outlet' AND key = p_outlets[i];
        -- Every permitted outlet sits under the account's parent and the caller's scope.
        IF o IS NULL OR NOT datamatic.covers(p_parent, o) THEN
            PERFORM datamatic.fail('not_permitted', '42501');
        END IF;
        INSERT INTO datamatic.connection_scope (connection_id, node_id, route_key)
            VALUES (p_connection, o, nullif(p_route_keys[i], ''));
    END LOOP;
END
$$;

CREATE FUNCTION datamatic.connection_register(p_provider text, p_account_id text,
    p_display_name text, p_parent_kind text, p_parent_key text, p_owner uuid,
    p_operations text[], p_routing text, p_outlets text[], p_route_keys text[],
    p_credential uuid, p_reason text, p_correlation text)
RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    cap text := datamatic.connection_capability(p_provider);
    parent uuid;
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
        OR NOT (coalesce(p_operations, '{}') <@ datamatic.provider_operations(p_provider))
        OR (p_owner IS NOT NULL AND NOT EXISTS (SELECT 1 FROM datamatic.employee
            WHERE id = p_owner AND status = 'active' AND kind = 'employee')) THEN
        PERFORM datamatic.fail('invalid_request', '22023');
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
    VALUES (p_provider, p_account_id, p_display_name, account, parent, p_owner,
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
            CASE WHEN ready THEN 'draft' ELSE 'needs_mapping' END));
    RETURN new_id;
END
$$;

CREATE FUNCTION datamatic.connection_locked(p_id uuid, p_expected_revision integer)
RETURNS datamatic.connection
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    c datamatic.connection;
BEGIN
    SELECT * INTO c FROM datamatic.connection WHERE id = p_id FOR UPDATE;
    IF c.id IS NULL
        OR NOT datamatic.may(datamatic.connection_capability(c.provider), c.account_node_id) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF p_expected_revision IS NOT NULL AND c.revision <> p_expected_revision THEN
        PERFORM datamatic.fail('stale', '40001');
    END IF;
    IF c.state = 'revoked' THEN
        PERFORM datamatic.fail('connection_revoked', '55000');
    END IF;
    RETURN c;
END
$$;

CREATE FUNCTION datamatic.connection_update(p_id uuid, p_expected_revision integer,
    p_display_name text, p_parent_kind text, p_parent_key text, p_owner uuid,
    p_operations text[], p_routing text, p_outlets text[], p_route_keys text[],
    p_reason text, p_correlation text)
RETURNS integer
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
DECLARE
    actor uuid := datamatic.current_employee();
    c datamatic.connection;
    parent uuid;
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
        OR (p_owner IS NOT NULL AND NOT EXISTS (SELECT 1 FROM datamatic.employee
            WHERE id = p_owner AND status = 'active' AND kind = 'employee')) THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    IF parent <> c.parent_node_id THEN
        DELETE FROM datamatic.scope_edge WHERE child_id = c.account_node_id;
        INSERT INTO datamatic.scope_edge (parent_id, child_id) VALUES (parent, c.account_node_id);
    END IF;
    UPDATE datamatic.connection SET display_name = p_display_name, parent_node_id = parent,
        owner_id = p_owner, allowed_operations = coalesce(p_operations, '{}'),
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
        jsonb_build_object('state', next_state, 'revision', c.revision + 1));
    RETURN c.revision + 1;
END
$$;

CREATE FUNCTION datamatic.connection_set_state(p_id uuid, p_expected_revision integer,
    p_state text, p_reason text, p_correlation text)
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

CREATE FUNCTION datamatic.connection_reauthorise(p_id uuid, p_expected_revision integer,
    p_credential uuid, p_reason text, p_correlation text)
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
    IF c.state = 'disabled' THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM datamatic.credential_reference r WHERE r.id = p_credential
        AND r.provider = c.provider AND r.provider_account_id = c.provider_account_id
        AND r.revoked_at IS NULL) THEN
        PERFORM datamatic.fail('credential_not_approved', '22023');
    END IF;
    UPDATE datamatic.connection SET credential_ref_id = p_credential, authorised_until = NULL,
        failure_reason = NULL,
        state = CASE WHEN datamatic.connection_scope_ready(c.id) THEN 'draft'
            ELSE 'needs_mapping' END,
        revision = revision + 1, updated_at = now() WHERE id = c.id;
    PERFORM datamatic.audit_write(actor, 'employee', 'connection.reauthorise', 'connection',
        c.account_node_id, c.id, p_reason, 'changed', p_correlation,
        jsonb_build_object('revision', c.revision + 1));
    RETURN c.revision + 1;
END
$$;

-- A local check: bound to the connection's revision when it starts. The handle goes only to
-- the API process that resolves it through the configured adapter; it is never stored in a
-- response, a log or an audit record.
CREATE FUNCTION datamatic.connection_check_start(p_id uuid, p_correlation text)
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

CREATE FUNCTION datamatic.connection_check_finish(p_check uuid, p_outcome text,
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

-- The isolated test adapter's lookup (development only, settings refuse it in production).
CREATE FUNCTION datamatic.test_credential_lookup(p_handle text)
RETURNS TABLE (valid_until timestamptz, latency_ms integer, accounts text[])
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT t.valid_until, t.latency_ms, t.accounts FROM datamatic.test_credential_store t
    JOIN datamatic.credential_reference r ON r.handle = t.handle AND r.store = 'test'
    WHERE t.handle = p_handle AND datamatic.current_employee() IS NOT NULL
$$;

CREATE FUNCTION datamatic.connections_list()
RETURNS TABLE (connection_id uuid, provider text, provider_account_id text,
    display_name text, parent_kind text, parent_key text, owner_id uuid, owner_name text,
    owner_status text, allowed_operations text[], routing text, outlets text[],
    route_keys text[], state text, effective_state text, revision integer,
    credential_label text, authorised_until timestamptz, last_verified_at timestamptz,
    last_sync_at timestamptz, provider_verified_at timestamptz, failure_reason text,
    updated_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT c.id, c.provider, c.provider_account_id, c.display_name, p.kind, p.key, c.owner_id,
        o.display_name, o.status, c.allowed_operations, c.routing,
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

CREATE FUNCTION datamatic.connection_reviews()
RETURNS TABLE (review_id uuid, provider text, provider_account_id text, reason text,
    found_at timestamptz, scope_kind text, scope_key text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT v.id, v.provider, v.provider_account_id, v.reason, v.found_at, n.kind, n.key
    FROM datamatic.connection_review v JOIN datamatic.scope_node n ON n.id = v.scope_id
    WHERE v.resolved_at IS NULL
      AND datamatic.may(datamatic.connection_capability(v.provider), v.scope_id)
    ORDER BY v.found_at
$$;

CREATE FUNCTION datamatic.credential_choices(p_provider text)
RETURNS TABLE (credential_id uuid, provider_account_id text, label text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT r.id, r.provider_account_id, r.label FROM datamatic.credential_reference r
    WHERE r.provider = p_provider AND r.revoked_at IS NULL
      AND datamatic.may(datamatic.connection_capability(p_provider), datamatic.company_node())
    ORDER BY r.label
$$;

CREATE FUNCTION datamatic.setup_counts()
RETURNS TABLE (item text, value integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT 'connections_' || c.state, count(*)::integer FROM datamatic.connection c
    WHERE datamatic.may('access.employees.manage', datamatic.company_node())
    GROUP BY c.state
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

CREATE FUNCTION datamatic.capability_holders(p_capability text)
RETURNS TABLE (display_name text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT DISTINCT e.display_name FROM datamatic.access_grant g
    JOIN datamatic.employee e ON e.id = g.employee_id
    WHERE datamatic.may('access.employees.manage', datamatic.company_node())
      AND g.capability = p_capability AND g.revoked_at IS NULL AND g.valid_from <= now()
      AND (g.valid_until IS NULL OR now() < g.valid_until) AND e.status = 'active'
    ORDER BY 1 LIMIT 5
$$;
"""

POLICIES = """
CREATE CONSTRAINT TRIGGER access_grant_last_administrator
    AFTER UPDATE OR DELETE ON datamatic.access_grant DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (datamatic.is_admin_capability(OLD.capability))
    EXECUTE FUNCTION datamatic.guard_last_administrator();
CREATE CONSTRAINT TRIGGER employee_last_administrator
    AFTER UPDATE OF status ON datamatic.employee DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (OLD.status = 'active' AND NEW.status <> 'active')
    EXECUTE FUNCTION datamatic.guard_last_administrator();

ALTER TABLE datamatic.installation ENABLE ROW LEVEL SECURITY;
ALTER TABLE datamatic.admin_designation ENABLE ROW LEVEL SECURITY;
ALTER TABLE datamatic.scope_node_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE datamatic.credential_reference ENABLE ROW LEVEL SECURITY;
ALTER TABLE datamatic.test_credential_store ENABLE ROW LEVEL SECURITY;
ALTER TABLE datamatic.scope_owner ENABLE ROW LEVEL SECURITY;
CREATE POLICY scope_owner_read ON datamatic.scope_owner FOR SELECT TO datamatic_runtime
    USING (datamatic.may('organisation.manage', node_id)
        OR employee_id = datamatic.current_employee());
ALTER TABLE datamatic.mapping_source ENABLE ROW LEVEL SECURITY;
CREATE POLICY mapping_source_read ON datamatic.mapping_source FOR SELECT TO datamatic_runtime
    USING (datamatic.may('mapping.review', company_id)
        OR datamatic.may('mapping.metadata.read', company_id));
ALTER TABLE datamatic.source_mapping ENABLE ROW LEVEL SECURITY;
CREATE POLICY source_mapping_read ON datamatic.source_mapping FOR SELECT TO datamatic_runtime
    USING (datamatic.may('mapping.review', scope_id)
        OR datamatic.may('mapping.metadata.read', scope_id));
ALTER TABLE datamatic.mapping_batch ENABLE ROW LEVEL SECURITY;
CREATE POLICY mapping_batch_own ON datamatic.mapping_batch FOR SELECT TO datamatic_runtime
    USING (created_by = datamatic.current_employee());
ALTER TABLE datamatic.source_sample ENABLE ROW LEVEL SECURITY;
CREATE POLICY source_sample_read ON datamatic.source_sample FOR SELECT TO datamatic_runtime
    USING (datamatic.may('mapping.reconcile.view', company_id));
ALTER TABLE datamatic.connection ENABLE ROW LEVEL SECURITY;
CREATE POLICY connection_read ON datamatic.connection FOR SELECT TO datamatic_runtime
    USING (datamatic.may(datamatic.connection_capability(provider), account_node_id));
ALTER TABLE datamatic.connection_scope ENABLE ROW LEVEL SECURITY;
CREATE POLICY connection_scope_read ON datamatic.connection_scope FOR SELECT
    TO datamatic_runtime
    USING (EXISTS (SELECT 1 FROM datamatic.connection c WHERE c.id = connection_id));
ALTER TABLE datamatic.connection_check ENABLE ROW LEVEL SECURITY;
CREATE POLICY connection_check_own ON datamatic.connection_check FOR SELECT
    TO datamatic_runtime USING (started_by = datamatic.current_employee());
ALTER TABLE datamatic.connection_review ENABLE ROW LEVEL SECURITY;
CREATE POLICY connection_review_read ON datamatic.connection_review FOR SELECT
    TO datamatic_runtime
    USING (datamatic.may(datamatic.connection_capability(provider), scope_id));
"""

NEW_FUNCTIONS = (
    "company_node()",
    "designation_live(text, text)",
    "session_lookup(bytea)",
    "is_admin_capability(text)",
    "trading_date(text, time, timestamptz)",
    "valid_timezone(text)",
    "fail(text, text)",
    "claim_installation(text, text, text, text, text)",
    "setup_state()",
    "node_snapshot(uuid)",
    "node_parents(uuid)",
    "org_create_node(text, text, text, text[], text, text, time, date, text, text)",
    "org_owner_state(uuid)",
    "org_update_node(text, text, integer, text, text, text, time, date, text, text, text)",
    "org_assign_owner(text, text, integer, uuid, text, text)",
    "org_nodes()",
    "org_owner_history(text, text)",
    "holds_anywhere(text)",
    "people_directory()",
    "may_administer_grant(text, uuid)",
    "employee_access(uuid)",
    "change_access(uuid, uuid[], uuid[], timestamptz, text, text[], uuid[], timestamptz,"
    " text, text)",
    "node_for_admin(text, text)",
    "mapping_destinations()",
    "mapping_sources()",
    "mapping_current(text, text)",
    "mapping_open_codes(text, text)",
    "mapping_preview_store(text, text, jsonb, jsonb, text, text)",
    "mapping_confirm(uuid, text, text, text)",
    "mapping_decide(text, text, text, text, text, date, integer, text, text)",
    "mapping_reconciliation(text, text)",
    "connection_capability(text)",
    "provider_operations(text)",
    "connection_scope_ready(uuid)",
    "connection_apply_scope(uuid, uuid, text[], text[])",
    "connection_register(text, text, text, text, text, uuid, text[], text, text[], text[],"
    " uuid, text, text)",
    "connection_locked(uuid, integer)",
    "connection_update(uuid, integer, text, text, text, uuid, text[], text, text[], text[],"
    " text, text)",
    "connection_set_state(uuid, integer, text, text, text)",
    "connection_reauthorise(uuid, integer, uuid, text, text)",
    "connection_check_start(uuid, text)",
    "connection_check_finish(uuid, text, timestamptz, text[], text)",
    "test_credential_lookup(text)",
    "connections_list()",
    "connection_reviews()",
    "credential_choices(text)",
    "setup_counts()",
    "capability_holders(text)",
)

#: Internal helpers the runtime role never calls directly.
INTERNAL_FUNCTIONS = (
    "guard_last_administrator()",
    "fail(text, text)",
    "connection_apply_scope(uuid, uuid, text[], text[])",
    "connection_locked(uuid, integer)",
)

NEW_TABLES = (
    "installation",
    "admin_designation",
    "scope_node_history",
    "scope_owner",
    "mapping_source",
    "source_mapping",
    "mapping_batch",
    "source_sample",
    "credential_reference",
    "test_credential_store",
    "connection",
    "connection_scope",
    "connection_check",
    "connection_review",
)

#: New tables the runtime role may read (row-level security still applies).
READABLE = (
    "scope_owner",
    "mapping_source",
    "source_mapping",
    "mapping_batch",
    "source_sample",
    "connection",
    "connection_scope",
    "connection_check",
    "connection_review",
)


def privileges() -> str:
    tables = ", ".join(f"datamatic.{t}" for t in NEW_TABLES)
    readable = ", ".join(f"datamatic.{t}" for t in READABLE)
    granted = ", ".join(f"datamatic.{f}" for f in NEW_FUNCTIONS if f not in INTERNAL_FUNCTIONS)
    internal = ", ".join(f"datamatic.{f}" for f in INTERNAL_FUNCTIONS)
    return f"""
REVOKE ALL ON {tables} FROM {RUNTIME};
GRANT SELECT ON {readable} TO {RUNTIME};
REVOKE ALL ON FUNCTION {granted}, {internal} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {granted} TO {RUNTIME};
REVOKE ALL ON FUNCTION {internal} FROM {RUNTIME};
"""


#: The DM-04 definition of current_employee, restored by downgrade.
CURRENT_EMPLOYEE_0002 = """
CREATE OR REPLACE FUNCTION datamatic.current_employee() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp AS $$
    SELECT s.employee_id
    FROM datamatic.session s JOIN datamatic.employee e ON e.id = s.employee_id
    WHERE s.token_hash = datamatic.session_hash()
      AND s.revoked_at IS NULL
      AND now() < s.idle_expires_at AND now() < s.absolute_expires_at
      AND e.status = 'active' AND e.kind = 'employee'
$$;
"""


def upgrade() -> None:
    op.execute(TABLES)
    op.execute(FUNCTIONS)
    op.execute(POLICIES)
    op.execute(privileges())
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0003 onboarding)'")


def downgrade() -> None:
    functions = ", ".join(f"datamatic.{f}" for f in NEW_FUNCTIONS)
    tables = ", ".join(f"datamatic.{t}" for t in reversed(NEW_TABLES))
    op.execute(
        f"""
        DROP TRIGGER access_grant_last_administrator ON datamatic.access_grant;
        DROP TRIGGER employee_last_administrator ON datamatic.employee;
        DROP TABLE {tables} CASCADE;
        {CURRENT_EMPLOYEE_0002}
        DROP FUNCTION IF EXISTS {functions}, datamatic.guard_last_administrator() CASCADE;
        DROP INDEX datamatic.scope_node_one_company;
        ALTER TABLE datamatic.scope_node DROP COLUMN status, DROP COLUMN trading_day_cutoff,
            DROP COLUMN opens_on, DROP COLUMN revision, DROP COLUMN updated_at;
        ALTER TABLE datamatic.access_grant DROP COLUMN role, DROP COLUMN reason;
        UPDATE datamatic.session SET revoked_at = coalesce(revoked_at, now()),
            revoke_reason = coalesce(revoke_reason, 'admin') WHERE purpose = 'setup';
        ALTER TABLE datamatic.session DROP COLUMN purpose;
        UPDATE datamatic.employee SET status = 'disabled' WHERE status = 'pending';
        ALTER TABLE datamatic.employee DROP CONSTRAINT employee_status_check;
        ALTER TABLE datamatic.employee ADD CONSTRAINT employee_status_check
            CHECK (status IN ('active', 'disabled', 'exited'));
        COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0002 identity)';
        """  # noqa: S608 - fixed table and function names, never input
    )
