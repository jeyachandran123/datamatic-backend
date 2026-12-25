"""DM-00: Datamatic's configuration and runtime names cannot resolve to another product's.

Synthetic markers stand in for inherited settings; no real service is contacted.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from app.config import ENV_FILE, Settings

BACKEND_ROOT = Path(__file__).resolve().parents[2]
SIBLING_FRONTEND = BACKEND_ROOT.parent / "datamatic-frontend"
LEGACY = re.compile(r"atlas|unity\s?works|vercel\.app|192\.168\.|ai[_-]coding[_-]assistant", re.I)


def default(field: str):
    return Settings.model_fields[field].default


# ── Configuration ────────────────────────────────────────────────────────────


def test_only_the_datamatic_env_file_is_read() -> None:
    assert ENV_FILE == ".env.datamatic"
    assert Settings.model_config["env_file"] == ".env.datamatic"


def test_an_inherited_dotenv_is_inert_and_the_datamatic_one_is_read(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CHROMA_HOST", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("CHROMA_HOST=legacy-marker.invalid\n", encoding="utf-8")
    assert Settings().chroma_host == "localhost"
    (tmp_path / ".env.datamatic").write_text(
        "CHROMA_HOST=datamatic-marker.invalid\n", encoding="utf-8"
    )
    assert Settings().chroma_host == "datamatic-marker.invalid"


def test_local_defaults_are_dedicated_and_loopback_only() -> None:
    assert default("db_name") == "datamatic_dev"
    assert (
        default("app_port"),
        default("db_port"),
        default("redis_port"),
        default("chroma_port"),
    ) == (
        8100,
        5433,
        6380,
        8002,
    )
    for host_field in ("db_host", "redis_host", "chroma_host"):
        assert default(host_field) == "localhost"
    for url_field in ("ollama_host", "ollama_base_url", "backend_public_url", "frontend_url"):
        assert re.match(r"^http://(localhost|127\.0\.0\.1):\d+$", default(url_field)), url_field
    assert default("cors_origins") == "http://localhost:3100,http://127.0.0.1:3100"


def test_no_default_names_another_product_or_live_host() -> None:
    for name, field in Settings.model_fields.items():
        if name.startswith("unityworks_") or name in {
            "document_vlm_provider",
            "dip_llm_provider",
            "vision_provider",
        }:
            continue  # the self-hosted UnityWorks VLM is a separately named external provider
        value = field.default
        if isinstance(value, str):
            assert not LEGACY.search(value), (name, value)
    assert default("default_org_name") == "Datamatic" and default("default_org_slug") == "datamatic"
    assert default("email_sender_name") == "Datamatic"
    assert default("dip_sandbox_image") == "datamatic-backend:latest"


def test_external_services_are_off_without_datamatic_credentials() -> None:
    blank = Settings(_env_file=None)
    assert blank.otel_exporter_otlp_endpoint == ""
    assert blank.firebase_service_account_path == ""
    assert blank.unityworks_base_url == ""
    assert blank.firebase_storage_bucket == "" and blank.aws_s3_bucket == ""
    for secret in (
        "nvidia_api_key",
        "gemini_api_key",
        "brevo_api_key",
        "you_api_key",
        "unityworks_api_key",
    ):
        assert getattr(blank, secret).get_secret_value() == "", secret


def test_firebase_admin_never_loads_an_implicit_credential(monkeypatch) -> None:
    import app.firebase_admin as fa
    from app.config import get_settings

    monkeypatch.setattr(fa, "_firebase_initialized", False)
    monkeypatch.setattr(get_settings(), "firebase_service_account_path", "")
    with pytest.raises(FileNotFoundError, match="FIREBASE_SERVICE_ACCOUNT_PATH"):
        fa.initialize_firebase()
    assert fa._firebase_initialized is False


# ── Runtime namespaces ───────────────────────────────────────────────────────


def test_namespaces_follow_the_environment() -> None:
    dev = Settings(_env_file=None, app_env="development")
    test = Settings(_env_file=None, app_env="test")
    prod = Settings(_env_file=None, app_env="production", secret_key="x" * 32)
    assert (dev.redis_namespace, test.redis_namespace, prod.redis_namespace) == (
        "datamatic:dev:",
        "datamatic:test:",
        "datamatic:prod:",
    )
    assert dev.vector_collection_prefix == "datamatic_dev_"
    assert dev.storage_namespace == "datamatic/dev"


def test_every_redis_key_and_queue_is_namespaced() -> None:
    from app.config import get_settings
    from app.document_platform.processing.queue import PROCESSING_QUEUE
    from app.document_platform.processing.retry import DEAD_LETTER_QUEUE
    from app.document_platform.semantic.queue import EMBEDDING_DEAD_LETTER_QUEUE, EMBEDDING_QUEUE
    from app.redis_client import INDEX_QUEUE
    from app.shared.namespace import redis_key
    from app.web_search.budget import _key

    ns = get_settings().redis_namespace
    assert ns.startswith("datamatic:")
    for name in (
        PROCESSING_QUEUE,
        DEAD_LETTER_QUEUE,
        EMBEDDING_QUEUE,
        EMBEDDING_DEAD_LETTER_QUEUE,
        INDEX_QUEUE,
        _key("2026-12-22"),
        redis_key("refresh:t"),
    ):
        assert name.startswith(ns), name


def test_no_bare_redis_key_literals_remain_in_app_code() -> None:
    key = re.compile(
        r'(redis_key\(\s*)?\bf?"(queue|session|refresh|ratelimit|signup|ltmem|docs|vision|index):'
    )
    offenders = [
        f"{p.relative_to(BACKEND_ROOT)}: {m.group(0)}"
        for p in (BACKEND_ROOT / "app").rglob("*.py")
        if "vision_os" not in p.parts
        for m in key.finditer(p.read_text(encoding="utf-8"))
        if m.group(1) is None
    ]
    assert offenders == []


def test_vector_collections_are_namespaced_and_fit_chroma_limits() -> None:
    from app.document_platform.semantic.vector_store import collection_name_for
    from app.vector_store.base import VectorStore

    uid = "0132f57f-8cf5-4e4a-92b7-f71014feb4a0"
    names = [
        VectorStore.code_collection(uid),
        VectorStore.docs_collection(uid),
        VectorStore.memory_collection(uid),
        collection_name_for(uid),
    ]
    for name in names:
        assert name.startswith("datamatic_"), name
        assert len(name) <= 63 and re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9._-]*[a-zA-Z0-9]", name
        ), name


def test_cloud_object_keys_are_namespaced(monkeypatch) -> None:
    from app.config import get_settings
    from app.storage import factory
    from app.storage.s3 import S3BlobStorage

    monkeypatch.setattr(get_settings(), "storage_backend", "s3")
    monkeypatch.setattr(get_settings(), "aws_s3_bucket", "synthetic-bucket")
    factory.reset_blob_storage()
    try:
        storage = factory.get_blob_storage("document_uploads")
        assert isinstance(storage, S3BlobStorage)
        assert (
            storage._object_key("a/b.pdf")
            == f"{get_settings().storage_namespace}/document_uploads/a/b.pdf"
        )
    finally:
        factory.reset_blob_storage()


# ── Delivery configuration ───────────────────────────────────────────────────


def test_compose_stack_is_datamatic_only() -> None:
    compose = yaml.safe_load((BACKEND_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["name"] == "datamatic"
    shared_ports = {
        "5432",
        "6379",
        "8000",
        "8001",
        "9090",
        "3000",
        "3001",
        "16686",
        "4317",
        "4318",
        "11434",
    }
    for name, svc in compose["services"].items():
        assert svc["container_name"].startswith("datamatic-"), name
        assert svc.get("networks") == ["datamatic_net"], name
        if "image" in svc and "build" in svc:
            assert svc["image"] == "datamatic-backend:latest", name
        if "env_file" in svc:
            assert svc["env_file"] == ".env.datamatic", name
        for port in svc.get("ports", []):
            assert port.split(":")[0] not in shared_ports, (name, port)
        for mount in svc.get("volumes", []):
            assert "service-account" not in mount and "Users" not in mount, (name, mount)
    assert all(v["name"].startswith("datamatic_") for v in compose["volumes"].values())
    assert list(compose["networks"]) == ["datamatic_net"]


def test_env_example_is_sanitised() -> None:
    text = (BACKEND_ROOT / ".env.example").read_text(encoding="utf-8")
    values = dict(
        line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#")
    )
    assert values["SECRET_KEY"] == "replace-with-a-new-random-value"
    assert values["DB_NAME"] == "datamatic_dev"
    assert values["FIREBASE_SERVICE_ACCOUNT_PATH"] == ""
    for key, value in values.items():
        if key.startswith("UNITYWORKS_") or key == "DOCUMENT_VLM_PROVIDER":
            continue
        assert not LEGACY.search(value), key


@pytest.mark.skipif(
    not (SIBLING_FRONTEND / "lib" / "server" / "session-config.ts").exists(),
    reason="datamatic-frontend is not a sibling checkout here",
)
def test_contract_with_datamatic_frontend() -> None:
    import json

    session = (SIBLING_FRONTEND / "lib" / "server" / "session-config.ts").read_text(
        encoding="utf-8"
    )
    assert 'REFRESH_COOKIE_NAME = "datamatic_refresh_token"' in session
    port = re.search(r'DEFAULT_BACKEND_URL = "http://127\.0\.0\.1:(\d+)"', session).group(1)
    assert int(port) == default("app_port")
    assert "process.env.DATAMATIC_BACKEND_URL" in session and "ATLAS" not in session
    package = json.loads((SIBLING_FRONTEND / "package.json").read_text(encoding="utf-8"))
    assert package["name"] == "datamatic-frontend"
    dev_port = re.search(r"-p (\d+)", package["scripts"]["dev"]).group(1)
    assert f"http://localhost:{dev_port}" in default("cors_origins").split(",")
    assert default("frontend_url") == f"http://localhost:{dev_port}"


def test_inherited_destructive_db_script_stays_disabled() -> None:
    script = (BACKEND_ROOT / "fix-postgres.ps1").read_text(encoding="utf-8")
    assert script.index("exit 1") < script.index("docker ")


def test_alembic_ini_carries_no_database_name() -> None:
    ini = (BACKEND_ROOT / "alembic.ini").read_text(encoding="utf-8")
    assert "sqlalchemy.url = driver://user:pass@localhost/dbname" in ini
    assert not LEGACY.search(ini)
