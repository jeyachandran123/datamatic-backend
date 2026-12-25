"""DM-04A: safe source file access, proved on disposable copies with instrumented file access.

Every test builds a throwaway copy shaped like the backend or the frontend, with protected
decoys (data, datasets, uploads, model storage, logs, private configuration) next to
legitimate source modules whose names look like storage (``app/storage``,
``app/vision_os/core/model``). A probe records every directory listing, ``stat`` and open
(wrapped calls plus a Python audit hook). Each test asserts that permitted source is checked
and that every decoy has zero directory visits and zero reads. A negative control re-runs the
earlier ad-hoc scan under the same probe and shows the probe catches it.
"""

from __future__ import annotations

import builtins
import importlib.util
import json
import os
import stat
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "dm_source_files_under_test", ROOT / "scripts" / "dm_source_files.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sf = _load()

DECOY_MARK = b"DM04A-DECOY-CONTENT"


# ── the probe ─────────────────────────────────────────────────────────────────────

_ACTIVE: list[Probe] = []


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _ACTIVE or event not in ("open", "os.listdir", "os.scandir"):
        return
    target = args[0] if args else None
    if isinstance(target, str | bytes | os.PathLike):
        _ACTIVE[-1].record(f"audit:{event}", target)


sys.addaudithook(_audit)


def _norm(path: Any) -> str:
    # abspath only: the copies are built at their real spelling, and realpath here could
    # call a patched lstat.
    return os.path.normcase(os.path.abspath(os.fsdecode(os.fspath(path))))


@dataclass
class Probe:
    decoys: list[str]
    decoy_files: set[tuple[int, int]]
    events: list[tuple[str, str]] = field(default_factory=list)
    content_reads_of_decoys: int = 0

    def record(self, kind: str, path: Any) -> None:
        try:
            self.events.append((kind, _norm(path)))
        except (TypeError, ValueError, OSError):
            self.events.append((kind, "<unresolvable>"))

    def touched(self) -> list[tuple[str, str]]:
        return [
            (kind, path)
            for kind, path in self.events
            if any(path == d or path.startswith(d + os.sep) for d in self.decoys)
        ]

    def listed(self) -> list[str]:
        return [p for k, p in self.events if k in ("scandir", "listdir", "audit:os.scandir")]


def _install(monkeypatch: pytest.MonkeyPatch, probe: Probe) -> None:
    real = {name: getattr(os, name) for name in ("scandir", "listdir", "lstat", "stat", "open")}
    real_open = builtins.open

    def wrap(name: str) -> Callable[..., Any]:
        def inner(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
            probe.record(name, path)
            result = real[name](path, *args, **kwargs)
            if name == "open":
                st = os.fstat(result)
                if (st.st_dev, st.st_ino) in probe.decoy_files:
                    probe.content_reads_of_decoys += 1
            return result

        return inner

    def open_wrapper(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, str | bytes | os.PathLike):
            probe.record("builtins.open", file)
        return real_open(file, *args, **kwargs)

    for name in real:
        monkeypatch.setattr(os, name, wrap(name))
    monkeypatch.setattr(builtins, "open", open_wrapper)


@pytest.fixture
def probe_for(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Path], Probe]]:
    started: list[Probe] = []

    def start(copy: Path) -> Probe:
        decoys = [_norm(copy / d) for d in DECOY_DIRS + DECOY_FILES if (copy / d).exists()]
        decoys.append(_norm(copy.parent / "outside"))
        files = set()
        for d in decoys:
            for dirpath, _dirs, names in os.walk(d):
                for n in names:
                    st = os.lstat(os.path.join(dirpath, n))
                    files.add((st.st_dev, st.st_ino))
            if os.path.isfile(d):
                st = os.lstat(d)
                files.add((st.st_dev, st.st_ino))
        probe = Probe(decoys, files)
        _install(monkeypatch, probe)
        _ACTIVE.append(probe)
        started.append(probe)
        return probe

    yield start
    for probe in started:
        if probe in _ACTIVE:
            _ACTIVE.remove(probe)


