"""DM-05A: the opt-in workflow profile of the local stack (``stack up --identity --workflow``).

Loaded by ``scripts/datamatic_stack.py`` only for a workflow run. One pinned, self-hosted n8n in
regular mode with its own PostgreSQL server, plus Datamatic's workflow service, gateway, worker
and the synthetic provider. Nothing here publishes a port, mounts source into n8n or gives n8n
a Datamatic credential other than its three per-run webhook tokens.

    stack workflow ready     --run ID       engine, its database and a real round trip, each on
                                            its own
    stack workflow import    --run ID       validated exports, imported inactive (repeatable)
    stack workflow publish   --run ID NAME  activate one named workflow
    stack workflow unpublish --run ID NAME  deactivate one named workflow
    stack workflow list      --run ID       what n8n holds: names, active, node kinds, drift
    stack workflow settings  --run ID       effective settings n8n itself resolved
    stack workflow storage   --run ID       rows n8n kept of executions (must be none)
    stack workflow routes    --run ID       what n8n can and cannot reach
    stack workflow recreate  --run ID       a new n8n container on the same database and key
    stack workflow kill|pause|resume --run ID SERVICE   test faults, run-owned services only
    stack workflow fixture   --run ID       test container: JSON steps on standard input
    stack workflow provider  --run ID CMD   the synthetic provider: update, receipt, control,
                                            facts (JSON on standard input)
    stack workflow console   --run ID       fixture, provider and faults over one open channel,
                                            a line of JSON each (the integration journey)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

N8N_VERSION = "3.7.6"
#: The official image, pinned by digest (index). linux/amd64 manifest:
#: sha256:ff18419c60e40a4c4d74b17118d767619678f3f7b273ed99e66fc2b4307f1e1d
N8N_IMAGE = (
    f"docker.n8n.io/n8nio/n8n:{N8N_VERSION}"
    "@sha256:159f0a34add1ebc16dfc788997f2c2d7efafc505527ce735564245520df7d7b4"
)
OVERLAY = "compose.workflow.yaml"
#: In the run's env file: this run carries the overlay.
MARKER = "DATAMATIC_N8N_IMAGE="

SECRET_NAMES = frozenset(
    {
        "workflow_db_password",
        "n8n_db_admin_password",
        "n8n_db_password",
        "n8n_encryption_key",
        "n8n_owner_hash",
        "n8n_runner_token",
        "wf_provider_token",
        *(f"wf_{d}_hook" for d in ("intake", "receipts", "dispatch")),
        *(
            f"wf_{d}_{part}"
            for d in ("provider", "intake", "receipts", "dispatch")
            for part in ("key", "public")
        ),
    }
)
#: Credential records in n8n: ID and name as the exports reference them, and the run's token.
CREDENTIALS = {
    "dmHookIntake0001": ("Datamatic intake hook", "wf_intake_hook"),
    "dmHookDispatch01": ("Datamatic dispatch hook", "wf_dispatch_hook"),
    "dmHookReceipts01": ("Datamatic receipts hook", "wf_receipts_hook"),
}
HOOK_HEADER = "X-Datamatic-Hook"
WORKFLOWS = {
    "intake": "dmIntakeV1000001",
    "dispatch": "dmDispatchV10001",
    "receipts": "dmReceiptsV10001",
}
SERVICES = ("workflow-service", "workflow-gateway", "workflow-worker", "provider-sim")
METRICS = {"workflow-service": 9465, "workflow-gateway": 9466, "workflow-worker": 9467}
#: The only networks each service may be on. Everything is internal.
NETWORKS = {
    "n8n-db": {"wf_engine_db"},
    "n8n-bootstrap": {"wf_engine_db"},
    "n8n-cli": {"wf_engine_db"},
    "n8n": {"wf_engine", "wf_engine_db"},
    "workflow-service": {"wf_engine", "wf_provider", "data", "scrape"},
    "workflow-gateway": {"wf_engine", "wf_provider", "scrape"},
    "workflow-worker": {"wf_engine", "data", "scrape"},
    "provider-sim": {"wf_provider"},
}
#: The only secrets each service may be given.
SECRETS = {
    "n8n-db": {"n8n_db_admin_password"},
    "n8n-bootstrap": {"n8n_db_admin_password", "n8n_db_password"},
    "n8n-cli": {"n8n_db_password", "n8n_encryption_key", "n8n_owner_hash", "n8n_runner_token"},
    "n8n": {"n8n_db_password", "n8n_encryption_key", "n8n_owner_hash", "n8n_runner_token"},
    "workflow-service": {
        "workflow_db_password",
        "wf_intake_public",
        "wf_receipts_public",
        "wf_dispatch_public",
        "wf_provider_token",
    },
    "workflow-gateway": {
        "wf_provider_public",
        "wf_intake_key",
        "wf_receipts_key",
        "wf_intake_hook",
        "wf_receipts_hook",
    },
    "workflow-worker": {"workflow_db_password", "wf_dispatch_key", "wf_dispatch_hook"},
    "provider-sim": {"wf_provider_key", "wf_provider_token"},
}
#: Settings that keep payloads out of storage, the engine in regular mode and it off the Internet.
REQUIRED = {
    "EXECUTIONS_MODE": "regular",
    "EXECUTIONS_DATA_SAVE_ON_SUCCESS": "none",
    "EXECUTIONS_DATA_SAVE_ON_ERROR": "none",
    "EXECUTIONS_DATA_SAVE_ON_PROGRESS": "false",
    "EXECUTIONS_DATA_SAVE_MANUAL_EXECUTIONS": "false",
    "EXECUTIONS_DATA_PRUNE": "false",
    "N8N_EXECUTION_DATA_STORAGE_MODE": "filesystem",
    "N8N_DISABLE_UI": "true",
    "N8N_PUBLIC_API_DISABLED": "true",
    "N8N_METRICS": "false",
    "N8N_DIAGNOSTICS_ENABLED": "false",
    "N8N_VERSION_NOTIFICATIONS_ENABLED": "false",
    "N8N_TEMPLATES_ENABLED": "false",
    "N8N_COMMUNITY_PACKAGES_ENABLED": "false",
    "N8N_BLOCK_ENV_ACCESS_IN_NODE": "true",
    "N8N_RUNNERS_MODE": "external",
    "N8N_SSRF_PROTECTION_ENABLED": "true",
    "N8N_SSRF_ALLOWED_HOSTNAMES": "workflow-service",
}

# ── the exports ───────────────────────────────────────────────────────────────

NODE_TYPES = {
    "n8n-nodes-base.webhook": 2.1,
    "n8n-nodes-base.if": 2.2,
    "n8n-nodes-base.httpRequest": 4.2,
    "n8n-nodes-base.respondToWebhook": 1.1,
}
URLS = {
    "intake": "http://workflow-service:8090/internal/v1/events",
    "dispatch": "http://workflow-service:8090/internal/v1/effects",
    "receipts": "http://workflow-service:8090/internal/v1/receipts",
}
WORKFLOW_KEYS = {
    "id",
    "name",
    "description",
    "active",
    "nodes",
    "connections",
    "settings",
}
NODE_KEYS = {
    "id",
    "name",
    "type",
    "typeVersion",
    "position",
    "parameters",
    "webhookId",
    "credentials",
    "onError",
    "retryOnFail",
}
SETTINGS = {
    "executionOrder": "v1",
    "saveDataSuccessExecution": "none",
    "saveDataErrorExecution": "none",
    "saveExecutionProgress": False,
    "saveManualExecutions": False,
    "executionTimeout": 25,
    "timezone": "UTC",
    "callerPolicy": "none",
}


def exports_dir(root: Path) -> Path:
    return root / "deploy" / "n8n" / "workflows"


def _node_problems(kind: str, node: dict[str, Any]) -> list[str]:
    where = f"{kind}/{node.get('name')}"
    problems = [f"{where}: field {k} is not allowed" for k in sorted(set(node) - NODE_KEYS)]
    node_type, parameters = str(node.get("type")), node.get("parameters") or {}
    if NODE_TYPES.get(node_type) != node.get("typeVersion"):
        problems.append(f"{where}: node type or version is not approved")
    if node.get("retryOnFail"):
        problems.append(f"{where}: retries belong to the worker only")
    if node_type == "n8n-nodes-base.httpRequest":
        options = parameters.get("options") or {}
        if parameters.get("url") != URLS[kind] or parameters.get("method") != "POST":
            problems.append(f"{where}: destination is not the approved one")
        if parameters.get("authentication") != "none" or node.get("credentials"):
            problems.append(f"{where}: carries a credential")
        if "proxy" in options or "allowUnauthorizedCerts" in options:
            problems.append(f"{where}: proxy or certificate override")
        if (options.get("redirect") or {}).get("redirect", {}).get("followRedirects") is not False:
            problems.append(f"{where}: follows redirects")
    if node_type == "n8n-nodes-base.webhook":
        if parameters.get("authentication") != "headerAuth" or not node.get("credentials"):
            problems.append(f"{where}: accepts unauthenticated calls")
        if parameters.get("path") != f"datamatic-{kind}-v1":
            problems.append(f"{where}: unexpected webhook address")
    for name, reference in (node.get("credentials") or {}).items():
        known = CREDENTIALS.get(str(reference.get("id")))
        if (
            name != "httpHeaderAuth"
            or set(reference) != {"id", "name"}
            or known is None
            or known[0] != reference["name"]
        ):
            problems.append(f"{where}: credential reference is not an approved one")
    return problems


def workflow_problems(kind: str, workflow: dict[str, Any]) -> list[str]:
    """What stops this export from being imported. Empty: it may be."""
    problems = [f"{kind}: field {k} is not allowed" for k in sorted(set(workflow) - WORKFLOW_KEYS)]
    if workflow.get("id") != WORKFLOWS[kind]:
        problems.append(f"{kind}: unexpected workflow ID")
    if workflow.get("active") is not False:
        problems.append(f"{kind}: must be exported inactive")
    if workflow.get("settings") != SETTINGS:
        problems.append(f"{kind}: settings differ from the approved ones")
    for node in workflow.get("nodes") or []:
        problems += _node_problems(kind, node)
    text = json.dumps(workflow)
    # Any address other than the approved one, anywhere, including inside an expression.
    for url in set(re.findall(r"[a-z][a-z0-9+.-]*://[^\s\"'\\]+", text)):
        if url != URLS[kind]:
            problems.append(f"{kind}: contains another address")
    for word in ("$env", "$vars", "$secrets", "require(", "PRIVATE KEY", "Bearer "):
        if word in text:
            problems.append(f"{kind}: contains {word.strip()}")
    return problems


def load_exports(root: Path) -> dict[str, dict[str, Any]]:
    """The versioned exports, after their checksums and contents were checked."""
    directory = exports_dir(root)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    problems: list[str] = []
    found: dict[str, dict[str, Any]] = {}
    if manifest.get("n8n") != N8N_VERSION:
        problems.append("the manifest names another n8n version")
    names = {str(entry["file"]) for entry in manifest["workflows"]}
    present = {p.name for p in directory.iterdir()} - {"manifest.json"}
    if names != present or len(names) != len(WORKFLOWS):
        problems.append("the folder and the manifest list different files")
    kinds = {ident: kind for kind, ident in WORKFLOWS.items()}
    for entry in manifest["workflows"]:
        kind = kinds.get(str(entry["id"]))
        path = directory / Path(str(entry["file"])).name
        if kind is None or not path.is_file():
            problems.append("the manifest names an unknown workflow")
            continue
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            problems.append(f"{kind}: checksum does not match the manifest")
        found[kind] = json.loads(data)
        problems += workflow_problems(kind, found[kind])
    if problems:
        raise SystemExit("The workflow exports are not acceptable: " + "; ".join(problems))
    return found


# ── the compose graph ─────────────────────────────────────────────────────────


def graph_problems(config: dict[str, Any]) -> list[str]:
    """Workflow rules on top of the stack's own graph check."""
    problems: list[str] = []
    services = config.get("services", {})
    missing = sorted(set(NETWORKS) - set(services))
    problems += [f"{name}: missing from the workflow graph" for name in missing]
    for name in sorted(set(NETWORKS) & set(services)):
        svc = services[name]
        if set(svc.get("networks", {})) != NETWORKS[name]:
            problems.append(f"{name}: on other networks than its own")
        if {s.get("source") for s in svc.get("secrets", [])} != SECRETS[name]:
            problems.append(f"{name}: given other secrets than its own")
        if svc.get("ports"):
            problems.append(f"{name}: publishes a port")
        volumes = [v.get("source") for v in svc.get("volumes", []) if v.get("type") != "tmpfs"]
        if volumes != (["n8ndata"] if name == "n8n-db" else []):
            problems.append(f"{name}: unexpected mount")
        if name != "n8n-db" and not (svc.get("read_only") and svc.get("cap_drop") == ["ALL"]):
            problems.append(f"{name}: writable root or added capabilities")
        if not re.search(r"@sha256:[0-9a-f]{64}$", str(svc.get("image"))) and name.startswith(
            "n8n"
        ):
            if name != "n8n-bootstrap":  # Datamatic's own image
                problems.append(f"{name}: image is not pinned by digest")
    for name in ("n8n", "n8n-cli"):
        env = {k: str(v) for k, v in (services.get(name, {}).get("environment") or {}).items()}
        problems += [f"{name}: {k} is not {v}" for k, v in REQUIRED.items() if env.get(k) != v]
        if any(k.startswith("DATAMATIC") or "QUEUE" in k or "REDIS" in k for k in env):
            problems.append(f"{name}: given Datamatic or queue settings")
        # The run directory's name may contain anything; the value must be a secret's path.
        for key in ("N8N_ENCRYPTION_KEY", "DB_POSTGRESDB_PASSWORD", "N8N_RUNNERS_AUTH_TOKEN"):
            if key in env or not env.get(f"{key}_FILE", "").startswith("/run/secrets/"):
                problems.append(f"{name}: {key} is not read from the run's secrets")
    networks = config.get("networks") or {}
    for name in ("wf_engine", "wf_engine_db", "wf_provider"):
        if not (networks.get(name) or {}).get("internal"):
            problems.append(f"network {name}: not internal")
    allowed = {"workflow-service", "workflow-worker"}
    for name in NETWORKS:
        env = services.get(name, {}).get("environment") or {}
        if "DATAMATIC_WF_DB_HOST" in env and name not in allowed:
            problems.append(f"{name}: given Datamatic's database address")
    return problems


