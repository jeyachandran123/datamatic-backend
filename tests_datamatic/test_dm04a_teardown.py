"""DM-04A: `stack down` removes exactly one run, and refuses anything it cannot prove it owns.

An in-memory engine stands in for Docker: containers, networks and volumes with labels and
names, the `ps` / `ls` label filters, `inspect` and `rm`, and the current context. Two runs,
A and B, are created as `up` leaves them. Removing A must leave B intact; every refusal must
remove nothing at all; with nothing owned, `down` must do nothing.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "datamatic_stack_teardown", ROOT / "scripts" / "datamatic_stack.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stack = _load()

A = "dm02-20261223t100000-aaaa"
B = "dm02-20261223t100000-bbbb"


class FakeEngine:
    """Enough of the Docker CLI for ownership: filters, inspect, rm, context."""

    def __init__(self, endpoint: str = "npipe:////./pipe/docker_engine") -> None:
        self.endpoint = endpoint
        self.objects: dict[str, dict[str, dict[str, Any]]] = {
            "container": {},
            "network": {},
            "volume": {},
        }
        self.calls: list[tuple[str, ...]] = []
        self.removed: list[str] = []
        self._n = 0

    def add(self, kind: str, name: str, labels: dict[str, str]) -> str:
        self._n += 1
        ident = f"{kind[0]}{self._n:04d}"
        self.objects[kind][ident] = {"name": name, "labels": dict(labels)}
        return ident

    def add_run(self, run: str) -> None:
        labels = {stack.RUN_LABEL: run, stack.PROJECT_LABEL: run}
        for service in ("postgres", "api"):
            self.add("container", f"{run}-{service}-1", labels)
        for name in ("data", "api_edge"):
            self.add("network", f"{run}_{name}", labels)
        self.add("volume", f"{run}_pgdata", labels)

    def names(self, kind: str) -> set[str]:
        return {o["name"] for o in self.objects[kind].values()}

    def __call__(self, *args: str, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        out = ""
        if args[:2] == ("context", "show"):
            out = "default"
        elif args[:2] == ("context", "inspect"):
            out = self.endpoint
        elif args[0] in ("ps", "volume", "network") and "--filter" in args:
            kind = {"ps": "container", "volume": "volume", "network": "network"}[args[0]]
            key, value = args[args.index("--filter") + 1].removeprefix("label=").split("=", 1)
            rows = []
            for ident, obj in self.objects[kind].items():
                if obj["labels"].get(key) == value:
                    row = (
                        {"ID": ident, "Names": obj["name"]}
                        if kind == "container"
                        else {"ID": ident, "Name": obj["name"]}
                    )
                    rows.append(json.dumps(row))
            out = "\n".join(rows)
        elif args[0] in ("container", "network", "volume") and args[1] == "inspect":
            out = json.dumps(self.objects[args[0]][args[2]]["labels"])
        elif args[0] == "rm" or args[1:2] == ("rm",):
            kind = "container" if args[0] == "rm" else args[0]
            ident = args[-1]
            self.removed.append(self.objects[kind].pop(ident)["name"])
        else:
            raise AssertionError(f"unexpected docker call {args[:2]}")
        return subprocess.CompletedProcess(list(args), 0, out + "\n", "")


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    fake = FakeEngine()
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(stack, "docker", fake)
    monkeypatch.setattr(
        stack, "docker_json", lambda *a: json.loads(fake(*a).stdout.strip() or "null")
    )
    return fake


def make_run(workspace: Path, run: str) -> Path:
    directory = stack.run_dir(workspace, run)
    (directory / "secrets").mkdir(parents=True)
    (directory / "evidence").mkdir()
    (directory / "evidence" / "kept.log").write_text("synthetic", encoding="utf-8")
    generated = {n: stack.write_secret(directory / "secrets" / n) for n in stack.SECRET_NAMES}
    stack.save_state(
        workspace,
        run,
        {"run": run, "project": run, "credentials": {"dir": "secrets", "generated": generated}},
    )
    return directory


@pytest.fixture
def two_runs(tmp_path: Path, engine: FakeEngine) -> tuple[Path, Path, Path]:
    workspace = tmp_path / "datamatic-build" / "backend"
    workspace.mkdir(parents=True)
    a, b = make_run(workspace, A), make_run(workspace, B)
    engine.add_run(A)
    engine.add_run(B)
    return workspace, a, b


def snapshot(engine: FakeEngine, *dirs: Path, only: str | None = None) -> tuple[Any, ...]:
    files = tuple(sorted(str(p) for d in dirs for p in d.rglob("*")))
    return (
        {
            k: sorted(n for n in engine.names(k) if only is None or only in n)
            for k in engine.objects
        },
        files,
        tuple((d / "state.json").read_text(encoding="utf-8") for d in dirs),
    )


def test_removing_run_a_leaves_run_b_intact(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine
) -> None:
    workspace, a, b = two_runs
    before_b = snapshot(engine, b, only=B)
    result = stack.cmd_down(workspace, A)
    assert result["action"] == "removed"
    assert result["left"] == {"container": 0, "network": 0, "volume": 0}
    assert sorted(engine.removed) == sorted(
        [f"{A}-postgres-1", f"{A}-api-1", f"{A}_data", f"{A}_api_edge", f"{A}_pgdata"]
    )
    assert not any(B in name for name in engine.removed)
    assert snapshot(engine, b, only=B) == before_b  # B's objects, files and manifest unchanged
    assert result["credentials"]["removed"] == len(stack.SECRET_NAMES)
    assert (a / "evidence" / "kept.log").exists() and (a / "state.json").exists()
    # Only the engine's own listing, inspect and removal calls: never a prune or image call.
    assert not any(c[0] in ("image", "rmi", "system") or "prune" in c for c in engine.calls)


def test_with_nothing_owned_down_does_nothing(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine
) -> None:
    workspace, a, b = two_runs
    stack.cmd_down(workspace, A)
    before = snapshot(engine, a, b)
    calls = len(engine.calls)
    result = stack.cmd_down(workspace, A)
    assert result["action"] == "none"
    assert snapshot(engine, a, b) == before  # not even the manifest is rewritten
    assert not any(c[0] == "rm" or c[1:2] == ("rm",) for c in engine.calls[calls:])


def _refused(workspace: Path, run: str, engine: FakeEngine, *dirs: Path, match: str) -> None:
    before = snapshot(engine, *dirs)
    with pytest.raises(stack.StackError, match=match):
        stack.cmd_down(workspace, run)
    assert engine.removed == []
    assert snapshot(engine, *dirs) == before


def test_a_missing_ownership_manifest_is_refused(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine
) -> None:
    workspace, a, b = two_runs
    (a / "state.json").unlink()
    _refused(workspace, A, engine, b, match="No ownership manifest")
    lone = "dm02-20261223t100000-cccc"
    engine.add("volume", f"{lone}_pgdata", {stack.RUN_LABEL: lone, stack.PROJECT_LABEL: lone})
    _refused(workspace, lone, engine, b, match="No ownership manifest")


def test_a_manifest_naming_another_run_is_refused(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine
) -> None:
    workspace, a, b = two_runs
    (a / "state.json").write_bytes((b / "state.json").read_bytes())
    _refused(workspace, A, engine, a, b, match="names another run")


@pytest.mark.parametrize(
    "kind, name, labels",
    [
        # Project label of A, run label of B.
        ("volume", f"{A}_extra", {stack.PROJECT_LABEL: A, stack.RUN_LABEL: B}),
        # Only the run label (no compose project): found by the second filter, refused.
        ("container", f"{A}-probe-1", {stack.RUN_LABEL: A}),
        # Both labels, but named for another run.
        ("network", f"{B}_data2", {stack.PROJECT_LABEL: A, stack.RUN_LABEL: A}),
        # Both labels, named with no run at all.
        ("volume", "shared_cache", {stack.PROJECT_LABEL: A, stack.RUN_LABEL: A}),
    ],
)
def test_conflicting_or_ambiguous_ownership_refuses_the_whole_teardown(
    two_runs: tuple[Path, Path, Path],
    engine: FakeEngine,
    kind: str,
    name: str,
    labels: dict[str, str],
) -> None:
    workspace, a, b = two_runs
    engine.add(kind, name, labels)
    _refused(workspace, A, engine, a, b, match="labels|not named")


def test_a_remote_engine_is_refused_before_anything_is_listed(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, a, b = two_runs
    engine.endpoint = "tcp://198.51.100.7:2376"
    _refused(workspace, A, engine, a, b, match="not a local engine")
    assert not any(c[0] in ("ps", "volume", "network") for c in engine.calls)
    engine.endpoint = "npipe:////./pipe/docker_engine"
    monkeypatch.setenv("DOCKER_HOST", "ssh://builder.example.invalid")
    calls = len(engine.calls)
    _refused(workspace, A, engine, a, b, match="remote engine")
    assert engine.calls[calls:] == []


@pytest.mark.parametrize(
    "run", ["dm02-2026", "dm02-*", "dm02-20261223t100000-AAAA", "../" + A, A + "/..", ""]
)
def test_run_ids_that_are_not_exactly_one_run_are_refused(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine, run: str
) -> None:
    workspace, a, b = two_runs
    _refused(workspace, run, engine, a, b, match="Run IDs")
    assert engine.calls == []


def test_the_command_line_takes_exactly_one_run(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine, tmp_path: Path
) -> None:
    workspace, a, b = two_runs
    before = snapshot(engine, a, b)
    with pytest.raises(stack.StackError, match="exactly one --run"):
        stack.main(["down", "--run", A, "--run", B], workspace=workspace, copy_root=tmp_path / "c")
    with pytest.raises(SystemExit):
        stack.main(["down"], workspace=workspace, copy_root=tmp_path / "c")
    assert snapshot(engine, a, b) == before and engine.removed == []


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows construct")
def test_a_run_directory_that_is_a_junction_is_refused(
    two_runs: tuple[Path, Path, Path], engine: FakeEngine
) -> None:
    import _winapi

    workspace, a, b = two_runs
    alias = stack.run_dir(workspace, "dm02-20261223t100000-dddd")
    _winapi.CreateJunction(str(b), str(alias))
    engine.add_run("dm02-20261223t100000-dddd")
    _refused(workspace, "dm02-20261223t100000-dddd", engine, b, match="link")