def assert_untouched(probe: Probe) -> None:
    assert probe.touched() == [], "a protected decoy was visited or opened"
    assert probe.content_reads_of_decoys == 0


# ── disposable copies ─────────────────────────────────────────────────────────────

DECOY_DIRS = [
    "vector_store",
    "data",
    "datasets",
    "uploads",
    "models",
    "storage",
    "logs",
    "media",
    "chroma_data",
    "secrets",
    ".dm-private",
    "app/data",
    "app/uploads",
    "lib/data",
]
DECOY_FILES = [".env", ".env.local", ".env.production", "app/.env", "app/key.pem"]

BACKEND_RUNNER = '''"""fixture runner"""
ALLOWLIST = (
    "app",
    "tests_datamatic",
    "scripts/datamatic.py",
    "pyproject.toml",
    "README.md",
)
'''
FRONTEND_RUNNER = """// fixture runner
const ALLOWLIST = [
  "app", "lib", "scripts",
  "package.json", "README.md",
];
"""


def make_copy(base: Path, kind: str) -> Path:
    copy = base / f"datamatic-{kind}"
    files: dict[str, bytes] = {
        "README.md": b"# fixture\n",
        "app/ok.py" if kind == "backend" else "app/ok.tsx": b"ok = 1\nvalue = 2\n",
        "app/inherited.py" if kind == "backend" else "app/inherited.ts": b"a = 1\r\nb = 2\r\n",
    }
    if kind == "backend":
        files.update(
            {
                "scripts/datamatic.py": BACKEND_RUNNER.encode(),
                "pyproject.toml": b"[project]\nname = 'fixture'\n",
                "app/__init__.py": b"",
                "app/storage/s3.py": b"BUCKET = 'synthetic'\n",
                "app/vector_store/client.py": b"CLIENT = None\n",
                "app/vision_os/core/model/frame.py": b"FRAME = 1\n",
                "app/vision_os/kernel/models/clock.py": b"CLOCK = 1\n",
                "tests_datamatic/test_x.py": b"def test_x():\n    pass\n",
                "scripts/inherited_tool.py": b"print('not approved')\n",
                "docs/notes.md": b"not approved\n",
            }
        )
    else:
        files.update(
            {
                "scripts/datamatic.mjs": FRONTEND_RUNNER.encode(),
                "package.json": b'{"name": "fixture"}\n',
                "lib/storage/keys.ts": b"export const k = 1;\n",
                "lib/models/today.ts": b"export type T = 1;\n",
                "public/logo.svg": b"<svg/>\n",
            }
        )
    for rel, data in files.items():
        target = copy / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for d in DECOY_DIRS:
        if kind == "frontend" and d.startswith("app/") and d != "app/data":
            continue
        (copy / d / "inner").mkdir(parents=True, exist_ok=True)
        for name in ("secret.txt", "rows.json", "notes.md", "dump.sql", "w.py"):
            (copy / d / name).write_bytes(DECOY_MARK + b"\r\nx\n")
        (copy / d / "inner" / "deep.json").write_bytes(DECOY_MARK)
    for f in DECOY_FILES:
        (copy / f).parent.mkdir(parents=True, exist_ok=True)
        (copy / f).write_bytes(DECOY_MARK + b"=value\n")
    outside = base / "outside"
    outside.mkdir(exist_ok=True)
    (outside / "escape.txt").write_bytes(DECOY_MARK)
    return Path(os.path.realpath(copy))


KINDS = ["backend", "frontend"]
LEGIT = {
    "backend": {
        "app/ok.py",
        "app/inherited.py",
        "app/storage/s3.py",
        "app/vector_store/client.py",
        "app/vision_os/core/model/frame.py",
        "app/vision_os/kernel/models/clock.py",
        "tests_datamatic/test_x.py",
        "scripts/datamatic.py",
        "pyproject.toml",
        "README.md",
    },
    "frontend": {
        "app/ok.tsx",
        "app/inherited.ts",
        "lib/storage/keys.ts",
        "lib/models/today.ts",
        "scripts/datamatic.mjs",
        "package.json",
        "README.md",
    },
}


