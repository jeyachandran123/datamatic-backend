"""DM-02 local data stack on the local Docker engine. Standard library only.

    python scripts\\datamatic.py stack <command> [options]

    preflight                    local engine and context, pinned images present
    pull                         setup only: pull the pinned images from their registries
    image [--offline]            build the API runtime and test images from the workspace
    inspect-image                image user, command and contents (no network)
    up --run ID [--observability] [--identity --web-origin URL [--short-sessions]]
                                 fresh project, ports, credentials and volumes; verify the
                                 Compose graph; start PostgreSQL; bootstrap; migrate; start
                                 the API (and Prometheus and Grafana). DM-04 --identity adds
                                 a disposable local OpenID Connect issuer (Keycloak, HTTPS,
                                 run-owned CA, synthetic users with TOTP), signs the API in
                                 to it and seeds synthetic employees and Today records.
                                 --short-sessions: 120 s idle expiry and 15 s rotation, so
                                 a browser journey can watch both happen
                                 DM-05 --onboarding (with --identity): no organisation, people
                                 without grants, synthetic credential references and the
                                 isolated test credential store; setup starts empty
                                 --interactive (with --identity): for the hands-on launcher;
                                 one-time passwords on a private sign-in sheet, and each
                                 person enrols their own authenticator on the issuer's pages
    designate-admin --run ID [--ttl-minutes N]
                                 DM-05 operator step (migration role, outside the API): the
                                 synthetic first administrator's exact issuer and subject
    revoke-designation --run ID  DM-05: revoke the live designation
    fixtures --run ID samples|today
                                 DM-05: synthetic source lines (after the claim) or Today
                                 records (after setup created the outlets)
    fixture-grant --run ID --person manager-b --capability organisation.manage --kind K --key KEY
                                 DM-05R-F browser persona: one organisation.manage grant at a
                                 market or brand for a seeded synthetic person (nothing else)
    expire-credential --run ID --label LABEL
                                 DM-05: one synthetic credential stops being valid now
    db-tests --run ID            migration, privilege, vector and readiness tests, inside the
                                 run's private network, in the test image
    volume-proof --run ID        a marker survives recreating the PostgreSQL container
    stop|start --run ID SVC...   stop or start run-owned services only
    status --run ID              containers, start times, PIDs, health (JSON)
    logs --run ID SVC            the service's log lines, sanitised (JSON lines)
    prom-query --run ID EXPR     query the run's Prometheus from inside its container
    isolation --run ID [--samples N] [--interval S]
                                 published ports, networks and live TCP peers per container
    down --run ID                remove only this run's containers, networks and volumes,
                                 then (once none remain) the credentials the run generated.
                                 DM-04A: exactly one run ID; the local engine, the run's
                                 ownership manifest (state.json) and every resource's labels
                                 and name are verified before anything is removed; any
                                 missing, conflicting or ambiguous ownership refuses the whole
                                 teardown; with nothing owned it does nothing. Images, other
                                 runs and anything unlabelled are never touched.
    scrub-credentials            earlier, completed runs: remove only their generated,
                                 manifest- or shape-confirmed credential files (DM-03)
    gate-holders --run ID        sessions holding or waiting for the release gate (state only)
    hold-gate --run ID           DM-04 test control: hold the API's release gate until
                                 "release" on stdin ("waiters" reports paused reads)
    scan --run ID                DM-04: read markers from stdin (never printed) and count
                                 them in the run's raw container logs and API metrics
    claim-facts --run ID         DM-05R-F: counts behind the first-administrator claim race
                                 (installations, companies, administrators, designations,
                                 claim audits, the claimant's sessions); no names or IDs
    audit --run ID               DM-04: the run's most recent audit records, metadata only
                                 (time, actor kind, action, scope key, result, reason,
                                 correlation); never detail values or names
    workflow ACTION --run ID     DM-05A: the opt-in n8n profile (up --identity --workflow);
                                 actions are listed in scripts/datamatic_workflow.py

Safety rules (every command):

* Only a local engine (npipe or unix socket) is used; a remote context or a TCP
  DOCKER_HOST is refused.
* Docker runs with a scrubbed environment and an explicit --env-file in the run
  directory outside both copies, so no inherited .env or variable can reach Compose.
* A run gets a unique project name, fresh loopback ports (proved free by binding),
  fresh volumes and synthetic credentials. An existing project, volume or network of
  the same name is refused.
* Every stop, start and removal first checks the object carries this run's project
  and run labels. Nothing is pruned; nothing outside the run is touched.
* Credentials live only as long as the run's resources: `down` (and a failed `up`)
  removes them once the engine holds nothing of the run. Values are never printed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

#: Images pinned by digest. The Dockerfile pins its own base images (python, uv).
IMAGES = {
    "postgres": "pgvector/pgvector:1.0.0-pg18-trixie"
    "@sha256:63e9cea029fb69c2afb405eadc3e39e40d0619028d7745d203c04fd3352d3f2d",
    "prometheus": "prom/prometheus:v3.13.7"
    "@sha256:51c6c8c4b7866c76507995b1a16559e32ea8e96a75f77aba60d681ff40a973b9",
    "grafana": "grafana/grafana:13.4.1"
    "@sha256:5733544633c2af3000acf7cb689848aaa9a87f8562d15e3f27b3f0f1341263a7",
    # DM-04: the disposable local OpenID Connect issuer, identity runs only.
    "keycloak": "quay.io/keycloak/keycloak:26.8.4"
    "@sha256:2fb894a2f22d48cecaf538fa7c552e6cbd8958dbd4f39f5c2718fbdf37778b17",
}
BASE_IMAGES = {
    "python": "python:3.12-slim-bookworm"
    "@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64",
    "uv": "ghcr.io/astral-sh/uv:0.11"
    "@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7",
}
API_REPOSITORY = "datamatic-api"
RUN_LABEL = "com.datamatic.run"
PROJECT_LABEL = "com.docker.compose.project"
RUN_ID = re.compile(r"^dm02-[0-9]{8}t[0-9]{6}-[0-9a-f]{4}$")
SECRET_NAMES = (
    "bootstrap_password",
    "migrator_password",
    "runtime_password",
    "grafana_admin_password",
)
#: DM-04 identity runs: credentials written by scripts/dm04_identity_assets.py.
IDENTITY_SECRET_NAMES = (
    "idp_ca",
    "idp_tls_cert",
    "idp_tls_key",
    "oidc_client_secret",
    "identity_key",
    "idp_realm.json",
    "idp_users.json",
)
#: DM-05 hands-on launcher (``up --interactive``): the one-time passwords, for the person at the
#: keyboard only. Generated, listed and removed like the names above.
INTERACTIVE_SHEET = "sign_in_sheet.txt"
#: The API's release gate (migration 0002): a test may hold it to pause reads.
RELEASE_GATE_KEY = 44040401
#: DM-04 journey profile (--short-sessions): idle expiry and rotation a browser can observe.
SHORT_SESSIONS = {"idle": 120, "rotate": 15}
#: Ports another product on this machine is known to use. Never chosen, never contacted.
INHERITED_PORTS = frozenset({3000, 5432, 5433, 6379, 6380, 8000, 8001, 8002, 8100, 9090, 11434})


class StackError(SystemExit):
    """A refused or failed step. The message holds no credential, path or address."""


# ── environment and docker ────────────────────────────────────────────────────


def docker_env() -> dict[str, str]:
    keep = (
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        # The Docker CLI finds its system plugins (compose, buildx) under %ProgramFiles%.
        "PROGRAMFILES",
        "PROGRAMW6432",
        "HOMEDRIVE",
        "HOMEPATH",
        "HOME",
    )
    env = {k: os.environ[k] for k in keep if k in os.environ}
    docker = shutil.which("docker")
    if not docker:
        raise StackError("docker is not installed or not on PATH.")
    system = (
        [os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")]
        if os.name == "nt"
        else ["/usr/bin", "/bin"]
    )
    env["PATH"] = os.pathsep.join([str(Path(docker).parent), *system])
    env.update(
        DOCKER_CLI_HINTS="false",
        DOCKER_SCAN_SUGGEST="false",
        COMPOSE_ANSI="never",
        COMPOSE_STATUS_STDOUT="1",
        BUILDX_NO_DEFAULT_ATTESTATIONS="1",
        NO_COLOR="1",
    )
    return env


def docker(
    *args: str,
    check: bool = True,
    capture: bool = True,
    timeout: float = 600,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("docker")
    if not executable:
        raise StackError("docker is not installed or not on PATH.")
    result = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
        [executable, *args],
        env=docker_env(),
        input=stdin,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if check and result.returncode != 0:
        raise StackError(f"docker {args[0]} {args[1] if len(args) > 1 else ''} failed")
    return result


def docker_json(*args: str) -> Any:
    out = docker(*args).stdout.strip()
    return json.loads(out) if out else None


def require_local_engine() -> dict[str, str]:
    """The current Docker context must be a local engine (named pipe or unix socket)."""
    host = os.environ.get("DOCKER_HOST", "")
    if host and not host.startswith(("npipe://", "unix://")):
        raise StackError("DOCKER_HOST names a remote engine: refused.")
    context = docker("context", "show").stdout.strip()
    endpoint = docker(
        "context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"
    ).stdout.strip()
    if not endpoint.startswith(("npipe://", "unix://")):
        raise StackError("The current Docker context is not a local engine: refused.")
    return {"context": context, "endpoint": endpoint}


def workflow_module() -> Any:
    """DM-05A: the opt-in workflow profile. Loaded only when it is asked for."""
    import importlib.util

    path = Path(__file__).resolve().with_name("datamatic_workflow.py")
    spec = importlib.util.spec_from_file_location("datamatic_workflow", path)
    if spec is None or spec.loader is None:
        raise StackError("The workflow profile is not part of this copy.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def workflow_tools() -> SimpleNamespace:
    """This module's checked helpers, as the workflow profile uses them."""
    return SimpleNamespace(**{**globals(), "container_json": _container_json})


