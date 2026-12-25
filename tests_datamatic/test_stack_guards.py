"""DM-02 stack command guards, without Docker: the effective-graph check, remote-engine
refusal, run IDs, label ownership, port choice and output sanitising. DM-03 adds the
run-credential lifecycle: removal after `down` and after a failed `up`, and the scrub of
earlier runs (manifest- or shape-confirmed files only; links, unrelated files and runs
with remaining resources are left alone)."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
ANY_INTERFACE = "0.0.0.0"  # noqa: S104 - the binding the check must refuse
#: The migrator credential the API must never be handed (a file path, not a secret).
MIGRATOR_SECRET_FILE = "/run/secrets/migrator_password"  # noqa: S105 - a path, not a value


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "datamatic_stack_under_test", ROOT / "scripts" / "datamatic_stack.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stack = _load()

GOOD: dict[str, Any] = {
    "services": {
        "postgres": {
            "pull_policy": "never",
            "networks": {"data": None},
            "volumes": [{"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql"}],
        },
        "api": {
            "pull_policy": "never",
            "networks": {"api_edge": None, "data": None, "scrape": None},
            "ports": [{"host_ip": "127.0.0.1", "published": "45001", "target": 8000}],
            "environment": {"DATAMATIC_DB_USER": "datamatic_runtime", "DATAMATIC_MODE": "data"},
            "secrets": [{"source": "runtime_password"}],
        },
        "grafana": {
            "pull_policy": "never",
            "networks": {"query": None, "grafana_edge": None},
            "ports": [{"host_ip": "127.0.0.1", "published": "45002", "target": 3000}],
        },
    },
    "networks": {
        "data": {"internal": True},
        "scrape": {"internal": True},
        "query": {"internal": True},
        "api_edge": {},
        "grafana_edge": {},
    },
    "volumes": {"pgdata": {}},
}


def _with(change: Any) -> dict[str, Any]:
    graph = copy.deepcopy(GOOD)
    change(graph)
    return graph


def test_the_reference_graph_passes() -> None:
    assert stack.check_graph(copy.deepcopy(GOOD)) == []


@pytest.mark.parametrize(
    ("label", "change", "problem"),
    [
        (
            "host networking",
            lambda g: g["services"]["api"].update(network_mode="host"),
            "api: host networking",
        ),
        (
            "privileged",
            lambda g: g["services"]["api"].update(privileged=True),
            "api: privileged",
        ),
        (
            "Docker socket mount",
            lambda g: g["services"]["api"].update(
                volumes=[{"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}]
            ),
            "api: Docker socket mount",
        ),
        (
            "a volume from outside the project",
            lambda g: g["services"]["postgres"]["volumes"].append(
                {"type": "volume", "source": "someone_elses_data", "target": "/x"}
            ),
            "postgres: volume outside the project",
        ),
        (
            "a shared (external) volume",
            lambda g: g["volumes"]["pgdata"].update(external=True),
            "volume pgdata: external (shared)",
        ),
        (
            "PostgreSQL published",
            lambda g: g["services"]["postgres"].update(
                ports=[{"host_ip": "127.0.0.1", "published": "5432", "target": 5432}]
            ),
            "postgres: publishes a port",
        ),
        (
            "a port on every interface",
            lambda g: g["services"]["api"]["ports"][0].update(host_ip=ANY_INTERFACE),
            "api: port not bound to loopback",
        ),
        (
            "pulling at startup",
            lambda g: g["services"]["grafana"].update(pull_policy="missing"),
            "grafana: may pull at startup",
        ),
        (
            "an env file",
            lambda g: g["services"]["api"].update(env_file=["../.env"]),
            "api: reads an env file",
        ),
        (
            "a non-internal data network",
            lambda g: g["networks"]["data"].update(internal=False),
            "network data: not internal",
        ),
        (
            "an external network",
            lambda g: g["networks"]["api_edge"].update(external=True),
            "network api_edge: external",
        ),
        (
            "PostgreSQL on another network",
            lambda g: g["services"]["postgres"]["networks"].update(api_edge=None),
            "postgres: not on the data network only",
        ),
        (
            "a privileged API role",
            lambda g: g["services"]["api"]["environment"].update(
                DATAMATIC_DB_USER="datamatic_migrator"
            ),
            "api: not the runtime role",
        ),
        (
            "migrator credentials for the API",
            lambda g: g["services"]["api"]["environment"].update(
                DATAMATIC_MIGRATOR_PASSWORD_FILE=MIGRATOR_SECRET_FILE
            ),
            "api: given bootstrap or migrator credentials",
        ),
        (
            "another secret for the API",
            lambda g: g["services"]["api"]["secrets"].append({"source": "bootstrap_password"}),
            "api: secrets other than the runtime password",
        ),
    ],
)
def test_the_effective_graph_check_refuses(label: str, change: Any, problem: str) -> None:
    assert problem in stack.check_graph(_with(change)), label


def test_a_remote_docker_host_is_refused_before_any_docker_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_docker(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("docker must not be called")

    monkeypatch.setenv("DOCKER_HOST", "tcp://198.51.100.7:2376")
    monkeypatch.setattr(stack, "docker", no_docker)
    with pytest.raises(stack.StackError, match="remote engine"):
        stack.preflight()


def test_a_remote_docker_context_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = {"show": "shared-remote", "inspect": "ssh://builder.example.invalid"}

    def fake(*args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 0, answers[args[1]] + "\n", "")

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(stack, "docker", fake)
    with pytest.raises(stack.StackError, match="not a local engine"):
        stack.preflight()


@pytest.mark.parametrize(
    "run",
    ["../dm02-20261222t000000-abcd", "dm02-20261222t000000-ABCD", "atlas", "dm02-x", ""],
)
def test_run_ids_are_validated(run: str, tmp_path: Path) -> None:
    with pytest.raises(stack.StackError):
        stack.run_dir(tmp_path / "backend", run)


def test_an_object_with_the_project_name_but_not_the_run_label_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = "dm02-20261222t000000-abcd"
    listing = json.dumps({"ID": "c0ffee", "Names": f"{run}-api-1"})

    def fake_docker(*args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 0, listing + "\n", "")

    monkeypatch.setattr(stack, "docker", fake_docker)
    monkeypatch.setattr(
        stack,
        "docker_json",
        lambda *_a: {stack.PROJECT_LABEL: run, stack.RUN_LABEL: "dm02-20261222t000000-ffff"},
    )
    with pytest.raises(stack.StackError, match="does not carry this run's labels"):
        stack.owned("container", run)
    monkeypatch.setattr(
        stack, "docker_json", lambda *_a: {stack.PROJECT_LABEL: run, stack.RUN_LABEL: run}
    )
    assert [o["id"] for o in stack.owned("container", run)] == ["c0ffee"]


def test_ports_are_fresh_and_never_an_inherited_one(monkeypatch: pytest.MonkeyPatch) -> None:
    candidates = iter([5432 - 40000, 1, 1, 2])  # 5432 (inherited), then 40001 twice, 40002
    monkeypatch.setattr(stack.secrets, "randbelow", lambda _n: next(candidates))
    busy = {40001}
    monkeypatch.setattr(stack, "port_is_free", lambda port: port not in busy)
    taken: set[int] = set()
    port = stack.fresh_port(taken)
    assert port == 40002 and port not in stack.INHERITED_PORTS and taken == {40002}


def test_sanitise_hides_the_home_folder_and_user_name() -> None:
    home = str(Path.home())
    text = stack.sanitise(
        f"log at {home}\\x and {home.replace(chr(92), '/')}/y by {Path.home().name}"
    )
    assert home not in text and Path.home().name not in text
    assert "<home>" in text


# ── DM-03: run credentials are removed once the run's resources are gone ─────

RUN = "dm02-20261222t000000-abcd"


def make_run(
    tmp_path: Path, run: str = RUN, *, manifest: bool = True, legacy_shape: bool = True
) -> tuple[Path, Path]:
    """A run directory as `up` leaves it. Returns (workspace, run directory)."""
    workspace = tmp_path / "datamatic-build" / "backend"
    workspace.mkdir(parents=True, exist_ok=True)
    directory = stack.run_dir(workspace, run)
    (directory / "secrets").mkdir(parents=True)
    (directory / "evidence").mkdir()
    (directory / "evidence" / "db-tests.log").write_text("synthetic evidence", encoding="utf-8")
    generated = {
        name: stack.write_secret(directory / "secrets" / name) for name in stack.SECRET_NAMES
    }
    if not legacy_shape:
        (directory / "secrets" / "runtime_password").write_text("not-generated", encoding="utf-8")
    (directory / "compose.env").write_text(
        f"DATAMATIC_RUN_ID={run}\nDATAMATIC_SECRETS_DIR={(directory / 'secrets').as_posix()}\n",
        encoding="utf-8",
    )
    state: dict[str, Any] = {"run": run, "project": run}
    if manifest:
        state["credentials"] = {"dir": "secrets", "generated": generated}
    stack.save_state(workspace, run, state)
    return workspace, directory


def no_resources(monkeypatch: pytest.MonkeyPatch, remaining: int = 0) -> None:
    monkeypatch.setattr(stack, "owned", lambda kind, run: [{"id": "x", "name": "x"}] * remaining)
    # DM-04A: `down` verifies the local engine first; these tests have no engine.
    monkeypatch.setattr(
        stack, "require_local_engine", lambda: {"context": "t", "endpoint": "npipe://t"}
    )


def test_up_records_a_manifest_of_names_and_digests_not_values(tmp_path: Path) -> None:
    workspace, directory = make_run(tmp_path)
    state = stack.load_state(workspace, RUN)
    generated = state["credentials"]["generated"]
    assert set(generated) == set(stack.SECRET_NAMES)
    for name, digest in generated.items():
        value = (directory / "secrets" / name).read_text(encoding="utf-8")
        assert value not in json.dumps(state) and len(digest) == 64


def test_down_removes_credentials_once_nothing_of_the_run_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, directory = make_run(tmp_path)
    (directory / "secrets" / "notes.txt").write_text("unrelated", encoding="utf-8")
    no_resources(monkeypatch)
    result = stack.cmd_down(workspace, RUN)
    assert result["credentials"]["removed"] == 4
    assert result["credentials"]["kept"] == ["notes.txt (not generated by this run)"]
    assert (directory / "secrets" / "notes.txt").exists()  # unrelated files stay
    assert (directory / "evidence" / "db-tests.log").exists()  # evidence stays
    assert (directory / "compose.env").exists() and (directory / "state.json").exists()
    assert stack.load_state(workspace, RUN)["credentials_removed"]["removed"] == 4


def test_down_keeps_credentials_while_resources_remain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, directory = make_run(tmp_path)
    no_resources(monkeypatch, remaining=1)
    monkeypatch.setattr(stack, "docker", lambda *a, **k: None)
    result = stack.cmd_down(workspace, RUN)
    assert "remain" in result["credentials"]["kept"]
    assert sorted(p.name for p in (directory / "secrets").iterdir()) == sorted(stack.SECRET_NAMES)


def test_a_replaced_credential_file_is_not_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, directory = make_run(tmp_path)
    (directory / "secrets" / "grafana_admin_password").write_text("edited", encoding="utf-8")
    no_resources(monkeypatch)
    result = stack.cmd_down(workspace, RUN)
    assert result["credentials"]["removed"] == 3
    assert result["credentials"]["kept"] == [
        "grafana_admin_password (does not match what the run generated)"
    ]
    assert result["credentials"]["secrets_dir_removed"] is False


def test_a_failed_up_tears_the_run_down_and_removes_its_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "datamatic-build" / "backend"
    workspace.mkdir(parents=True)
    (workspace / ".datamatic-workspace.json").write_text(
        json.dumps({"fingerprint": "f" * 64}), encoding="utf-8"
    )
    monkeypatch.setattr(stack, "preflight", lambda: {"images_missing": []})
    monkeypatch.setattr(
        stack, "docker", lambda *a, **k: subprocess.CompletedProcess(list(a), 0, "", "")
    )
    no_resources(monkeypatch)
    monkeypatch.setattr(stack, "fresh_port", lambda taken: 41000 + len(taken))

    def broken(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise stack.StackError("Step postgres_up failed (exit 1).")

    monkeypatch.setattr(stack, "_bring_up", broken)
    with pytest.raises(stack.StackError):
        stack.cmd_up(workspace, RUN, observability=False)
    directory = stack.run_dir(workspace, RUN)
    assert not (directory / "secrets").exists()
    state = stack.load_state(workspace, RUN)
    assert state["failed_up_cleanup"]["credentials"]["removed"] == 4
    assert state["credentials_removed"]["removed"] == 4


def test_scrub_removes_only_confirmed_credentials_of_completed_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, first = make_run(tmp_path)  # manifest-confirmed
    root = stack.runs_root(workspace)
    legacy = "dm02-20261222t000001-abcd"
    make_run(tmp_path, legacy, manifest=False)  # shape-confirmed, as DM-02 runs left them
    odd = "dm02-20261222t000002-abcd"
    make_run(tmp_path, odd, manifest=False, legacy_shape=False)
    elsewhere = "dm02-20261222t000003-abcd"
    make_run(tmp_path, elsewhere)
    (root / elsewhere / "compose.env").write_text(  # points the credentials somewhere else
        f"DATAMATIC_SECRETS_DIR={(tmp_path / 'other' / 'secrets').as_posix()}\n",
        encoding="utf-8",
    )
    (root / "notes.txt").write_text("unrelated", encoding="utf-8")
    no_resources(monkeypatch)
    report = stack.cmd_scrub_credentials(workspace)
    assert report["runs_examined"] == 4 and report["unrelated_left_alone"] == 1
    assert report["files_removed"] == 4 + 4 + 3 and report["runs_scrubbed"] == 3
    assert report["secrets_dirs_removed"] == 2
    reasons = {u["run"]: u["reason"] for u in report["uncertain"]}
    assert "does not match what the run generated" in reasons[odd]
    assert "own folder" in reasons[elsewhere]
    assert (root / odd / "secrets" / "runtime_password").exists()
    assert len(list((root / elsewhere / "secrets").iterdir())) == 4
    assert (root / "notes.txt").exists() and (first / "evidence" / "db-tests.log").exists()
    assert stack.cmd_scrub_credentials(workspace)["already_clean"] == 2


def test_scrub_leaves_runs_with_resources_and_refuses_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, directory = make_run(tmp_path)
    no_resources(monkeypatch, remaining=2)
    report = stack.cmd_scrub_credentials(workspace)
    assert report["files_removed"] == 0
    assert report["uncertain"] == [
        {"run": RUN, "reason": "the run still has resources on the engine"}
    ]
    no_resources(monkeypatch)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "bootstrap_password").write_text("x" * 43, encoding="utf-8")
    for entry in (directory / "secrets").iterdir():
        entry.unlink()
    (directory / "secrets").rmdir()
    link = directory / "secrets"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("this account cannot create symbolic links")
        import _winapi  # a junction needs no symlink privilege on Windows

        _winapi.CreateJunction(str(target), str(link))  # type: ignore[attr-defined]
    assert stack.is_link(link)
    report = stack.cmd_scrub_credentials(workspace)
    assert report["files_removed"] == 0
    assert "refused" in report["uncertain"][0]["reason"]
    assert (target / "bootstrap_password").exists()  # never removed through a link