# ── approved files and line endings ───────────────────────────────────────────────


@pytest.mark.parametrize("kind", KINDS)
def test_approved_files_are_source_only_and_no_decoy_is_visited(
    tmp_path: Path, kind: str, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, kind)
    probe = probe_for(copy)
    report = sf.Report()
    files = sf.approved_files(sf.canonical_root(copy), kind, report)
    assert LEGIT[kind] <= set(files)
    assert "app/__init__.py" in files or kind == "frontend"
    assert not any(f.startswith(("docs/", "public/", "scripts/inherited")) for f in files)
    assert_untouched(probe)
    # The copy root itself is never listed: only the runner's approved entries are.
    assert _norm(copy) not in probe.listed()
    assert report.skipped["protected_or_build_folder"] >= 1
    assert report.skipped["private_file"] >= 1


@pytest.mark.parametrize("kind", KINDS)
def test_permitted_source_is_checked_and_a_line_ending_defect_is_caught(
    tmp_path: Path, kind: str, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, kind)
    defect = "app/defect.py" if kind == "backend" else "app/defect.ts"
    (copy / defect).write_bytes(b"line one\r\nline two\nline three\r\n")
    probe = probe_for(copy)
    root = sf.canonical_root(copy)
    report = sf.Report()
    files = sf.approved_files(root, kind, report)
    styles, defects = sf.eol_check(root, files, report, scope=sf.runner_entries(root, kind))
    assert defects == [defect]
    ok_file = "app/ok.py" if kind == "backend" else "app/ok.tsx"
    inherited = "app/inherited.py" if kind == "backend" else "app/inherited.ts"
    assert styles[ok_file] == "lf" and styles[inherited] == "crlf" and styles[defect] == "mixed"
    assert report.checked >= len(LEGIT[kind])
    assert not report.refused
    assert_untouched(probe)


@pytest.mark.parametrize("kind", KINDS)
def test_the_command_line_exits_1_on_a_defect_and_prints_counts_not_names(
    tmp_path: Path,
    kind: str,
    probe_for: Callable[[Path], Probe],
    capsys: pytest.CaptureFixture[str],
) -> None:
    copy = make_copy(tmp_path, kind)
    probe = probe_for(copy)
    assert sf.main(["eol", "--root", str(copy), "--profile", kind]) == 0
    clean = json.loads(capsys.readouterr().out)
    assert clean["defects"] == 0 and clean["checked"] >= 5
    (copy / "app" / "bad.py").write_bytes(b"a\r\nb\n")
    assert sf.main(["eol", "--root", str(copy), "--profile", kind]) == 1
    out = capsys.readouterr().out
    assert json.loads(out)["defects"] == 1
    for word in ("secret", "rows.json", "dump.sql", ".env", "DM04A"):
        assert word not in out
    assert_untouched(probe)


def test_a_style_change_against_the_recorded_styles_is_a_defect(tmp_path: Path) -> None:
    copy = make_copy(tmp_path, "backend")
    styles_file = tmp_path / "styles.json"
    assert (
        sf.main(
            ["eol", "--root", str(copy), "--profile", "backend", "--write-styles", str(styles_file)]
        )
        == 0
    )
    # CRLF file rewritten as LF: consistent on its own, but not what it was.
    (copy / "app" / "inherited.py").write_bytes(b"a = 1\nb = 2\n")
    code = sf.main(
        ["eol", "--root", str(copy), "--profile", "backend", "--expect", str(styles_file)]
    )
    assert code == 1


# ── spellings ─────────────────────────────────────────────────────────────────────

