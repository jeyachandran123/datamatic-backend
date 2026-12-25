"""Workflow ledger: event intake, outbox, attempts, receipts, review and replay.

Revision ID: 0007_workflow
Revises: 0006_access_gaps

DM-05A section 05A.2, additive to 0006. PostgreSQL decides; the workflow engine only carries
signed messages between Datamatic's own processes.

* **Two callers, two sets of functions.** Employees reach ``workflow_*`` functions through the
  runtime role and their own session. The workflow service and worker log in as
  ``datamatic_workflow``, which can run the ``wf_*`` functions and read no table at all. Neither
  role can run the other's functions.
* **One logical event.** ``(provider, account, external ID)`` is unique, so duplicates, also
  parallel ones, meet the same row. An edit is a new immutable revision; different content under
  the same revision goes to review. Transport replay is separate: a delivery ID works once.
* **Accept, then acknowledge.** The event, its revision and the work it requires (an
  acknowledgement waiting for approval) commit together or not at all.
* **One gate.** ``workflow_verdict`` asks ``connection_gate_verdict`` (0006) and adds what an
  outbound message needs: the exact approved payload, a live approval, people who still hold
  their rights, the same recipient, and an event that still needs an answer. It is evaluated
  when work is queued, claimed, about to take effect, retried and replayed.
* **Unknown is its own state.** Once an effect may have happened, nothing sends again until the
  outcome is established. Every attempt of a job uses one stable operation key.
* **A receipt never closes a business issue** and never moves a job backwards.

Nothing here creates an approval. ``workflow_enqueue`` is reserved for the approval step
(DM-10) and is granted to nobody; tests call it as the schema owner, on databases whose policy
row says that fixture approvals are allowed.
"""

from __future__ import annotations

from alembic import op

from app.datamatic.migrations.versions.v0003_onboarding import PROVIDERS

revision = "0007_workflow"
down_revision = "0006_access_gaps"
branch_labels = None
depends_on = None

RUNTIME = "datamatic_runtime"
WORKFLOW = "datamatic_workflow"

#: A replay needs a sign-in (with its second factor) at most this old.
FRESH_SIGN_IN_MINUTES = 15

JOB_STATES = (
    "queued",
    "leased",
    "sending",
    "accepted",
    "delivered",
    "failed",
    "rejected",
    "unknown",
    "blocked",
    "dead",
    "cancelled",
)

#: Refusals that no retry or replay can fix: the approval itself no longer stands.
FINAL_REFUSALS = (
    "approval_pending",
    "approval_revoked",
    "approval_expired",
    "approval_invalid",
    "payload_changed",
    "recipient_changed",
    "event_revised",
    "no_longer_needed",
)

COMPONENTS = ("worker", "service", "gateway", "engine", "engine_database", "round_trip")

CODE = "~ '^[a-z][a-z0-9_]{0,60}$'"
ACCOUNT = "~ '^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$'"
EXTERNAL = "~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$'"

NEW_TABLES = (
    "workflow_policy",
    "workflow_identity",
    "workflow_component",
    "workflow_delivery",
    "workflow_event",
    "workflow_content",
    "workflow_event_revision",
    "workflow_quarantine",
    "workflow_acknowledgement",
    "workflow_job",
    "workflow_attempt",
    "workflow_receipt",
    "workflow_replay_request",
    "workflow_log",
)

TABLES = (
    r"""
-- One row of settings. Only the schema owner may change it.
CREATE TABLE datamatic.workflow_policy (
    only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts BETWEEN 1 AND 20),
    retry_base_seconds numeric NOT NULL DEFAULT 5 CHECK (retry_base_seconds BETWEEN 0.1 AND 600),
    retry_max_seconds numeric NOT NULL DEFAULT 900
        CHECK (retry_max_seconds BETWEEN 0.1 AND 86400),
    lease_seconds integer NOT NULL DEFAULT 60 CHECK (lease_seconds BETWEEN 5 AND 600),
    reconcile_seconds numeric NOT NULL DEFAULT 30
        CHECK (reconcile_seconds BETWEEN 0.5 AND 3600),
    reconcile_max integer NOT NULL DEFAULT 5 CHECK (reconcile_max BETWEEN 1 AND 20),
    stale_after_seconds integer NOT NULL DEFAULT 45
        CHECK (stale_after_seconds BETWEEN 5 AND 3600),
    -- True only in a disposable test database: an approval written by a fixture counts.
    fixture_approvals boolean NOT NULL DEFAULT false
);
INSERT INTO datamatic.workflow_policy DEFAULT VALUES;

-- One service identity per direction, with the purposes it may use.
CREATE TABLE datamatic.workflow_identity (
    key text PRIMARY KEY CHECK (key ~ '^dm\.[a-z]+\.[a-z]+$'),
    purposes text[] NOT NULL,
    disabled_at timestamptz
);
INSERT INTO datamatic.workflow_identity (key, purposes) VALUES
    ('dm.gateway.intake', '{account.resolve,content.stage,event.intake}'),
    ('dm.gateway.receipts', '{receipt.record}'),
    ('dm.worker.dispatch', '{engine.probe,job.dispatch,job.reconcile}');

-- What the worker last saw of each part of the runtime.
CREATE TABLE datamatic.workflow_component (
    key text PRIMARY KEY CHECK (key IN ({components})),
    state text NOT NULL CHECK (state IN ('up', 'down')),
    code text CHECK (code IS NULL OR code {code}),
    checked_at timestamptz NOT NULL DEFAULT now(),
    changed_at timestamptz NOT NULL DEFAULT now(),
    last_up_at timestamptz
);

-- Transport replay protection: one delivery ID per issuer works once.
CREATE TABLE datamatic.workflow_delivery (
    issuer text NOT NULL REFERENCES datamatic.workflow_identity (key),
    delivery_id uuid NOT NULL,
    purpose text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (issuer, delivery_id)
);
CREATE INDEX workflow_delivery_expiry ON datamatic.workflow_delivery (expires_at);

CREATE TABLE datamatic.workflow_event (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL CHECK (provider IN ({providers})),
    account_key text NOT NULL CHECK (account_key {account}),
    external_id text NOT NULL CHECK (external_id {external}),
    kind text NOT NULL CHECK (kind IN ('supplier_update')),
    connection_id uuid NOT NULL REFERENCES datamatic.connection (id),
    outlet_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    current_revision integer NOT NULL CHECK (current_revision >= 1),
    -- Whether the matter itself is settled. Messages and receipts never change it.
    business_state text NOT NULL DEFAULT 'open' CHECK (business_state IN ('open', 'closed')),
    duplicates integer NOT NULL DEFAULT 0,
    first_received_at timestamptz NOT NULL DEFAULT now(),
    last_received_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (provider, account_key, external_id)
);
CREATE INDEX workflow_event_scope ON datamatic.workflow_event (outlet_node_id, last_received_at);

-- Free text someone outside wrote. The engine never sees it: it carries the reference.
CREATE TABLE datamatic.workflow_content (
    reference text PRIMARY KEY CHECK (reference ~ '^cr_[0-9a-f]{40}$'),
    provider text NOT NULL,
    account_key text NOT NULL,
    external_id text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    body text NOT NULL CHECK (length(body) BETWEEN 1 AND 4000),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    claimed_by uuid REFERENCES datamatic.workflow_event (id),
    revoked_at timestamptz
);

-- Immutable: an edit from outside is another row.
CREATE TABLE datamatic.workflow_event_revision (
    event_id uuid NOT NULL REFERENCES datamatic.workflow_event (id),
    revision integer NOT NULL CHECK (revision BETWEEN 1 AND 100000),
    order_ref text NOT NULL CHECK (order_ref ~ '^[A-Z]{2,4}-[A-Z0-9-]{1,24}$'),
    sender_ref text NOT NULL CHECK (sender_ref {external}),
    fields jsonb NOT NULL CHECK (jsonb_typeof(fields) = 'object'),
    content_ref text REFERENCES datamatic.workflow_content (reference),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    occurred_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    connection_revision integer NOT NULL,
    delivery_id uuid NOT NULL,
    PRIMARY KEY (event_id, revision)
);

-- Messages that must not be acted on until a person has looked: never business-routed.
CREATE TABLE datamatic.workflow_quarantine (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    direction text NOT NULL CHECK (direction IN ('intake', 'receipt')),
    reason text NOT NULL CHECK (reason {code}),
    provider text NOT NULL CHECK (provider IN ({providers})),
    account_key text NOT NULL,
    external_id text NOT NULL,
    revision integer NOT NULL DEFAULT 0,
    sha256 text NOT NULL,
    connection_id uuid REFERENCES datamatic.connection (id),
    scope_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    seen integer NOT NULL DEFAULT 1,
    first_at timestamptz NOT NULL DEFAULT now(),
    last_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    UNIQUE (direction, reason, provider, account_key, external_id, revision, sha256)
);

-- The answer an event asks for. It waits for a person's approval (DM-10).
CREATE TABLE datamatic.workflow_acknowledgement (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id uuid NOT NULL REFERENCES datamatic.workflow_event (id),
    event_revision integer NOT NULL,
    connection_id uuid NOT NULL REFERENCES datamatic.connection (id),
    outlet_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    operation text NOT NULL CHECK (operation IN ('send_approved_reply')),
    recipient_ref text NOT NULL,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'revoked')),
    requested_by uuid REFERENCES datamatic.employee (id),
    approved_by uuid REFERENCES datamatic.employee (id),
    approved_at timestamptz,
    approved_sha256 text CHECK (approved_sha256 IS NULL OR approved_sha256 ~ '^[0-9a-f]{64}$'),
    approval_expires_at timestamptz,
    approval_source text CHECK (approval_source IN ('person', 'test_fixture')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, event_revision),
    FOREIGN KEY (event_id, event_revision)
        REFERENCES datamatic.workflow_event_revision (event_id, revision),
    CHECK (status = 'pending' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL
        AND approved_sha256 IS NOT NULL AND approval_expires_at IS NOT NULL
        AND approval_source IS NOT NULL AND requested_by IS NOT NULL))
);

-- The outbox and the job ledger in one row per acknowledgement.
CREATE TABLE datamatic.workflow_job (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    acknowledgement_id uuid NOT NULL UNIQUE REFERENCES datamatic.workflow_acknowledgement (id),
    event_id uuid NOT NULL REFERENCES datamatic.workflow_event (id),
    connection_id uuid NOT NULL REFERENCES datamatic.connection (id),
    outlet_node_id uuid NOT NULL REFERENCES datamatic.scope_node (id),
    -- The same key for every attempt: the provider can recognise a repeat.
    operation_key text NOT NULL UNIQUE CHECK (operation_key ~ '^op_[0-9a-f]{40}$'),
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ({states})),
    reason text CHECK (reason IS NULL OR reason {code}),
    version integer NOT NULL DEFAULT 1,
    attempts integer NOT NULL DEFAULT 0,
    -- Attempts since it was queued or last replayed: what the retry limit counts.
    cycle_attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz DEFAULT now(),
    lease_owner text,
    lease_until timestamptz,
    reconcile_at timestamptz,
    reconcile_count integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    accepted_at timestamptz,
    finished_at timestamptz,
    CHECK ((state = 'queued') = (next_attempt_at IS NOT NULL)),
    CHECK ((state IN ('leased', 'sending')) = (lease_until IS NOT NULL))
);
CREATE INDEX workflow_job_due ON datamatic.workflow_job (next_attempt_at) WHERE state = 'queued';
CREATE INDEX workflow_job_lease ON datamatic.workflow_job (lease_until)
    WHERE state IN ('leased', 'sending');
CREATE INDEX workflow_job_scope ON datamatic.workflow_job (outlet_node_id, state, updated_at);

CREATE TABLE datamatic.workflow_attempt (
    job_id uuid NOT NULL REFERENCES datamatic.workflow_job (id),
    number integer NOT NULL CHECK (number >= 1),
    cause text NOT NULL CHECK (cause IN ('automatic', 'replay')),
    worker text NOT NULL,
    delivery_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    connection_revision integer NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    -- Set just before the effect: from here on the outcome may be real.
    effect_at timestamptz,
    finished_at timestamptz,
    outcome text CHECK (outcome IN ('accepted', 'rejected', 'transient', 'unknown', 'refused',
        'abandoned')),
    reason text CHECK (reason IS NULL OR reason {code}),
    PRIMARY KEY (job_id, number)
);

CREATE TABLE datamatic.workflow_receipt (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL,
    account_key text NOT NULL,
    receipt_id text NOT NULL CHECK (receipt_id {external}),
    job_id uuid NOT NULL REFERENCES datamatic.workflow_job (id),
    attempt integer NOT NULL,
    kind text NOT NULL CHECK (kind IN ('accepted', 'delivered', 'failed')),
    occurred_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    -- Whether it moved the job; a late or repeated fact is kept without moving anything.
    applied boolean NOT NULL,
    note text CHECK (note IS NULL OR note {code}),
    connection_verdict text NOT NULL,
    UNIQUE (provider, account_key, receipt_id),
    FOREIGN KEY (job_id, attempt) REFERENCES datamatic.workflow_attempt (job_id, number)
);

CREATE TABLE datamatic.workflow_replay_request (
    job_id uuid NOT NULL REFERENCES datamatic.workflow_job (id),
    attempt integer NOT NULL,
    requested_by uuid NOT NULL REFERENCES datamatic.employee (id),
    reason text NOT NULL CHECK (reason {code}),
    from_state text NOT NULL,
    from_reason text,
    requested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, attempt)
);

-- The redacted timeline: codes and times, never content, names or contacts.
CREATE TABLE datamatic.workflow_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    event_id uuid REFERENCES datamatic.workflow_event (id),
    job_id uuid REFERENCES datamatic.workflow_job (id),
    attempt integer,
    kind text NOT NULL CHECK (kind {code}),
    code text CHECK (code IS NULL OR code {code}),
    actor text NOT NULL CHECK (actor IN ('service', 'employee', 'system'))
);
CREATE INDEX workflow_log_job ON datamatic.workflow_log (job_id, id);
CREATE INDEX workflow_log_event ON datamatic.workflow_log (event_id, id);
""".replace(
        "{components}", ", ".join(f"'{c}'" for c in COMPONENTS)
    )
    .replace("{states}", ", ".join(f"'{s}'" for s in JOB_STATES))
    .replace("{providers}", PROVIDERS)
    .replace("{account}", ACCOUNT)
    .replace("{external}", EXTERNAL)
    .replace("{code}", CODE)
)