# ── commands ──────────────────────────────────────────────────────────────────


class Workflow:
    """Commands on one run. ``stack`` is ``datamatic_stack``'s namespace."""

    def __init__(self, stack: Any, workspace: Path, run: str) -> None:
        self.stack, self.workspace, self.run = stack, workspace, run
        self.directory: Path = stack.run_dir(workspace, run)

    def require(self) -> dict[str, Any]:
        state: dict[str, Any] = self.stack.load_state(self.workspace, self.run)
        if not state.get("workflow"):
            raise self.stack.StackError("This is not a workflow run (up --workflow).")
        return state

    def _id(self, service: str) -> str:
        item = self.stack.service_container(self.run, service)
        if item is None:
            raise self.stack.StackError(f"Service {service} is not a container of this run.")
        return str(item["id"])

    def _exec(self, service: str, *args: str, stdin: str | None = None) -> Any:
        flags = ["-i"] if stdin is not None else []
        return self.stack.docker(
            "exec", *flags, self._id(service), *args, check=False, timeout=120, stdin=stdin
        )

    def engine_sql(self, sql: str) -> Any:
        """One JSON value from n8n's own database (never Datamatic's)."""
        result = self._exec(
            "n8n-db",
            "psql",
            "-U",
            "n8n_bootstrap",
            "-d",
            "n8n",
            "-v",
            "ON_ERROR_STOP=1",
            "-At",
            "-c",
            sql,
        )
        if result.returncode != 0:
            raise self.stack.StackError("n8n's database did not answer the question.")
        return json.loads(result.stdout.strip() or "null")

    def cli(self, script: str, stdin: str = "") -> dict[str, Any]:
        """The official n8n command line in a one-off container; files arrive on stdin only."""
        started = time.monotonic()
        result = self.stack.compose(
            self.workspace,
            self.run,
            "--profile",
            "tools",
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "n8n-cli",
            script,
            check=False,
            timeout=300,
            stdin=stdin,
        )
        lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
        return {
            "exit": result.returncode,
            "seconds": round(time.monotonic() - started, 1),
            "said": [self.stack.sanitise(ln)[:200] for ln in lines[-3:]],
        }

    # ── imports ──────────────────────────────────────────────────────────────

    def held(self) -> dict[str, Any]:
        """What n8n holds, compared with the exports. Names, kinds and flags only."""
        rows = self.engine_sql(
            "SELECT coalesce(json_agg(json_build_object('id', id, 'name', name, 'active',"
            " active, 'nodes', nodes, 'connections', connections, 'settings', settings,"
            " 'pinned', \"pinData\", 'static', \"staticData\") ORDER BY id), '[]')"
            " FROM n8n.workflow_entity"
        )
        credentials = self.engine_sql(
            "SELECT coalesce(json_agg(json_build_object('id', id, 'name', name, 'type', type,"
            " 'encrypted', left(data, 1) <> '{') ORDER BY id), '[]') FROM n8n.credentials_entity"
        )
        source = load_exports(self.workspace)
        kinds = {ident: kind for kind, ident in WORKFLOWS.items()}
        found = []
        for row in rows:
            kind = kinds.get(row["id"])
            wanted = source.get(kind or "")
            same = wanted is not None and all(
                row[key] == wanted[key] for key in ("nodes", "connections", "settings")
            )
            found.append(
                {
                    "workflow": kind or "UNKNOWN",
                    "name": row["name"],
                    "active": row["active"],
                    "nodes": sorted({str(n["type"]).split(".")[-1] for n in row["nodes"]}),
                    "same_as_export": same,
                    "pinned_data": bool(row["pinned"]),
                    "static_data": bool(row["static"]),
                }
            )
        return {"workflows": found, "credentials": credentials}

    def import_all(self) -> dict[str, Any]:
        """Credentials, then the three workflows, all inactive. Repeating it adds nothing."""
        source = load_exports(self.workspace)
        before = self.held()
        secrets_dir = self.directory / "secrets"
        credentials = [
            {
                "id": ident,
                "name": name,
                "type": "httpHeaderAuth",
                "data": {
                    "name": HOOK_HEADER,
                    "value": (secrets_dir / token).read_text(encoding="utf-8"),
                },
            }
            for ident, (name, token) in CREDENTIALS.items()
        ]
        take = "umask 077; cat > /tmp/in.json && n8n import:{what} --input=/tmp/in.json"
        steps = {
            "credentials": self.cli(take.format(what="credentials"), json.dumps(credentials)),
            "workflows": self.cli(
                take.format(what="workflow"),
                json.dumps([source[k] for k in sorted(source)]),
            ),
        }
        # n8n's own words may quote what it read: only the exit code is kept for credentials.
        steps["credentials"].pop("said")
        after = self.held()
        ok = all(s["exit"] == 0 for s in steps.values())
        return {
            "exit": 0 if ok else 1,
            "steps": steps,
            "before": {k: len(v) for k, v in before.items()},
            "after": {k: len(v) for k, v in after.items()},
            "active": [w["workflow"] for w in after["workflows"] if w["active"]],
            "drift": [w["workflow"] for w in after["workflows"] if not w["same_as_export"]],
        }

    def set_active(self, name: str, active: bool) -> dict[str, Any]:
        """Activate or deactivate one individually named workflow."""
        if name not in WORKFLOWS:
            raise self.stack.StackError("Name one of: " + ", ".join(sorted(WORKFLOWS)))
        verb = "publish" if active else "unpublish"
        done = self.cli(f"n8n {verb}:workflow --id={WORKFLOWS[name]}")
        now = {w["workflow"]: w["active"] for w in self.held()["workflows"]}
        return {**done, "workflow": name, "active": now}

    # ── state of the runtime ─────────────────────────────────────────────────

    def _health(self, path: str) -> bool:
        item = self.stack.service_container(self.run, "n8n")
        if item is None:
            return False
        result = self.stack.docker(
            "exec",
            item["id"],
            "wget",
            "-q",
            "-T",
            "3",
            "-O",
            "/dev/null",
            f"http://127.0.0.1:5678{path}",
            check=False,
            timeout=30,
        )
        return int(result.returncode) == 0

    def components(self) -> dict[str, Any]:
        out = self.stack.psql(
            self.run,
            "datamatic",
            "SELECT coalesce(json_object_agg(key, json_build_object('state', state, 'code', code,"
            " 'age_s', round(extract(epoch FROM now() - checked_at)::numeric, 1))), '{}')"
            " FROM datamatic.workflow_component",
        )
        found: dict[str, Any] = json.loads(out or "{}")
        return found

    def ready(self) -> dict[str, Any]:
        """Three separate questions: is it reachable, does its database answer, does a signed
        question make the whole trip through a real workflow and back."""
        seen = self.components()
        trip = seen.get("round_trip") or {}
        return {
            "engine_reachable": self._health("/healthz"),
            "engine_database_ready": self._health("/healthz/readiness"),
            "workflow_round_trip": trip.get("state") == "up" and trip.get("age_s", 999) < 45,
            "components": seen,
        }

    def settings(self) -> dict[str, Any]:
        """The settings n8n resolved for itself, read with its own configuration loader."""
        result = self._exec("n8n", "node", "-e", SETTINGS_PROBE)
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith("{")]
        if result.returncode != 0 or not lines:
            return {"exit": 1, "effective": None}
        found: dict[str, Any] = json.loads(lines[-1])
        wrong = {k: v for k, v in found.items() if k in EFFECTIVE and v != EFFECTIVE[k]}
        absent = sorted(set(EFFECTIVE) - set(found))
        # With the public API "disabled", 3.7.6 still routes /api/v1 and answers 401. What
        # keeps it shut is that no key exists, nobody can sign in to make one, and only
        # Datamatic's workflow processes share a network with it.
        accounts = self.engine_sql(
            "SELECT json_build_object('api_keys', (SELECT count(*) FROM n8n.user_api_keys),"
            " 'users', (SELECT count(*) FROM n8n.\"user\"))"
        )
        return {
            "exit": 1 if wrong or absent or accounts["api_keys"] else 0,
            "effective": found,
            "accounts": accounts,
            "wrong": wrong,
            "absent": absent,
        }

    def storage(self) -> dict[str, Any]:
        """Rows n8n kept about executions and their data. At rest every count is zero.

        A run in progress has a row of its own until it ends, so pause the worker first.
        ``totals`` is what n8n always keeps: how often each workflow ran and how that ended.
        """
        tables = self.engine_sql(
            "SELECT coalesce(json_agg(tablename ORDER BY tablename), '[]') FROM pg_tables"
            " WHERE schemaname = 'n8n' AND (tablename LIKE 'execution%' OR tablename LIKE"
            " 'binary%' OR tablename = 'processed_data' OR tablename LIKE 'chat_hub%')"
        )
        counts = {
            t: self.engine_sql(f'SELECT count(*) FROM n8n."{t}"')  # noqa: S608 - catalogue names
            for t in tables
        }
        data = sum(v for k, v in counts.items() if "data" in k or "binary" in k)
        # A run in progress keeps its input in the container's memory-only home folder.
        listed = self._exec("n8n", "find", "/home/node/.n8n/storage", "-type", "f")
        files = len([ln for ln in listed.stdout.splitlines() if ln.strip()])
        return {
            "rows": {k: v for k, v in counts.items() if v},
            "tables": len(tables),
            "totals": self.engine_sql(
                "SELECT coalesce(json_object_agg(w, t), '{}') FROM (SELECT \"workflowId\" w,"
                " json_object_agg(name, count) t FROM n8n.workflow_statistics GROUP BY 1) x"
            ),
            "payload_rows": data,
            "payload_files": files,
        }

    def own_secrets(self) -> dict[str, str]:
        """The run's secrets for the marker scan. Not the public keys, nor the owner's hash,
        which n8n keeps in its user record and which has no known password behind it."""
        names = {
            *(n for n in SECRET_NAMES if not n.endswith("_public") and n != "n8n_owner_hash"),
            *self.stack.SECRET_NAMES,
            "oidc_client_secret",
            "identity_key",
        }
        folder = self.directory / "secrets"
        found = {}
        for name in names:
            text = (folder / name).read_text(encoding="utf-8").strip()
            # A key file is recognised by its longest line, however it is wrapped or quoted.
            found[name] = max(text.splitlines(), key=len)
        return found

    def dump(self) -> str:
        """n8n's whole database as text, for the marker scan only. Never stored or printed."""
        result = self._exec("n8n-db", "pg_dump", "-U", "n8n_bootstrap", "-d", "n8n")
        if result.returncode != 0:
            raise self.stack.StackError("n8n's database could not be read for the scan.")
        return str(result.stdout)

    def scanned(self) -> dict[str, str]:
        """Texts for the run's marker scan: each process's metrics and all of n8n's database."""
        found = {"database:n8n": self.dump()}
        # Everything n8n wrote in its home folder, except the file that holds its own key.
        files = self._exec(
            "n8n",
            "sh",
            "-c",
            "find /home/node -type f ! -path /home/node/.n8n/config -exec cat {} +",
        )
        found["files:n8n"] = files.stdout
        for service, port in METRICS.items():
            item = self.stack.service_container(self.run, service)
            if item is None:
                continue
            probe = (
                "import urllib.request;print(urllib.request.urlopen("
                f"'http://{service}-metrics:{port}/metrics',timeout=5).read().decode())"
            )
            result = self.stack.docker("exec", item["id"], "python", "-c", probe, check=False)
            found[f"metrics:{service}"] = result.stdout if result.returncode == 0 else ""
        return found

    def routes(self) -> dict[str, Any]:
        """What the n8n container can reach. Sends nothing outside: it has no route to."""
        result = self._exec("n8n", "node", "-e", ROUTE_PROBE)
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith("{")]
        found: dict[str, Any] = json.loads(lines[-1]) if lines else {}
        reachable = {k for k, v in (found.get("peers") or {}).items() if v == "connected"}
        ok = (
            reachable == {"workflow-service:8090", "n8n-db:5432"}
            and found.get("default_routes") == 0
            and not any(found.get("names_outside", {"?": True}).values())
        )
        return {"exit": 0 if ok else 1, **found}

    # ── faults and controls ──────────────────────────────────────────────────

    def recreate(self) -> dict[str, Any]:
        """A new n8n container on the same database, with the same run-owned key."""
        before = self._id("n8n")
        self.stack.compose(
            self.workspace,
            self.run,
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            "--no-build",
            "--pull",
            "never",
            "n8n",
            timeout=180,
        )
        waited = self._engine_healthy()
        return {"new_container": self._id("n8n") != before, "healthy_after_s": waited}

    def fault(self, action: str, service: str) -> dict[str, Any]:
        if service not in {*SERVICES, "n8n", "n8n-db"}:
            raise self.stack.StackError("Faults apply to the workflow services only.")
        verb = {"kill": "kill", "start": "start", "pause": "pause", "resume": "unpause"}[action]
        self.stack.docker(verb, self._id(service), timeout=60)
        return {
            "action": action,
            "service": service,
            "at": dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds"),
        }

    def console(self, asked: Any, said: Any) -> dict[str, Any]:
        """One line of JSON in, one out, until the input ends: many test steps, one start.

        {"to": "fixture", "steps": [...]}            as ``fixture run``
        {"to": "provider", "command": .., "spec": ..} as ``provider``
        {"to": "fault", "action": .., "service": ..}  as ``kill``, ``start``, ``pause``, ``resume``

        With "kill_when_claimed" on a fixture line the worker is killed the moment the fixture
        says that a job is claimed while its connection row is still held: after the claim and
        before that job may send anything.
        """
        open_: dict[str, Any] = {}

        def channel(name: str, *args: str) -> Any:
            if name not in open_:
                open_[name] = subprocess.Popen(  # noqa: S603 - fixed argument list, no shell
                    [shutil.which("docker") or "docker", *args],
                    env=self.stack.docker_env(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                )
            return open_[name]

        def ask(process: Any, body: Any, kill_when_claimed: bool = False) -> dict[str, Any]:
            worker = self._id("workflow-worker") if kill_when_claimed else None
            killed = None
            process.stdin.write(json.dumps(body) + "\n")
            process.stdin.flush()
            for line in process.stdout:
                if not line.startswith("{"):
                    continue
                answer: dict[str, Any] = json.loads(line)
                if not answer.get("claimed"):
                    return {**answer, "killed_at": killed} if worker else answer
                if worker and killed is None:
                    self.stack.docker("kill", worker, timeout=30)
                    killed = dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds")
            return {"error": "the channel closed"}

        def answer_to(line: str) -> dict[str, Any]:
            wanted = json.loads(line)
            if wanted["to"] == "fault":
                return self.fault(wanted["action"], wanted["service"])
            if wanted["to"] == "fixture":
                base = self.stack.compose_base(self.workspace, self.run)
                one_off = ("--profile", "tests", "run", "--rm", "--no-deps", "-T", "dbtest")
                module = ("python", "-m", "tests_datamatic.workflow_fixture", "console")
                process = channel("fixture", *base, *one_off, *module)
                return ask(process, wanted["steps"], bool(wanted.get("kill_when_claimed")))
            module = ("python", "-m", "tests_datamatic.provider_sim", "console")
            process = channel("provider", "exec", "-i", self._id("provider-sim"), *module)
            return ask(process, {"command": wanted["command"], "spec": wanted.get("spec")})

        lines = 0
        try:
            for line in asked:
                lines += 1
                try:
                    answer = answer_to(line)
                except (KeyError, ValueError, SystemExit) as error:
                    answer = {"error": f"{type(error).__name__}: {error}"[:300]}
                said.write(json.dumps(answer) + "\n")
                said.flush()
        finally:
            for process in open_.values():
                process.stdin.close()
                process.wait(timeout=30)
        return {"exit": 0, "lines": lines}

    def fixture(self, command: str, spec: str) -> dict[str, Any]:
        """The synthetic accounts, approvals and changes, in the run's test container."""
        json.loads(spec or "{}")
        found: dict[str, Any] = self.stack.container_json(
            self.workspace,
            self.run,
            "--profile",
            "tests",
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "dbtest",
            "python",
            "-m",
            "tests_datamatic.workflow_fixture",
            command,
            spec or "{}",
        )
        return found

    def provider(self, command: str, spec: str) -> dict[str, Any]:
        """The synthetic provider sends, answers and reports."""
        json.loads(spec or "{}")
        started = time.monotonic()
        result = self._exec(
            "provider-sim",
            "python",
            "-m",
            "tests_datamatic.provider_sim",
            command,
            spec or "{}",
        )
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith(("{", "["))]
        return {
            "exit": result.returncode,
            "seconds": round(time.monotonic() - started, 2),
            "output": json.loads(lines[-1]) if lines else None,
        }

    # ── start ────────────────────────────────────────────────────────────────

    def bring_up_engine(self, step: Callable[..., Any], state: dict[str, Any]) -> None:
        up = ("up", "-d", "--no-deps", "--no-build", "--pull", "never")
        step("engine_db_up", *up, "n8n-db")
        health = self.stack.container_health
        state["steps"]["engine_db_healthy_s"] = self.stack.wait_for(
            "n8n's database", lambda: health(self.run, "n8n-db") == "healthy", 90
        )
        step("engine_db_prepare", "run", "--rm", "--no-deps", "n8n-bootstrap")
        step("engine_up", *up, "n8n")
        state["steps"]["engine_healthy_s"] = self._engine_healthy()
        state["workflow_ready"] = "engine"

    def _engine_healthy(self) -> float:
        """Wait for n8n; when it stops or never answers, keep what it said before teardown."""

        def probe() -> bool:
            state = self.stack.container_health(self.run, "n8n")
            info = self.stack.docker_json("inspect", self._id("n8n"), "--format", "{{json .State}}")
            if not info.get("Running"):
                raise self.stack.StackError(f"n8n stopped (exit {info.get('ExitCode')}).")
            return bool(state == "healthy")

        try:
            waited: float = self.stack.wait_for("n8n", probe, 180)
        except SystemExit:
            lines = self.stack.cmd_logs(self.workspace, self.run, "n8n")
            (self.directory / "evidence" / "n8n-start.log").write_text(
                "\n".join(lines[-200:]) + "\n", encoding="utf-8"
            )
            raise
        return waited

    def bring_up_services(self, step: Callable[..., Any], state: dict[str, Any]) -> None:
        imported = self.import_all()
        state["steps"]["workflows_imported"] = imported
        if imported["exit"] != 0 or imported["active"] or imported["drift"]:
            raise self.stack.StackError("The workflow import did not end as expected.")
        for name in sorted(WORKFLOWS):
            done = self.set_active(name, True)
            state["steps"][f"workflow_published_{name}"] = {k: done[k] for k in ("exit", "seconds")}
            if done["exit"] != 0 or not done["active"].get(name):
                raise self.stack.StackError(f"The {name} workflow could not be activated.")
        step(
            "workflow_services_up",
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            *SERVICES,
        )
        started = time.monotonic()
        state["steps"]["round_trip_s"] = self.stack.wait_for(
            "a round trip through n8n", lambda: self.ready()["workflow_round_trip"], 150
        )
        state["steps"]["round_trip_waited_s"] = round(time.monotonic() - started, 1)
        state["workflow_ready"] = "round trip"