SPELLINGS = [
    ("data/secret.txt", "protected_tree"),
    ("DATA/secret.txt", "protected_tree"),
    ("Datasets/rows.json", "protected_tree"),
    ("uploads/notes.md", "protected_tree"),
    ("models/w.py", "protected_tree"),
    ("storage/w.py", "protected_tree"),
    ("logs/notes.md", "protected_tree"),
    ("app/data/rows.json", "protected_tree"),
    ("app/Data/rows.json", "protected_tree"),
    ("data\\secret.txt", "separator_or_absolute"),
    ("app\\..\\data\\secret.txt", "separator_or_absolute"),
    ("./data/secret.txt", "dot_or_empty_component"),
    ("app/../data/secret.txt", "dot_or_empty_component"),
    ("app//ok.py", "dot_or_empty_component"),
    ("data./secret.txt", "trailing_dot_or_space"),
    ("data /secret.txt", "trailing_dot_or_space"),
    ("app/ok.py.", "trailing_dot_or_space"),
    ("app/ok.py ", "trailing_dot_or_space"),
    ("DATASE~1/rows.json", "short_name"),
    ("APP~1/ok.py", "short_name"),
    ("data::$INDEX_ALLOCATION/secret.txt", "drive_or_stream"),
    ("app/ok.py:hidden", "drive_or_stream"),
    ("app/ok.py::$DATA", "drive_or_stream"),
    ("C:/Windows/win.ini", "drive_or_stream"),
    ("c:data/secret.txt", "drive_or_stream"),
    ("/data/secret.txt", "separator_or_absolute"),
    ("//server/share/x.txt", "separator_or_absolute"),
    ("\\\\?\\C:\\data\\secret.txt", "separator_or_absolute"),
    ("\\\\.\\PhysicalDrive0", "separator_or_absolute"),
    ("con", "device_name"),
    ("app/aux.py", "device_name"),
    ("app/NUL.txt", "device_name"),
    ("app/com1", "device_name"),
    ("", "empty_or_control"),
    ("app/ok\x00.py", "reserved_character"),
    ("app/o*k.py", "reserved_character"),
    (".env", "private_file"),
    ("app/.env.local", "private_file"),
    ("app/key.pem", "private_file"),
    ("app/firebase-service-account.json", "private_file"),
    (".dm-private/DM-04/x.md", "protected_tree"),
]


@pytest.mark.parametrize("rel, category", SPELLINGS)
def test_windows_path_spellings_are_refused_before_any_file_system_call(
    tmp_path: Path, rel: str, category: str, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "backend")
    root = sf.canonical_root(copy)
    probe = probe_for(copy)
    with pytest.raises(sf.Refused) as refused:
        sf.read_approved(root, rel, scope=["app", "README.md"])
    assert refused.value.category == category
    assert probe.events == []  # refused from the spelling alone
    assert_untouched(probe)


def test_a_case_variant_of_an_approved_entry_is_outside_the_approved_list(
    tmp_path: Path, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "backend")
    root = sf.canonical_root(copy)
    probe = probe_for(copy)
    with pytest.raises(sf.Refused) as refused:
        sf.read_approved(root, "APP/ok.py", scope=["app"])
    assert refused.value.category == "outside_approved_entries"
    assert probe.events == []


def test_root_spellings_resolve_to_one_root_with_the_same_files(tmp_path: Path) -> None:
    copy = make_copy(tmp_path, "backend")
    real = os.path.realpath(copy)
    variants = {real, real.replace("\\", "/"), real + os.sep}
    if len(real) > 1 and real[1] == ":":
        variants |= {real[0].swapcase() + real[1:], "\\\\?\\" + real}
    roots = {sf.canonical_root(v) for v in variants}
    assert len(roots) == 1
    lists = {tuple(sf.approved_files(r, "backend", sf.Report())) for r in roots}
    assert len(lists) == 1


# ── links ────────────────────────────────────────────────────────────────────────