def preflight(extra_images: tuple[str, ...] = ()) -> dict[str, Any]:
    engine = require_local_engine()
    context, endpoint = engine["context"], engine["endpoint"]
    version = docker_json("version", "--format", "{{json .}}")
    server = version.get("Server") or {}
    if server.get("Os") != "linux":
        raise StackError("A local Linux container engine is required.")
    missing = [
        ref
        for ref in [*IMAGES.values(), *BASE_IMAGES.values(), *extra_images]
        if docker("image", "inspect", ref, check=False).returncode != 0
    ]
    return {
        "context": context,
        "endpoint": "local " + endpoint.split("://", 1)[0],
        "client": (version.get("Client") or {}).get("Version"),
        "server": server.get("Version"),
        "compose": docker("compose", "version", "--short").stdout.strip(),
        "images_missing": missing,
    }


def image_record(ref: str) -> dict[str, Any]:
    info = docker_json("image", "inspect", ref, "--format", "{{json .}}")
    return {
        "ref": ref,
        "id": info.get("Id"),
        "repo_digests": info.get("RepoDigests") or [],
        "created": info.get("Created"),
        "os_arch": f"{info.get('Os')}/{info.get('Architecture')}",
    }


# ── run directory, ports, credentials ─────────────────────────────────────────


def runs_root(workspace: Path) -> Path:
    return workspace.parent / "dm02-runs"


def run_dir(workspace: Path, run: str) -> Path:
    if not RUN_ID.match(run):
        raise StackError("Run IDs look like dm02-YYYYMMDDtHHMMSS-xxxx.")
    return runs_root(workspace) / run


def new_run_id() -> str:
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dt%H%M%S")
    return f"dm02-{stamp}-{secrets.token_hex(2)}"


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def fresh_port(taken: set[int]) -> int:
    for _ in range(200):
        port = secrets.randbelow(20000) + 40000
        if port in taken or port in INHERITED_PORTS:
            continue
        if port_is_free(port):
            taken.add(port)
            return port
    raise StackError("No free loopback port found.")


def write_secret(path: Path) -> str:
    """Write a fresh synthetic credential; return its SHA-256 for the run's manifest."""
    value = secrets.token_urlsafe(32)
    path.write_text(value, encoding="utf-8")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


#: What ``write_secret`` produces: 43 URL-safe base64 characters, nothing else.
GENERATED_SHAPE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def is_link(path: Path) -> bool:
    """A symbolic link or (Windows) junction: never followed, never removed through."""
    return path.is_symlink() or path.is_junction()


def remove_credentials(directory: Path, manifest: dict[str, str] | None) -> dict[str, Any]:
    """Delete the run's generated credential files, and nothing else.

    A file is removed only when it is a regular file (not a link), its name is one the
    run generated, and it is confirmed as generated: by the SHA-256 the run recorded
    (``manifest``) or, for runs from before the manifest existed, by the generator's
    exact output shape. Anything else stays and is reported by name only. Values are
    never printed.
    """
    report: dict[str, Any] = {"removed": 0, "kept": [], "secrets_dir_removed": False}
    secret_dir = directory / "secrets"
    if not secret_dir.exists() and not secret_dir.is_symlink():
        return report
    if is_link(secret_dir) or not secret_dir.is_dir():
        report["kept"].append("secrets (link or not a directory: refused)")
        return report
    names = set(manifest) if manifest is not None else set(SECRET_NAMES)
    for entry in sorted(secret_dir.iterdir(), key=lambda p: p.name):
        if entry.name not in names:
            report["kept"].append(f"{entry.name} (not generated by this run)")
            continue
        if is_link(entry) or not entry.is_file():
            report["kept"].append(f"{entry.name} (link or not a regular file: refused)")
            continue
        data = entry.read_bytes()
        if manifest is not None:
            confirmed = hashlib.sha256(data).hexdigest() == manifest[entry.name]
        else:
            confirmed = GENERATED_SHAPE.match(data.decode("ascii", "replace")) is not None
        if not confirmed:
            report["kept"].append(f"{entry.name} (does not match what the run generated)")
            continue
        entry.unlink()
        report["removed"] += 1
    if not any(secret_dir.iterdir()):
        secret_dir.rmdir()
        report["secrets_dir_removed"] = True
    return report


def compose_base(workspace: Path, run: str) -> list[str]:
    directory = run_dir(workspace, run)
    files = ["--file", str(workspace / "deploy" / "compose.yaml")]
    if is_identity_run(directory):
        files += ["--file", str(workspace / "deploy" / "compose.identity.yaml")]
    if is_workflow_run(directory):
        files += ["--file", str(workspace / "deploy" / "compose.workflow.yaml")]
    return [
        "compose",
        "--project-name",
        run,
        "--project-directory",
        str(workspace / "deploy"),
        *files,
        "--env-file",
        str(directory / "compose.env"),
    ]


def is_identity_run(directory: Path) -> bool:
    """DM-04 identity runs carry the issuer overlay; the marker is in the run's env file."""
    env = directory / "compose.env"
    return env.exists() and "DATAMATIC_IDP_PORT=" in env.read_text(encoding="utf-8")


def is_workflow_run(directory: Path) -> bool:
    """DM-05A workflow runs carry the n8n overlay; the marker is in the run's env file."""
    env = directory / "compose.env"
    return env.exists() and "DATAMATIC_N8N_IMAGE=" in env.read_text(encoding="utf-8")


def compose(workspace: Path, run: str, *args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
    return docker(*compose_base(workspace, run), *args, **kw)


def load_state(workspace: Path, run: str) -> dict[str, Any]:
    path = run_dir(workspace, run) / "state.json"
    if not path.exists():
        raise StackError("No such run.")
    state: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return state


def save_state(workspace: Path, run: str, state: dict[str, Any]) -> None:
    path = run_dir(workspace, run) / "state.json"
    path.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# ── ownership ─────────────────────────────────────────────────────────────────


def named_for_run(kind: str, name: str, run: str) -> bool:
    """Compose names a run's objects ``<run>-<service>-N`` and ``<run>_<name>``."""
    name = name.lstrip("/")
    return name.startswith(f"{run}-") if kind == "container" else name.startswith(f"{run}_")


def owned(kind: str, run: str) -> list[dict[str, Any]]:
    """Objects of one kind carrying this run's project *or* run label, each fully checked.

    DM-04A: both labels are listed, so an object carrying only one of them is found and
    refused rather than silently left out. Every object must carry both labels with this
    run's ID and be named for this run; otherwise ownership is conflicting and the whole
    call is refused.
    """
    listing = {
        "container": ["ps", "-a", "--no-trunc"],
        "volume": ["volume", "ls"],
        "network": ["network", "ls", "--no-trunc"],
    }[kind]
    entries: dict[str, dict[str, Any]] = {}
    for label in (PROJECT_LABEL, RUN_LABEL):
        out = docker(*listing, "--filter", f"label={label}={run}", "--format", "{{json .}}")
        for line in out.stdout.splitlines():
            if line.strip():
                entry = json.loads(line)
                entries.setdefault(str(entry.get("ID") or entry.get("Name")), entry)
    found = []
    for ident, entry in entries.items():
        labels = (
            docker_json(kind, "inspect", ident, "--format", "{{json .Config.Labels}}")
            if (kind == "container")
            else docker_json(kind, "inspect", ident, "--format", "{{json .Labels}}")
        )
        if (labels or {}).get(RUN_LABEL) != run or (labels or {}).get(PROJECT_LABEL) != run:
            raise StackError(f"A {kind} with this project name does not carry this run's labels.")
        name = str(entry.get("Names") or entry.get("Name") or "")
        if not named_for_run(kind, name, run):
            raise StackError(f"A {kind} carrying this run's labels is not named for it: refused.")
        found.append({"id": ident, "name": name, "labels": labels})
    return found


def service_container(run: str, service: str) -> dict[str, Any] | None:
    for item in owned("container", run):
        if (
            item["labels"].get("com.docker.compose.service") == service
            and not item["labels"].get("com.docker.compose.oneoff") == "True"
        ):
            return item
    return None


def require_owned_services(run: str, services: list[str]) -> None:
    for service in services:
        if service_container(run, service) is None:
            raise StackError(f"Service {service} is not a container of this run.")


# ── image ─────────────────────────────────────────────────────────────────────


def cmd_image(workspace: Path, offline: bool) -> dict[str, Any]:
    manifest = json.loads((workspace / ".datamatic-workspace.json").read_text(encoding="utf-8"))
    tag = manifest["fingerprint"][:12]
    common = [
        "build",
        "--file",
        str(workspace / "Dockerfile"),
        "--pull=false",
        "--build-arg",
        f"PYTHON_IMAGE={BASE_IMAGES['python']}",
        "--build-arg",
        f"UV_IMAGE={BASE_IMAGES['uv']}",
        "--label",
        f"com.datamatic.source-fingerprint={manifest['fingerprint']}",
    ]
    rebuild = None
    if offline:
        # No network, and a fresh REBUILD value so every dependency step re-runs from the
        # local uv cache filled during setup. (--no-cache would also empty that cache mount.)
        rebuild = f"offline-{secrets.token_hex(4)}"
        common += ["--network", "none", "--build-arg", "UV_OFFLINE=1"]
        common += ["--build-arg", f"REBUILD={rebuild}"]
    results: dict[str, Any] = {
        "source_fingerprint": manifest["fingerprint"],
        "offline": offline,
        "rebuild": rebuild,
    }
    for target, repo in (("runtime", API_REPOSITORY), ("test", f"{API_REPOSITORY}-test")):
        ref = f"{repo}:{tag}"
        started = time.monotonic()
        build = docker(
            *common, "--target", target, "--tag", ref, str(workspace), check=False, capture=False
        )
        if build.returncode != 0:
            raise StackError(f"The {target} image did not build.")
        results[target] = {**image_record(ref), "seconds": round(time.monotonic() - started, 1)}
    return results


IMAGE_PROBE = r"""
import importlib.metadata as md, json, os, sys
files = []
for root, dirs, names in os.walk("/app"):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    files += [os.path.relpath(os.path.join(root, n), "/app") for n in names]
dists = sorted({d.metadata["Name"].lower() for d in md.distributions()})
print(json.dumps({"uid": os.getuid(), "gid": os.getgid(), "python": sys.version.split()[0],
                  "app_files": sorted(files), "distributions": dists}))
"""
FORBIDDEN_DISTRIBUTIONS = {
    "redis",
    "chromadb",
    "langchain",
    "langchain-core",
    "langgraph",
    "ollama",
    "openai",
    "firebase-admin",
    "asyncpg",
    "celery",
    "torch",
}


def cmd_inspect_image(workspace: Path) -> dict[str, Any]:
    manifest = json.loads((workspace / ".datamatic-workspace.json").read_text(encoding="utf-8"))
    ref = f"{API_REPOSITORY}:{manifest['fingerprint'][:12]}"
    config = docker_json("image", "inspect", ref, "--format", "{{json .Config}}")
    probe = docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--entrypoint",
        "python",
        ref,
        "-c",
        IMAGE_PROBE,
    )
    facts = json.loads(probe.stdout.strip().splitlines()[-1])
    unexpected = [
        f
        for f in facts["app_files"]
        if not (f == "app/__init__.py" or f.startswith("app/datamatic/"))
    ]
    forbidden = sorted(set(facts["distributions"]) & FORBIDDEN_DISTRIBUTIONS)
    private = [f for f in facts["app_files"] if f.split("/")[-1].startswith(".env")]
    return {
        "ref": ref,
        "user": config.get("User"),
        "cmd": config.get("Cmd"),
        "exposed_ports": sorted((config.get("ExposedPorts") or {}).keys()),
        "uid": facts["uid"],
        "python": facts["python"],
        "app_files": len(facts["app_files"]),
        "unexpected_files": unexpected,
        "private_files": private,
        "distributions": facts["distributions"],
        "forbidden_distributions": forbidden,
        "requirements_txt_present": any("requirements" in f for f in facts["app_files"]),
        "ok": facts["uid"] != 0 and not unexpected and not forbidden and not private,
    }