DEFINER = "SECURITY DEFINER SET search_path = datamatic, pg_catalog, pg_temp"

FUNCTIONS = (
    r"""
CREATE FUNCTION datamatic.workflow_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION USING MESSAGE = 'append_only', ERRCODE = '42501';
END
$$;
CREATE TRIGGER workflow_event_revision_fixed BEFORE UPDATE OR DELETE
    ON datamatic.workflow_event_revision
    FOR EACH ROW EXECUTE FUNCTION datamatic.workflow_append_only();
CREATE TRIGGER workflow_receipt_fixed BEFORE UPDATE OR DELETE ON datamatic.workflow_receipt
    FOR EACH ROW EXECUTE FUNCTION datamatic.workflow_append_only();
CREATE TRIGGER workflow_replay_request_fixed BEFORE UPDATE OR DELETE
    ON datamatic.workflow_replay_request
    FOR EACH ROW EXECUTE FUNCTION datamatic.workflow_append_only();
CREATE TRIGGER workflow_log_fixed BEFORE UPDATE OR DELETE ON datamatic.workflow_log
    FOR EACH ROW EXECUTE FUNCTION datamatic.workflow_append_only();

-- ── shared, internal ────────────────────────────────────────────────────────────────

CREATE FUNCTION datamatic.workflow_note(p_event uuid, p_job uuid, p_attempt integer,
    p_kind text, p_code text, p_actor text) RETURNS void
LANGUAGE sql VOLATILE {definer} AS $$
    INSERT INTO datamatic.workflow_log (event_id, job_id, attempt, kind, code, actor)
    VALUES (p_event, p_job, p_attempt, p_kind, p_code, p_actor)
$$;

-- Whether one named employee holds a right now. (``may`` answers for the caller's session;
-- a queued message is re-checked long after its requester signed out.)
CREATE FUNCTION datamatic.workflow_holds(p_employee uuid, wanted text, node uuid)
RETURNS boolean
LANGUAGE sql STABLE {definer} AS $$
    SELECT EXISTS (SELECT 1 FROM datamatic.access_grant g
        JOIN datamatic.employee e ON e.id = g.employee_id
        WHERE g.employee_id = p_employee AND e.status = 'active' AND e.kind = 'employee'
          AND g.capability = wanted AND g.revoked_at IS NULL AND g.valid_from <= now()
          AND (g.valid_until IS NULL OR now() < g.valid_until)
          AND datamatic.covers(g.scope_node_id, node))
$$;

-- The operation or right each step needs, per provider. No row means: not supported here.
CREATE FUNCTION datamatic.workflow_provider_rule(p_provider text, p_step text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE p_step
        WHEN 'receive' THEN CASE p_provider WHEN 'whatsapp' THEN 'receive_message'
            WHEN 'gmail' THEN 'read_thread' WHEN 'outlook' THEN 'read_thread' END
        WHEN 'status' THEN CASE p_provider WHEN 'whatsapp' THEN 'delivery_status'
            WHEN 'gmail' THEN 'read_thread' WHEN 'outlook' THEN 'read_thread' END
        WHEN 'send_right' THEN CASE p_provider WHEN 'whatsapp' THEN 'whatsapp.message.send'
            WHEN 'gmail' THEN 'mail.reply.send' WHEN 'outlook' THEN 'mail.reply.send' END
        WHEN 'approve_right' THEN CASE p_provider
            WHEN 'whatsapp' THEN 'whatsapp.message.approve'
            WHEN 'gmail' THEN 'mail.reply.approve' WHEN 'outlook' THEN 'mail.reply.approve' END
        END
$$;

-- What an approval covers: exactly this recipient, operation and payload.
CREATE FUNCTION datamatic.workflow_digest(p_recipient text, p_operation text, p_payload jsonb)
RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT encode(sha256(convert_to(
        p_recipient || E'\n' || p_operation || E'\n' || p_payload::text, 'UTF8')), 'hex')
$$;

-- Whether this acknowledgement may be sent now, or the first reason it may not.
CREATE FUNCTION datamatic.workflow_ack_verdict(p_ack uuid) RETURNS text
LANGUAGE plpgsql STABLE {definer} AS $$
DECLARE
    a datamatic.workflow_acknowledgement;
    e datamatic.workflow_event;
    c datamatic.connection;
    sender text;
BEGIN
    SELECT * INTO a FROM datamatic.workflow_acknowledgement WHERE id = p_ack;
    IF a.id IS NULL THEN
        RETURN 'approval_pending';
    END IF;
    IF a.status = 'revoked' THEN
        RETURN 'approval_revoked';
    END IF;
    IF a.status <> 'approved' THEN
        RETURN 'approval_pending';
    END IF;
    IF a.approval_source <> 'person'
        AND NOT (SELECT p.fixture_approvals FROM datamatic.workflow_policy p) THEN
        RETURN 'approval_invalid';
    END IF;
    IF a.approved_sha256 <> datamatic.workflow_digest(a.recipient_ref, a.operation, a.payload)
    THEN
        RETURN 'payload_changed';
    END IF;
    IF a.approval_expires_at <= now() THEN
        RETURN 'approval_expired';
    END IF;
    SELECT * INTO e FROM datamatic.workflow_event WHERE id = a.event_id;
    IF e.business_state <> 'open' THEN
        RETURN 'no_longer_needed';
    END IF;
    IF e.current_revision <> a.event_revision THEN
        RETURN 'event_revised';
    END IF;
    SELECT r.sender_ref INTO sender FROM datamatic.workflow_event_revision r
        WHERE r.event_id = a.event_id AND r.revision = a.event_revision;
    IF sender IS DISTINCT FROM a.recipient_ref THEN
        RETURN 'recipient_changed';
    END IF;
    SELECT * INTO c FROM datamatic.connection WHERE id = a.connection_id;
    IF c.provider <> e.provider OR c.provider_account_id <> e.account_key THEN
        RETURN 'account_changed';
    END IF;
    IF NOT datamatic.workflow_holds(a.requested_by,
            datamatic.workflow_provider_rule(c.provider, 'send_right'), c.account_node_id)
        OR NOT datamatic.workflow_holds(a.approved_by,
            datamatic.workflow_provider_rule(c.provider, 'approve_right'), c.account_node_id)
    THEN
        RETURN 'actor_not_permitted';
    END IF;
    RETURN datamatic.connection_gate_verdict(c.id, a.operation, a.outlet_node_id);
END
$$;

CREATE FUNCTION datamatic.workflow_verdict(p_job uuid) RETURNS text
LANGUAGE sql STABLE {definer} AS $$
    SELECT coalesce((SELECT datamatic.workflow_ack_verdict(j.acknowledgement_id)
        FROM datamatic.workflow_job j WHERE j.id = p_job), 'job_unknown')
$$;

-- The gate said no before any effect. A refusal the approval cannot survive ends the job;
-- anything else waits for a person to fix the cause and replay it.
CREATE FUNCTION datamatic.workflow_stop(p_job uuid, p_code text) RETURNS text
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    target text := CASE WHEN p_code IN ({final}) THEN 'cancelled' ELSE 'blocked' END;
    j datamatic.workflow_job;
BEGIN
    UPDATE datamatic.workflow_job SET state = target, reason = p_code, version = version + 1,
        next_attempt_at = NULL, lease_owner = NULL, lease_until = NULL, updated_at = now(),
        finished_at = CASE WHEN target = 'cancelled' THEN now() END
        WHERE id = p_job RETURNING * INTO j;
    UPDATE datamatic.workflow_attempt SET finished_at = now(), outcome = 'refused',
        reason = p_code WHERE job_id = p_job AND number = j.attempts AND finished_at IS NULL;
    PERFORM datamatic.workflow_note(j.event_id, j.id, nullif(j.attempts, 0), 'job_' || target,
        p_code, 'system');
    PERFORM datamatic.audit_write(NULL, 'system', 'workflow.job.' || target, 'workflow_job',
        j.outlet_node_id, j.id, p_code, 'denied', NULL, NULL);
    RETURN target;
END
$$;

-- An attempt that certainly had no effect: try again later, or give up at the limit.
CREATE FUNCTION datamatic.workflow_retry(p_job uuid, p_outcome text, p_code text)
RETURNS text
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    p datamatic.workflow_policy;
    j datamatic.workflow_job;
    wait numeric;
BEGIN
    SELECT * INTO p FROM datamatic.workflow_policy;
    SELECT * INTO j FROM datamatic.workflow_job WHERE id = p_job;
    UPDATE datamatic.workflow_attempt SET finished_at = now(), outcome = p_outcome,
        reason = p_code WHERE job_id = p_job AND number = j.attempts;
    IF j.cycle_attempts >= p.max_attempts THEN
        UPDATE datamatic.workflow_job SET state = 'dead', reason = p_code,
            version = version + 1, next_attempt_at = NULL, lease_owner = NULL,
            lease_until = NULL, reconcile_at = NULL, updated_at = now() WHERE id = p_job;
        PERFORM datamatic.workflow_note(j.event_id, j.id, j.attempts, 'job_dead', p_code,
            'system');
        PERFORM datamatic.audit_write(NULL, 'system', 'workflow.job.dead', 'workflow_job',
            j.outlet_node_id, j.id, p_code, 'failed', NULL,
            jsonb_build_object('attempts', j.attempts));
        RETURN 'dead';
    END IF;
    -- Doubling, capped, with jitter so that many jobs do not return together.
    wait := least(p.retry_max_seconds, p.retry_base_seconds * power(2, j.cycle_attempts - 1))
        * (0.5 + random()::numeric / 2);
    UPDATE datamatic.workflow_job SET state = 'queued', reason = p_code, version = version + 1,
        next_attempt_at = now() + make_interval(secs => wait::double precision),
        lease_owner = NULL, lease_until = NULL, reconcile_at = NULL, updated_at = now()
        WHERE id = p_job;
    PERFORM datamatic.workflow_note(j.event_id, j.id, j.attempts, 'retry_scheduled', p_code,
        'system');
    RETURN 'queued';
END
$$;

CREATE FUNCTION datamatic.workflow_review(p_direction text, p_reason text, p_provider text,
    p_account text, p_external text, p_revision integer, p_sha text, p_connection uuid,
    p_scope uuid) RETURNS void
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    fresh boolean;
BEGIN
    INSERT INTO datamatic.workflow_quarantine AS q (direction, reason, provider, account_key,
        external_id, revision, sha256, connection_id, scope_node_id)
    VALUES (p_direction, p_reason, p_provider, p_account, p_external, coalesce(p_revision, 0),
        p_sha, p_connection, coalesce(p_scope, datamatic.company_node()))
    ON CONFLICT (direction, reason, provider, account_key, external_id, revision, sha256)
        DO UPDATE SET seen = q.seen + 1, last_at = now(), resolved_at = NULL
    RETURNING q.seen = 1 INTO fresh;
    IF fresh THEN
        PERFORM datamatic.audit_write(NULL, 'service', 'workflow.review.open',
            'workflow_review', p_scope, NULL, p_reason, 'denied', NULL,
            jsonb_build_object('direction', p_direction, 'provider', p_provider));
    END IF;
END
$$;

-- For the approval step (DM-10). Granted to nobody in this revision.
CREATE FUNCTION datamatic.workflow_enqueue(p_ack uuid) RETURNS uuid
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    a datamatic.workflow_acknowledgement;
    verdict text;
    job uuid;
BEGIN
    SELECT * INTO a FROM datamatic.workflow_acknowledgement WHERE id = p_ack FOR UPDATE;
    verdict := datamatic.workflow_ack_verdict(p_ack);
    IF verdict <> 'usable_local' THEN
        PERFORM datamatic.fail(verdict, '55000');
    END IF;
    INSERT INTO datamatic.workflow_job (acknowledgement_id, event_id, connection_id,
        outlet_node_id, operation_key)
    VALUES (a.id, a.event_id, a.connection_id, a.outlet_node_id,
        'op_' || left(encode(sha256(convert_to(a.id::text || ':' || a.approved_sha256,
            'UTF8')), 'hex'), 40))
    RETURNING id INTO job;
    PERFORM datamatic.workflow_note(a.event_id, job, NULL, 'job_queued', NULL, 'system');
    PERFORM datamatic.audit_write(a.approved_by, 'employee', 'workflow.job.queue',
        'workflow_job', a.outlet_node_id, job, NULL, 'changed', NULL, NULL);
    RETURN job;
END
$$;

-- ── the workflow role: service identities only ──────────────────────────────────────

CREATE FUNCTION datamatic.workflow_require(p_identity text, p_purpose text) RETURNS void
LANGUAGE plpgsql STABLE {definer} AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM datamatic.workflow_identity i WHERE i.key = p_identity
        AND i.disabled_at IS NULL AND p_purpose = ANY (i.purposes)) THEN
        PERFORM datamatic.fail('identity_not_allowed', '42501');
    END IF;
END
$$;

-- True the first time a delivery ID is seen. In the caller's transaction, so a message that
-- was not stored can be delivered again.
CREATE FUNCTION datamatic.workflow_first_delivery(p_identity text, p_delivery uuid,
    p_purpose text, p_expires timestamptz) RETURNS boolean
LANGUAGE plpgsql VOLATILE {definer} AS $$
BEGIN
    INSERT INTO datamatic.workflow_delivery (issuer, delivery_id, purpose, expires_at)
        VALUES (p_identity, p_delivery, p_purpose, p_expires) ON CONFLICT DO NOTHING;
    RETURN FOUND;
END
$$;

-- What the gateway needs to bind a message to: whether the account is registered and at which
-- revision. Nothing about who owns it or where it routes.
CREATE FUNCTION datamatic.wf_resolve_account(p_identity text, p_provider text, p_account text)
RETURNS integer
LANGUAGE plpgsql STABLE {definer} AS $$
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'account.resolve');
    RETURN (SELECT c.revision FROM datamatic.connection c WHERE c.provider = p_provider
        AND c.provider_account_id = p_account AND c.state <> 'revoked');
END
$$;

CREATE FUNCTION datamatic.wf_stage_content(p_identity text, p_delivery uuid,
    p_expires timestamptz, p_provider text, p_account text, p_external text, p_body text)
RETURNS TABLE (reference text, sha256 text)
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    ref text := 'cr_' || left(encode(sha256(uuid_send(gen_random_uuid())
        || uuid_send(gen_random_uuid())), 'hex'), 40);
    digest text := encode(sha256(convert_to(p_body, 'UTF8')), 'hex');
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'content.stage');
    IF NOT datamatic.workflow_first_delivery(p_identity, p_delivery, 'content.stage', p_expires)
    THEN
        PERFORM datamatic.fail('replayed_delivery', '55000');
    END IF;
    INSERT INTO datamatic.workflow_content (reference, provider, account_key, external_id,
        sha256, body, expires_at)
    VALUES (ref, p_provider, p_account, p_external, digest, p_body,
        now() + interval '10 minutes');
    RETURN QUERY SELECT ref, digest;
END
$$;

CREATE FUNCTION datamatic.wf_intake(p_identity text, p_delivery uuid, p_expires timestamptz,
    p_provider text, p_account text, p_connection_revision integer, p_external text,
    p_revision integer, p_kind text, p_order_ref text, p_sender_ref text, p_fields jsonb,
    p_content_ref text, p_occurred_at timestamptz, p_correlation text)
RETURNS TABLE (outcome text, code text, event_id uuid, revision integer)
LANGUAGE plpgsql VOLATILE {definer} AS $$
#variable_conflict use_column
DECLARE
    c datamatic.connection;
    e datamatic.workflow_event;
    k datamatic.workflow_content;
    verdict text;
    outlet uuid;
    outlets integer;
    digest text;
    known text;
    created boolean := false;
    refusal text;
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'event.intake');
    IF NOT datamatic.workflow_first_delivery(p_identity, p_delivery, 'event.intake', p_expires)
    THEN
        RETURN QUERY SELECT 'replayed'::text, 'replayed_delivery'::text, NULL::uuid,
            NULL::integer;
        RETURN;
    END IF;
    IF p_content_ref IS NOT NULL THEN
        SELECT * INTO k FROM datamatic.workflow_content t WHERE t.reference = p_content_ref
            FOR UPDATE;
        -- Bound to one message and short-lived: anything else is as good as no reference.
        IF k.reference IS NULL OR k.revoked_at IS NOT NULL OR k.expires_at <= now()
            OR k.claimed_by IS NOT NULL OR k.provider <> p_provider
            OR k.account_key <> p_account OR k.external_id <> p_external THEN
            PERFORM datamatic.fail('content_unavailable', '55000');
        END IF;
    END IF;
    digest := encode(sha256(convert_to(jsonb_build_object('kind', p_kind, 'order', p_order_ref,
        'sender', p_sender_ref, 'fields', p_fields, 'content', k.sha256,
        'occurred', extract(epoch FROM p_occurred_at))::text, 'UTF8')), 'hex');
    -- Shared lock: a revocation in progress is waited for, and one after this waits for us.
    SELECT * INTO c FROM datamatic.connection t WHERE t.provider = p_provider
        AND t.provider_account_id = p_account AND t.state <> 'revoked' FOR SHARE;
    IF c.id IS NULL THEN
        SELECT * INTO c FROM datamatic.connection t WHERE t.provider = p_provider
            AND t.provider_account_id = p_account ORDER BY t.updated_at DESC LIMIT 1;
        refusal := CASE WHEN c.id IS NULL THEN 'unknown_account' ELSE 'connection_revoked' END;
    ELSE
        -- The sender's view of the connection is out of date: nothing is kept, send afresh.
        IF p_connection_revision IS DISTINCT FROM c.revision THEN
            PERFORM datamatic.fail('connection_changed', '55000');
        END IF;
        verdict := datamatic.connection_gate_verdict(c.id,
            datamatic.workflow_provider_rule(p_provider, 'receive'), NULL);
        IF verdict <> 'usable_local' THEN
            refusal := verdict;
        ELSE
            SELECT count(*), min(s.node_id::text)::uuid INTO outlets, outlet
                FROM datamatic.connection_scope s JOIN datamatic.scope_node n ON n.id = s.node_id
                WHERE s.connection_id = c.id AND n.kind = 'outlet';
            IF outlets > 1 THEN
                SELECT count(*), min(s.node_id::text)::uuid INTO outlets, outlet
                    FROM datamatic.connection_scope s WHERE s.connection_id = c.id
                      AND s.route_key IS NOT NULL AND s.route_key = p_fields ->> 'route';
            END IF;
            IF outlets <> 1 THEN
                refusal := 'ambiguous_scope';
            END IF;
        END IF;
    END IF;
    IF refusal IS NOT NULL THEN
        PERFORM datamatic.workflow_review('intake', refusal, p_provider, p_account, p_external,
            p_revision, digest, c.id, c.account_node_id);
        RETURN QUERY SELECT 'review'::text, refusal, NULL::uuid, NULL::integer;
        RETURN;
    END IF;
    INSERT INTO datamatic.workflow_event (provider, account_key, external_id, kind,
        connection_id, outlet_node_id, current_revision)
    VALUES (p_provider, p_account, p_external, p_kind, c.id, outlet, p_revision)
    ON CONFLICT (provider, account_key, external_id) DO NOTHING RETURNING * INTO e;
    created := e.id IS NOT NULL;
    IF NOT created THEN
        SELECT * INTO e FROM datamatic.workflow_event t WHERE t.provider = p_provider
            AND t.account_key = p_account AND t.external_id = p_external FOR UPDATE;
        SELECT r.sha256 INTO known FROM datamatic.workflow_event_revision r
            WHERE r.event_id = e.id AND r.revision = p_revision;
        IF known = digest THEN
            UPDATE datamatic.workflow_event t SET duplicates = t.duplicates + 1,
                last_received_at = now() WHERE t.id = e.id;
            RETURN QUERY SELECT 'duplicate'::text, NULL::text, e.id, p_revision;
            RETURN;
        END IF;
        IF known IS NOT NULL THEN
            PERFORM datamatic.workflow_review('intake', 'conflicting_content', p_provider,
                p_account, p_external, p_revision, digest, c.id, e.outlet_node_id);
            RETURN QUERY SELECT 'review'::text, 'conflicting_content'::text, e.id, p_revision;
            RETURN;
        END IF;
    END IF;
    INSERT INTO datamatic.workflow_event_revision (event_id, revision, order_ref, sender_ref,
        fields, content_ref, sha256, occurred_at, connection_revision, delivery_id)
    VALUES (e.id, p_revision, p_order_ref, p_sender_ref, p_fields, p_content_ref, digest,
        p_occurred_at, c.revision, p_delivery);
    UPDATE datamatic.workflow_content t SET claimed_by = e.id WHERE t.reference = p_content_ref;
    IF NOT created THEN
        UPDATE datamatic.workflow_event t SET last_received_at = now(),
            current_revision = greatest(t.current_revision, p_revision) WHERE t.id = e.id;
    END IF;
    IF created OR p_revision > e.current_revision THEN
        -- The work this event asks for, stored with it. A person approves it first.
        INSERT INTO datamatic.workflow_acknowledgement (event_id, event_revision,
            connection_id, outlet_node_id, operation, recipient_ref, payload)
        VALUES (e.id, p_revision, c.id, e.outlet_node_id, 'send_approved_reply', p_sender_ref,
            jsonb_build_object('template', 'supplier_update_received', 'order', p_order_ref));
    END IF;
    PERFORM datamatic.workflow_note(e.id, NULL, NULL,
        CASE WHEN created THEN 'event_accepted' WHEN p_revision > e.current_revision
            THEN 'event_revised' ELSE 'older_revision' END, NULL, 'service');
    PERFORM datamatic.audit_write(NULL, 'service', 'workflow.event.' ||
        CASE WHEN created THEN 'accept' ELSE 'revise' END, 'workflow_event', e.outlet_node_id,
        e.id, NULL, 'changed', p_correlation, jsonb_build_object('revision', p_revision));
    RETURN QUERY SELECT CASE WHEN created THEN 'accepted' WHEN p_revision > e.current_revision
        THEN 'revised' ELSE 'recorded' END, NULL::text, e.id, p_revision;
END
$$;

CREATE FUNCTION datamatic.wf_claim(p_worker text, p_limit integer)
RETURNS TABLE (job_id uuid, attempt integer, delivery_id uuid, provider text, account_key text,
    connection_revision integer, payload_sha256 text, lease_until timestamptz)
LANGUAGE plpgsql VOLATILE {definer} AS $$
#variable_conflict use_column
DECLARE
    j datamatic.workflow_job;
    verdict text;
    until timestamptz;
    made uuid;
BEGIN
    FOR j IN SELECT * FROM datamatic.workflow_job t WHERE t.state = 'queued'
        AND t.next_attempt_at <= now() ORDER BY t.next_attempt_at, t.created_at
        LIMIT least(greatest(p_limit, 1), 20) FOR UPDATE SKIP LOCKED
    LOOP
        verdict := datamatic.workflow_verdict(j.id);
        IF verdict <> 'usable_local' THEN
            PERFORM datamatic.workflow_stop(j.id, verdict);
            CONTINUE;
        END IF;
        until := now() + make_interval(secs =>
            (SELECT p.lease_seconds FROM datamatic.workflow_policy p));
        INSERT INTO datamatic.workflow_attempt AS a (job_id, number, cause, worker,
            connection_revision)
        SELECT j.id, j.attempts + 1, CASE WHEN EXISTS (
            SELECT 1 FROM datamatic.workflow_replay_request r WHERE r.job_id = j.id
              AND r.attempt = j.attempts + 1) THEN 'replay' ELSE 'automatic' END, p_worker,
            c.revision FROM datamatic.connection c WHERE c.id = j.connection_id
        RETURNING a.delivery_id INTO made;
        UPDATE datamatic.workflow_job t SET state = 'leased', reason = NULL,
            version = t.version + 1, attempts = t.attempts + 1,
            cycle_attempts = t.cycle_attempts + 1, next_attempt_at = NULL,
            lease_owner = p_worker, lease_until = until, updated_at = now() WHERE t.id = j.id;
        PERFORM datamatic.workflow_note(j.event_id, j.id, j.attempts + 1, 'attempt_started',
            NULL, 'system');
        RETURN QUERY SELECT j.id, j.attempts + 1, made, c.provider, c.provider_account_id,
            c.revision, datamatic.workflow_digest(k.recipient_ref, k.operation, k.payload), until
            FROM datamatic.connection c, datamatic.workflow_acknowledgement k
            WHERE c.id = j.connection_id AND k.id = j.acknowledgement_id;
    END LOOP;
END
$$;

-- The worker could not hand the job over. Only while no effect was allowed. A hand-over the
-- engine never received stays in the history but uses up none of the job's retries: an outage
-- of the engine is not a fault of the message, and nothing is claimed while it lasts.
CREATE FUNCTION datamatic.wf_release(p_worker text, p_job uuid, p_attempt integer, p_code text)
RETURNS text
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    j datamatic.workflow_job;
BEGIN
    SELECT * INTO j FROM datamatic.workflow_job WHERE id = p_job FOR UPDATE;
    IF j.id IS NULL OR j.state <> 'leased' OR j.attempts <> p_attempt
        OR j.lease_owner <> p_worker THEN
        RETURN coalesce(j.state, 'job_unknown');
    END IF;
    IF p_code = 'engine_unavailable' THEN
        UPDATE datamatic.workflow_job SET cycle_attempts = greatest(cycle_attempts - 1, 0)
            WHERE id = p_job;
    END IF;
    RETURN datamatic.workflow_retry(p_job, 'transient', p_code);
END
$$;

-- The final gate, called at the effect boundary. When it answers ``allowed`` the job is
-- ``sending``: from that commit on, only an established outcome can move it.
CREATE FUNCTION datamatic.wf_effect_begin(p_identity text, p_delivery uuid,
    p_expires timestamptz, p_job uuid, p_attempt integer, p_provider text, p_account text,
    p_connection_revision integer, p_payload_sha256 text)
RETURNS TABLE (allowed boolean, code text, operation_key text, recipient_ref text,
    payload jsonb)
LANGUAGE plpgsql VOLATILE {definer} AS $$
#variable_conflict use_column
DECLARE
    j datamatic.workflow_job;
    t datamatic.workflow_attempt;
    a datamatic.workflow_acknowledgement;
    c datamatic.connection;
    verdict text;
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'job.dispatch');
    IF NOT datamatic.workflow_first_delivery(p_identity, p_delivery, 'job.dispatch', p_expires)
    THEN
        RETURN QUERY SELECT false, 'replayed_delivery'::text, NULL::text, NULL::text,
            NULL::jsonb;
        RETURN;
    END IF;
    SELECT * INTO j FROM datamatic.workflow_job x WHERE x.id = p_job FOR UPDATE;
    SELECT * INTO t FROM datamatic.workflow_attempt x WHERE x.job_id = p_job
        AND x.number = p_attempt;
    IF j.id IS NULL OR j.state <> 'leased' OR j.attempts <> p_attempt
        OR j.lease_until <= now() OR t.delivery_id IS DISTINCT FROM p_delivery THEN
        RETURN QUERY SELECT false, 'not_current'::text, NULL::text, NULL::text, NULL::jsonb;
        RETURN;
    END IF;
    -- Shared locks (in the order intake takes them): whatever could withdraw this message
    -- either committed before the check below or waits until the decision is recorded.
    SELECT * INTO c FROM datamatic.connection x WHERE x.id = j.connection_id FOR SHARE;
    PERFORM 1 FROM datamatic.workflow_event x WHERE x.id = j.event_id FOR SHARE;
    SELECT * INTO a FROM datamatic.workflow_acknowledgement x
        WHERE x.id = j.acknowledgement_id FOR SHARE;
    IF c.provider <> p_provider OR c.provider_account_id <> p_account THEN
        verdict := 'account_changed';
    ELSIF p_payload_sha256 IS DISTINCT FROM
        datamatic.workflow_digest(a.recipient_ref, a.operation, a.payload) THEN
        verdict := 'payload_changed';
    ELSE
        verdict := datamatic.workflow_verdict(j.id);
    END IF;
    IF verdict <> 'usable_local' THEN
        PERFORM datamatic.workflow_stop(j.id, verdict);
        RETURN QUERY SELECT false, verdict, NULL::text, NULL::text, NULL::jsonb;
        RETURN;
    END IF;
    IF p_connection_revision IS DISTINCT FROM c.revision THEN
        -- Still usable, but changed since the job was signed: sign again.
        PERFORM datamatic.workflow_retry(j.id, 'refused', 'connection_changed');
        RETURN QUERY SELECT false, 'connection_changed'::text, NULL::text, NULL::text,
            NULL::jsonb;
        RETURN;
    END IF;
    UPDATE datamatic.workflow_job x SET state = 'sending', version = x.version + 1,
        updated_at = now() WHERE x.id = j.id;
    UPDATE datamatic.workflow_attempt x SET effect_at = now() WHERE x.job_id = j.id
        AND x.number = p_attempt;
    PERFORM datamatic.workflow_note(j.event_id, j.id, p_attempt, 'effect_allowed', NULL,
        'service');
    PERFORM datamatic.audit_write(NULL, 'service', 'workflow.effect.allow', 'workflow_job',
        j.outlet_node_id, j.id, NULL, 'allowed', NULL, jsonb_build_object('attempt', p_attempt));
    RETURN QUERY SELECT true, NULL::text, j.operation_key, a.recipient_ref, a.payload;
END
$$;

-- What the provider answered: accepted, rejected, transient (certainly not accepted) or
-- unknown. Also used when a lookup establishes the outcome later.
CREATE FUNCTION datamatic.wf_effect_finish(p_identity text, p_job uuid, p_attempt integer,
    p_outcome text, p_code text) RETURNS text
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    j datamatic.workflow_job;
    p datamatic.workflow_policy;
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'job.dispatch');
    IF p_outcome NOT IN ('accepted', 'rejected', 'transient', 'unknown') THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    SELECT * INTO p FROM datamatic.workflow_policy;
    SELECT * INTO j FROM datamatic.workflow_job WHERE id = p_job FOR UPDATE;
    -- A receipt may already have settled it, or a newer attempt exists: leave it alone.
    IF j.id IS NULL OR j.state NOT IN ('sending', 'unknown') OR j.attempts <> p_attempt THEN
        RETURN coalesce(j.state, 'job_unknown');
    END IF;
    IF p_outcome = 'transient' THEN
        RETURN datamatic.workflow_retry(p_job, 'transient', p_code);
    END IF;
    IF p_outcome = 'unknown' AND j.state = 'unknown' THEN
        RETURN 'unknown';
    END IF;
    UPDATE datamatic.workflow_job SET state = p_outcome, reason = p_code,
        version = version + 1, lease_owner = NULL, lease_until = NULL, updated_at = now(),
        accepted_at = CASE WHEN p_outcome = 'accepted' THEN now() ELSE accepted_at END,
        reconcile_count = 0, reconcile_at = CASE WHEN p_outcome = 'unknown'
            THEN now() + make_interval(secs => p.reconcile_seconds::double precision) END
        WHERE id = p_job;
    UPDATE datamatic.workflow_attempt SET finished_at = now(), outcome = p_outcome,
        reason = p_code WHERE job_id = p_job AND number = p_attempt;
    PERFORM datamatic.workflow_note(j.event_id, j.id, p_attempt, 'outcome_' || p_outcome,
        p_code, 'service');
    PERFORM datamatic.audit_write(NULL, 'service', 'workflow.effect.outcome', 'workflow_job',
        j.outlet_node_id, j.id, p_outcome,
        CASE WHEN p_outcome = 'accepted' THEN 'changed' ELSE 'failed' END, NULL,
        jsonb_build_object('attempt', p_attempt));
    RETURN p_outcome;
END
$$;

-- Leases that ran out. Before the effect: safe to try again. After it: unknown.
CREATE FUNCTION datamatic.wf_recover(p_worker text)
RETURNS TABLE (requeued integer, uncertain integer)
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    j datamatic.workflow_job;
    again integer := 0;
    unsure integer := 0;
BEGIN
    FOR j IN SELECT * FROM datamatic.workflow_job t WHERE t.state IN ('leased', 'sending')
        AND t.lease_until <= now() ORDER BY t.lease_until LIMIT 50 FOR UPDATE SKIP LOCKED
    LOOP
        IF j.state = 'leased' THEN
            PERFORM datamatic.workflow_retry(j.id, 'abandoned', 'worker_lost');
            again := again + 1;
        ELSE
            UPDATE datamatic.workflow_job SET state = 'unknown', reason = 'no_answer',
                version = version + 1, lease_owner = NULL, lease_until = NULL,
                reconcile_at = now(), reconcile_count = 0, updated_at = now() WHERE id = j.id;
            UPDATE datamatic.workflow_attempt SET finished_at = now(), outcome = 'unknown',
                reason = 'no_answer' WHERE job_id = j.id AND number = j.attempts;
            PERFORM datamatic.workflow_note(j.event_id, j.id, j.attempts, 'outcome_unknown',
                'no_answer', 'system');
            unsure := unsure + 1;
        END IF;
    END LOOP;
    DELETE FROM datamatic.workflow_delivery d WHERE d.expires_at < now() - interval '1 hour';
    DELETE FROM datamatic.workflow_content t WHERE t.claimed_by IS NULL
        AND t.expires_at < now();
    RETURN QUERY SELECT again, unsure;
END
$$;

-- Unknown outcomes whose provider may be asked now. Asking uses the connection, so it passes
-- the same gate; when it may not be asked, the job is held for a person.
CREATE FUNCTION datamatic.wf_reconcile_due(p_worker text, p_limit integer)
RETURNS TABLE (job_id uuid, attempt integer, provider text, account_key text,
    connection_revision integer)
LANGUAGE plpgsql VOLATILE {definer} AS $$
#variable_conflict use_column
DECLARE
    j datamatic.workflow_job;
    c datamatic.connection;
    verdict text;
    p datamatic.workflow_policy;
BEGIN
    SELECT * INTO p FROM datamatic.workflow_policy;
    FOR j IN SELECT * FROM datamatic.workflow_job t WHERE t.state = 'unknown'
        AND t.reconcile_at <= now() ORDER BY t.reconcile_at
        LIMIT least(greatest(p_limit, 1), 20) FOR UPDATE SKIP LOCKED
    LOOP
        SELECT * INTO c FROM datamatic.connection t WHERE t.id = j.connection_id;
        verdict := datamatic.connection_gate_verdict(c.id,
            datamatic.workflow_provider_rule(c.provider, 'status'), NULL);
        IF verdict <> 'usable_local' THEN
            UPDATE datamatic.workflow_job t SET reconcile_at = NULL, reason = verdict,
                version = t.version + 1, updated_at = now() WHERE t.id = j.id;
            PERFORM datamatic.workflow_note(j.event_id, j.id, j.attempts, 'held_for_review',
                verdict, 'system');
            CONTINUE;
        END IF;
        UPDATE datamatic.workflow_job t SET reconcile_at = now()
            + make_interval(secs => greatest(p.reconcile_seconds, 10)::double precision)
            WHERE t.id = j.id;
        RETURN QUERY SELECT j.id, j.attempts, c.provider, c.provider_account_id, c.revision;
    END LOOP;
END
$$;

CREATE FUNCTION datamatic.wf_operation_key(p_identity text, p_job uuid, p_attempt integer)
RETURNS text
LANGUAGE plpgsql STABLE {definer} AS $$
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'job.reconcile');
    RETURN (SELECT j.operation_key FROM datamatic.workflow_job j WHERE j.id = p_job
        AND j.attempts = p_attempt AND j.state = 'unknown');
END
$$;

-- What the provider said when asked: ``accepted``, ``absent`` (it certainly has no record of
-- the operation) or ``unanswered``. Unanswered often enough: held for a person.
CREATE FUNCTION datamatic.wf_reconcile_finish(p_identity text, p_job uuid, p_attempt integer,
    p_finding text) RETURNS text
LANGUAGE plpgsql VOLATILE {definer} AS $$
DECLARE
    j datamatic.workflow_job;
    p datamatic.workflow_policy;
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'job.reconcile');
    SELECT * INTO p FROM datamatic.workflow_policy;
    SELECT * INTO j FROM datamatic.workflow_job WHERE id = p_job FOR UPDATE;
    IF j.id IS NULL OR j.state <> 'unknown' OR j.attempts <> p_attempt THEN
        RETURN coalesce(j.state, 'job_unknown');
    END IF;
    IF p_finding = 'accepted' THEN
        UPDATE datamatic.workflow_job SET state = 'accepted', reason = NULL,
            version = version + 1, accepted_at = now(), reconcile_at = NULL, updated_at = now()
            WHERE id = p_job;
        UPDATE datamatic.workflow_attempt SET finished_at = now(), outcome = 'accepted',
            reason = 'found_by_lookup' WHERE job_id = p_job AND number = p_attempt;
        PERFORM datamatic.workflow_note(j.event_id, j.id, p_attempt, 'outcome_accepted',
            'found_by_lookup', 'service');
        RETURN 'accepted';
    ELSIF p_finding = 'absent' THEN
        RETURN datamatic.workflow_retry(p_job, 'transient', 'provider_has_no_record');
    ELSIF p_finding <> 'unanswered' THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    IF j.reconcile_count + 1 >= p.reconcile_max THEN
        UPDATE datamatic.workflow_job SET reconcile_at = NULL, reason = 'outcome_unconfirmed',
            reconcile_count = reconcile_count + 1, version = version + 1, updated_at = now()
            WHERE id = p_job;
        PERFORM datamatic.workflow_note(j.event_id, j.id, p_attempt, 'held_for_review',
            'outcome_unconfirmed', 'system');
    ELSE
        UPDATE datamatic.workflow_job SET reconcile_count = reconcile_count + 1,
            reconcile_at = now() + make_interval(secs => (p.reconcile_seconds
                * power(2, j.reconcile_count))::double precision) WHERE id = p_job;
    END IF;
    RETURN 'unknown';
END
$$;

CREATE FUNCTION datamatic.wf_receipt(p_identity text, p_delivery uuid, p_expires timestamptz,
    p_provider text, p_account text, p_receipt text, p_operation_key text, p_attempt integer,
    p_kind text, p_occurred_at timestamptz)
RETURNS TABLE (outcome text, code text, state text)
LANGUAGE plpgsql VOLATILE {definer} AS $$
#variable_conflict use_column
DECLARE
    j datamatic.workflow_job;
    c datamatic.connection;
    r datamatic.workflow_receipt;
    refusal text;
    target text;
    said text;
    digest text := encode(sha256(convert_to(concat_ws(':', p_operation_key, p_attempt, p_kind),
        'UTF8')), 'hex');
BEGIN
    PERFORM datamatic.workflow_require(p_identity, 'receipt.record');
    IF NOT datamatic.workflow_first_delivery(p_identity, p_delivery, 'receipt.record',
        p_expires) THEN
        RETURN QUERY SELECT 'replayed'::text, 'replayed_delivery'::text, NULL::text;
        RETURN;
    END IF;
    SELECT * INTO j FROM datamatic.workflow_job t WHERE t.operation_key = p_operation_key
        FOR UPDATE;
    SELECT * INTO c FROM datamatic.connection t WHERE t.id = j.connection_id;
    SELECT * INTO r FROM datamatic.workflow_receipt t WHERE t.provider = p_provider
        AND t.account_key = p_account AND t.receipt_id = p_receipt;
    IF r.id IS NOT NULL THEN
        IF r.job_id = j.id AND r.attempt = p_attempt AND r.kind = p_kind THEN
            RETURN QUERY SELECT 'duplicate'::text, NULL::text, j.state;
            RETURN;
        END IF;
        refusal := 'conflicting_content';
    ELSIF j.id IS NULL THEN
        refusal := 'unknown_operation';
    ELSIF c.provider <> p_provider OR c.provider_account_id <> p_account THEN
        refusal := 'wrong_account';
    ELSIF NOT EXISTS (SELECT 1 FROM datamatic.workflow_attempt t WHERE t.job_id = j.id
        AND t.number = p_attempt AND t.effect_at IS NOT NULL) THEN
        refusal := 'unknown_attempt';
    ELSIF (p_kind = 'delivered' AND j.state = 'failed')
        OR (p_kind = 'failed' AND j.state = 'delivered')
        OR (p_kind <> 'failed' AND j.state = 'rejected') THEN
        refusal := 'conflicting_receipt';
    END IF;
    IF refusal IS NOT NULL THEN
        -- Filed under the account that spoke: another account's job is never named.
        SELECT * INTO c FROM datamatic.connection t WHERE t.provider = p_provider
            AND t.provider_account_id = p_account ORDER BY (t.state <> 'revoked') DESC,
            t.updated_at DESC LIMIT 1;
        PERFORM datamatic.workflow_review('receipt', refusal, p_provider, p_account, p_receipt,
            p_attempt, digest, c.id, c.account_node_id);
        RETURN QUERY SELECT 'review'::text, refusal, NULL::text;
        RETURN;
    END IF;
    -- Forward only: accepted, then delivered or failed. Anything else is kept as a fact. An
    -- acceptance also stops a retry that was waiting: the message is out. A failure of an
    -- earlier attempt decides nothing about a later one.
    target := CASE
        WHEN p_kind = 'accepted' AND j.state NOT IN ('accepted', 'delivered', 'failed')
            THEN 'accepted'
        WHEN p_kind = 'delivered' AND j.state <> 'delivered' THEN 'delivered'
        WHEN p_kind = 'failed' AND j.state NOT IN ('failed', 'rejected')
            AND p_attempt = j.attempts THEN 'failed' END;
    said := CASE WHEN target IS NULL AND p_attempt < j.attempts THEN 'earlier_attempt'
        WHEN target IS NULL THEN 'already_known'
        WHEN j.state = 'unknown' THEN 'settled_unknown'
        WHEN j.state NOT IN ('sending', 'accepted') THEN 'late' END;
    INSERT INTO datamatic.workflow_receipt (provider, account_key, receipt_id, job_id, attempt,
        kind, occurred_at, applied, note, connection_verdict)
    VALUES (p_provider, p_account, p_receipt, j.id, p_attempt, p_kind, p_occurred_at,
        target IS NOT NULL, said, datamatic.connection_gate_verdict(c.id,
            datamatic.workflow_provider_rule(c.provider, 'status'), NULL));
    IF target IS NOT NULL THEN
        UPDATE datamatic.workflow_job t SET state = target, reason =
            CASE WHEN target = 'failed' THEN 'provider_reported_failure' END,
            version = t.version + 1, next_attempt_at = NULL, lease_owner = NULL,
            lease_until = NULL, reconcile_at = NULL, updated_at = now(),
            accepted_at = coalesce(t.accepted_at, p_occurred_at),
            finished_at = CASE WHEN target <> 'accepted' THEN now() END WHERE t.id = j.id;
        UPDATE datamatic.workflow_attempt t SET finished_at = coalesce(t.finished_at, now()),
            outcome = 'accepted' WHERE t.job_id = j.id AND t.number = p_attempt
              AND t.outcome IS DISTINCT FROM 'accepted';
    END IF;
    PERFORM datamatic.workflow_note(j.event_id, j.id, p_attempt, 'receipt_' || p_kind, said,
        'service');
    PERFORM datamatic.audit_write(NULL, 'service', 'workflow.receipt.record', 'workflow_job',
        j.outlet_node_id, j.id, p_kind, 'changed', NULL,
        jsonb_build_object('attempt', p_attempt, 'applied', target IS NOT NULL));
    RETURN QUERY SELECT CASE WHEN target IS NULL THEN 'recorded' ELSE 'applied' END, said,
        coalesce(target, j.state);
END
$$;

CREATE FUNCTION datamatic.wf_component(p_worker text, p_key text, p_up boolean, p_code text)
RETURNS void
LANGUAGE sql VOLATILE {definer} AS $$
    INSERT INTO datamatic.workflow_component AS k (key, state, code, last_up_at)
    VALUES (p_key, CASE WHEN p_up THEN 'up' ELSE 'down' END, p_code,
        CASE WHEN p_up THEN now() END)
    ON CONFLICT (key) DO UPDATE SET state = excluded.state, code = excluded.code,
        checked_at = now(), last_up_at = coalesce(excluded.last_up_at, k.last_up_at),
        changed_at = CASE WHEN k.state = excluded.state THEN k.changed_at ELSE now() END
$$;

-- Everything a metric may say: fixed names, no identifiers.
CREATE FUNCTION datamatic.wf_stats()
RETURNS TABLE (name text, label text, value double precision)
LANGUAGE sql STABLE {definer} AS $$
    SELECT 'jobs', s.state, count(j.id)::double precision
        FROM unnest(ARRAY[{states}]) AS s(state)
        LEFT JOIN datamatic.workflow_job j ON j.state = s.state GROUP BY s.state
    UNION ALL SELECT 'oldest_waiting_seconds', '',
        extract(epoch FROM now() - min(j.created_at))::double precision
        FROM datamatic.workflow_job j WHERE j.state IN ('queued', 'leased', 'sending')
        HAVING count(*) > 0
    UNION ALL SELECT 'reviews_open', '', count(*)::double precision
        FROM datamatic.workflow_quarantine q WHERE q.resolved_at IS NULL
    UNION ALL SELECT 'last_event_timestamp', '',
        extract(epoch FROM max(e.last_received_at))::double precision
        FROM datamatic.workflow_event e HAVING count(*) > 0
    UNION ALL SELECT 'last_delivered_timestamp', '',
        extract(epoch FROM max(j.finished_at))::double precision
        FROM datamatic.workflow_job j WHERE j.state = 'delivered' HAVING count(*) > 0
$$;

-- ── employees: observation and replay ───────────────────────────────────────────────

CREATE FUNCTION datamatic.workflow_may_see(p_node uuid) RETURNS boolean
LANGUAGE sql STABLE {definer} AS $$
    SELECT datamatic.may('workflow.health.view', p_node)
$$;

CREATE FUNCTION datamatic.workflow_viewer() RETURNS void
LANGUAGE plpgsql STABLE {definer} AS $$
BEGIN
    IF datamatic.current_employee() IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    IF NOT datamatic.holds_anywhere('workflow.health.view') THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
END
$$;

-- Why this job cannot be replayed, or NULL. One rule for what the page says and what the
-- replay does.
CREATE FUNCTION datamatic.workflow_replay_block(p_job uuid) RETURNS text
LANGUAGE plpgsql STABLE {definer} AS $$
DECLARE
    now_state text;
    verdict text;
BEGIN
    SELECT j.state INTO now_state FROM datamatic.workflow_job j WHERE j.id = p_job;
    IF now_state IN ('queued', 'leased', 'sending') THEN
        RETURN 'in_progress';
    ELSIF now_state IN ('accepted', 'delivered') THEN
        RETURN 'already_sent';
    ELSIF now_state = 'unknown' THEN
        RETURN 'outcome_unknown';
    ELSIF now_state = 'failed' THEN
        RETURN 'provider_failed';
    ELSIF now_state = 'cancelled' THEN
        RETURN 'approval_ended';
    END IF;
    verdict := datamatic.workflow_verdict(p_job);
    RETURN CASE WHEN verdict = 'usable_local' THEN NULL ELSE verdict END;
END
$$;

CREATE FUNCTION datamatic.workflow_runtime()
RETURNS TABLE (key text, state text, code text, checked_at timestamptz,
    changed_at timestamptz, last_up_at timestamptz, stale boolean)
LANGUAGE plpgsql STABLE {definer} AS $$
#variable_conflict use_column
BEGIN
    PERFORM datamatic.workflow_viewer();
    RETURN QUERY SELECT k.key, k.state, k.code, k.checked_at, k.changed_at, k.last_up_at,
        k.checked_at < now() - make_interval(secs => p.stale_after_seconds)
        FROM datamatic.workflow_component k, datamatic.workflow_policy p
        ORDER BY array_position(ARRAY[{components}], k.key);
END
$$;

CREATE FUNCTION datamatic.workflow_overview()
RETURNS TABLE (waiting bigint, in_progress bigint, awaiting_approval bigint, blocked bigint,
    dead bigint, rejected bigint, failed bigint, unknown bigint, delivered bigint,
    accepted bigint, reviews bigint, oldest_waiting_at timestamptz,
    next_attempt_at timestamptz, last_event_at timestamptz, last_delivered_at timestamptz,
    timezones text[], may_replay boolean)
LANGUAGE plpgsql STABLE {definer} AS $$
#variable_conflict use_column
BEGIN
    PERFORM datamatic.workflow_viewer();
    RETURN QUERY
    WITH seen AS MATERIALIZED (
        -- Scope first: every count below is over what the caller may observe.
        SELECT n.id, n.timezone FROM datamatic.scope_node n
        WHERE n.kind = 'outlet' AND datamatic.workflow_may_see(n.id)
    ), jobs AS MATERIALIZED (
        SELECT j.* FROM datamatic.workflow_job j JOIN seen ON seen.id = j.outlet_node_id
    )
    SELECT (SELECT count(*) FROM jobs j WHERE j.state = 'queued'),
        (SELECT count(*) FROM jobs j WHERE j.state IN ('leased', 'sending')),
        (SELECT count(*) FROM datamatic.workflow_acknowledgement a
            JOIN seen ON seen.id = a.outlet_node_id
            JOIN datamatic.workflow_event e ON e.id = a.event_id
            WHERE a.status = 'pending' AND a.event_revision = e.current_revision),
        (SELECT count(*) FROM jobs j WHERE j.state = 'blocked'),
        (SELECT count(*) FROM jobs j WHERE j.state = 'dead'),
        (SELECT count(*) FROM jobs j WHERE j.state = 'rejected'),
        (SELECT count(*) FROM jobs j WHERE j.state = 'failed'),
        (SELECT count(*) FROM jobs j WHERE j.state = 'unknown'),
        (SELECT count(*) FROM jobs j WHERE j.state = 'delivered'),
        (SELECT count(*) FROM jobs j WHERE j.state = 'accepted'),
        (SELECT count(*) FROM datamatic.workflow_quarantine q WHERE q.resolved_at IS NULL
            AND datamatic.workflow_may_see(q.scope_node_id)),
        (SELECT min(j.created_at) FROM jobs j WHERE j.state IN ('queued', 'leased', 'sending')),
        (SELECT min(j.next_attempt_at) FROM jobs j WHERE j.state = 'queued'),
        (SELECT max(e.last_received_at) FROM datamatic.workflow_event e
            JOIN seen ON seen.id = e.outlet_node_id),
        (SELECT max(j.finished_at) FROM jobs j WHERE j.state = 'delivered'),
        (SELECT array_agg(DISTINCT s.timezone) FROM seen s WHERE s.timezone IS NOT NULL),
        datamatic.holds_anywhere('workflow.job.replay');
END
$$;

-- Accounts the caller may observe, and whether each may be used right now. A revoked one is
-- listed only while a message of it still needs somebody, so that the reason can be seen.
CREATE FUNCTION datamatic.workflow_connections()
RETURNS TABLE (connection_id uuid, provider text, display_name text, verdict text)
LANGUAGE plpgsql STABLE {definer} AS $$
#variable_conflict use_column
BEGIN
    PERFORM datamatic.workflow_viewer();
    RETURN QUERY SELECT c.id, c.provider, c.display_name,
        datamatic.connection_gate_verdict(c.id, 'send_approved_reply',
            (SELECT min(s.node_id::text)::uuid FROM datamatic.connection_scope s
                WHERE s.connection_id = c.id HAVING count(*) = 1))
        FROM datamatic.connection c
        WHERE (c.state <> 'revoked' OR EXISTS (SELECT 1 FROM datamatic.workflow_job j
            WHERE j.connection_id = c.id AND j.state NOT IN ('delivered', 'accepted',
              'cancelled') AND datamatic.workflow_may_see(j.outlet_node_id)))
          AND datamatic.workflow_provider_rule(c.provider, 'receive') IS NOT NULL
          AND (datamatic.workflow_may_see(c.account_node_id) OR EXISTS (
            SELECT 1 FROM datamatic.connection_scope s WHERE s.connection_id = c.id
              AND datamatic.workflow_may_see(s.node_id)))
        ORDER BY c.provider, lower(c.display_name) LIMIT 50;
END
$$;

CREATE FUNCTION datamatic.workflow_jobs(p_states text[], p_job uuid, p_limit integer)
RETURNS TABLE (job_id uuid, state text, reason text, version integer, attempts integer,
    max_attempts integer, outlet_key text, outlet_name text, timezone text, provider text,
    account_name text, order_ref text, business_state text, created_at timestamptz,
    updated_at timestamptz, next_attempt_at timestamptz, accepted_at timestamptz,
    finished_at timestamptz, may_replay boolean, replay_block text)
LANGUAGE plpgsql STABLE {definer} AS $$
#variable_conflict use_column
BEGIN
    PERFORM datamatic.workflow_viewer();
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    RETURN QUERY SELECT j.id, j.state, j.reason, j.version, j.attempts, p.max_attempts, n.key,
        n.name, n.timezone, c.provider, c.display_name,
        -- The order number is business information: only for someone who may read orders.
        CASE WHEN datamatic.may('purchasing.order.read', n.id)
            OR datamatic.may('purchasing.supplier.read', n.id) THEN r.order_ref END,
        e.business_state, j.created_at, j.updated_at, j.next_attempt_at, j.accepted_at,
        j.finished_at, datamatic.may('workflow.job.replay', n.id),
        datamatic.workflow_replay_block(j.id)
        FROM datamatic.workflow_job j
        JOIN datamatic.scope_node n ON n.id = j.outlet_node_id
        JOIN datamatic.connection c ON c.id = j.connection_id
        JOIN datamatic.workflow_event e ON e.id = j.event_id
        JOIN datamatic.workflow_acknowledgement a ON a.id = j.acknowledgement_id
        JOIN datamatic.workflow_event_revision r ON r.event_id = a.event_id
            AND r.revision = a.event_revision
        CROSS JOIN datamatic.workflow_policy p
        WHERE datamatic.workflow_may_see(j.outlet_node_id)
          AND (p_states IS NULL OR j.state = ANY (p_states))
          AND (p_job IS NULL OR j.id = p_job)
        ORDER BY j.updated_at DESC, j.id LIMIT p_limit + 1;
END
$$;

CREATE FUNCTION datamatic.workflow_timeline(p_job uuid)
RETURNS TABLE (at timestamptz, kind text, code text, attempt integer, actor text)
LANGUAGE plpgsql STABLE {definer} AS $$
#variable_conflict use_column
DECLARE
    j datamatic.workflow_job;
BEGIN
    PERFORM datamatic.workflow_viewer();
    SELECT * INTO j FROM datamatic.workflow_job t WHERE t.id = p_job
        AND datamatic.workflow_may_see(t.outlet_node_id);
    IF j.id IS NULL THEN
        PERFORM datamatic.fail('not_found', '42501');
    END IF;
    RETURN QUERY SELECT x.at, x.kind, x.code, x.attempt, x.actor FROM (
        SELECT l.* FROM datamatic.workflow_log l WHERE l.job_id = j.id
            OR (l.event_id = j.event_id AND l.job_id IS NULL)
        ORDER BY l.id DESC LIMIT 200) x ORDER BY x.id;
END
$$;

CREATE FUNCTION datamatic.workflow_reviews(p_limit integer)
RETURNS TABLE (review_id uuid, direction text, reason text, provider text, account_hint text,
    account_name text, seen integer, first_at timestamptz, last_at timestamptz)
LANGUAGE plpgsql STABLE {definer} AS $$
#variable_conflict use_column
BEGIN
    PERFORM datamatic.workflow_viewer();
    IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    RETURN QUERY SELECT q.id, q.direction, q.reason, q.provider,
        CASE WHEN c.id IS NULL THEN right(q.account_key, 4) END, c.display_name, q.seen,
        q.first_at, q.last_at
        FROM datamatic.workflow_quarantine q
        LEFT JOIN datamatic.connection c ON c.id = q.connection_id
        WHERE q.resolved_at IS NULL AND datamatic.workflow_may_see(q.scope_node_id)
        ORDER BY q.last_at DESC, q.id LIMIT p_limit + 1;
END
$$;

-- One audited new attempt on the existing job, after everything is checked again.
CREATE FUNCTION datamatic.workflow_replay(p_job uuid, p_expected_version integer,
    p_reason text, p_correlation text)
RETURNS TABLE (attempt integer, version integer)
LANGUAGE plpgsql VOLATILE {definer} AS $$
#variable_conflict use_column
DECLARE
    actor uuid := datamatic.current_employee();
    j datamatic.workflow_job;
    block text;
BEGIN
    IF actor IS NULL THEN
        PERFORM datamatic.fail('not_authenticated', '28000');
    END IF;
    SELECT * INTO j FROM datamatic.workflow_job t WHERE t.id = p_job FOR UPDATE;
    -- Someone who may not observe the job is told what an unknown ID is told.
    IF j.id IS NULL OR NOT datamatic.workflow_may_see(j.outlet_node_id) THEN
        PERFORM datamatic.fail('not_found', '42501');
    END IF;
    IF NOT datamatic.may('workflow.job.replay', j.outlet_node_id) THEN
        PERFORM datamatic.fail('not_permitted', '42501');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM datamatic.session s
        WHERE s.token_hash = datamatic.session_hash()
          AND s.auth_time > now() - interval '{fresh} minutes') THEN
        PERFORM datamatic.fail('fresh_sign_in_required', '42501');
    END IF;
    IF p_reason IS NULL OR p_reason !~ '^[a-z][a-z0-9_]{0,60}$' THEN
        PERFORM datamatic.fail('invalid_request', '22023');
    END IF;
    IF j.version <> p_expected_version THEN
        PERFORM datamatic.fail('stale', '55000');
    END IF;
    block := datamatic.workflow_replay_block(j.id);
    IF block IS NOT NULL THEN
        PERFORM datamatic.fail(block, '55000');
    END IF;
    INSERT INTO datamatic.workflow_replay_request (job_id, attempt, requested_by, reason,
        from_state, from_reason) VALUES (j.id, j.attempts + 1, actor, p_reason, j.state,
        j.reason);
    UPDATE datamatic.workflow_job t SET state = 'queued', reason = 'replay_requested',
        version = t.version + 1, cycle_attempts = 0, next_attempt_at = now(),
        updated_at = now(), finished_at = NULL WHERE t.id = j.id;
    PERFORM datamatic.workflow_note(j.event_id, j.id, j.attempts + 1, 'replay_requested',
        p_reason, 'employee');
    PERFORM datamatic.audit_write(actor, 'employee', 'workflow.job.replay', 'workflow_job',
        j.outlet_node_id, j.id, p_reason, 'changed', p_correlation,
        jsonb_build_object('attempt', j.attempts + 1, 'from_state', j.state));
    RETURN QUERY SELECT j.attempts + 1, j.version + 1;
END
$$;
""".replace(
        "{definer}", DEFINER
    )
    .replace("{final}", ", ".join(f"'{r}'" for r in FINAL_REFUSALS))
    .replace("{states}", ", ".join(f"'{s}'" for s in JOB_STATES))
    .replace("{components}", ", ".join(f"'{c}'" for c in COMPONENTS))
    .replace("{fresh}", str(FRESH_SIGN_IN_MINUTES))
)

