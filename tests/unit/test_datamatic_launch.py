"""DM-00A: what each Datamatic launch path actually reads and contacts.

Every value here is a synthetic marker. No real dotenv file, credential, service or
network is touched: subprocesses get a cleared environment and a temporary cwd, and
connections are intercepted before any socket leaves the process.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

BACKEND_ROOT = Path(__file__).resolve().parents[2]
SIBLING_FRONTEND = BACKEND_ROOT.parent / "datamatic-frontend"

# ── Settings loader: which file is read, which value is selected ─────────────

_PROBE = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
opened = set()
def _hook(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        name = os.path.basename(os.fsdecode(args[0]))
        if name.startswith(".env"):
            opened.add(name)
sys.addaudithook(_hook)
try:
    from app.config import Settings  # the module builds its settings at import time
    s = Settings()
    out = {"ok": True, "db_name": s.db_name, "app_port": s.app_port, "db_port": s.db_port,
           "ollama_host": s.ollama_host, "ollama_base_url": s.ollama_base_url}
except Exception as exc:
    out = {"ok": False, "error": type(exc).__name__}
out["opened"] = sorted(opened)
print(json.dumps(out))
"""

#: The previous product's shared names, carrying markers, as an inherited file would.
INHERITED_FILE = (
    "DB_NAME=legacy_marker_db\nAPP_PORT=18001\nDB_PORT=18002\n"
    "OLLAMA_HOST=http://legacy-marker.invalid:11434\nOLLAMA_BASE_URL=http://legacy-marker.invalid:11434\n"
)
DATAMATIC_FILE = (
    "DB_NAME=datamatic_marker_db\nAPP_PORT=18100\nDB_PORT=18433\n"
    "DATAMATIC_OLLAMA_HOST=http://127.0.0.1:18435\nDATAMATIC_OLLAMA_BASE_URL=http://127.0.0.1:18436\n"
)


