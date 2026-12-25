"""Datamatic backend: build workspace, locked install, checks, contract and startup.

Standard library only. Run it with Python 3.12, for example through uv:

    uv run --no-config --no-project --python 3.12.13 scripts/datamatic.py <command>

Commands
    workspace  Mirror the allowlisted source into the build workspace and verify it.
    install    workspace + a locked environment there (uv sync --frozen). --cold empties it first.
    check      Active checks in the workspace, offline: Ruff, Black, mypy, compile,
               tests_datamatic, contract drift (production and preview) and package contents.
    contract   Check the pinned OpenAPI contract; --write re-pins it into contracts/.
               --preview does the same for the DM-03 preview harness contract.
    coverage   Active coverage (tests_datamatic over app/datamatic and preview_datamatic),
               reported separately from the inherited suite. Reports; never gates.
    preview-serve  DM-03: the isolated preview harness (synthetic data) on 127.0.0.1 only.
    package    Build the wheel and sdist offline and list their members.
    start      Start the supported API from the workspace with a scrubbed environment.
    lock       Setup only: re-resolve uv.lock from pyproject.toml (PyPI) and copy it back.
    stack ...  DM-02 local data stack on the local Docker engine; see scripts/datamatic_stack.py.

The workspace defaults to ../datamatic-build/backend next to this copy. Builds,
tests and the server run there, never in the copy, so nothing inherited in the
copy (dotenv files, credentials, data, models, the copied virtual environments)
is read, imported or packaged. Only the setup steps (install, lock, stack pull
and image) may use the network, and only for the packages uv.lock declares, from
PyPI, and the pinned images, from their registries.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKSPACE = ROOT.parent / "datamatic-build" / "backend"
PYTHON_VERSION = "3.12.13"
INDEX = "https://pypi.org/simple"
MANIFEST = ".datamatic-workspace.json"

#: What the supported build needs, relative to the copy. Nothing else is mirrored.
ALLOWLIST = (
    "app",
    "tests_datamatic",
    # DM-03 preview harness: mirrored for tests and preview-serve, never packaged or imaged.
    "preview_datamatic",
    "contracts",
    "deploy",
    "scripts/datamatic.py",
    "scripts/datamatic_stack.py",
    # DM-05A: the opt-in n8n profile and its per-run keys.
    "scripts/datamatic_workflow.py",
    "scripts/dm05a_workflow_assets.py",
    # DM-04: per-run local issuer assets (run with the workspace interpreter).
    "scripts/dm04_identity_assets.py",
    # DM-04A: safe source file access (approved files only; never data or private trees).
    "scripts/dm_source_files.py",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    "README.md",
    # Boundary inputs the active tests inspect, never execute.
    ".gitignore",
    ".dockerignore",
    "Dockerfile",
    "docker-compose.yml",
    ".github/workflows",
)
#: Never mirrored, wherever they appear.
SKIP_DIRS = {
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "node_modules",
    ".git",
    ".dm-private",
    "build",
    "dist",
}
SKIP_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".log",
)
#: Workspace entries the sync owns but never deletes.
WORKSPACE_KEEP = {".venv", "dist", MANIFEST, ".pytest_cache", ".mypy_cache", ".ruff_cache"}

#: Paths the active checks cover.
ACTIVE_PATHS = [
    "app/datamatic",
    "preview_datamatic",
    "tests_datamatic",
    "scripts/datamatic.py",
    "scripts/datamatic_stack.py",
    "scripts/datamatic_workflow.py",
    "scripts/dm05a_workflow_assets.py",
    "scripts/dm04_identity_assets.py",
    "scripts/dm_source_files.py",
]
PREVIEW_CONTRACT = "contracts/openapi/datamatic-preview-api.json"
#: The approved releases the production contract is judged against, each on its own: the pin
#: alone is the candidate's own output and cannot judge it. 2.0.0 is the forward baseline
#: (DM-05A); 1.3.0 stays as the historical pre-DM-05R fixture.
APPROVED_CONTRACTS = {
    "2.0.0": "contracts/openapi/approved/datamatic-api-2.0.0.json",
    "1.3.0": "contracts/openapi/approved/datamatic-api-1.3.0.json",
}
#: The preview harness listens on loopback only.
LOOPBACK_HOSTS = {"127.0.0.1", "::1"}

#: Members a wheel may contain.
WHEEL_PREFIXES = ("app/__init__.py", "app/datamatic/")


class WorkspaceError(SystemExit):
    pass


def is_private(rel: PurePosixPath) -> bool:
    name = rel.name.lower()
    if name.startswith(".env") and name != ".env.example":
        return True
    if "service-account" in name or name in {".coverage", "credentials.json"}:
        return True
    return name.endswith(SKIP_SUFFIXES)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(files: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(f"{rel}\0{files[rel]}\n".encode())
    return digest.hexdigest()


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path))


def collect(root: Path = ROOT) -> dict[str, str]:
    """The allowlisted source files and their hashes. Any link stops the build."""
    files: dict[str, str] = {}
    for entry in ALLOWLIST:
        start = root / entry
        if not start.exists():
            continue
        if _is_link(start):
            raise WorkspaceError(f"refusing link in the build input: {entry}")
        candidates = [start] if start.is_file() else None
        if candidates is None:
            candidates = []
            for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
                here = Path(dirpath)
                for name in list(dirnames):
                    if _is_link(here / name):
                        target = os.path.realpath(here / name)
                        where = (
                            "escapes the copy"
                            if not target.startswith(str(root))
                            else "inside the copy"
                        )
                        raise WorkspaceError(
                            f"refusing link ({where}): {(here / name).relative_to(root).as_posix()}"
                        )
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
                candidates.extend(here / f for f in sorted(filenames))
        for path in candidates:
            rel = PurePosixPath(path.relative_to(root).as_posix())
            if _is_link(path):
                raise WorkspaceError(f"refusing link in the build input: {rel}")
            if is_private(rel):
                continue
            files[str(rel)] = sha256_file(path)
    return files


def sync_workspace(workspace: Path, root: Path = ROOT) -> dict[str, object]:
    files = collect(root)
    workspace.mkdir(parents=True, exist_ok=True)
    manifest_path = workspace / MANIFEST
    current = manifest_path.read_text(encoding="utf-8") if manifest_path.exists() else ""
    previous: dict[str, str] = json.loads(current).get("files", {}) if current else {}
    for rel in sorted(set(previous) - set(files)):
        stale = workspace / rel
        if stale.is_file() and rel.split("/")[0] not in WORKSPACE_KEEP:
            stale.unlink()
    for rel, digest in files.items():
        target = workspace / rel
        if target.is_file() and sha256_file(target) == digest:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, target)
    record = {
        "profile": "active (allowlisted; not the full inherited tree)",
        "source": root.name,
        "files": files,
        "fingerprint": fingerprint(files),
    }
    # Every command syncs first and commands overlap (a journey's lock holder, a look at the run).
    # Rewriting the manifest in place let one command read it half written and die before it
    # started, so an unchanged manifest is left alone and a changed one is swapped in whole.
    text = json.dumps(record, indent=1, sort_keys=True) + "\n"
    if text != current:
        partial = manifest_path.with_name(f"{MANIFEST}.{os.getpid()}.tmp")
        partial.write_text(text, encoding="utf-8")
        os.replace(partial, manifest_path)
    return verify_workspace(workspace, root)


def verify_workspace(workspace: Path, root: Path = ROOT) -> dict[str, object]:
    """The workspace holds exactly the copy's current allowlisted files."""
    source = collect(root)
    recorded = json.loads((workspace / MANIFEST).read_text(encoding="utf-8"))
    mirrored = {
        rel: sha256_file(workspace / rel)
        for rel in recorded["files"]
        if (workspace / rel).is_file()
    }
    if source != mirrored or recorded["files"] != source:
        missing = sorted(set(source) - set(mirrored))
        changed = sorted(r for r in set(source) & set(mirrored) if source[r] != mirrored[r])
        raise WorkspaceError(
            f"workspace differs from the copy: {len(missing)} missing, {len(changed)} changed"
        )
    return {"files": len(source), "fingerprint": fingerprint(source), "verified": True}


