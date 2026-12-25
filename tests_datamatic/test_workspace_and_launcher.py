"""The build workspace takes only allowlisted source, refuses links, and the launcher scrubs settings."""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "datamatic_script", ROOT / "scripts" / "datamatic.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dm() -> ModuleType:
    return load_script()


def fake_copy(root: Path) -> Path:
    """A synthetic copy: wanted source next to fake private files. Contents are markers only."""
    files = {
        "app/__init__.py": "",
        "app/datamatic/factory.py": "# source\n",
        "app/vision_os/adapters/models/__init__.py": "# source dir named models\n",
        "app/.env": "FAKE=1\n",
        "app/keys/fake.pem": "fake\n",
        "app/__pycache__/x.cpython-312.pyc": "fake\n",
        "tests_datamatic/test_x.py": "# test\n",
        "contracts/openapi/datamatic-api.json": "{}\n",
        "pyproject.toml": "[project]\nname='x'\n",
        ".env": "FAKE=1\n",
        ".env.datamatic": "FAKE=1\n",
        "firebase-service-account.json": "{}\n",
        "data/fake.csv": "x\n",
        "datasets/fake.bin": "x\n",
        "models/fake.onnx": "x\n",
        "venv/pyvenv.cfg": "x\n",
        ".dm-private/x.md": "x\n",
        "www.html": "x\n",
        "test_api.py": "x\n",
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def test_only_allowlisted_non_private_source_is_collected(dm: ModuleType, tmp_path: Path) -> None:
    collected = dm.collect(fake_copy(tmp_path / "copy"))
    assert sorted(collected) == [
        "app/__init__.py",
        "app/datamatic/factory.py",
        "app/vision_os/adapters/models/__init__.py",
        "contracts/openapi/datamatic-api.json",
        "pyproject.toml",
        "tests_datamatic/test_x.py",
    ]


def _link(link: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_a_link_escaping_the_copy_is_refused(dm: ModuleType, tmp_path: Path) -> None:
    copy = fake_copy(tmp_path / "copy")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("x\n", encoding="utf-8")
    _link(copy / "app" / "escape", outside)
    with pytest.raises(SystemExit, match="escapes the copy"):
        dm.collect(copy)


def test_the_workspace_mirrors_the_latest_source_and_detects_drift(
    dm: ModuleType, tmp_path: Path
) -> None:
    copy, ws = fake_copy(tmp_path / "copy"), tmp_path / "ws"
    first = dm.sync_workspace(ws, copy)
    assert first["verified"] and first["files"] == 6
    assert not (ws / ".env").exists() and not (ws / "data").exists()
    (copy / "app" / "datamatic" / "factory.py").write_text("# changed\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="1 changed"):
        dm.verify_workspace(ws, copy)
    second = dm.sync_workspace(ws, copy)
    assert second["fingerprint"] != first["fingerprint"]
    assert (ws / "app" / "datamatic" / "factory.py").read_text(encoding="utf-8") == "# changed\n"
    (copy / "contracts" / "openapi" / "datamatic-api.json").unlink()
    dm.sync_workspace(ws, copy)
    assert not (ws / "contracts" / "openapi" / "datamatic-api.json").exists()


def test_an_overlapping_command_never_finds_a_half_written_manifest(
    dm: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DM-05R-F: `stack hold-gate` died before it started because another command was rewriting
    the manifest in place; the identity journey then waited 30 s for a gate nobody held."""
    copy, ws = fake_copy(tmp_path / "copy"), tmp_path / "ws"
    dm.sync_workspace(ws, copy)
    manifest = ws / dm.MANIFEST
    before = manifest.read_text(encoding="utf-8")
    swaps: list[bool] = []
    replace = os.replace

    def watched(src: Any, dst: Any) -> None:
        # At the moment of the swap a reader still finds the old manifest, whole.
        swaps.append(manifest.read_text(encoding="utf-8") == before)
        replace(src, dst)

    monkeypatch.setattr(dm.os, "replace", watched)
    dm.sync_workspace(ws, copy)
    assert swaps == [], "an unchanged workspace must not rewrite its manifest"
    (copy / "app" / "datamatic" / "factory.py").write_text("# changed\n", encoding="utf-8")
    dm.sync_workspace(ws, copy)
    assert swaps == [True] and manifest.read_text(encoding="utf-8") != before
    assert [p.name for p in ws.glob(f"{dm.MANIFEST}*")] == [dm.MANIFEST]


def test_the_workspace_must_be_outside_the_copy(dm: ModuleType) -> None:
    with pytest.raises(SystemExit, match="outside the copy"):
        dm.main(["--workspace", str(ROOT / "build-here"), "workspace"])


def test_the_launcher_passes_only_datamatic_settings(
    dm: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
        "OLLAMA_HOST": "http://generic-marker.invalid:11434",
        "DB_HOST": "generic-marker.invalid",
        "APP_ENV": "production",
        "PYTHONPATH": "generic-marker",
        "VIRTUAL_ENV": "generic-marker",
        "HTTP_PROXY": "http://generic-marker.invalid",
        "FIREBASE_PROJECT_ID": "generic-marker",
        "DATAMATIC_LOG_LEVEL": "WARNING",
    }.items():
        monkeypatch.setenv(name, value)
    ws = tmp_path / "ws"
    (ws / ".venv" / "Scripts").mkdir(parents=True)
    (ws / ".venv" / "bin").mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.update(cmd=cmd, **kwargs)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(dm, "_ready", lambda _ws: None)
    monkeypatch.setattr(dm.subprocess, "run", fake_run)
    assert dm.main(["--workspace", str(ws), "start", "--port", "18123"]) == 0
    env, cmd = captured["env"], captured["cmd"]
    leaked = [
        n
        for n in env
        if n.upper()
        in {
            "OLLAMA_HOST",
            "DB_HOST",
            "APP_ENV",
            "PYTHONPATH",
            "VIRTUAL_ENV",
            "HTTP_PROXY",
            "FIREBASE_PROJECT_ID",
        }
    ]
    assert leaked == [] and env["DATAMATIC_LOG_LEVEL"] == "WARNING"
    assert "generic-marker" not in " ".join(env.values())
    assert cmd[1:3] == ["-E", "-s"]
    for part in ("app.datamatic.factory:create_app", "--factory", "--no-access-log", "18123"):
        assert part in cmd
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert captured["cwd"] == ws.resolve()


def test_the_smoke_mode_runs_the_same_factory_under_the_network_guard(
    dm: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    (ws / ".venv" / "Scripts").mkdir(parents=True)
    (ws / ".venv" / "bin").mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.update(cmd=cmd, **kwargs)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(dm, "_ready", lambda _ws: None)
    monkeypatch.setattr(dm.subprocess, "run", fake_run)
    log = tmp_path / "api-attempts.jsonl"
    args = ["--workspace", str(ws), "start", "--port", "18124", "--egress-log", str(log)]
    assert dm.main(args) == 0
    cmd = captured["cmd"]
    module = cmd.index("-m") + 1
    assert cmd[module : module + 3] == [
        "tests_datamatic.guarded_serve",
        str(log.resolve()),
        "app.datamatic.factory:create_app",
    ]
    assert "uvicorn" not in cmd and "--factory" in cmd and "18124" in cmd


def test_guarded_serve_installs_the_logging_guard_before_starting_uvicorn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    import uvicorn.main  # noqa: F401 - loads the submodule, which the package name shadows

    from tests_datamatic import egress_guard, guarded_serve

    calls: list[Any] = []
    monkeypatch.setattr(egress_guard, "install", lambda log_path=None: calls.append(log_path))
    monkeypatch.setattr(sys.modules["uvicorn.main"], "main", _FakeCommand(calls))
    log = str(tmp_path / "a.jsonl")
    assert guarded_serve.main([log, "app.datamatic.factory:create_app", "--factory"]) == 0
    assert calls == [log, ["app.datamatic.factory:create_app", "--factory"]]
    assert guarded_serve.main([]) == 2


class _FakeCommand:
    def __init__(self, calls: list[Any]) -> None:
        self.calls = calls

    def main(self, *, args: list[str], prog_name: str, standalone_mode: bool) -> None:
        assert prog_name == "uvicorn" and standalone_mode is False
        self.calls.append(args)