# ── compose graph ─────────────────────────────────────────────────────────────


def check_graph(config: dict[str, Any], identity: bool = False) -> list[str]:
    """Problems with the effective Compose graph. Empty means it is acceptable."""
    problems: list[str] = []
    publishing = {"api", "grafana", *({"keycloak"} if identity else set())}
    services = config.get("services", {})
    for name, svc in services.items():
        if svc.get("network_mode") == "host":
            problems.append(f"{name}: host networking")
        if svc.get("privileged"):
            problems.append(f"{name}: privileged")
        for vol in svc.get("volumes", []):
            if "docker.sock" in str(vol.get("source", "")):
                problems.append(f"{name}: Docker socket mount")
            if vol.get("type") == "volume" and vol.get("source") not in (
                config.get("volumes") or {}
            ):
                problems.append(f"{name}: volume outside the project")
        for port in svc.get("ports", []):
            if name not in publishing:
                problems.append(f"{name}: publishes a port")
            if port.get("host_ip") != "127.0.0.1":
                problems.append(f"{name}: port not bound to loopback")
        if svc.get("pull_policy") != "never":
            problems.append(f"{name}: may pull at startup")
        if svc.get("env_file"):
            problems.append(f"{name}: reads an env file")
    for name, net in (config.get("networks") or {}).items():
        if net.get("external"):
            problems.append(f"network {name}: external")
        if name in {"data", "scrape", "query", "idp"} and not net.get("internal"):
            problems.append(f"network {name}: not internal")
    for name, vol in (config.get("volumes") or {}).items():
        if vol.get("external"):
            problems.append(f"volume {name}: external (shared)")
    postgres = services.get("postgres", {})
    if set(postgres.get("networks", {})) != {"data"}:
        problems.append("postgres: not on the data network only")
    api = services.get("api", {})
    env = api.get("environment", {})
    if env.get("DATAMATIC_DB_USER") != "datamatic_runtime":
        problems.append("api: not the runtime role")
    if any("BOOTSTRAP" in k or "MIGRATOR" in k for k in env):
        problems.append("api: given bootstrap or migrator credentials")
    allowed = {"runtime_password"} | (
        {"oidc_client_secret", "idp_ca", "identity_key"} if identity else set()
    )
    if {s.get("source") for s in api.get("secrets", [])} != allowed:
        problems.append("api: secrets other than the runtime password")
    if identity:
        keycloak = services.get("keycloak", {})
        if set(keycloak.get("networks", {})) != {"idp", "idp_edge"}:
            problems.append("keycloak: not on the issuer networks only")
        if any("DATAMATIC" in k or "KC_DB" in k for k in keycloak.get("environment", {})):
            problems.append("keycloak: given Datamatic or database settings")
        if env.get("DATAMATIC_IDENTITY") != "oidc":
            problems.append("api: company sign-in not enabled")
    return problems


# ── waiting ───────────────────────────────────────────────────────────────────


def http_status(url: str, timeout: float = 3.0, auth: str | None = None) -> int | None:
    request = urllib.request.Request(url)  # noqa: S310 - run-owned loopback URL only
    if auth:
        request.add_header("Authorization", auth)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, OSError):
        return None


def wait_for(what: str, probe: Any, timeout: float) -> float:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if probe():
            return round(time.monotonic() - started, 2)
        time.sleep(0.5)
    raise StackError(f"Timed out waiting for {what}.")


def container_health(run: str, service: str) -> str | None:
    item = service_container(run, service)
    if item is None:
        return None
    state = docker_json("inspect", item["id"], "--format", "{{json .State}}")
    return (state.get("Health") or {}).get("Status") or state.get("Status")


# ── commands ──────────────────────────────────────────────────────────────────


def cmd_up(
    workspace: Path,
    run: str | None,
    observability: bool,
    identity: bool = False,
    web_origin: str | None = None,
    short_sessions: bool = False,
    onboarding: bool = False,
    interactive: bool = False,
    workflow: bool = False,
) -> dict[str, Any]:
    if workflow and not identity:
        raise StackError("--workflow applies to --identity runs only.")
    if interactive and not identity:
        raise StackError("--interactive applies to --identity runs only.")
    if short_sessions and not identity:
        raise StackError("--short-sessions applies to --identity runs only.")
    if onboarding and not identity:
        raise StackError("--onboarding applies to --identity runs only.")
    if identity and not (web_origin and re.fullmatch(r"https://localhost:[0-9]{4,5}", web_origin)):
        raise StackError("--identity needs --web-origin https://localhost:<port>.")
    flow = workflow_module() if workflow else None
    facts = preflight((flow.N8N_IMAGE,)) if flow else preflight()
    if flow:
        flow.load_exports(workspace)  # refused before anything is started
    if facts["images_missing"]:
        raise StackError("Pinned images are missing: run `stack pull` (setup) first.")
    manifest = json.loads((workspace / ".datamatic-workspace.json").read_text(encoding="utf-8"))
    tag = manifest["fingerprint"][:12]
    api_image, test_image = f"{API_REPOSITORY}:{tag}", f"{API_REPOSITORY}-test:{tag}"
    for ref in (api_image, test_image):
        if docker("image", "inspect", ref, check=False).returncode != 0:
            raise StackError("The API images for this source are missing: run `stack image`.")
    run = run or new_run_id()
    directory = run_dir(workspace, run)
    if directory.exists():
        raise StackError("This run already exists; every run starts fresh.")
    for kind in ("container", "volume", "network"):
        if owned(kind, run):
            raise StackError(f"A {kind} of this project already exists: refused.")
    (directory / "secrets").mkdir(parents=True)
    (directory / "evidence").mkdir()
    (directory / "seed").mkdir()
    generated = {name: write_secret(directory / "secrets" / name) for name in SECRET_NAMES}
    taken: set[int] = set()
    if web_origin:
        taken.add(int(web_origin.rsplit(":", 1)[1]))
    ports = {"api": fresh_port(taken), "grafana": fresh_port(taken)}
    if identity:
        ports["idp"] = fresh_port(taken)
    state: dict[str, Any] = {
        "run": run,
        "project": run,
        "created": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "observability": observability,
        "ports": ports,
        "images": {"api": api_image, "test": test_image, **IMAGES},
        "source_fingerprint": manifest["fingerprint"],
        "engine": facts,
        "steps": {},
        # Names and SHA-256 of the credentials this run generated: what `down` may remove.
        "credentials": {"dir": "secrets", "generated": generated},
        "onboarding": onboarding,
        "interactive": interactive,
        "workflow": workflow,
    }
    if flow:
        state["images"]["n8n"] = flow.N8N_IMAGE
    save_state(workspace, run, state)
    try:
        state["sessions"] = SHORT_SESSIONS if short_sessions else None
        identity_info = _prepare(
            workspace, run, directory, state, generated, ports, api_image, test_image, web_origin
        )
        return _bring_up(workspace, run, state, observability, directory, ports, identity_info)
    except BaseException:
        # A failed start leaves nothing behind: this run's resources go first, then
        # (only once none remain) its credentials. The failure itself is re-raised.
        try:
            # The engine was verified by preflight() in this same call.
            cleanup: dict[str, Any] = cmd_down(workspace, run, engine_verified=True)
        except BaseException:  # noqa: BLE001 - never mask the original failure
            cleanup = {"error": "cleanup did not complete; run `down`"}
        latest = load_state(workspace, run)  # `down` records the credential removal there
        latest["failed_up_cleanup"] = cleanup
        save_state(workspace, run, latest)
        raise