def scrubbed_env(workspace: Path, *, offline: bool) -> dict[str, str]:
    """Only what the tools need. Inherited service settings never pass."""
    keep = (
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "LOCALAPPDATA",
        "APPDATA",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "HOME",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
    )
    env = {k: os.environ[k] for k in keep if k in os.environ}
    uv = shutil.which("uv")
    venv_bin = workspace / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    system = (
        [os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")]
        if os.name == "nt"
        else ["/usr/bin", "/bin"]
    )
    env["PATH"] = os.pathsep.join([str(venv_bin), *([str(Path(uv).parent)] if uv else []), *system])
    env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        UV_NO_CONFIG="1",
        UV_PYTHON=PYTHON_VERSION,
        UV_DEFAULT_INDEX=INDEX,
        NO_COLOR="1",
    )
    if offline:
        env["UV_OFFLINE"] = "1"
    return env


def run(cmd: list[str], *, cwd: Path, env: dict[str, str], label: str) -> int:
    print(f"\n== {label}", flush=True)
    result = subprocess.run(cmd, cwd=cwd, env=env, check=False)  # noqa: S603 - fixed argument lists
    print(f"== {label}: exit {result.returncode}", flush=True)
    return result.returncode


def uv_cmd() -> str:
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv is required (tested with 0.11.19); see README 'Builds'.")
    return uv