def _junction(target: Path, link: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:  # pragma: no cover - the supported runtime is Windows
        os.symlink(target, link, target_is_directory=True)


def test_a_junction_inside_an_approved_entry_stops_the_run_unfollowed(
    tmp_path: Path, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "backend")
    _junction(copy / "data", copy / "app" / "jdata")
    root = sf.canonical_root(copy)
    probe = probe_for(copy)
    with pytest.raises(sf.Refused) as refused:
        sf.approved_files(root, "backend", sf.Report())
    assert refused.value.category == "link_or_junction"
    with pytest.raises(sf.Refused) as through:
        sf.read_approved(root, "app/jdata/secret.txt", scope=["app"])
    assert through.value.category == "link_or_junction"
    assert_untouched(probe)


def test_a_junction_escaping_the_copy_is_refused(
    tmp_path: Path, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "frontend")
    _junction(tmp_path / "outside", copy / "lib" / "out")
    root = sf.canonical_root(copy)
    probe = probe_for(copy)
    with pytest.raises(sf.Refused):
        sf.approved_files(root, "frontend", sf.Report())
    with pytest.raises(sf.Refused):
        sf.read_approved(root, "lib/out/escape.txt", scope=["lib"])
    assert_untouched(probe)


def test_a_root_that_is_a_junction_is_refused(tmp_path: Path) -> None:
    copy = make_copy(tmp_path, "backend")
    _junction(copy, tmp_path / "alias")
    with pytest.raises(sf.Refused) as refused:
        sf.canonical_root(tmp_path / "alias")
    assert refused.value.category == "root_is_link"


def test_an_approved_entry_that_is_a_junction_is_refused(tmp_path: Path) -> None:
    copy = make_copy(tmp_path, "backend")
    (copy / "tests_datamatic" / "test_x.py").unlink()
    (copy / "tests_datamatic").rmdir()
    _junction(copy / "datasets", copy / "tests_datamatic")
    with pytest.raises(sf.Refused) as refused:
        sf.approved_files(sf.canonical_root(copy), "backend", sf.Report())
    assert refused.value.category == "link_or_junction"


def test_a_hardlink_to_protected_content_is_refused_without_reading_it(
    tmp_path: Path, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "backend")
    os.link(copy / "data" / "secret.txt", copy / "app" / "alias.py")
    root = sf.canonical_root(copy)
    probe = probe_for(copy)
    with pytest.raises(sf.Refused) as refused:
        sf.read_approved(root, "app/alias.py", scope=["app"])
    assert refused.value.category == "hardlinked"
    report = sf.Report()
    files = sf.approved_files(root, "backend", report)
    _styles, _defects = sf.eol_check(root, files, report)
    assert report.refused["hardlinked"] == 1
    assert_untouched(probe)


def test_a_symbolic_link_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "backend")
    link = copy / "app" / "sl.py"
    try:
        os.symlink(copy / "data" / "secret.txt", link)
        real_link = True
    except OSError:
        # Creating symbolic links needs a privilege this account may not hold: the link is
        # simulated at the lstat boundary instead, which is where the check happens.
        link.write_bytes(b"placeholder\n")
        real_lstat = os.lstat
        target = _norm(link)

        def fake_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            st = real_lstat(path, *args, **kwargs)
            if _norm(path) == target:
                fields = list(st)
                fields[0] = stat.S_IFLNK | 0o777
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(os, "lstat", fake_lstat)
        real_link = False
    root = sf.canonical_root(copy)
    probe = probe_for(copy)
    with pytest.raises(sf.Refused) as refused:
        sf.read_approved(root, "app/sl.py", scope=["app"])
    assert refused.value.category == "link_or_junction"
    assert_untouched(probe)
    print("symlink:", "real" if real_link else "simulated (no privilege to create one)")


def test_a_swap_between_check_and_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = make_copy(tmp_path, "backend")
    root = sf.canonical_root(copy)
    real_fstat = os.fstat

    def swapped(fd: int) -> os.stat_result:
        fields = list(real_fstat(fd))
        fields[1] = fields[1] + 1  # another file now sits at the checked path
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", swapped)
    with pytest.raises(sf.Refused) as refused:
        sf.read_approved(root, "app/ok.py", scope=["app"])
    assert refused.value.category == "changed_while_checking"


# ── failure paths ────────────────────────────────────────────────────────────────