#: What n8n's own configuration must have resolved to. Names are this probe's, not n8n's.
EFFECTIVE: dict[str, Any] = {
    "mode": "regular",
    "save_success": "none",
    "save_error": "none",
    "save_progress": False,
    "save_manual": False,
    "delayed_deletion": False,
    "ui_disabled": True,
    "public_api_disabled": True,
    "diagnostics": False,
    "version_notifications": False,
    "templates": False,
    "metrics": False,
    "database": "postgresdb",
    "database_host": "n8n-db",
    "run_records": False,
}
SETTINGS_PROBE = r"""
const at = (p) => require('/usr/local/lib/node_modules/n8n/node_modules/' + p);
at('reflect-metadata');
const { Container } = at('@n8n/di'); const { GlobalConfig } = at('@n8n/config');
const c = Container.get(GlobalConfig);
console.log(JSON.stringify({
  mode: c.executions.mode, save_success: c.executions.saveDataOnSuccess,
  save_error: c.executions.saveDataOnError, save_progress: c.executions.saveExecutionProgress,
  save_manual: c.executions.saveDataManualExecutions,
  delayed_deletion: c.executions.pruneData, ui_disabled: c.endpoints.disableUi,
  public_api_disabled: c.publicApi.disabled, diagnostics: c.diagnostics.enabled,
  version_notifications: c.versionNotifications.enabled, templates: c.templates.enabled,
  metrics: c.endpoints.metrics.enable, database: c.database.type,
  database_host: c.database.postgresdb.host,
  run_records: Container.get(at('@n8n/backend-common').ModuleRegistry).eligibleModules
    .some((m) => m === 'execution-ledger' || m === 'execution-limits'),
}));
"""
ROUTE_PROBE = r"""
const net = require('net'), dns = require('dns').promises, fs = require('fs');
const peers = ['workflow-service:8090', 'n8n-db:5432', 'postgres:5432', 'api:8000',
  'datamatic-api-metrics:9464', 'provider-sim:8092', 'keycloak:8443', 'prometheus:9090',
  'grafana:3000', 'workflow-service-metrics:9465'];
const dial = (p) => new Promise((done) => {
  const [host, port] = p.split(':'); const s = net.connect({ host, port: +port, timeout: 1500 });
  s.on('connect', () => { s.destroy(); done('connected'); });
  s.on('timeout', () => { s.destroy(); done('no route'); });
  s.on('error', (e) => done(e.code === 'ENOTFOUND' || e.code === 'EAI_AGAIN' ? 'no such name' : e.code));
});
(async () => {
  const seen = {}; await Promise.all(peers.map(async (p) => { seen[p] = await dial(p); }));
  const outside = {}; await Promise.all(['example.com', 'api.n8n.io', 'host.docker.internal'].map(
    async (n) => { outside[n] = await dns.lookup(n).then(() => true, () => false); }));
  const routes = fs.readFileSync('/proc/net/route', 'utf8').split('\n').slice(1)
    .filter((l) => l.split('\t')[1] === '00000000').length;
  console.log(JSON.stringify({ peers: seen, names_outside: outside, default_routes: routes }));
})();
"""