def venv_python(workspace: Path) -> Path:
    return workspace / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def cmd_workspace(args: argparse.Namespace) -> int:
    print(json.dumps(sync_workspace(args.workspace), indent=1))
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    ws = args.workspace
    print(json.dumps(sync_workspace(ws), indent=1))
    if args.cold and (ws / ".venv").exists():
        shutil.rmtree(ws / ".venv")
        print("removed the workspace environment for a cold install")
    env = scrubbed_env(ws, offline=args.offline)
    code = run(
        [
            uv_cmd(),
            "sync",
            "--frozen",
            "--no-install-project",
            "--all-groups",
            "--python",
            PYTHON_VERSION,
        ],
        cwd=ws,
        env=env,
        label="uv sync --frozen",
    )
    if code == 0:
        lock = hashlib.sha256((ws / "uv.lock").read_bytes()).hexdigest()
        freeze = subprocess.run(  # noqa: S603
            [uv_cmd(), "pip", "freeze", "--python", str(venv_python(ws))],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        print(
            json.dumps(
                {
                    "uv_lock_sha256": lock,
                    "installed": len(freeze.split()),
                    "freeze_sha256": hashlib.sha256(freeze.encode()).hexdigest(),
                },
                indent=1,
            )
        )
        # Fetches the pinned build backend once, so later package builds run offline.
        code = cmd_package(args, quiet=True, offline=args.offline)
    return code


def _ready(ws: Path) -> None:
    if not venv_python(ws).exists():
        raise SystemExit("no workspace environment: run `install` first")
    sync_workspace(ws)


def cmd_check(args: argparse.Namespace) -> int:
    ws = args.workspace
    _ready(ws)
    env = scrubbed_env(ws, offline=True)
    py = str(venv_python(ws))
    steps = [
        ("lock matches pyproject", [uv_cmd(), "lock", "--check"]),
        ("ruff", [py, "-m", "ruff", "check", "--no-cache", *ACTIVE_PATHS]),
        ("black", [py, "-m", "black", "--check", "--quiet", *ACTIVE_PATHS]),
        (
            "mypy (strict, supported runtime)",
            [
                py,
                "-m",
                "mypy",
                "--strict",
                "--no-incremental",
                "app/datamatic",
                "preview_datamatic",
            ],
        ),
        (
            "compile (whole app tree, syntax only)",
            [
                py,
                "-m",
                "compileall",
                "-q",
                "app",
                "preview_datamatic",
                "tests_datamatic",
                "scripts",
            ],
        ),
        (
            "tests_datamatic",
            [
                py,
                "-m",
                "pytest",
                "-o",
                "addopts=",
                "-p",
                "no:cacheprovider",
                "-q",
                "tests_datamatic",
            ],
        ),
        (
            "contract",
            [
                py,
                "-m",
                "app.datamatic.contract",
                "check",
                "--pinned",
                "contracts/openapi/datamatic-api.json",
            ],
        ),
        *(
            (
                f"contract against the approved {version} release",
                [py, "-m", "app.datamatic.contract", "compat", "--baseline", path],
            )
            for version, path in APPROVED_CONTRACTS.items()
        ),
        (
            "preview contract (DM-03 harness)",
            [
                py,
                "-m",
                "preview_datamatic.contract",
                "check",
                "--pinned",
                PREVIEW_CONTRACT,
            ],
        ),
    ]
    results = {label: run(cmd, cwd=ws, env=env, label=label) for label, cmd in steps}
    results["package"] = cmd_package(args, quiet=True)
    print(
        "\n"
        + json.dumps(
            {"results": results, "passed": all(v == 0 for v in results.values())}, indent=1
        )
    )
    return 0 if all(v == 0 for v in results.values()) else 1


def cmd_lock(args: argparse.Namespace) -> int:
    """Setup only: resolve uv.lock in the workspace (PyPI, declared packages) and copy it back."""
    ws = args.workspace
    sync_workspace(ws)
    env = scrubbed_env(ws, offline=False)
    code = run([uv_cmd(), "lock"], cwd=ws, env=env, label="uv lock (PyPI, setup only)")
    if code == 0:
        shutil.copyfile(ws / "uv.lock", ROOT / "uv.lock")
        print(f"uv.lock sha256={sha256_file(ROOT / 'uv.lock')} copied into the copy")
        sync_workspace(ws)
    return code


def cmd_stack(args: argparse.Namespace) -> int:
    # Images and Compose files are read from the workspace: bring it up to date first.
    _ready(args.workspace)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import datamatic_stack

    return int(datamatic_stack.main(args.stack_args, workspace=args.workspace, copy_root=ROOT))


def cmd_contract(args: argparse.Namespace) -> int:
    ws = args.workspace
    _ready(ws)
    env = scrubbed_env(ws, offline=True)
    py = str(venv_python(ws))
    module, pinned = (
        ("preview_datamatic.contract", PREVIEW_CONTRACT)
        if args.preview
        else ("app.datamatic.contract", "contracts/openapi/datamatic-api.json")
    )
    name = PurePosixPath(pinned).name
    if not args.write:
        return run(
            [py, "-m", module, "check", "--pinned", pinned],
            cwd=ws,
            env=env,
            label=f"contract check ({name})",
        )
    out = ws / "dist" / "contract" / name
    code = run(
        [py, "-m", module, "export", "--out", str(out), "--pinned", pinned],
        cwd=ws,
        env=env,
        label=f"contract export ({name})",
    )
    if code == 0:
        target = ROOT / "contracts" / "openapi"
        target.mkdir(parents=True, exist_ok=True)
        for file in (name, f"{name}.sha256"):
            shutil.copyfile(out.parent / file, target / file)
        print(f"pinned {name} into contracts/openapi/")
    return code


def cmd_coverage(args: argparse.Namespace) -> int:
    """Active coverage: the active suite over the active code, never the inherited tree."""
    ws = args.workspace
    _ready(ws)
    env = scrubbed_env(ws, offline=True)
    py = str(venv_python(ws))
    out = ws / "dist" / "coverage"
    out.mkdir(parents=True, exist_ok=True)
    data = str(out / ".coverage")
    source = "app/datamatic,preview_datamatic"
    code = run(
        [
            py,
            "-m",
            "coverage",
            "run",
            f"--data-file={data}",
            "--branch",
            f"--source={source}",
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "-q",
            "tests_datamatic",
        ],
        cwd=ws,
        env=env,
        label="tests_datamatic under coverage",
    )
    report = run(
        [py, "-m", "coverage", "report", f"--data-file={data}", "--skip-empty"],
        cwd=ws,
        env=env,
        label="active coverage report",
    )
    run(
        [py, "-m", "coverage", "json", f"--data-file={data}", "-o", str(out / "coverage.json")],
        cwd=ws,
        env=env,
        label="active coverage json",
    )
    return code or report


def cmd_preview_serve(args: argparse.Namespace) -> int:
    """The DM-03 preview harness: synthetic data, standalone mode, loopback only."""
    ws = args.workspace
    _ready(ws)
    if args.host not in LOOPBACK_HOSTS:
        raise SystemExit("the preview harness listens on loopback only")
    env = scrubbed_env(ws, offline=True)  # nothing from the caller, not even DATAMATIC_*
    cmd = [
        str(venv_python(ws)),
        "-E",
        "-s",
        "-X",
        "utf8",
        "-m",
        "uvicorn",
        "preview_datamatic.app:create_preview_app",
        "--factory",
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--no-access-log",
        "--no-server-header",
        "--log-level",
        "info",
    ]
    print(
        f"starting the DM-03 preview harness (synthetic data) on {args.host}:{args.port}",
        flush=True,
    )
    return subprocess.run(cmd, cwd=ws, env=env, check=False).returncode  # noqa: S603


def cmd_package(args: argparse.Namespace, quiet: bool = False, offline: bool = True) -> int:
    ws = args.workspace
    _ready(ws)
    dist = ws / "dist" / "package"
    # Build output only: a stale egg-info manifest would add files the selection excludes.
    for stale in [dist, ws / "build", *ws.glob("*.egg-info")]:
        if stale.exists():
            shutil.rmtree(stale)
    env = scrubbed_env(ws, offline=offline)
    code = run(
        [uv_cmd(), "build", "--no-config", "--out-dir", str(dist)],
        cwd=ws,
        env=env,
        label="package build",
    )
    if code != 0:
        return code
    problems: list[str] = []
    for artifact in sorted(dist.iterdir()):
        if artifact.suffix == ".whl":
            members = zipfile.ZipFile(artifact).namelist()
            unexpected = [
                m for m in members if not (m.startswith(WHEEL_PREFIXES) or ".dist-info/" in m)
            ]
        elif artifact.name.endswith(".tar.gz"):
            import tarfile

            with tarfile.open(artifact) as tar:
                members = [m.split("/", 1)[1] if "/" in m else m for m in tar.getnames()]
            top_level = {"pyproject.toml", "PKG-INFO", "setup.cfg", "README.md"}
            prefixes = (*WHEEL_PREFIXES, "datamatic_backend.egg-info/")
            members = [m for m in members if m and m != artifact.name.removesuffix(".tar.gz")]
            unexpected = [
                m
                for m in members
                if m not in top_level
                and not m.startswith(prefixes)
                and m not in {"app", "app/datamatic", "datamatic_backend.egg-info"}
            ]
        else:
            continue
        private = [m for m in members if is_private(PurePosixPath(m))]
        print(
            f"{artifact.name}: {len(members)} members, unexpected={unexpected}, private={private}"
        )
        if not quiet:
            print("\n".join(f"  {m}" for m in members))
        problems += unexpected + private
    return 1 if problems else 0


def cmd_start(args: argparse.Namespace) -> int:
    ws = args.workspace
    _ready(ws)
    env = scrubbed_env(ws, offline=True)
    # A deliberate Datamatic setting passes through; nothing else from the caller does.
    env.update({k: v for k, v in os.environ.items() if k.startswith("DATAMATIC_")})
    if args.env_file:
        env["DATAMATIC_SETTINGS_FILE"] = str(Path(args.env_file).resolve())
    # --egress-log is for paired smoke tests: the same server under the test network guard,
    # which refuses and records every connection attempt the API process makes.
    serve = (
        ["tests_datamatic.guarded_serve", str(Path(args.egress_log).resolve())]
        if args.egress_log
        else ["uvicorn"]
    )
    cmd = [
        str(venv_python(ws)),
        "-E",
        "-s",
        "-X",
        "utf8",
        "-m",
        *serve,
        "app.datamatic.factory:create_app",
        "--factory",
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--no-access-log",
        "--no-server-header",
        "--log-level",
        "info",
    ]
    mode = " under the network guard (smoke test)" if args.egress_log else ""
    print(
        f"starting datamatic-api on {args.host}:{args.port} from the build workspace{mode}",
        flush=True,
    )
    return subprocess.run(cmd, cwd=ws, env=env, check=False).returncode  # noqa: S603


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts/datamatic.py", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("workspace")
    install = sub.add_parser("install")
    install.add_argument(
        "--cold", action="store_true", help="empty the workspace environment first"
    )
    install.add_argument("--offline", action="store_true", help="use only the local uv cache")
    sub.add_parser("check")
    contract = sub.add_parser("contract")
    contract.add_argument("--write", action="store_true")
    contract.add_argument("--preview", action="store_true", help="the DM-03 preview contract")
    sub.add_parser("coverage")
    preview = sub.add_parser("preview-serve", help="DM-03 preview harness, loopback only")
    preview.add_argument("--host", default="127.0.0.1")
    preview.add_argument("--port", type=int, required=True)
    sub.add_parser("package")
    start = sub.add_parser("start")
    start.add_argument("--host", default="127.0.0.1")
    start.add_argument("--port", type=int, default=8100)
    start.add_argument("--env-file", help="explicit settings file (DATAMATIC_* names only)")
    start.add_argument(
        "--egress-log",
        help="smoke tests only: run under the network guard and log every connection attempt",
    )
    sub.add_parser("lock")
    stack = sub.add_parser("stack", help="DM-02 local data stack (see scripts/datamatic_stack.py)")
    stack.add_argument("stack_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    args.workspace = args.workspace.resolve()
    if args.workspace == ROOT or ROOT in args.workspace.parents:
        raise SystemExit("the build workspace must be outside the copy")
    handlers = {
        "workspace": cmd_workspace,
        "install": cmd_install,
        "check": cmd_check,
        "contract": cmd_contract,
        "package": cmd_package,
        "start": cmd_start,
        "lock": cmd_lock,
        "stack": cmd_stack,
        "coverage": cmd_coverage,
        "preview-serve": cmd_preview_serve,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