def probe(tmp_path: Path, files: dict[str, str], process_env: dict[str, str] | None = None) -> dict:
    """Run Settings() in a fresh interpreter: cleared environment, cwd holding only `files`."""
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
    env.update(process_env or {})
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed probe, synthetic env
        [sys.executable, "-I", "-c", _PROBE, str(BACKEND_ROOT)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


DEFAULTS = {
    "db_name": "datamatic_dev",
    "app_port": 8100,
    "db_port": 5433,
    "ollama_host": "http://localhost:11435",
    "ollama_base_url": "http://localhost:11435",
}
INHERITED = {
    ".env": INHERITED_FILE,
    ".env.local": INHERITED_FILE,
    ".env.production": INHERITED_FILE,
}


def selected(result: dict) -> dict:
    return {k: result[k] for k in DEFAULTS}


def test_no_settings_selects_datamatic_defaults_and_reads_no_file(tmp_path) -> None:
    result = probe(tmp_path, {})
    assert result["ok"] and result["opened"] == []
    assert selected(result) == DEFAULTS


def test_inherited_dotenv_files_are_never_opened(tmp_path) -> None:
    result = probe(tmp_path, INHERITED)
    assert result["ok"] and result["opened"] == []
    assert selected(result) == DEFAULTS


def test_the_datamatic_file_is_the_only_one_read(tmp_path) -> None:
    result = probe(tmp_path, {**INHERITED, ".env.datamatic": DATAMATIC_FILE})
    assert result["ok"] and result["opened"] == [".env.datamatic"]
    assert selected(result) == {
        "db_name": "datamatic_marker_db",
        "app_port": 18100,
        "db_port": 18433,
        "ollama_host": "http://127.0.0.1:18435",
        "ollama_base_url": "http://127.0.0.1:18436",
    }


def test_machine_wide_ollama_host_is_ignored(tmp_path) -> None:
    # The Ollama installer's own variables, as a Windows service sets them.
    inherited = {
        "OLLAMA_HOST": "0.0.0.0:11434",
        "OLLAMA_BASE_URL": "http://legacy-marker.invalid:11434",
    }
    assert selected(probe(tmp_path, {}, inherited))["ollama_host"] == "http://localhost:11435"
    with_file = probe(tmp_path, {".env.datamatic": DATAMATIC_FILE}, inherited)
    assert with_file["ollama_host"] == "http://127.0.0.1:18435"
    assert with_file["ollama_base_url"] == "http://127.0.0.1:18436"


def test_a_process_variable_outranks_the_datamatic_file(tmp_path) -> None:
    """Documented precedence: an explicitly exported setting wins over .env.datamatic."""
    result = probe(tmp_path, {".env.datamatic": DATAMATIC_FILE}, {"DB_NAME": "process_marker_db"})
    assert result["db_name"] == "process_marker_db" and result["app_port"] == 18100


@pytest.mark.parametrize("where", ["process", "file"])
def test_the_inherited_database_name_fails_closed(tmp_path, where) -> None:
    legacy = "ai_coding_assistant"
    if where == "process":
        result = probe(tmp_path, {}, {"DB_NAME": legacy})
    else:
        result = probe(tmp_path, {".env.datamatic": f"DB_NAME={legacy}\n"})
    assert result == {"ok": False, "error": "ValidationError", "opened": result["opened"]}


# ── Startup: what the API contacts with the selected settings ────────────────


def _loopback(host: str) -> str:
    return "loopback" if host in {"localhost", "127.0.0.1", "::1"} else host


def test_startup_contacts_only_the_selected_datamatic_services(monkeypatch) -> None:
    from app.config import get_settings

    cfg = get_settings()
    ollama = re.match(r"https?://([^:/]+):(\d+)", cfg.ollama_host)
    assert ollama
    expected = {
        (_loopback(cfg.db_host), cfg.db_port),
        (_loopback(cfg.redis_host), cfg.redis_port),
        (_loopback(cfg.chroma_host), cfg.chroma_port),
        (_loopback(ollama.group(1)), int(ollama.group(2))),
    }
    attempts: list[tuple[str, int]] = []

    async def intercepted_create_connection(self, protocol_factory, host=None, port=None, *a, **kw):
        attempts.append((_loopback(str(host)), int(port)))
        raise ConnectionRefusedError("DM-00A: intercepted")

    real_connect = socket.socket.connect

    def intercepted_connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append((_loopback(str(address[0])), int(address[1])))
            raise ConnectionRefusedError("DM-00A: intercepted")
        return real_connect(self, address)

    from app.main import app

    async def start_and_stop() -> None:
        async with app.router.lifespan_context(app):
            pass

    loop = asyncio.new_event_loop()  # before interception: its self-pipe is a loopback socketpair
    monkeypatch.setattr(
        asyncio.base_events.BaseEventLoop, "create_connection", intercepted_create_connection
    )
    monkeypatch.setattr(socket.socket, "connect", intercepted_connect)
    try:
        loop.run_until_complete(asyncio.wait_for(start_and_stop(), timeout=90))
    finally:
        monkeypatch.undo()
        loop.close()

    assert attempts, "startup made no connection attempt at all; interception is not working"
    assert set(attempts) <= expected, sorted(set(attempts) - expected)
    if not os.environ.get("DATAMATIC_OLLAMA_HOST"):
        assert ("loopback", 11434) not in attempts and cfg.ollama_host == "http://localhost:11435"


# ── Compose: interpolation and service wiring ─────────────────────────────────


def test_compose_interpolates_only_datamatic_names_and_requires_the_password() -> None:
    text = (BACKEND_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    refs = re.findall(r"\$\{([A-Z0-9_]+)([^}]*)\}", text)
    assert refs and {name for name, _ in refs} <= {
        "DATAMATIC_DB_NAME",
        "DATAMATIC_DB_USER",
        "DATAMATIC_DB_PASSWORD",
    }
    for name, rest in refs:
        if name == "DATAMATIC_DB_PASSWORD":
            assert rest.startswith(":?"), "the database password must be required, never defaulted"
    assert "host.docker.internal" not in text


def test_compose_points_every_service_at_datamatics_own_ollama() -> None:
    compose = yaml.safe_load((BACKEND_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert services["ollama"]["container_name"] == "datamatic-ollama"
    wired = 0
    for name, svc in services.items():
        for key, value in (svc.get("environment") or {}).items():
            if "OLLAMA" in key and ("HOST" in key or "BASE_URL" in key):
                assert key.startswith("DATAMATIC_"), (name, key)
                assert value == "http://ollama:11434", (name, key)
                wired += 1
            if key in {"DB_NAME", "DB_USER", "DB_PASSWORD"}:
                assert str(value).startswith("${DATAMATIC_"), (name, key)
    assert wired >= 2


# ── Exclusions: version control, Docker build context ────────────────────────

#: Synthetic path names in the shape of the inherited private material. Never opened.
PRIVATE = [
    ".env",
    ".env.production",
    ".env.local",
    ".env.datamatic",
    "firebase-service-account.json",
    "config/x-service-account.json",
    "data/document_uploads/a.pdf",
    "data/vision_uploads/a.jpg",
    "data/_e2e/run.json",
    "datasets/kitchen-01/frame.jpg",
    "models/detector.onnx",
    "venv/Lib/x.py",
    ".venv/x.py",
    ".dm-private/DM-00A/evidence.json",
    "keys/server.pem",
    "server.key",
    ".coverage",
    "app/__pycache__/main.cpython-311.pyc",
    "test_api.py",
]
#: Docker additionally keeps the inactive legacy page out of the image context.
DOCKER_ONLY = ["www.html"]
NEEDED = [
    "app/main.py",
    "app/vision_os/adapters/models/__init__.py",
    "pyproject.toml",
    "alembic.ini",
    "requirements.txt",
    "tests/unit/test_datamatic_launch.py",
    ".env.example",
]


def _docker_regex(pattern: str) -> re.Pattern[str]:
    """Docker's .dockerignore matching (moby/patternmatcher), emulated: root-relative, `**` crosses '/'."""
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif c == "*":
            out, i = out + "[^/]*", i + 1
        elif c == "?":
            out, i = out + "[^/]", i + 1
        elif c == "[":
            j = pattern.index("]", i)
            out, i = out + pattern[i : j + 1], j + 1
        else:
            out, i = out + re.escape(c), i + 1
    return re.compile(out + "$")


def docker_excludes(lines: list[str], path: str) -> bool:
    rules = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        rules.append((negate, _docker_regex(line.lstrip("!").strip().lstrip("/"))))
    parts = path.split("/")
    candidates = [
        "/".join(parts[: n + 1]) for n in range(len(parts))
    ]  # a parent match excludes children
    excluded = False
    for negate, rx in rules:
        if any(rx.match(c) for c in candidates):
            excluded = not negate
    return excluded


def test_the_docker_build_context_excludes_private_material() -> None:
    lines = (BACKEND_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    leaked = [p for p in PRIVATE + DOCKER_ONLY if not docker_excludes(lines, p)]
    assert leaked == []
    copied = re.findall(
        r"^\s*COPY\s+(?!--from)(?:--\S+\s+)*(\S+)", (BACKEND_ROOT / "Dockerfile").read_text(), re.M
    )
    # DM-02 replaced the legacy container path: the image runs app.datamatic.factory only,
    # so the context admits what the Dockerfile copies and keeps the legacy entry points out.
    missing = [
        p
        for p in [*copied, "app/datamatic/factory.py"]
        if docker_excludes(lines, p.rstrip("/") if p != "." else p)
    ]
    assert copied and missing == []
    legacy = ["app/main.py", "app/vision_os/adapters/models/__init__.py", "requirements.txt"]
    assert [p for p in legacy if not docker_excludes(lines, p)] == []


def test_version_control_ignores_private_material_but_keeps_source() -> None:
    pathspec = pytest.importorskip("pathspec")
    spec = pathspec.GitIgnoreSpec.from_lines(
        (BACKEND_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    )
    assert [p for p in PRIVATE if not spec.match_file(p)] == []
    assert [p for p in NEEDED if spec.match_file(p)] == []


@pytest.mark.skipif(
    not (SIBLING_FRONTEND / ".gitignore").exists(),
    reason="datamatic-frontend is not a sibling here",
)
def test_frontend_version_control_ignores_every_dotenv_variant() -> None:
    pathspec = pytest.importorskip("pathspec")
    spec = pathspec.GitIgnoreSpec.from_lines(
        (SIBLING_FRONTEND / ".gitignore").read_text(encoding="utf-8").splitlines()
    )
    for p in [
        ".env",
        ".env.local",
        ".env.development",
        ".env.test",
        ".env.production",
        ".env.development.local",
        ".dm-private/DM-00A/x.png",
        "node_modules/next/package.json",
        ".next/BUILD_ID",
    ]:
        assert spec.match_file(p), p
    for p in [".env.example", "app/page.tsx", "lib/auth/providers.ts", "tests/sign-in.test.tsx"]:
        assert not spec.match_file(p), p
