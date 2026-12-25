# Datamatic backend

`datamatic-backend` serves the **Datamatic API** for Datamatic, the company's internal
operations assistant. It reports itself as `datamatic-api`.

The supported service is deliberately small: a FastAPI application from one factory,
`app.datamatic.factory:create_app`. By default it runs **standalone**: two routes and no
outside connection at all. DM-02 adds an explicit **data mode** (PostgreSQL 18 with pgvector,
a readiness route, private metrics and local tracing) and a run-owned Docker stack to test it;
see [Data mode](#data-mode-dm-02). Other modules (documents, sign-in and the rest) come in
reviewed later phases, each behind its own switch. The inherited assistant pipeline described
further down is still in this copy, but the supported service never imports it.

## Run it (PowerShell, from this folder)

Needs [uv](https://docs.astral.sh/uv/); uv provides Python 3.12.13 (`.python-version`).
Nothing else: no PostgreSQL, Redis, ChromaDB, Ollama, Firebase, Docker or model.

```powershell
python scripts\datamatic.py install --cold          # locked install into ..\datamatic-build\backend
python scripts\datamatic.py start --port 8100       # http://127.0.0.1:8100/health/live
```

`python` here is any Python 3.12 (for example uv's: `uv python find 3.12.13`). The launcher
uses only the standard library and runs the API with the workspace's own environment.

`scripts\datamatic.py` mirrors an **allowlist** of source (`app`, `preview_datamatic`, `tests_datamatic`,
`contracts`, the lock and project files) into a build workspace outside this folder. It
refuses links and private files, and checks the workspace matches the copy before every
command. The copy's inherited environments (`venv`, `.venv`) and dotenv files are never used.

| Command | Does |
|---|---|
| `install [--cold] [--offline]` | `uv sync --frozen` from `uv.lock`; `--offline` proves the cache is enough |
| `check` | lock check, Ruff, Black, mypy `--strict`, compile, `tests_datamatic`, contract check, preview-contract check, package check, all offline |
| `contract [--write] [--preview]` | compare the API with `contracts/openapi/datamatic-api.json`; `--write` re-exports it (refused for a breaking change without a major version); `--preview` does the same for the preview harness's own contract |
| `coverage` | branch coverage of `app/datamatic` and `preview_datamatic` under `tests_datamatic` (report only, no threshold; database tests run in the container, so their modules read low here) |
| `preview-serve --port N` | the **synthetic preview harness** on loopback; see [Today preview](#today-preview-dm-03) |
| `package` | build the wheel and sdist and list their contents; only `app/datamatic` may be in them |
| `start [--port N] [--host 127.0.0.1]` | run the API on loopback with a scrubbed environment |
| `start ... --egress-log FILE` | the same factory under the test network guard, recording every attempted connection to `FILE` (used by the frontend's paired smoke test) |
| `lock` | setup only: re-resolve `uv.lock` in the workspace (online, PyPI) and copy it back |
| `stack <command>` | DM-02 data stack on the local Docker engine; see [Data mode](#data-mode-dm-02) |

### Routes

| Route | Answer |
|---|---|
| `GET /health/live` | `{"service": "datamatic-api", "status": "live"}` |
| `GET /api/v1/admin/health` | `{"status": "ok", "service": "datamatic-api"}` (kept from DM-00) |
| `GET /health/ready` | data mode only: `{"service": "datamatic-api", "status": "ready"}`, or a typed `503 not_ready` (standalone: 404, no route at all) |
| `POST /api/v1/auth/sign-in`, `/auth/callback`, `/auth/sign-out`; `GET /api/v1/me`, `/outlets`, `/today`, `/today/evidence`; `GET`/`POST /api/v1/admin/employees/{id}/grants`, `POST .../status` | data mode with `DATAMATIC_IDENTITY=oidc` only; see [Company sign-in](#company-sign-in-and-permissions-dm-04) |

| `GET /api/v1/workflows/health`, `/jobs`, `/jobs/{id}`, `/reviews`; `POST /api/v1/workflows/jobs/{id}/replay` | the same, for people with `workflow.health.view` (and `workflow.job.replay` to replay); see [Workflows](#workflows-and-n8n-dm-05a) |

Anything else gets a typed `{"status": "error", "code", "message", "request_id"}` reply.
There is no root page and no `/docs`, `/redoc` or `/openapi.json`. The OpenAPI document is
exported to `contracts/` instead. Each response carries an `x-request-id` the API issued
itself (a client's own is never echoed). The access log is one JSON line per request with
the route template, never the query, headers or body.

### Settings

Only `DATAMATIC_` variables are read, from the process or from `.env.datamatic`
(`DATAMATIC_SETTINGS_FILE` names another file). Process variables win.

| Variable | Values | Default |
|---|---|---|
| `DATAMATIC_ENV` | `development`, `test`, `production` | `development` |
| `DATAMATIC_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` | `INFO` |
| `DATAMATIC_MODULES` | comma-separated optional modules | empty (none exist yet; an unknown name stops startup) |
| `DATAMATIC_MODE` | `standalone`, `data` | `standalone` (connects to nothing) |
| `DATAMATIC_DB_HOST`, `_DB_PORT`, `_DB_NAME` | data mode: where PostgreSQL is | `""`, `5432`, `datamatic` |
| `DATAMATIC_DB_USER` | data mode: the **runtime** role (privileged role names are refused) | `""` |
| `DATAMATIC_DB_PASSWORD_FILE` | data mode: a file holding the runtime password (never the password itself) | `""` |
| `DATAMATIC_DB_POOL_SIZE` | 1–10 | `2` |
| `DATAMATIC_READINESS_INTERVAL_SECONDS` | background readiness probe, 1–300 | `5` |
| `DATAMATIC_METRICS_HOST`, `_METRICS_PORT` | private metrics listener; port `0` means none; wildcard addresses are refused | `127.0.0.1`, `0` |
| `DATAMATIC_TRACING` | local OpenTelemetry spans for log correlation (no exporter) | `false` |
| `DATAMATIC_IDENTITY` | `off`, `oidc` (data mode only) | `off` (no sign-in routes at all) |
| `DATAMATIC_OIDC_ISSUER`, `_CLIENT_ID`, `_CLIENT_SECRET_FILE`, `_AUTHORIZATION_ENDPOINT`, `_TOKEN_ENDPOINT`, `_JWKS_URI`, `_CA_FILE`, `_REDIRECT_URI` | the issuer, compared exactly; secrets only as files | `""` |
| `DATAMATIC_OIDC_MFA_ACR`, `_MAX_AUTH_AGE_SECONDS` | `acr` values that count as a second factor; the longest gap since the issuer's `auth_time` | `mfa`, `600` |
| `DATAMATIC_SESSION_IDLE_SECONDS`, `_ABSOLUTE_SECONDS`, `_ROTATE_SECONDS`, `_GRACE_SECONDS` | opaque server-side sessions | `1800`, `43200`, `900`, `30` |
| `DATAMATIC_IDENTITY_KEY_FILE` | key for keyed hashes (CSRF tokens, phone numbers) | `""` |

Generic names (`APP_ENV`, `DB_HOST`, `OLLAMA_HOST`, `ATLAS_BACKEND_URL` ...) are ignored.

### API contract

The API owns its contract: see [contracts/README.md](contracts/README.md).

## Data mode (DM-02)

Data mode is opt-in (`DATAMATIC_MODE=data`). The API then uses PostgreSQL 18 with pgvector,
**as the runtime role only**, and adds `GET /health/ready`. It never migrates or bootstraps
anything itself, and it starts and serves liveness even when the database is offline.

**Readiness.** Each request runs a fresh check: a pooled runtime connection, the expected
schema revision (`0001_baseline`) and a working `vector` type. The whole check, pool wait and
connection included, is bounded to **2 seconds**. A failure is a typed
`503 {"status": "error", "code": "not_ready", ...}` and is logged only as a fixed outcome name
(`timeout`, `pool_exhausted`, `unavailable`, `schema_missing`, `schema_outdated`,
`vector_missing`), never as exception text.

**Roles.** Three roles keep ownership apart:

| Role | Owns / may | Used by |
|---|---|---|
| `dm_bootstrap` | the local cluster's superuser; owns the database and the `vector` extension | `bootstrap` only |
| `datamatic_migrator` | owns schema `datamatic`; runs Alembic; no role attributes | `migrate` only |
| `datamatic_runtime` | CONNECT, USAGE, SELECT (through default privileges); no CREATE, TEMP, DDL, role or extension rights | the API |

Bootstrap and migrations are explicit commands that first verify the target (database name,
a per-run marker comment, role attributes, schema owner):

```powershell
python -m app.datamatic.db bootstrap                 # roles, database, extension, schema
python -m app.datamatic.db migrate upgrade           # as datamatic_migrator
python -m app.datamatic.db migrate current
```

They read `DATAMATIC_DB_HOST`, `DATAMATIC_TARGET_ID` and `DATAMATIC_{BOOTSTRAP,MIGRATOR,RUNTIME}_PASSWORD_FILE`.
The migrations in `app/datamatic/migrations` are Datamatic's own baseline (none from Atlas).
Downgrading never drops the extension, which belongs to bootstrap.

**Metrics and tracing.** One worker, one `prometheus_client` registry: request counts by
method, route template (or the fixed `unmatched`) and status class, duration histograms in
seconds, in-flight requests and database readiness (`unknown` until the first check; the
age gauge shows staleness). They are served only on a private listener
(`DATAMATIC_METRICS_HOST`/`_PORT`), never on the API port, and scrapes are not counted.
`DATAMATIC_TRACING=true` adds local spans whose IDs appear in the JSON access log; nothing is
exported. No ID, path, query value or credential is ever a metric label.

### The data stack (`stack`, local Docker only)

`scripts\datamatic.py stack` runs everything as one **run-owned** Compose project
(`deploy/compose.yaml`) on the local Docker engine. It refuses remote contexts and
`DOCKER_HOST`, gives each run a unique project name, internal networks, fresh volumes,
synthetic credentials (files under `..\datamatic-build\dm02-runs\<run>\secrets`, never in
this copy) and fresh loopback ports, and acts only on containers, networks and volumes whose
labels name the run. It never prunes and never runs `docker compose down`.

| Command | Does |
|---|---|
| `stack preflight` | local engine, Compose, pinned images present |
| `stack pull` | setup only: pull the pinned images (by digest) |
| `stack image [--offline]` | build the API and test images from `uv.lock` (`--offline`: no network, dependencies re-installed from the local uv cache) |
| `stack inspect-image` | non-root, only `app/datamatic`, no legacy distribution |
| `stack up [--observability]` | new run: PostgreSQL, `bootstrap`, `migrate`, API; with Prometheus and an authenticated Grafana |
| `stack up --identity --web-origin https://localhost:N [--short-sessions]` | DM-04: the same plus the disposable local issuer (pinned Keycloak over HTTPS, run-owned CA, synthetic employees with TOTP) and seeded synthetic grants and Today records; `--short-sessions` shortens idle expiry (120 s) and rotation (15 s) for the identity journey |
| `stack db-tests --run R` | migration, privilege, vector, readiness, isolation, identity, row-security, audit and phone-link tests inside the run's private network |
| `stack hold-gate --run R` | test control: hold the release gate so a read waits between retrieval and release |
| `stack audit --run R` | the latest audit records as metadata (no actor or target IDs, no detail values) |
| `stack scan --run R` | redaction scan of API, issuer and database logs and API metrics for markers read from stdin |
| `stack up --identity --web-origin https://localhost:N --workflow [--observability]` | DM-05A: the same plus a private n8n with its own database, the workflow gateway, service and worker, and a simulated provider; see [Workflows](#workflows-and-n8n-dm-05a) |
| `stack workflow ACTION --run R [NAME]` | DM-05A: `ready`, `import`, `publish`, `unpublish`, `list`, `settings`, `storage`, `routes`, `recreate`, and test controls; see [deploy/n8n/README.md](deploy/n8n/README.md) |
| `stack volume-proof --run R` | a marker survives recreating the PostgreSQL container on the run's volume |
| `stack stop/start --run R SERVICE...` | outage drills |
| `stack status / logs / prom-query / isolation --run R` | evidence (logs sanitised) |
| `stack down --run R` | exactly one explicit run ID. Refused unless the Docker context is a local engine, the run's own manifest (`dm02-runs\<run>\state.json`, a real folder) names it, and every container, network and volume carrying its project *or* run label carries both and is named for the run; all of that is checked before anything is removed. Nothing owned: does nothing. Then removes those objects by ID and, once nothing of the run is left, its generated credential files. Never iterate over runs, prune, or remove images |
| `stack scrub-credentials` | for earlier runs: delete only generated credential files that the run's own manifest (or, for older runs, the generator's exact shape) confirms, in completed, run-owned, non-link directories; reports counts and anything left uncertain, never a value |

Only the API and Grafana publish ports, both on `127.0.0.1`. PostgreSQL, Prometheus and the
metrics listener are reachable only on internal networks. The frontend's
`node scripts/datamatic.mjs data-smoke --backend-root ..\datamatic-backend` drives a full run
in a browser.

**Rollback.** Data mode is off unless `DATAMATIC_MODE=data`. To return the source to DM-01,
restore the files listed in `.dm-private/DM-02/ROLLBACK.md` (private, outside every package).
DM-03's changes are listed the same way in `.dm-private/DM-03/ROLLBACK.md`. For DM-04 and
DM-04A use only `.dm-private/DM-04A/ROLLBACK.md`: the earlier `.dm-private/DM-04/ROLLBACK.md` is
superseded and unsafe (it looped over every run folder and removed images by tag).

**Source file access (DM-04A).** Scans, manifests, mirrors and line-ending checks select files
only through `scripts/dm_source_files.py` (`approved`, `manifest`, `mirror`, `eol`). It starts
from the runner's reviewed `ALLOWLIST`, never lists the copy's root, refuses protected trees
(`data`, `datasets`, `uploads`, `models`, storage, logs and the like), private names, unusual
spellings, links, junctions and hardlinks before opening anything, and reports counts only.
Never select source files with a recursive walk, `find`, or a search over a copy's root.

## Today preview (DM-03)

`app/datamatic/today` holds the **Today** calculations (decimal, half-up, rounded once) and
the typed Today, calculation and evidence responses. Since DM-04 the normal application serves
them signed in, through the permission path below.

`preview_datamatic/` is a separate **local test harness**, never packaged, never in an
image and outside the module registry the application reads. It builds the same factory with
its own private registry and serves versioned synthetic responses
(`preview_datamatic/fixtures/v1`, labelled *Sample data*, frozen at Tuesday 19 January 2027,
08:00 Asia/Singapore) for three synthetic outlets, one of them denied:

| Route (harness only) | Answer |
|---|---|
| `GET /api/v1/preview/outlets` | the synthetic viewer and the outlets listed for them |
| `GET /api/v1/preview/today?outlet_id=` | Today for one granted outlet; an ungranted or unknown outlet gets the same `403 scope_not_available` |
| `GET /api/v1/preview/today/evidence?outlet_id&trading_date&snapshot_id&subject` | the calculation and source record behind one figure or exception; `409 snapshot_mismatch` if any of outlet, date or snapshot disagree |
| `/harness/v1/*` | test-runner controls (scenario, delay, fault, reset); not in any contract and never proxied by the web app |

Its contract is `contracts/openapi/datamatic-preview-api.json`, pinned and checked like the
production one. The normal application answers `404` for every preview and harness path,
whatever headers are sent. Start it with `python scripts\datamatic.py preview-serve --port N`
(loopback only); the frontend's `preview` command starts it for you.

## Company sign-in and permissions (DM-04)

**Sign-in** (`app/datamatic/identity`). Authorization code flow with PKCE S256 against one
configured OpenID Connect issuer (Authlib), exact callback address, one-time state and nonce
bound to the browser, and a server-side code exchange. The ID token's signature, issuer,
audience, expiry, `auth_time` and MFA assurance (`acr`) are checked; a missing or weaker `acr`
is refused. The verified issuer and subject must belong to an active, pre-provisioned employee:
an email address or phone number alone never grants access, and there is no registration,
first-user privilege or bypass. First-admin onboarding is DM-05's (below).

**Sessions.** Opaque tokens, stored only as hashes in PostgreSQL, with idle and absolute expiry,
rotation (a short grace for the previous token), revocation and sign-out. CSRF tokens are
keyed hashes. Provider tokens are never stored, returned or logged. `GET /me` returns only a
safe identity, effective capabilities and permitted scopes.

**Permissions.** One server-side policy service (`identity/policy.py`, capabilities in
`identity/capabilities.py`) denies by default and checks the active employee, action, resource,
purpose, fields, scope and grant validity. Release 1's six features (WhatsApp Business, Gmail
and Outlook, Instagram, social monitoring, marketing, AI dashboards) have stable capability IDs
and allowed and denied policy tests against synthetic resources (`tests_datamatic/test_dm04_policy.py`);
they have no routes or connectors yet. HR/payroll and central kitchen intelligence are deferred,
and their restrictions exist already.

**PostgreSQL.** Migration `0002_identity` adds employees, issuer links, sessions, the scope
hierarchy, grants, phone links and an append-only audit log, with row-level security on scoped
data for the non-owner runtime role. The session identity is set transaction-locally; without
it every private read is empty. A read is rechecked against committed access before release.
Grant changes and their audit records commit together. Phone verification uses a local
simulator only (no SMS or WhatsApp).

## Onboarding and connections (DM-05)

**One company per installation; the first administrator** (`app/datamatic/db/operator.py`,
migration `0003_onboarding`). There is no public registration, shared password, email-only
match, first-login promotion, magic header or reusable endpoint. An operator, outside the web
runtime, names one exact issuer and subject for a short time:

```powershell
python -m app.datamatic.db designate-admin --issuer https://<issuer> --subject <subject> --display-name "<name>" --ttl-minutes 30
python -m app.datamatic.db revoke-designation
```

Both run as the migration role under one advisory lock, write an audit record (actor `system`)
and print JSON with a short hash of the subject only. Designation is refused on an installation
that is claimed, was upgraded from a populated DM-04 database, holds a company, business
records or a live administrator, for an issuer that is not an exact https URL, for a subject
already linked to a non-pending employee, and outside 5 to 240 minutes. The designated person
signs in with MFA and gets a *setup* session that can only read setup status and claim. The
claim (`POST /api/v1/setup/claim`) is one transaction: the `installation` singleton's key makes
a second claimant fail, the designation is consumed, the company is created and the first
administrator receives administrative capabilities only (no Today, messages or amounts). Reuse,
expiry, revocation, weaker MFA and reopening after a restart are refused. See
[docs/operations/first-administrator-recovery.md](docs/operations/first-administrator-recovery.md)
for recovery; there is no bypass.

**Setup** (`/api/v1/setup/*`, `app/datamatic/onboarding`). Organisation (market, brand, legal
entity, outlet, kitchen, opening project; stable scoped codes, parentage checked, time zone,
trading-day cutoff, currency; UTC instants with the trading date derived per outlet;
`onboarding/trading.py` and `datamatic.trading_date` agree), accountable owners with history
(an outlet or project cannot be activated without one, an owner who leaves is flagged and never
silently replaced), people and access (roles within the caller's delegated scope, effective
access with why; no self-change, no cross-company grant, the last administrator kept by a
deferred trigger even under concurrent edits), source mappings (a bounded CSV check that writes
nothing, every row classified with a reason, cells never treated as formulas, no name matching
and no default outlet; confirmation with a reason, stale edits refused, a repeated confirmation
idempotent; reconciliation amounts only for `mapping.reconcile.view`) and the connections
registry (WhatsApp Business, Gmail, Outlook, Instagram, Facebook Pages, Google Business
Profile: owner, outlets or brand, allowed operations, state, revision, last local check, "Never
synced"; credentials are opaque references; a check is bound to the revision it started from,
so revocation is immediate and a late result cannot reactivate). Every change commits with its
audit record in one transaction under row-level security. No provider is contacted: live
operations are reported unavailable until their adapters (DM-05A to DM-05C).

**Owner picker** (DM-05R, migration `0004_owner_picker`). Administering a connection does not
open the people directory: `GET /api/v1/setup/people` answers only those who administer people,
access or the organisation. A connection administrator names an owner through
`POST /api/v1/setup/owner-candidates`, which validates their authority over the proposed
provider, parent and outlets, and lists only active employees whose live access covers that
scope: an opaque `selection_id`, a `display_name` and, only when two names are the same, a
`label` (the place their access covers). At most 25 a page, with `truncated` instead of a
total. A selection ID is bound to the session, the connection and the scope; the save rechecks
the actor and the candidate in its own transaction and refuses anything else with one answer,
`owner_not_eligible`, keeping the previous owner. An owner who stops being eligible is flagged
`owner_review`, and local checks and enabling wait until it is resolved.

**Accountable owner and purpose-specific lookups** (DM-05R-F, migration
`0005_accountable_owner`, API contract `2.0.0`). An operational connection always has an
active owner eligible for its whole scope. One database rule (`connection_owner_state`) is
applied at assignment, at the start and the end of a local check (a late result is rechecked
against current grants and the revision), on enabling, and by `connection_use_gate`, the
check every future use must call. A missing (`owner_required`) or ineligible (`owner_review`)
owner blocks all of them, also for records that were already ready: such a record reads
`owner_required`, and an access change that makes an owner ineligible resets the readiness
it held. Revoked records stay revoked and the audit history is kept.
`organisation.manage` and `access.grants.manage` no longer open the people directory; only a
company-wide `access.employees.manage` does. An outlet or project owner comes from
`POST /api/v1/setup/organisation/nodes/{kind}/{key}/owner-candidates` (`oo_` selections, that
record only); a delegated access administrator finds people through
`POST /api/v1/setup/people/assignees` (`ga_` selections, usable only as the person in their
own access requests). The three selection formats (`os_`, `oo_`, `ga_`) are disjoint and bound
to the session and purpose.

**Credential store.** `DATAMATIC_CREDENTIAL_STORE` is `none` (default: every check answers
"unavailable") or `test` (a local, synthetic store for development and the stack's
`--onboarding` runs). `test` is refused in production.

**Stack.** `stack up --identity --onboarding` seeds people without grants and synthetic credential
references; `stack designate-admin`, `revoke-designation`, `fixtures samples|today` and
`expire-credential --label` drive the journey; `claim-facts` (counts behind the claim race),
`fixture-grant` (one `organisation.manage` persona grant) and `gate-holders` (release-gate
diagnostics) serve DM-05R-F (`node scripts/datamatic.mjs onboarding-journey`
in the frontend).

## Workflows and n8n (DM-05A)

A supplier update arrives through n8n, is stored once, and an approved answer goes back through
n8n once. Setup, commands, limits and rollback: [deploy/n8n/README.md](deploy/n8n/README.md).

- **Who decides.** PostgreSQL and the workflow service (`app/datamatic/workflow`). n8n only
  carries signed envelopes (ES256, `joserfc`) between fixed addresses. Each direction has its own
  key, audience and purpose; a bad signature, wrong audience, old, malformed or oversized
  envelope is refused before anything is processed.
- **What is kept** (migration `0007_workflow`). Events and their immutable revisions,
  acknowledgements, the outbox, every attempt, receipts, held items and replays. Business
  duplicates (account and message ID) are separate from replayed deliveries.
- **The last check.** Immediately before the provider is called, one transaction checks the
  approval, the person who approved it, the owner, the outlet owner, the update's revision and
  `connection_use_gate` again. A retry and a replay pass the same check. A stored `ready_local`
  is never enough.
- **Never twice on a guess.** Each message has a stable operation key. When the outcome is
  unknown the provider is asked about that key, and if nobody can say, the message is held for a
  person. Delivery never closes the order matter.
- **One retry owner.** Only `workflow-worker` retries, with growing, jittered waits up to a limit.
  An engine that cannot be reached uses up no retries.
- **Replay.** `workflow.job.replay` is separate from watching. It needs a reason, a confirmation,
  the current version and a sign-in from the last 15 minutes, and adds an attempt to the same
  message.
- **No approval feature yet.** Nothing in the product approves an answer. The only approvals are
  test fixtures, allowed by a policy that a normal installation leaves off.

**Access gaps** (migration `0006_access_gaps`). A search that finds a person outside the caller's
verified scope says the same as one that finds nobody. A person without any verified assignment
gets their first role from a company administrator. An outlet owner is checked again after a
transfer, revocation, expiry or disablement, and what depends on them waits for a new one.

## Inherited full stack (not the supported path)

The inherited assistant (`app.main:app`) and its `docker-compose.yml`, `requirements.txt`,
Redis and ChromaDB are **not** a supported launch path. The supported container is the root
`Dockerfile` with `deploy/compose.yaml` above. Do not start the inherited stack, never run
`docker compose down` on it, and keep `fix-postgres.ps1` disabled. Its compose services, for
reference only:

| Service | Port | Purpose |
|---------|-----|---------|
| PostgreSQL | 5433 | `datamatic_dev` database |
| Redis | 6380 | queues, sessions |
| ChromaDB | 8002 | vector store |
| Grafana / Prometheus / Jaeger | 3002 / 9091 / 16687 | observability |

## Architecture (inherited assistant pipeline)

```
User Query
  → FastAPI API (auth, rate limiting, request ID)
  → LangGraph Orchestrator (V1.2)
      ┌──────────────────────────────────────────────────┐
      │ 1. route_intent (keyword-based)              │
      │ 2. load_memory (session + long-term)         │
      │ 3. retrieve_context (ChromaDB semantic search)│
      │ 4. plan_tools (LLM decides what tools needed) │
      └──────────────────────────────────────────────────┘
            ↓
      ┌──────────────────────────────────────────────────┐
      │ Tool Loop (max 5 iterations)                 │
      │   → execute_tools (read, write, search, git)│
      │   → coding_agent (Ollama generates response) │
      │   → should_continue? (needs more tools?)    │
      │   └── loops back to plan_tools if needed     │
      └──────────────────────────────────────────────────┘
            ↓
      ┌──────────────────────────────────────────────────┐
      │ Review Loop (fix/test intents, max 2 cycles) │
      │   → review_agent (adversarial validation)   │
      │   → check_revision (approved vs needs work)  │
      │   └── loops to plan_tools if NEEDS_REVISION │
      └──────────────────────────────────────────────────┘
            ↓
      finalise (save to memory)
  → Streaming response via SSE
```

**Tool-Use Loop (V1.2):**
- Agent autonomously calls tools based on user request
- Available tools: read_file, write_file, search_code, git_diff, run_command
- LLM planner decides which tools to call and in what order
- Tools execute sequentially (later tools can use earlier results)
- Max 5 iterations to prevent infinite loops
- Tool failures don't crash the pipeline — agent adapts
- Agent can request more tools mid-conversation

**Review Loop (V1.2):**
- Triggered automatically for fix/test/review intents or file modifications
- Adversarial ReviewAgent validates code quality, security, correctness
- Can request up to 2 revisions before finalizing
- Prevents bugs from reaching users
- Skipped for explain/search intents (no code changes)

**Memory System (V1.2):**
- Session memory: Last 20 messages in Redis, 24h TTL
- Long-term memory: Important facts in PostgreSQL + ChromaDB semantic search
- Automatic fact extraction from conversations
- Memory types: preference, fact, pattern, issue
- Importance scoring and access tracking
- Consolidated into long-term storage asynchronously

**Repository indexing** runs in a background worker:

```
Git repo → Scanner (SHA256 hash) → AST Chunker (tree-sitter)
        → Embedder (nomic-embed-text) → ChromaDB + PostgreSQL
```

## Key Design Decisions

| Decision | Choice | Why |
|----------|--------|-----|
| Agent framework | LangGraph | Explicit state graph, loops, conditional edges |
| Chunking | AST-aware (tree-sitter) | 30-40% better retrieval vs text chunking |
| Vector DB | ChromaDB → Qdrant (V3) | Zero-config for V1; abstract interface for migration |
| Database | PostgreSQL + asyncpg | Simpler than MSSQL, excellent async support |
| Memory | Session (Redis) + Long-term (PostgreSQL) | Fast access, automatic consolidation, persistent learning |
| Review | Adversarial agent (V1.2) | Separate agent catches bugs collaborative approach misses |

## Status

Datamatic is delivered in reviewed phases. DM-01 made the minimal API above the supported
service; the assistant pipeline described above is inherited, unreachable from it, and kept
for review in later phases.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to add features, agents, and language support.

See [docs/development/](docs/development/) for implementation details, completion reports, and technical deep-dives.

```powershell
python scripts\datamatic.py check    # the supported service's checks, offline, in the workspace
```

The inherited test suite (`tests/`) targets the assistant and its services. It is run only in
a disposable mirror with a separately built environment, and its results are reported
apart from the active checks.

## License

MIT