#: What an employee's own session may run, through the runtime role.
RUNTIME_FUNCTIONS = (
    "workflow_runtime()",
    "workflow_overview()",
    "workflow_connections()",
    "workflow_jobs(text[], uuid, integer)",
    "workflow_timeline(uuid)",
    "workflow_reviews(integer)",
    "workflow_replay(uuid, integer, text, text)",
)

#: What the workflow service and worker may run, through their own role.
WORKFLOW_FUNCTIONS = (
    "wf_resolve_account(text, text, text)",
    "wf_stage_content(text, uuid, timestamptz, text, text, text, text)",
    "wf_intake(text, uuid, timestamptz, text, text, integer, text, integer, text, text, text,"
    " jsonb, text, timestamptz, text)",
    "wf_claim(text, integer)",
    "wf_release(text, uuid, integer, text)",
    "wf_effect_begin(text, uuid, timestamptz, uuid, integer, text, text, integer, text)",
    "wf_effect_finish(text, uuid, integer, text, text)",
    "wf_recover(text)",
    "wf_reconcile_due(text, integer)",
    "wf_operation_key(text, uuid, integer)",
    "wf_reconcile_finish(text, uuid, integer, text)",
    "wf_receipt(text, uuid, timestamptz, text, text, text, text, integer, text, timestamptz)",
    "wf_component(text, text, boolean, text)",
    "wf_stats()",
)

