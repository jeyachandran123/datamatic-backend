"""Git, Docker, package and CI boundaries, checked with fake paths only. No private file is opened."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pathspec
import yaml

ROOT = Path(__file__).resolve().parent.parent

#: Fake paths that must never enter version control, an image or a package.
PRIVATE = [
    ".dm-private/DM-01/pre/pre-source.zip",
    ".env",
    ".env.local",
    ".env.production",
    ".env.datamatic",
    "app/.env.local",
    "firebase-service-account.json",
    "config/other-service-account.json",
    "infra/keys/private.pem",
    "server.key",
    "venv/Scripts/python.exe",
    ".venv/pyvenv.cfg",
    "data/document_uploads/x.pdf",
    "datasets/x.parquet",
    "models/x.onnx",
    "media/x.mp4",
    "logs/api.log",
    "app.db",
    "local.sqlite3",
    "local.sqlite",
    ".coverage",
    "coverage.xml",
    "htmlcov/index.html",
    "build/lib/app/__init__.py",
    "dist/datamatic_backend-1.0.0-py3-none-any.whl",
    "datamatic_backend.egg-info/PKG-INFO",
    ".pytest_cache/v/x",
    ".mypy_cache/3.12/x.json",
    ".ruff_cache/x",
    "app/__pycache__/factory.cpython-312.pyc",
    "test_api.py",
]
#: Source that must stay in.
NEEDED = [
    "app/datamatic/factory.py",
    "app/vision_os/adapters/models/__init__.py",
    "contracts/openapi/datamatic-api.json",
    "contracts/openapi/datamatic-api.json.sha256",
    "tests_datamatic/test_exclusions.py",
    "scripts/datamatic.py",
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    ".env.example",
]


def _docker_regex(pattern: str) -> re.Pattern[str]:
    """.dockerignore matching (moby/patternmatcher), emulated: root-relative, ``**`` crosses '/'."""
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
        if line and not line.startswith("#"):
            rules.append(
                (line.startswith("!"), _docker_regex(line.lstrip("!").strip().lstrip("/")))
            )
    parts = path.split("/")
    candidates = ["/".join(parts[: n + 1]) for n in range(len(parts))]
    excluded = False
    for negate, rx in rules:
        if any(rx.match(c) for c in candidates):
            excluded = not negate
    return excluded


def test_git_ignores_private_material_and_keeps_source() -> None:
    spec = pathspec.GitIgnoreSpec.from_lines(
        (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    )
    assert [p for p in PRIVATE if not spec.match_file(p)] == []
    assert [p for p in NEEDED if spec.match_file(p)] == []


def test_the_docker_context_excludes_private_material_and_keeps_what_the_image_copies() -> None:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert [p for p in [*PRIVATE, "www.html"] if not docker_excludes(lines, p)] == []
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    copied = re.findall(r"^\s*COPY\s+(?!--from)(?:--\S+\s+)*(\S+)", dockerfile, re.M)
    assert copied and [p for p in copied if docker_excludes(lines, p.rstrip("/"))] == []


def test_the_image_starts_the_supported_factory() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "app.datamatic.factory:create_app" in dockerfile and "--factory" in dockerfile
    assert "app.main:app" not in dockerfile


def test_the_package_selects_only_the_supported_runtime() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    setuptools = config["tool"]["setuptools"]
    # DM-02: the migrations ship with the runtime package; still nothing outside app.datamatic.
    # DM-03: app.datamatic.today (typed models and arithmetic, no data) ships; the preview
    # harness (preview_datamatic, with the synthetic fixtures) never does.
    # DM-04: app.datamatic.identity ships (no seed data, no synthetic employees).
    # DM-05A: app.datamatic.onboarding was missing from this list since DM-05 (the image copies
    # the source tree, so nothing failed); app.datamatic.workflow is new. No fixtures ship.
    assert setuptools["packages"] == [
        "app.datamatic",
        "app.datamatic.db",
        "app.datamatic.identity",
        "app.datamatic.onboarding",
        "app.datamatic.today",
        "app.datamatic.workflow",
        "app.datamatic.migrations",
        "app.datamatic.migrations.versions",
    ]
    assert setuptools["include-package-data"] is False
    # DM-04 adds Authlib (OpenID Connect, with joserfc) and httpx as a runtime dependency.
    assert sorted(d.split("==")[0] for d in config["project"]["dependencies"]) == [
        "alembic",
        "authlib",
        "fastapi",
        "httpx",
        "opentelemetry-api",
        "opentelemetry-sdk",
        "prometheus-client",
        "psycopg[binary]",
        "pydantic",
        "pydantic-settings",
        "sqlalchemy[asyncio]",
        "uvicorn",
    ]
    assert all("==" in d for d in config["project"]["dependencies"])


def test_the_supported_image_uses_the_frozen_lock_and_no_legacy_requirements() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "uv sync --frozen --no-dev" in dockerfile
    assert "requirements.txt" not in dockerfile.split("# ──", 1)[1]
    assert re.search(r"^USER 10001:10001$", dockerfile, re.M)
    # Base images are pinned by digest, and the same pins drive the stack command.
    pins = re.findall(r"^ARG (PYTHON_IMAGE|UV_IMAGE)=(\S+)$", dockerfile, re.M)
    assert len(pins) == 2 and all("@sha256:" in ref for _, ref in pins)
    stack = (ROOT / "scripts" / "datamatic_stack.py").read_text(encoding="utf-8")
    for _, ref in pins:
        name, digest = ref.split("@")
        assert f'"{name}"' in stack and f'"@{digest}"' in stack


def test_the_supported_compose_graph_is_private_and_needs_no_inherited_value() -> None:
    compose = yaml.safe_load((ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert set(services) == {
        "postgres",
        "bootstrap",
        "migrate",
        "api",
        "dbtest",
        "prometheus",
        "grafana",
    }
    assert {s for s, v in services.items() if v.get("profiles") == ["observability"]} == {
        "prometheus",
        "grafana",
    }
    for name, svc in services.items():
        assert svc["pull_policy"] == "never" and "env_file" not in svc, name
        assert "network_mode" not in svc and not svc.get("privileged"), name
        for port in svc.get("ports", []):
            assert name in {"api", "grafana"} and port.startswith("127.0.0.1:"), name
    assert "ports" not in services["postgres"] and services["postgres"]["networks"] == ["data"]
    assert services["api"]["environment"]["DATAMATIC_DB_USER"] == "datamatic_runtime"
    assert services["api"]["secrets"] == ["runtime_password"]
    assert services["api"]["environment"]["DATAMATIC_METRICS_HOST"] == "datamatic-api-metrics"
    assert all(compose["networks"][n]["internal"] for n in ("data", "scrape", "query"))
    assert not any(v.get("external") for v in compose["volumes"].values())
    text = (ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")
    for absent in ("redis", "chroma", "ollama", "requirements.txt", "docker.sock", ".env"):
        assert absent not in text.lower(), absent
    # Grafana: authenticated, no anonymous access, no phone-home or external notifications.
    grafana = services["grafana"]["environment"]
    assert grafana["GF_AUTH_ANONYMOUS_ENABLED"] == "false"
    for key in (
        "GF_ANALYTICS_REPORTING_ENABLED",
        "GF_ANALYTICS_CHECK_FOR_UPDATES",
        "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES",
        "GF_NEWS_NEWS_FEED_ENABLED",
        "GF_UNIFIED_ALERTING_ENABLED",
        "GF_SNAPSHOTS_EXTERNAL_ENABLED",
    ):
        assert grafana[key] == "false", key
    assert grafana["GF_PLUGINS_PREINSTALL_DISABLED"] == "true"
    assert "GF_SECURITY_ADMIN_PASSWORD__FILE" in grafana
    assert "GF_SECURITY_ADMIN_PASSWORD" not in grafana


def test_remote_workflows_and_uploads_stay_inactive() -> None:
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        triggers = doc.get(True, doc.get("on"))  # YAML 1.1 reads a bare `on` key as True
        names = (
            set(triggers)
            if isinstance(triggers, dict)
            else {triggers} if isinstance(triggers, str) else set(triggers)
        )
        assert names <= {"workflow_dispatch"}, workflow.name
        for job in doc.get("jobs", {}).values():
            for step in job.get("steps", []):
                if "codecov" in str(step.get("uses", "")):
                    assert str(step.get("if", "")).strip() in {
                        "false",
                        "${{ false }}",
                    }, workflow.name


def test_the_preview_harness_never_enters_the_image_or_the_package() -> None:
    """DM-03: fixtures, preview routes and the synthetic viewer stay out of what ships."""
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    harness = [
        "preview_datamatic/app.py",
        "preview_datamatic/routes.py",
        "preview_datamatic/fixtures/v1/tampines.json",
        "contracts/openapi/datamatic-preview-api.json",
    ]
    assert [p for p in harness if not docker_excludes(lines, p)] == []
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert not any("preview" in p for p in config["tool"]["setuptools"]["packages"])
    runtime = list((ROOT / "app" / "datamatic").rglob("*"))
    shipped_text = "\n".join(
        f.read_text(encoding="utf-8") for f in runtime if f.suffix in {".py", ".json", ".mako"}
    )
    for fixture_marker in ("TP-0118", "PO-1182", "MSG-3041", "Sample manager", "12480.00"):
        assert fixture_marker not in shipped_text, fixture_marker