def _prepare(
    workspace: Path,
    run: str,
    directory: Path,
    state: dict[str, Any],
    generated: dict[str, str],
    ports: dict[str, int],
    api_image: str,
    test_image: str,
    web_origin: str | None,
) -> dict[str, Any] | None:
    """Seed records, (identity runs) issuer assets, and the run's Compose env file."""
    # DM-04: the synthetic Today records the test container seeds from (read-only mount).
    export_today(workspace, directory / "seed" / "today.json")
    identity_info: dict[str, Any] | None = None
    if "idp" in ports:
        identity_info = identity_assets(
            workspace,
            run,
            directory,
            ports["idp"],
            web_origin or "",
            interactive=bool(state.get("interactive")),
        )
        generated.update(identity_info.pop("files"))
        state["identity"] = {"web_origin": web_origin, **identity_info}
        save_state(workspace, run, state)
    env = {
        "DATAMATIC_RUN_ID": run,
        "DATAMATIC_TARGET_ID": f"{run}-{secrets.token_hex(4)}",
        "DATAMATIC_API_IMAGE": api_image,
        "DATAMATIC_TEST_IMAGE": test_image,
        "DATAMATIC_POSTGRES_IMAGE": IMAGES["postgres"],
        "DATAMATIC_PROMETHEUS_IMAGE": IMAGES["prometheus"],
        "DATAMATIC_GRAFANA_IMAGE": IMAGES["grafana"],
        "DATAMATIC_API_PORT": str(ports["api"]),
        "DATAMATIC_GRAFANA_PORT": str(ports["grafana"]),
        "DATAMATIC_SECRETS_DIR": (directory / "secrets").as_posix(),
        "DATAMATIC_SEED_DIR": (directory / "seed").as_posix(),
    }
    if identity_info is not None:
        env.update(
            {
                "DATAMATIC_KEYCLOAK_IMAGE": IMAGES["keycloak"],
                "DATAMATIC_IDP_PORT": str(ports["idp"]),
                "DATAMATIC_OIDC_ISSUER": identity_info["issuer"],
                "DATAMATIC_OIDC_REDIRECT_URI": f"{web_origin}/api/auth/callback",
            }
        )
        for name, seconds in (state.get("sessions") or {}).items():
            env[f"DATAMATIC_SESSION_{name.upper()}_SECONDS"] = str(seconds)
        if state.get("onboarding"):
            env["DATAMATIC_CREDENTIAL_STORE"] = "test"
    if state.get("workflow"):
        generated.update(workflow_assets(workspace, directory))
        save_state(workspace, run, state)
        env["DATAMATIC_N8N_IMAGE"] = state["images"]["n8n"]
    (directory / "compose.env").write_text(
        "".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8"
    )
    return identity_info


def _bring_up(
    workspace: Path,
    run: str,
    state: dict[str, Any],
    observability: bool,
    directory: Path,
    ports: dict[str, int],
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    profiles = ["--profile", "observability"] if observability else []
    config = json.loads(
        compose(
            workspace,
            run,
            *profiles,
            "--profile",
            "tools",
            "--profile",
            "tests",
            "config",
            "--format",
            "json",
        ).stdout
    )
    problems = check_graph(config, identity=identity is not None)
    flow = None
    if state.get("workflow"):
        module = workflow_module()
        problems += module.graph_problems(config)
        flow = module.Workflow(workflow_tools(), workspace, run)
    (directory / "evidence" / "compose-config.json").write_text(
        sanitise(json.dumps(config, indent=1, sort_keys=True)), encoding="utf-8"
    )
    state["graph"] = {"services": sorted(config.get("services", {})), "problems": problems}
    if problems:
        save_state(workspace, run, state)
        raise StackError("The effective Compose graph is not acceptable: " + "; ".join(problems))

    def step(name: str, *args: str) -> dict[str, Any]:
        started = time.monotonic()
        result = compose(workspace, run, *args, check=False, timeout=300)
        record: dict[str, Any] = {
            "exit": result.returncode,
            "seconds": round(time.monotonic() - started, 2),
        }
        last = [ln for ln in result.stdout.splitlines() if ln.strip().startswith("{")]
        if last:
            record["output"] = json.loads(last[-1])
        state["steps"][name] = record
        save_state(workspace, run, state)
        if result.returncode != 0:
            raise StackError(f"Step {name} failed (exit {result.returncode}).")
        return record

    step("postgres_up", "up", "-d", "--no-build", "--pull", "never", "postgres")
    state["steps"]["postgres_healthy_s"] = wait_for(
        "PostgreSQL", lambda: container_health(run, "postgres") == "healthy", 90
    )
    step("bootstrap", "run", "--rm", "--no-deps", "bootstrap")
    step("migrate", "run", "--rm", "--no-deps", "migrate")
    if identity is not None:
        step("issuer_up", "up", "-d", "--no-build", "--pull", "never", "keycloak")
        discovery = f"https://localhost:{ports['idp']}/realms/datamatic"
        ca = directory / "secrets" / "idp_ca"
        state["steps"]["issuer_ready_s"] = wait_for(
            "the local issuer", lambda: https_status(discovery, ca) == 200, 240
        )
        step(
            "seed",
            "--profile",
            "tests",
            "run",
            "--rm",
            "--no-deps",
            "dbtest",
            "python",
            "-m",
            "tests_datamatic.identity_seed",
            "seed",
            "--issuer",
            identity["issuer"],
            "--subjects",
            "/seed/subjects.json",
            "--mode",
            "onboarding" if state.get("onboarding") else "identity",
        )
    if flow is not None:
        flow.bring_up_engine(step, state)
    services = ["api", *(["prometheus", "grafana"] if observability else [])]
    step("services_up", *profiles, "up", "-d", "--no-build", "--pull", "never", *services)
    base = f"http://127.0.0.1:{ports['api']}"
    state["steps"]["api_live_s"] = wait_for(
        "API liveness", lambda: http_status(f"{base}/health/live") == 200, 60
    )
    state["steps"]["api_ready_s"] = wait_for(
        "API readiness", lambda: http_status(f"{base}/health/ready") == 200, 60
    )
    if observability:
        state["steps"]["grafana_s"] = wait_for(
            "Grafana",
            lambda: http_status(f"http://127.0.0.1:{ports['grafana']}/api/health") == 200,
            120,
        )
        state["steps"]["scrape_up_s"] = wait_for(
            "the first successful scrape",
            lambda: prom_value(workspace, run, 'up{job="datamatic-api"}') == 1.0,
            90,
        )
    if flow is not None:
        flow.bring_up_services(step, state)
    save_state(workspace, run, state)
    return {
        "run": run,
        "ports": ports,
        "run_dir": "<runs>/" + run,
        "steps": state["steps"],
        "images": state["images"],
        **({"identity": state["identity"]} if identity is not None else {}),
    }


def workspace_python(workspace: Path) -> Path:
    for candidate in (
        workspace / ".venv" / "Scripts" / "python.exe",
        workspace / ".venv" / "bin" / "python",
    ):
        if candidate.is_file():
            return candidate
    raise StackError("The build workspace has no environment: run `install` first.")


def workspace_run(workspace: Path, *args: str) -> dict[str, Any]:
    """Run the workspace interpreter on a fixed module or script; parse its last JSON line."""
    keep = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATHEXT", "COMSPEC")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", NO_COLOR="1")
    result = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
        [str(workspace_python(workspace)), *args],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise StackError(f"A workspace step failed (exit {result.returncode}).")
    lines = [ln for ln in result.stdout.splitlines() if ln.startswith("{")]
    parsed: dict[str, Any] = json.loads(lines[-1]) if lines else {}
    return parsed


def export_today(workspace: Path, out: Path) -> None:
    """The DM-03 synthetic Today records, built in the workspace (never in an image)."""
    workspace_run(
        workspace, "-m", "tests_datamatic.identity_seed", "export-today", "--out", str(out)
    )


def identity_assets(
    workspace: Path,
    run: str,
    directory: Path,
    idp_port: int,
    web_origin: str,
    *,
    interactive: bool = False,
) -> dict[str, Any]:
    info = workspace_run(
        workspace,
        "-I",
        str(workspace / "scripts" / "dm04_identity_assets.py"),
        "--run",
        run,
        "--secrets",
        str(directory / "secrets"),
        "--seed",
        str(directory / "seed"),
        "--idp-port",
        str(idp_port),
        "--web-origin",
        web_origin,
        *(["--interactive"] if interactive else []),
    )
    expected = set(IDENTITY_SECRET_NAMES) | ({INTERACTIVE_SHEET} if interactive else set())
    if set(info.get("files", {})) != expected:
        raise StackError("The identity assets are not the expected set.")
    return info


def workflow_assets(workspace: Path, directory: Path) -> dict[str, str]:
    """DM-05A: the run's own keys and tokens. Names and SHA-256 come back, never a value."""
    info = workspace_run(
        workspace,
        "-I",
        str(workspace / "scripts" / "dm05a_workflow_assets.py"),
        "--secrets",
        str(directory / "secrets"),
    )
    files: dict[str, str] = info.get("files", {})
    if set(files) != workflow_module().SECRET_NAMES:
        raise StackError("The workflow assets are not the expected set.")
    return files