def add_arguments(sub: Any) -> None:
    parser = sub.add_parser("workflow")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("ready", "import", "list", "settings", "storage", "routes", "recreate"):
        actions.add_parser(name).add_argument("--run", required=True)
    for name in ("publish", "unpublish", "kill", "start", "pause", "resume"):
        action = actions.add_parser(name)
        action.add_argument("--run", required=True)
        action.add_argument("name")
    actions.add_parser("console").add_argument("--run", required=True)
    for name in ("fixture", "provider"):
        action = actions.add_parser(name)
        action.add_argument("--run", required=True)
        action.add_argument("name")


FIXTURE_COMMANDS = ("seed", "run")
PROVIDER_COMMANDS = ("update", "receipt", "control", "facts")


def command(stack: Any, workspace: Path, args: Any) -> dict[str, Any]:
    import sys

    flow = Workflow(stack, workspace, args.run)
    flow.require()
    simple: dict[str, Callable[[], dict[str, Any]]] = {
        "ready": flow.ready,
        "import": flow.import_all,
        "list": flow.held,
        "settings": flow.settings,
        "storage": flow.storage,
        "routes": flow.routes,
        "recreate": flow.recreate,
    }
    if args.action in simple:
        return simple[args.action]()
    if args.action in ("publish", "unpublish"):
        return flow.set_active(args.name, args.action == "publish")
    if args.action in ("kill", "start", "pause", "resume"):
        return flow.fault(args.action, args.name)
    if args.action == "console":
        return flow.console(sys.stdin, sys.stdout)
    known = FIXTURE_COMMANDS if args.action == "fixture" else PROVIDER_COMMANDS
    if args.name not in known:
        raise stack.StackError(f"{args.action}: one of " + ", ".join(known))
    spec = "" if args.name == "facts" else sys.stdin.read()
    run = flow.fixture if args.action == "fixture" else flow.provider
    return run(args.name, spec)
