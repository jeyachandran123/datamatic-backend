"""Generic settings left on a machine never select anything; Datamatic's own names do.

Every value here is a synthetic marker. No real file, host or credential is used.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.datamatic.settings import RuntimeSettings, load_settings

ROOT = Path(__file__).resolve().parent.parent

GENERIC = {
    "APP_ENV": "production",
    "ENV": "production",
    "LOG_LEVEL": "DEBUG",
    "MODULES": "database",
    "DB_HOST": "generic-marker.invalid",
    "DB_NAME": "ai_coding_assistant",
    "REDIS_HOST": "generic-marker.invalid",
    "OLLAMA_HOST": "http://generic-marker.invalid:11434",
    "ATLAS_BACKEND_URL": "http://generic-marker.invalid",
}


def test_generic_process_settings_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in GENERIC.items():
        monkeypatch.setenv(name, value)
    s = load_settings()
    assert (s.env, s.log_level, s.module_names) == ("development", "INFO", [])


def test_datamatic_process_settings_are_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in GENERIC.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DATAMATIC_ENV", "test")
    monkeypatch.setenv("DATAMATIC_LOG_LEVEL", "warning")
    s = load_settings()
    assert (s.env, s.log_level) == ("test", "WARNING")


def test_only_the_datamatic_file_is_read(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("DATAMATIC_LOG_LEVEL=ERROR\nLOG_LEVEL=ERROR\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text("DATAMATIC_LOG_LEVEL=ERROR\n", encoding="utf-8")
    (tmp_path / ".env.production").write_text("DATAMATIC_ENV=production\n", encoding="utf-8")
    assert load_settings().log_level == "INFO"
    (tmp_path / ".env.datamatic").write_text(
        "DATAMATIC_LOG_LEVEL=WARNING\nAPP_ENV=production\n", encoding="utf-8"
    )
    s = load_settings()
    assert (s.env, s.log_level) == ("development", "WARNING")


def test_a_datamatic_process_value_outranks_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env.datamatic").write_text("DATAMATIC_LOG_LEVEL=WARNING\n", encoding="utf-8")
    monkeypatch.setenv("DATAMATIC_LOG_LEVEL", "ERROR")
    assert load_settings().log_level == "ERROR"


def test_an_explicit_settings_file_replaces_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env.datamatic").write_text("DATAMATIC_LOG_LEVEL=WARNING\n", encoding="utf-8")
    chosen = tmp_path / "chosen.settings"
    chosen.write_text("DATAMATIC_LOG_LEVEL=DEBUG\n", encoding="utf-8")
    monkeypatch.setenv("DATAMATIC_SETTINGS_FILE", str(chosen))
    assert load_settings().log_level == "DEBUG"


def test_missing_configuration_uses_safe_defaults(tmp_path: Path) -> None:
    s = load_settings()
    assert (s.env, s.log_level, s.modules) == ("development", "INFO", "")


def test_invalid_configuration_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATAMATIC_ENV", "staging-marker")
    with pytest.raises(ValueError):
        load_settings()


def test_no_inherited_dotenv_file_is_ever_opened(tmp_path: Path) -> None:
    """A fresh interpreter with an audit hook: which dotenv files does startup open?"""
    for name in (".env", ".env.local", ".env.production", ".env.development"):
        (tmp_path / name).write_text("DATAMATIC_LOG_LEVEL=ERROR\n", encoding="utf-8")
    probe = textwrap.dedent(
        """
        import json, os, sys
        opened = []
        def hook(event, args):
            if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
                name = os.path.basename(os.fsdecode(args[0]))
                if name.startswith(".env"):
                    opened.append(name)
        sys.addaudithook(hook)
        sys.path.insert(0, sys.argv[1])
        from app.datamatic.factory import create_app
        app = create_app()
        print(json.dumps(sorted(set(opened))))
        """
    )
    out = subprocess.run(  # noqa: S603 - this interpreter, a fixed probe, synthetic files
        [sys.executable, "-I", "-c", probe, str(ROOT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(out.strip().splitlines()[-1]) in ([], [".env.datamatic"])


def test_generic_values_cannot_change_the_settings_model() -> None:
    fields = set(RuntimeSettings.model_fields)
    # DM-02 adds the explicit data mode, its runtime-role connection, metrics and tracing.
    assert fields == {
        "env",
        "log_level",
        "modules",
        "mode",
        "db_host",
        "db_port",
        "db_name",
        "db_user",
        "db_password_file",
        "db_pool_size",
        "readiness_interval_seconds",
        "metrics_host",
        "metrics_port",
        "tracing",
        # DM-04: company sign-in (off by default), its issuer and session limits.
        "identity",
        "oidc_issuer",
        "oidc_client_id",
        "oidc_client_secret_file",
        "oidc_authorization_endpoint",
        "oidc_token_endpoint",
        "oidc_jwks_uri",
        "oidc_ca_file",
        "oidc_redirect_uri",
        "oidc_mfa_acr",
        "oidc_max_auth_age_seconds",
        "session_idle_seconds",
        # DM-05: the credential store for connection checks ("test" refused in production).
        "credential_store",
        "session_absolute_seconds",
        "session_rotate_seconds",
        "session_grace_seconds",
        "identity_key_file",
    }
    assert RuntimeSettings.model_config["env_prefix"] == "DATAMATIC_"