def https_status(url: str, ca_file: Path, timeout: float = 3.0) -> int | None:
    """GET a run-owned HTTPS URL, trusting only the run's own CA."""
    import ssl

    context = ssl.create_default_context(cafile=str(ca_file))
    request = urllib.request.Request(url)  # noqa: S310 - run-owned loopback URL only
    try:
        with urllib.request.urlopen(  # noqa: S310
            request, timeout=timeout, context=context
        ) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, OSError):
        return None


def _container_json(workspace: Path, run: str, *args: str) -> dict[str, Any]:
    result = compose(workspace, run, *args, check=False, timeout=300)
    lines = [ln for ln in result.stdout.splitlines() if ln.strip().startswith("{")]
    output: dict[str, Any] = json.loads(lines[-1]) if lines else {}
    return {"exit": result.returncode, "output": output}


def _onboarding_state(workspace: Path, run: str) -> dict[str, Any]:
    state = load_state(workspace, run)
    if not state.get("onboarding"):
        raise StackError("This is not a DM-05 onboarding run.")
    require_owned_services(run, ["postgres"])
    return state


def cmd_designate(workspace: Path, run: str, minutes: int) -> dict[str, Any]:
    """The operator step, as the migration role, in the run's own tools container."""
    state = _onboarding_state(workspace, run)
    subjects = json.loads((run_dir(workspace, run) / "seed" / "subjects.json").read_text("utf-8"))
    return _container_json(
        workspace,
        run,
        "--profile",
        "tools",
        "run",
        "--rm",
        "--no-deps",
        "migrate",
        "python",
        "-m",
        "app.datamatic.db",
        "designate-admin",
        "--issuer",
        state["identity"]["issuer"],
        "--subject",
        subjects["first-admin"],
        "--display-name",
        "Synthetic First Admin",
        "--ttl-minutes",
        str(minutes),
    )


def cmd_revoke_designation(workspace: Path, run: str) -> dict[str, Any]:
    _onboarding_state(workspace, run)
    return _container_json(
        workspace,
        run,
        "--profile",
        "tools",
        "run",
        "--rm",
        "--no-deps",
        "migrate",
        "python",
        "-m",
        "app.datamatic.db",
        "revoke-designation",
    )


def cmd_fixtures(workspace: Path, run: str, *args: str) -> dict[str, Any]:
    _onboarding_state(workspace, run)
    return _container_json(
        workspace,
        run,
        "--profile",
        "tests",
        "run",
        "--rm",
        "--no-deps",
        "dbtest",
        "python",
        "-m",
        "tests_datamatic.identity_seed",
        *args,
    )


#: DM-05: db-tests may run one module (or one test) of the PostgreSQL suite; default all.
DB_TEST_SELECTION = re.compile(r"^tests_datamatic/db(/[a-z0-9_]+\.py(::[A-Za-z0-9_]+)?)?$")


def cmd_db_tests(workspace: Path, run: str, select: str = "tests_datamatic/db") -> dict[str, Any]:
    if not DB_TEST_SELECTION.fullmatch(select):
        raise StackError("db-tests --select names a module or test under tests_datamatic/db.")
    load_state(workspace, run)
    require_owned_services(run, ["postgres"])
    started = time.monotonic()
    result = compose(
        workspace,
        run,
        "--profile",
        "tests",
        "run",
        "--rm",
        "--no-deps",
        "dbtest",
        "python",
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "-p",
        "no:cacheprovider",
        "-q",
        "-rA",
        select,
        check=False,
        timeout=1500,
    )
    output = sanitise(result.stdout + result.stderr)
    (run_dir(workspace, run) / "evidence" / "db-tests.log").write_text(output, encoding="utf-8")
    summary = [ln for ln in output.splitlines() if re.search(r"\d+ (passed|failed|error)", ln)]
    return {
        "exit": result.returncode,
        "seconds": round(time.monotonic() - started, 1),
        "summary": summary[-1] if summary else None,
        "results": [
            ln
            for ln in output.splitlines()
            if ln.startswith(("PASSED", "FAILED", "ERROR", "SKIPPED"))
        ],
    }


def psql(run: str, database: str, sql: str) -> str:
    item = service_container(run, "postgres")
    if item is None:
        raise StackError("PostgreSQL is not a container of this run.")
    result = docker(
        "exec",
        item["id"],
        "psql",
        "-U",
        "dm_bootstrap",
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
        "-c",
        sql,
    )
    return result.stdout.strip()


#: How long ``hold-gate`` waits for the lock before it gives up and reports who holds it. The
#: database enforces it (``lock_timeout``): ending the ``docker exec`` client alone would leave
#: the session inside the container still queued for the gate.
GATE_WAIT_SECONDS = 20.0

GATE_HOLDERS = (
    "SELECT l.pid, l.mode, l.granted, a.state, a.wait_event_type, a.wait_event,"  # noqa: S608
    " a.backend_type, a.usename, a.application_name,"
    " round(extract(epoch FROM now() - a.xact_start)::numeric, 1) AS xact_age_s"
    " FROM pg_catalog.pg_locks l LEFT JOIN pg_catalog.pg_stat_activity a ON a.pid = l.pid"
    f" WHERE l.locktype = 'advisory' AND l.objid = {RELEASE_GATE_KEY}"
    " ORDER BY l.granted DESC, l.pid"
)


def gate_holders(run: str) -> list[dict[str, Any]]:
    """Sessions holding or waiting for the release gate: lock and session state only.

    Sanitised: no query text, no client address; names are PostgreSQL role and application
    names, cut to a safe alphabet.
    """
    sql = f"SELECT coalesce(json_agg(h), '[]') FROM ({GATE_HOLDERS}) h"  # noqa: S608 - constant
    out = psql(run, "datamatic", sql)
    rows: list[dict[str, Any]] = json.loads(out or "[]")
    for row in rows:
        for key in ("usename", "application_name", "wait_event", "wait_event_type", "state"):
            value = row.get(key)
            if isinstance(value, str):
                row[key] = re.sub(r"[^A-Za-z0-9_. -]", "", value)[:40]
    return rows


def cmd_gate_holders(workspace: Path, run: str) -> dict[str, Any]:
    load_state(workspace, run)
    holders = gate_holders(run)
    return {
        "holders": holders,
        "granted": sum(1 for h in holders if h.get("granted")),
        "waiting": sum(1 for h in holders if not h.get("granted")),
    }