INTERNAL_FUNCTIONS = (
    "workflow_append_only()",
    "workflow_note(uuid, uuid, integer, text, text, text)",
    "workflow_holds(uuid, text, uuid)",
    "workflow_provider_rule(text, text)",
    "workflow_digest(text, text, jsonb)",
    "workflow_ack_verdict(uuid)",
    "workflow_verdict(uuid)",
    "workflow_stop(uuid, text)",
    "workflow_retry(uuid, text, text)",
    "workflow_review(text, text, text, text, text, integer, text, uuid, uuid)",
    "workflow_enqueue(uuid)",
    "workflow_require(text, text)",
    "workflow_first_delivery(text, uuid, text, timestamptz)",
    "workflow_may_see(uuid)",
    "workflow_viewer()",
    "workflow_replay_block(uuid)",
)


def _names(functions: tuple[str, ...]) -> str:
    return ", ".join(f"datamatic.{f}" for f in functions)


def privileges() -> str:
    tables = ", ".join(f"datamatic.{t}" for t in NEW_TABLES)
    every = _names(RUNTIME_FUNCTIONS + WORKFLOW_FUNCTIONS + INTERNAL_FUNCTIONS)
    rls = "\n".join(f"ALTER TABLE datamatic.{t} ENABLE ROW LEVEL SECURITY;" for t in NEW_TABLES)
    return f"""
{rls}
REVOKE ALL ON {tables} FROM PUBLIC, {RUNTIME}, {WORKFLOW};
REVOKE ALL ON FUNCTION {every} FROM PUBLIC, {RUNTIME}, {WORKFLOW};
GRANT EXECUTE ON FUNCTION {_names(RUNTIME_FUNCTIONS)} TO {RUNTIME};
GRANT EXECUTE ON FUNCTION {_names(WORKFLOW_FUNCTIONS)} TO {WORKFLOW};
GRANT SELECT ON datamatic.alembic_version TO {WORKFLOW};
"""


#: The role is the cluster's, made by ``bootstrap`` before any migration runs.
ROLE_CHECK = f"""
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WORKFLOW}') THEN
        RAISE EXCEPTION 'The {WORKFLOW} role is missing: run bootstrap first.'
            USING ERRCODE = '42704';
    END IF;
END
$$;
"""  # noqa: S608 - fixed role name


def upgrade() -> None:
    op.execute(ROLE_CHECK)
    op.execute(TABLES)
    op.execute(FUNCTIONS)
    op.execute(privileges())
    op.execute("COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0007 workflow)'")


def downgrade() -> None:
    tables = ", ".join(f"datamatic.{t}" for t in reversed(NEW_TABLES))
    every = _names(RUNTIME_FUNCTIONS + WORKFLOW_FUNCTIONS + INTERNAL_FUNCTIONS)
    op.execute(
        f"""
        REVOKE ALL ON datamatic.alembic_version FROM {WORKFLOW};
        DROP TABLE {tables} CASCADE;
        DROP FUNCTION {every} CASCADE;
        COMMENT ON SCHEMA datamatic IS 'Datamatic application schema (0006 access gaps)';
        """  # noqa: S608 - fixed table and function names, never input
    )