def test_failure_paths_are_refused_with_a_category(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = make_copy(tmp_path, "backend")
    root = sf.canonical_root(copy)
    with pytest.raises(sf.Refused, match="missing"):
        sf.read_approved(root, "app/absent.py")
    with pytest.raises(sf.Refused, match="not_a_regular_file"):
        sf.read_approved(root, "app/storage")
    with pytest.raises(sf.Refused, match="root_missing"):
        sf.canonical_root(tmp_path / "nowhere")
    with pytest.raises(sf.Refused, match="root_not_directory"):
        sf.canonical_root(copy / "README.md")
    with pytest.raises(sf.Refused, match="unknown_profile"):
        sf.runner_entries(root, "atlas")
    bad = tmp_path / "list.json"
    bad.write_text('{"files": [1, 2]}', encoding="utf-8")
    with pytest.raises(sf.Refused, match="list_malformed"):
        sf.load_list(str(bad))
    with pytest.raises(sf.Refused, match="mirror_overlaps_copy"):
        sf.mirror(root, ["README.md"], copy / "app" / "mirror", sf.Report())
    (copy / "scripts" / "datamatic.py").write_text("NOTHING = 1\n", encoding="utf-8")
    with pytest.raises(sf.Refused, match="runner_allowlist_not_found"):
        sf.runner_entries(root, "backend")
    # Through the command line: exit 2 and a category, never a path.
    assert sf.main(["eol", "--root", str(tmp_path / "nowhere"), "--profile", "backend"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["refusal"] == "root_missing" and "nowhere" not in json.dumps(out)
    listed = tmp_path / "approved.json"
    listed.write_text(
        json.dumps({"files": ["README.md", "data/secret.txt", "app/gone.py"]}), "utf-8"
    )
    assert sf.main(["eol", "--root", str(copy), "--list", str(listed)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["refused"] == {"missing": 1, "protected_tree": 1} and out["checked"] == 1


def test_manifest_and_mirror_hold_approved_source_only(
    tmp_path: Path, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "backend")
    root = sf.canonical_root(copy)
    probe = probe_for(copy)
    report = sf.Report()
    files = sf.approved_files(root, "backend", report)
    out = sf.manifest(root, files, report, tmp_path / "pre.zip")
    assert set(out) == set(files)
    dest = tmp_path / "mirror"
    sf.mirror(root, files, dest, sf.Report())
    copied = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
    assert copied - {sf.MIRROR_MARK} == set(files)
    assert_untouched(probe)


# ── the negative control ──────────────────────────────────────────────────────────


def _earlier_ad_hoc_scan(root: Path) -> int:
    """The 2026-12-23 line-ending scan, reconstructed from its command definition."""
    skip = {"node_modules", ".next", ".next-preview", ".dm-private", ".venv", "venv"}
    skip |= {"__pycache__", ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
    private = {".env", ".env.local", ".env.production", ".coverage"}
    private |= {"firebase-service-account.json", "tsconfig.tsbuildinfo"}
    suffixes = {".py", ".ts", ".tsx", ".mjs", ".js", ".css", ".json", ".md", ".yaml", ".yml"}
    suffixes |= {".toml", ".ini", ".sql", ".txt", ".cfg", ".sh", ".ps1"}
    found = 0
    for p in root.rglob("*"):
        if any(part in skip for part in p.parts) or not p.is_file() or p.name in private:
            continue
        if p.suffix not in suffixes:
            continue
        found += b"\r\n" in p.read_bytes()
    return found


def test_negative_control_the_probe_catches_the_earlier_scan(
    tmp_path: Path, probe_for: Callable[[Path], Probe]
) -> None:
    copy = make_copy(tmp_path, "backend")
    probe = probe_for(copy)
    _earlier_ad_hoc_scan(copy)
    touched = probe.touched()
    assert len(touched) > 0, "the probe must see the earlier scan reach the decoys"
    assert any("open" in kind for kind, _ in touched)
    assert any(kind in ("scandir", "audit:os.scandir") for kind, _ in touched)


def test_the_backend_profile_is_the_runners_allowlist() -> None:
    spec = importlib.util.spec_from_file_location(
        "dm_runner_for_profile", ROOT / "scripts" / "datamatic.py"
    )
    assert spec and spec.loader
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    assert sf.runner_entries(sf.canonical_root(ROOT), "backend") == list(runner.ALLOWLIST)
    assert "scripts/dm_source_files.py" in runner.ALLOWLIST