def cmd_hold_gate(workspace: Path, run: str) -> int:
    """Hold the release gate in one PostgreSQL session until told to release it.

    Test control for the DM-04 transfer journey: while held, every API read finishes its
    retrieval and then waits, before release, for its recheck of current access. Reads
    commands from stdin, one per line: ``waiters`` (paused reads) and ``release``.

    DM-05R final corrections: every stage is timestamped (started, lock_requested with the
    holders at that moment, acquired, release_requested, released, cleanup with any holder
    left), and the wait for the lock is bounded by ``GATE_WAIT_SECONDS``.
    """
    import queue
    import sys
    import threading

    def emit(payload: dict[str, Any]) -> None:
        payload["at"] = dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds")
        print(json.dumps(payload, default=str), flush=True)

    emit({"stage": "started"})
    load_state(workspace, run)
    item = service_container(run, "postgres")
    if item is None:
        raise StackError("PostgreSQL is not a container of this run.")
    executable = shutil.which("docker") or "docker"
    session = subprocess.Popen(  # noqa: S603 - fixed argument list, no shell
        [
            executable,
            "exec",
            "-i",
            item["id"],
            "psql",
            "-U",
            "dm_bootstrap",
            "-d",
            "datamatic",
            "-v",
            "ON_ERROR_STOP=1",
            "-At",
            "-q",
        ],
        env=docker_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert session.stdin is not None and session.stdout is not None
    lines: queue.Queue[str] = queue.Queue()
    stdout = session.stdout

    def pump() -> None:
        for line in stdout:
            lines.put(line)
        lines.put("")  # psql ended

    threading.Thread(target=pump, daemon=True).start()
    # Who holds it before asking: a leftover holder would make the wait below unbounded.
    emit({"stage": "lock_requested", "holders_before": gate_holders(run)})
    asked = time.monotonic()
    session.stdin.write(
        f"SET lock_timeout = '{int(GATE_WAIT_SECONDS * 1000)}ms';"
        f" SELECT pg_advisory_lock({RELEASE_GATE_KEY}); SELECT 'held';\n"
    )
    session.stdin.flush()
    deadline = asked + GATE_WAIT_SECONDS + 5  # the database answers first; this is the backstop
    held = False
    while not held and time.monotonic() < deadline:
        try:
            line = lines.get(timeout=max(0.05, deadline - time.monotonic()))
        except queue.Empty:
            break
        if not line:
            break
        held = line.strip() == "held"
    if not held:
        # Bounded: the request is withdrawn, whoever holds the gate is named, and this fails.
        # No retry.
        waited = round(time.monotonic() - asked, 1)
        if session.poll() is None:
            session.kill()
        session.wait(timeout=30)
        emit(
            {
                "stage": "lock_wait_timeout",
                "waited_s": waited,
                "holders": gate_holders(run),
                "session_exit": session.returncode,
            }
        )
        emit({"stage": "cleanup", "holders_after": gate_holders(run)})
        return 3
    emit({"held": True, "stage": "acquired"})
    waiting = (
        "SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype = 'advisory'"  # noqa: S608
        f" AND objid = {RELEASE_GATE_KEY} AND NOT granted"
    )
    try:
        for command in sys.stdin:
            if command.strip() == "waiters":
                emit({"waiters": int(psql(run, "datamatic", waiting) or 0)})
            elif command.strip() == "release":
                emit({"stage": "release_requested"})
                break
    finally:
        session.stdin.write(f"SELECT pg_advisory_unlock({RELEASE_GATE_KEY});\n\\q\n")
        session.stdin.flush()
        session.wait(timeout=30)
        emit({"released": True, "stage": "released", "session_exit": session.returncode})
        emit({"stage": "cleanup", "holders_after": gate_holders(run)})
    return 0


AUDIT_QUERY = """
SELECT coalesce(json_agg(r ORDER BY r.occurred_at), '[]'::json) FROM (
  SELECT a.occurred_at, a.actor_kind, a.action, a.resource_kind, n.kind AS scope_kind,
         n.key AS scope_key, a.result, a.reason, a.correlation_id,
         a.actor_id IS NOT NULL AS has_actor, a.target_id IS NOT NULL AS has_target,
         (SELECT coalesce(json_agg(k ORDER BY k), '[]'::json) FROM jsonb_object_keys(a.detail) k)
           AS detail_keys
  FROM datamatic.audit_event a LEFT JOIN datamatic.scope_node n ON n.id = a.scope_node_id
  ORDER BY a.occurred_at DESC LIMIT 200
) r
"""


CLAIM_FACTS = """
WITH c AS (SELECT claimed_by AS employee_id, claimed_at, designation_id
           FROM datamatic.installation)
SELECT json_build_object(
  'installations', (SELECT count(*) FROM datamatic.installation),
  'companies', (SELECT count(*) FROM datamatic.scope_node WHERE kind = 'company'),
  'administrators', (SELECT count(DISTINCT g.employee_id) FROM datamatic.access_grant g
      WHERE g.capability = 'access.administrators.manage' AND g.revoked_at IS NULL),
  'administrator_is_claimant', (SELECT coalesce(bool_and(g.employee_id = c.employee_id), false)
      FROM datamatic.access_grant g, c
      WHERE g.capability = 'access.administrators.manage' AND g.revoked_at IS NULL),
  'designations', (SELECT count(*) FROM datamatic.admin_designation),
  'designations_consumed', (SELECT count(*) FROM datamatic.admin_designation
      WHERE consumed_at IS NOT NULL),
  'consumed_is_the_claimed_one', (SELECT coalesce(bool_and(ad.id = c.designation_id), false)
      FROM datamatic.admin_designation ad, c WHERE ad.consumed_at IS NOT NULL),
  'claimant_status', (SELECT e.status FROM datamatic.employee e, c WHERE e.id = c.employee_id),
  'claim_audits', (SELECT coalesce(json_agg(json_build_object('result', a.result,
      'reason', a.reason, 'after_claim', a.occurred_at >= c.claimed_at)
      ORDER BY a.occurred_at), '[]'::json)
      FROM datamatic.audit_event a LEFT JOIN c ON true WHERE a.action = 'setup.claim'),
  'claimant_sessions', (SELECT coalesce(json_agg(json_build_object(
      'purpose', s.purpose,
      'revoked', s.revoked_at IS NOT NULL,
      'expired', now() >= s.idle_expires_at OR now() >= s.absolute_expires_at,
      'started_before_claim', s.created_at < c.claimed_at,
      'valid_now', s.revoked_at IS NULL AND now() < s.idle_expires_at
          AND now() < s.absolute_expires_at AND e.kind = 'employee'
          AND ((s.purpose = 'company' AND e.status = 'active')
            OR (s.purpose = 'setup' AND e.status = 'pending'))
      ) ORDER BY s.created_at), '[]'::json)
      FROM datamatic.session s JOIN datamatic.employee e ON e.id = s.employee_id
      JOIN c ON c.employee_id = s.employee_id)
)
"""


#: DM-05R-F: the only persona fixture grant: an organisation manager with no people rights.
FIXTURE_PEOPLE = {"manager-b": "Synthetic Manager B"}
FIXTURE_CAPABILITIES = frozenset({"organisation.manage"})
FIXTURE_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def cmd_fixture_grant(
    workspace: Path, run: str, person: str, capability: str, kind: str, key: str
) -> dict[str, Any]:
    """Give one seeded synthetic person one organisation.manage grant (browser persona)."""
    load_state(workspace, run)
    if (
        person not in FIXTURE_PEOPLE
        or capability not in FIXTURE_CAPABILITIES
        or kind not in ("market", "brand")
        or not FIXTURE_KEY.fullmatch(key)
    ):
        raise StackError(
            "fixture-grant: only organisation.manage at a market or brand, for a seeded person."
        )
    # Every value is from the allowlists above or matched by FIXTURE_KEY.
    sql = f"""
WITH e AS (SELECT id FROM datamatic.employee
           WHERE kind = 'employee' AND status = 'active' AND display_name = '{FIXTURE_PEOPLE[person]}'),
     n AS (SELECT id FROM datamatic.scope_node WHERE kind = '{kind}' AND key = '{key}'),
     g AS (INSERT INTO datamatic.access_grant (employee_id, capability, scope_node_id, reason)
           SELECT e.id, '{capability}', n.id, 'test_fixture' FROM e, n RETURNING employee_id),
     b AS (UPDATE datamatic.employee SET access_epoch = access_epoch + 1, updated_at = now()
           WHERE id IN (SELECT employee_id FROM g) RETURNING id)
SELECT count(*) FROM b
"""  # noqa: S608
    granted = int((psql(run, "datamatic", sql) or "0").strip() or "0")
    return {
        "exit": 0 if granted == 1 else 1,
        "granted": granted,
        "person": person,
        "capability": capability,
        "scope": f"{kind}:{key}",
    }


def cmd_claim_facts(workspace: Path, run: str) -> dict[str, Any]:
    """DM-05R-F: the facts a first-administrator claim race is judged on. Counts and flags only."""
    load_state(workspace, run)
    return dict(json.loads(psql(run, "datamatic", CLAIM_FACTS) or "{}"))


def cmd_audit(workspace: Path, run: str) -> dict[str, Any]:
    """The run's latest audit records (DM-04 journey evidence). Metadata only."""
    load_state(workspace, run)
    rows = json.loads(psql(run, "datamatic", AUDIT_QUERY) or "[]")
    return {"records": rows, "count": len(rows)}


def cmd_scan(workspace: Path, run: str) -> dict[str, Any]:
    """Count secret markers in the run's raw logs and the API's metrics. Never prints them.

    Markers arrive on stdin as a JSON list (session tokens, codes, passwords, phone
    numbers the journey used). Only counts per source leave this function.
    """
    import sys

    load_state(workspace, run)
    markers = [
        m for m in json.loads(sys.stdin.read() or "[]") if isinstance(m, str) and len(m) >= 6
    ]
    sources: dict[str, str] = {}
    for item in owned("container", run):
        service = item["labels"].get("com.docker.compose.service", "?")
        if item["labels"].get("com.docker.compose.oneoff") == "True":
            continue
        result = docker("logs", item["id"], check=False)
        sources[f"logs:{service}"] = result.stdout + result.stderr
    api = service_container(run, "api")
    if api is not None:
        probe = (
            "import urllib.request;print(urllib.request.urlopen("
            "'http://datamatic-api-metrics:9464/metrics',timeout=5).read().decode())"
        )
        result = docker("exec", api["id"], "python", "-c", probe, check=False, timeout=30)
        sources["metrics:api"] = result.stdout if result.returncode == 0 else ""
    own: dict[str, str] = {}
    if load_state(workspace, run).get("workflow"):
        flow = workflow_module().Workflow(workflow_tools(), workspace, run)
        sources.update(flow.scanned())
        own = flow.own_secrets()
    counts = {name: sum(text.count(marker) for marker in markers) for name, text in sources.items()}
    leaked = {
        name: sorted(source for source, text in sources.items() if value in text)
        for name, value in own.items()
        if any(value in text for text in sources.values())
    }
    return {
        "markers": len(markers),
        "sources": {name: len(text) for name, text in sources.items()},
        "hits": counts,
        # DM-05A: the run's own secrets, by name only.
        "own_secrets": {"checked": len(own), "found": leaked},
        "clean": not any(counts.values()) and not leaked,
    }


def cmd_volume_proof(workspace: Path, run: str) -> dict[str, Any]:
    load_state(workspace, run)
    marker = f"dm02-volume-marker-{secrets.token_hex(6)}"
    before = service_container(run, "postgres")
    if before is None:
        raise StackError("PostgreSQL is not a container of this run.")
    mounts = docker_json("inspect", before["id"], "--format", "{{json .Mounts}}")
    data_directory = psql(run, "postgres", "SHOW data_directory")
    psql(run, "postgres", "DROP DATABASE IF EXISTS dm_volume_probe")
    psql(run, "postgres", "CREATE DATABASE dm_volume_probe")
    psql(run, "dm_volume_probe", "CREATE TABLE marker (value text NOT NULL)")
    insert = f"INSERT INTO marker VALUES ('{marker}')"  # noqa: S608 - a generated hex marker
    psql(run, "dm_volume_probe", insert)
    compose(
        workspace,
        run,
        "up",
        "-d",
        "--no-deps",
        "--force-recreate",
        "--no-build",
        "--pull",
        "never",
        "postgres",
        timeout=180,
    )
    waited = wait_for("PostgreSQL", lambda: container_health(run, "postgres") == "healthy", 90)
    after = service_container(run, "postgres")
    read_back = psql(run, "dm_volume_probe", "SELECT value FROM marker")
    after_mounts = (
        docker_json("inspect", after["id"], "--format", "{{json .Mounts}}") if after else []
    )
    psql(run, "postgres", "DROP DATABASE dm_volume_probe")
    volume = [m for m in mounts if m.get("Type") == "volume"]
    after_volume = [m for m in after_mounts if m.get("Type") == "volume"]
    return {
        "data_directory": data_directory,
        "mount_destination": [m.get("Destination") for m in volume],
        "volume_name": [m.get("Name") for m in volume],
        "container_before": before["id"][:12],
        "container_after": after["id"][:12] if after else None,
        "recreated": bool(after) and after["id"] != before["id"],
        "same_volume": [m.get("Name") for m in volume] == [m.get("Name") for m in after_volume],
        "data_directory_on_volume": any(
            data_directory.startswith(str(m.get("Destination"))) for m in volume
        ),
        "marker_survived": read_back == marker,
        "healthy_after_s": waited,
    }


def cmd_service(workspace: Path, run: str, action: str, services: list[str]) -> dict[str, Any]:
    state = load_state(workspace, run)
    require_owned_services(run, services)
    profiles = ["--profile", "observability"] if state.get("observability") else []
    started = time.monotonic()
    compose(workspace, run, *profiles, action, *services, timeout=180)
    return {
        "action": action,
        "services": services,
        "seconds": round(time.monotonic() - started, 2),
        "at": dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds"),
    }


def cmd_status(workspace: Path, run: str) -> dict[str, Any]:
    state = load_state(workspace, run)
    services: dict[str, Any] = {}
    for item in owned("container", run):
        labels = item["labels"]
        if labels.get("com.docker.compose.oneoff") == "True":
            continue
        info = docker_json("inspect", item["id"], "--format", "{{json .}}")
        st = info["State"]
        services[labels.get("com.docker.compose.service", "?")] = {
            "id": item["id"][:12],
            "status": st.get("Status"),
            "running": st.get("Running"),
            "pid": st.get("Pid"),
            "started_at": st.get("StartedAt"),
            "restart_count": info.get("RestartCount"),
            "health": (st.get("Health") or {}).get("Status"),
            "image": info.get("Image"),
        }
    return {"run": run, "ports": state["ports"], "services": services}


def cmd_logs(workspace: Path, run: str, service: str) -> list[str]:
    load_state(workspace, run)
    item = service_container(run, service)
    if item is None:
        raise StackError(f"Service {service} is not a container of this run.")
    result = docker("logs", item["id"], check=False)
    return [sanitise(line) for line in (result.stdout + result.stderr).splitlines() if line.strip()]


def prom_value(workspace: Path, run: str, expr: str) -> float | None:
    data = prom_query(workspace, run, expr)
    results = (data.get("data") or {}).get("result") or []
    if not results:
        return None
    try:
        return float(results[0]["value"][1])
    except (KeyError, IndexError, ValueError):
        return None


def prom_query(workspace: Path, run: str, expr: str) -> dict[str, Any]:
    item = service_container(run, "prometheus")
    if item is None:
        raise StackError("Prometheus is not a container of this run.")
    from urllib.parse import quote

    url = f"http://127.0.0.1:9090/api/v1/query?query={quote(expr, safe='')}"
    result = docker("exec", item["id"], "wget", "-qO-", url, check=False, timeout=30)
    if result.returncode != 0:
        # wget also fails on HTTP 400 (a malformed expression): report the exit, not a guess.
        return {"status": "no_answer", "expr": expr, "wget_exit": result.returncode}
    parsed: dict[str, Any] = json.loads(result.stdout)
    return {"expr": expr, **parsed}


TCP_STATES = {
    "01": "ESTABLISHED",
    "02": "SYN_SENT",
    "03": "SYN_RECV",
    "06": "TIME_WAIT",
    "08": "CLOSE_WAIT",
}


def _hex_address(value: str) -> tuple[str, int]:
    host, port = value.split(":")
    raw = bytes.fromhex(host)
    if len(raw) == 4:
        address = str(ipaddress.IPv4Address(raw[::-1]))
    else:
        words = b"".join(raw[i : i + 4][::-1] for i in range(0, 16, 4))
        v6 = ipaddress.IPv6Address(words)
        address = str(v6.ipv4_mapped or v6)
    return address, int(port, 16)


def tcp_peers(container: str) -> list[dict[str, Any]]:
    out = docker("exec", container, "cat", "/proc/net/tcp", "/proc/net/tcp6", check=False).stdout
    peers = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0] == "sl" or parts[3] not in TCP_STATES:
            continue
        local, remote = _hex_address(parts[1]), _hex_address(parts[2])
        peers.append({"local": local, "remote": remote, "state": TCP_STATES[parts[3]]})
    return peers


def cmd_isolation(workspace: Path, run: str, samples: int, interval: float) -> dict[str, Any]:
    load_state(workspace, run)
    containers = {
        item["labels"].get("com.docker.compose.service"): item
        for item in owned("container", run)
        if item["labels"].get("com.docker.compose.oneoff") != "True"
    }
    networks: dict[str, Any] = {}
    run_subnets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    gateways: set[str] = set()
    for net in owned("network", run):
        info = docker_json("network", "inspect", net["id"], "--format", "{{json .}}")
        configs = (info.get("IPAM") or {}).get("Config") or []
        for cfg in configs:
            if cfg.get("Subnet"):
                run_subnets.append(ipaddress.ip_network(cfg["Subnet"]))
            if cfg.get("Gateway"):
                gateways.add(cfg["Gateway"])
        networks[str(info.get("Name"))] = {
            "internal": info.get("Internal"),
            "subnets": len(configs),
        }
    report: dict[str, Any] = {"networks": networks, "containers": {}}
    for service, item in containers.items():
        info = docker_json("inspect", item["id"], "--format", "{{json .}}")
        host_config = info.get("HostConfig") or {}
        bindings = host_config.get("PortBindings") or {}
        report["containers"][service] = {
            "running": info["State"].get("Running"),
            "user": (info.get("Config") or {}).get("User") or "image default",
            "network_mode_host": host_config.get("NetworkMode") == "host",
            "privileged": host_config.get("Privileged"),
            "published": {
                port: [b.get("HostIp") for b in binding or []] for port, binding in bindings.items()
            },
            "docker_socket_mounted": any(
                "docker.sock" in str(m.get("Source")) for m in info.get("Mounts") or []
            ),
            "networks": sorted((info.get("NetworkSettings") or {}).get("Networks", {}).keys()),
            "peers": {"internal": 0, "host_via_published_port": 0, "loopback": 0, "unexpected": []},
        }
    for index in range(max(1, samples)):
        for service, item in containers.items():
            entry = report["containers"][service]
            if not entry["running"]:
                continue
            for peer in tcp_peers(item["id"]):
                remote = ipaddress.ip_address(peer["remote"][0])
                if remote.is_loopback:
                    entry["peers"]["loopback"] += 1
                elif peer["remote"][0] in gateways and peer["local"][1] in {8000, 3000}:
                    entry["peers"]["host_via_published_port"] += 1
                elif any(remote in subnet for subnet in run_subnets):
                    entry["peers"]["internal"] += 1
                else:
                    entry["peers"]["unexpected"].append(
                        {"remote_port": peer["remote"][1], "state": peer["state"]}
                    )
        if index + 1 < samples:
            time.sleep(interval)
    report["unexpected_total"] = sum(
        len(c["peers"]["unexpected"]) for c in report["containers"].values()
    )
    return report


def ownership_manifest(workspace: Path, run: str) -> dict[str, Any]:
    """The run's own record of what it created. Missing or conflicting: refused."""
    directory = run_dir(workspace, run)
    if not directory.exists() and not directory.is_symlink():
        raise StackError("No ownership manifest for this run: refused.")
    if is_link(directory) or not directory.is_dir():
        raise StackError("The run directory is a link or not a directory: refused.")
    path = directory / "state.json"
    if is_link(path) or not path.is_file():
        raise StackError("No ownership manifest for this run: refused.")
    try:
        state: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StackError("The ownership manifest is unreadable: refused.") from exc
    if state.get("run") != run or state.get("project") != run:
        raise StackError("The ownership manifest names another run: refused.")
    return state


def _confirmed_credentials(directory: Path, manifest: dict[str, str] | None) -> int:
    """How many generated credential files are still present (counted, never read here)."""
    secret_dir = directory / "secrets"
    if is_link(secret_dir) or not secret_dir.is_dir():
        return 0
    names = set(manifest) if manifest is not None else set(SECRET_NAMES)
    return sum(1 for entry in secret_dir.iterdir() if entry.name in names)


def cmd_down(workspace: Path, run: str, *, engine_verified: bool = False) -> dict[str, Any]:
    """Remove exactly one run's resources. Everything is verified before anything is removed."""
    directory = run_dir(workspace, run)
    if not engine_verified:
        require_local_engine()
    state = ownership_manifest(workspace, run)
    manifest = (state.get("credentials") or {}).get("generated")
    # Every object of every kind is listed and checked first: a conflict anywhere refuses
    # the whole teardown before a single object is removed.
    found = {kind: owned(kind, run) for kind in ("container", "network", "volume")}
    credentials_present = _confirmed_credentials(directory, manifest)
    if not any(found.values()) and not credentials_present:
        return {
            "run": run,
            "action": "none",
            "removed": {kind: [] for kind in found},
            "left": {kind: 0 for kind in found},
            "credentials": {"removed": 0, "note": "nothing of this run remains"},
        }
    removed: dict[str, list[str]] = {}
    for kind, remove in (
        ("container", ["rm", "-f", "-v"]),
        ("network", ["network", "rm"]),
        ("volume", ["volume", "rm"]),
    ):
        for item in found[kind]:
            docker(*remove, item["id"])
        removed[kind] = [str(i["name"]) for i in found[kind]]
    left = {kind: len(owned(kind, run)) for kind in ("container", "network", "volume")}
    result: dict[str, Any] = {"run": run, "action": "removed", "removed": removed, "left": left}
    if any(left.values()):
        result["credentials"] = {"kept": "resources of this run remain; run `down` again"}
        return result
    result["credentials"] = remove_credentials(directory, manifest)
    state["credentials_removed"] = {
        "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        **result["credentials"],
    }
    save_state(workspace, run, state)
    return result


def cmd_scrub_credentials(workspace: Path) -> dict[str, Any]:
    """Remove generated credentials left by earlier, completed runs (before DM-03's fix).

    A run directory qualifies only when every check holds: its name is a run ID, it is a
    real directory (no link or junction), its state.json names this run as both run and
    project, its compose.env points the credentials at exactly its own secrets folder,
    and the engine holds no container, network or volume of the run. Evidence, state and
    compose.env stay. Anything uncertain is left in place and reported, by name only.
    """
    root = runs_root(workspace)
    report: dict[str, Any] = {
        "runs_examined": 0,
        "runs_scrubbed": 0,
        "files_removed": 0,
        "secrets_dirs_removed": 0,
        "already_clean": 0,
        "unrelated_left_alone": 0,
        "uncertain": [],
    }
    if not root.exists():
        return report
    if is_link(root):
        report["uncertain"].append({"entry": "<runs>", "reason": "the runs folder is a link"})
        return report
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not RUN_ID.match(entry.name):
            report["unrelated_left_alone"] += 1
            continue
        report["runs_examined"] += 1

        def doubt(reason: str, name: str = entry.name) -> None:
            report["uncertain"].append({"run": name, "reason": reason})

        if is_link(entry) or not entry.is_dir():
            doubt("not a real directory (link, junction or file)")
            continue
        state_file, env_file = entry / "state.json", entry / "compose.env"
        if is_link(state_file) or not state_file.is_file():
            doubt("no state.json")
            continue
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doubt("state.json is unreadable")
            continue
        if state.get("run") != entry.name or state.get("project") != entry.name:
            doubt("state.json names another run")
            continue
        expected = f"DATAMATIC_SECRETS_DIR={(entry / 'secrets').as_posix()}"
        if (
            is_link(env_file)
            or not env_file.is_file()
            or expected not in env_file.read_text(encoding="utf-8").splitlines()
        ):
            doubt("compose.env does not point the credentials at this run's own folder")
            continue
        try:
            remaining = sum(
                len(owned(kind, entry.name)) for kind in ("container", "network", "volume")
            )
        except StackError:
            doubt("the engine could not confirm the run is stopped")
            continue
        if remaining:
            doubt("the run still has resources on the engine")
            continue
        secret_dir = entry / "secrets"
        if not secret_dir.exists() and not secret_dir.is_symlink():
            report["already_clean"] += 1
            continue
        manifest = (state.get("credentials") or {}).get("generated")
        outcome = remove_credentials(entry, manifest)
        report["files_removed"] += outcome["removed"]
        report["secrets_dirs_removed"] += int(outcome["secrets_dir_removed"])
        if outcome["removed"]:
            report["runs_scrubbed"] += 1
        for kept in outcome["kept"]:
            doubt(f"left in place: {kept}")
        state["credentials_removed"] = {
            "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "by": "scrub-credentials",
            **outcome,
        }
        state_file.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return report


def cmd_pull(workflow: bool = False) -> dict[str, Any]:
    pulled = {}
    for ref in [*IMAGES.values(), *([workflow_module().N8N_IMAGE] if workflow else [])]:
        docker("pull", "--quiet", ref, timeout=900)
        pulled[ref] = image_record(ref)
    return pulled


def sanitise(text: str) -> str:
    home = str(Path.home())
    for variant in {home, home.replace("\\", "/"), home.replace("\\", "\\\\")}:
        text = text.replace(variant, "<home>")
    user = Path.home().name
    return text.replace(user, "<user>") if len(user) > 2 else text


def main(argv: list[str], *, workspace: Path, copy_root: Path) -> int:
    parser = argparse.ArgumentParser(prog="scripts/datamatic.py stack")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight")
    sub.add_parser("pull").add_argument("--workflow", action="store_true")
    image = sub.add_parser("image")
    image.add_argument("--offline", action="store_true")
    sub.add_parser("inspect-image")
    up = sub.add_parser("up")
    up.add_argument("--run")
    up.add_argument("--observability", action="store_true")
    up.add_argument("--identity", action="store_true")
    up.add_argument("--web-origin")
    up.add_argument("--short-sessions", action="store_true")
    up.add_argument("--onboarding", action="store_true")
    up.add_argument("--interactive", action="store_true")
    up.add_argument("--workflow", action="store_true")
    designate = sub.add_parser("designate-admin")
    designate.add_argument("--run", required=True)
    designate.add_argument("--ttl-minutes", type=int, default=30)
    sub.add_parser("revoke-designation").add_argument("--run", required=True)
    fixtures = sub.add_parser("fixtures")
    fixtures.add_argument("--run", required=True)
    fixtures.add_argument("what", choices=["samples", "today"])
    fg = sub.add_parser("fixture-grant")
    fg.add_argument("--run", required=True)
    fg.add_argument("--person", required=True)
    fg.add_argument("--capability", required=True)
    fg.add_argument("--kind", required=True)
    fg.add_argument("--key", required=True)
    expire = sub.add_parser("expire-credential")
    expire.add_argument("--run", required=True)
    expire.add_argument("--label", required=True)
    for name in ("db-tests", "volume-proof", "status"):
        sub.add_parser(name).add_argument("--run", required=True)
    sub.choices["db-tests"].add_argument("--select", default="tests_datamatic/db")
    # DM-04A: teardown takes exactly one explicit run ID; a repeated --run is refused.
    sub.add_parser("down").add_argument("--run", required=True, action="append")
    for name in ("stop", "start"):
        p = sub.add_parser(name)
        p.add_argument("--run", required=True)
        p.add_argument("services", nargs="+")
    logs = sub.add_parser("logs")
    logs.add_argument("--run", required=True)
    logs.add_argument("service")
    query = sub.add_parser("prom-query")
    query.add_argument("--run", required=True)
    query.add_argument("expr")
    iso = sub.add_parser("isolation")
    iso.add_argument("--run", required=True)
    iso.add_argument("--samples", type=int, default=1)
    iso.add_argument("--interval", type=float, default=1.0)
    sub.add_parser("scrub-credentials")
    for name in ("hold-gate", "gate-holders", "claim-facts", "scan", "audit"):
        sub.add_parser(name).add_argument("--run", required=True)
    # DM-05A: nothing of the profile is loaded for any other command.
    if argv[:1] == ["workflow"]:
        workflow_module().add_arguments(sub)
    args = parser.parse_args(argv)
    if workspace == copy_root or copy_root in workspace.parents:
        raise StackError("The workspace must be outside the copy.")
    command = args.command
    result: Any
    if command == "preflight":
        result = preflight()
    elif command == "pull":
        result = cmd_pull(args.workflow)
    elif command == "image":
        result = cmd_image(workspace, args.offline)
    elif command == "inspect-image":
        result = cmd_inspect_image(workspace)
    elif command == "up":
        result = cmd_up(
            workspace,
            args.run,
            args.observability,
            args.identity,
            args.web_origin,
            args.short_sessions,
            args.onboarding,
            args.interactive,
            args.workflow,
        )
    elif command == "designate-admin":
        result = cmd_designate(workspace, args.run, args.ttl_minutes)
    elif command == "revoke-designation":
        result = cmd_revoke_designation(workspace, args.run)
    elif command == "fixtures":
        result = cmd_fixtures(workspace, args.run, "fixtures", args.what)
    elif command == "expire-credential":
        if not re.fullmatch(r"[A-Za-z0-9 ._-]{1,60}", args.label):
            raise StackError("expire-credential --label names a synthetic credential label.")
        result = cmd_fixtures(workspace, args.run, "expire-credential", "--label", args.label)
    elif command == "db-tests":
        result = cmd_db_tests(workspace, args.run, args.select)
    elif command == "volume-proof":
        result = cmd_volume_proof(workspace, args.run)
    elif command in ("stop", "start"):
        result = cmd_service(workspace, args.run, command, args.services)
    elif command == "status":
        result = cmd_status(workspace, args.run)
    elif command == "logs":
        for line in cmd_logs(workspace, args.run, args.service):
            print(line)
        return 0
    elif command == "prom-query":
        result = prom_query(workspace, args.run, args.expr)
    elif command == "isolation":
        result = cmd_isolation(workspace, args.run, args.samples, args.interval)
    elif command == "scrub-credentials":
        result = cmd_scrub_credentials(workspace)
    elif command == "hold-gate":
        return cmd_hold_gate(workspace, args.run)
    elif command == "gate-holders":
        result = cmd_gate_holders(workspace, args.run)
    elif command == "scan":
        result = cmd_scan(workspace, args.run)
    elif command == "fixture-grant":
        result = cmd_fixture_grant(
            workspace, args.run, args.person, args.capability, args.kind, args.key
        )
    elif command == "claim-facts":
        result = cmd_claim_facts(workspace, args.run)
    elif command == "audit":
        result = cmd_audit(workspace, args.run)
    elif command == "workflow":
        result = workflow_module().command(workflow_tools(), workspace, args)
    else:
        if len(args.run) != 1:
            raise StackError("down takes exactly one --run: refused.")
        result = cmd_down(workspace, args.run[0])
    print(json.dumps(result, indent=1, sort_keys=True, default=str))
    if command == "db-tests":
        return 0 if result["exit"] == 0 else 1
    if command in (
        "designate-admin",
        "revoke-designation",
        "fixtures",
        "expire-credential",
        "fixture-grant",
    ):
        return 0 if result["exit"] == 0 else 1
    if command == "inspect-image":
        return 0 if result["ok"] else 1
    if command == "isolation":
        return 0 if result["unexpected_total"] == 0 else 1
    if command == "workflow":
        return 0 if result.get("exit", 0) == 0 else 1
    return 0
