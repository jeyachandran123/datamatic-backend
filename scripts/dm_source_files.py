"""Safe source file access for Datamatic copies (DM-04A). Standard library only.

Every scan, manifest, mirror and line-ending check starts from an explicit list of approved
files and opens nothing else. The copy root is never listed. Protected trees (data,
datasets, uploads, model storage, logs, private configuration) are never listed, stat'ed or
opened: a path that names one is refused from its spelling alone, before any file system call.

    python -I scripts/dm_source_files.py approved --root COPY --profile backend|frontend [--out LIST]
    python -I scripts/dm_source_files.py eol      --root COPY (--list LIST | --profile P)
                                                  [--expect STYLES] [--write-styles FILE] [--show]
    python -I scripts/dm_source_files.py manifest --root COPY (--list LIST | --profile P) --out FILE
                                                  [--archive ZIP]
    python -I scripts/dm_source_files.py mirror   --root COPY (--list LIST | --profile P) --dest DIR

Approved files come from the copy's own runner allowlist (``scripts/datamatic.py`` ALLOWLIST
for the backend, ``scripts/datamatic.mjs`` ALLOWLIST for the frontend), read as text and never
executed. Only those entries are listed, never the copy root. Inside them, private files and
nested storage folders are skipped by name without being opened, and any link or junction
stops the run before it is followed.

Opening an approved file: the relative path is checked lexically (no drive, UNC, device,
alternate stream, ``..``, short 8.3 name, trailing dot or space, or protected component).
Then each component is checked with ``lstat`` from the root down: a link or junction anywhere
is refused. The file must be a regular file with exactly one link, so a hardlink to protected
content is refused. Its identity is compared again after opening, so a swap between the check
and the open is refused too.

Output is counts by category. Relative paths are printed only for approved source files, and
only with ``--show``. Exit codes: 0 clean, 1 line-ending defects, 2 refused or incomplete.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import stat
import sys
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

#: Directly under a copy root these are data or private storage, never source.
ROOT_PROTECTED = frozenset(
    {
        "data",
        "datasets",
        "dataset",
        "uploads",
        "upload",
        "models",
        "model",
        "storage",
        "media",
        "logs",
        "log",
        "chroma_data",
        "chroma",
        "vector_store",
        "weights",
        "checkpoints",
        "backups",
        "secrets",
        "credentials",
        "coverage",
        "htmlcov",
        ".dm-private",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".next",
        ".next-preview",
    }
)
#: Anywhere in a path. ``models``, ``model``, ``storage`` and ``vector_store`` are not listed
#: here: inside approved source trees they are code packages (``app/storage``,
#: ``app/vector_store``, ``app/vision_os/core/model``), so location, not the name, decides.
NESTED_PROTECTED = frozenset(
    {
        "data",
        "datasets",
        "dataset",
        "uploads",
        "upload",
        "media",
        "logs",
        "chroma_data",
        "chroma",
        "weights",
        "checkpoints",
        "backups",
        "secrets",
        "credentials",
        ".dm-private",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".next",
        ".next-preview",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "test-results",
        "playwright-report",
    }
)
PRIVATE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".crt",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".log",
    ".tsbuildinfo",
    ".pyc",
    ".pyo",
)
PRIVATE_NAMES = frozenset(
    {".coverage", "credentials.json", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", ".netrc"}
)
TEXT_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".mts",
        ".cts",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".css",
        ".json",
        ".md",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".txt",
        ".sql",
        ".sh",
        ".ps1",
        ".mako",
        ".html",
        ".sha256",
        ".lock",
    }
)
TEXT_NAMES = frozenset(
    {".gitignore", ".dockerignore", "Dockerfile", ".python-version", "pnpm-lock.yaml"}
)
DEVICE = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(\..*)?$", re.I)
SHORT_NAME = re.compile(r"~[0-9]")
BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f\\]')
PROFILES = ("backend", "frontend")
RUNNER = {"backend": "scripts/datamatic.py", "frontend": "scripts/datamatic.mjs"}


class Refused(Exception):
    """A path or root that may not be used. ``category`` is printed; the path is not."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def is_private_name(name: str) -> bool:
    low = name.lower()
    if low.startswith(".env") and low != ".env.example":
        return True
    if "service-account" in low or "serviceaccount" in low or low in PRIVATE_NAMES:
        return True
    return low.endswith(PRIVATE_SUFFIXES)


def check_spelling(rel: str) -> PurePosixPath:
    """Refuse, from the spelling alone, anything that is not a plain path inside the copy."""
    if not isinstance(rel, str) or not rel or rel != rel.strip("\n\r"):
        raise Refused("empty_or_control")
    if "\\" in rel or rel.startswith("/") or rel.startswith("//"):
        raise Refused("separator_or_absolute")
    if ":" in rel:
        raise Refused("drive_or_stream")
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise Refused("dot_or_empty_component")
        if BAD_CHARS.search(part):
            raise Refused("reserved_character")
        if part != part.strip(" ") or part.endswith("."):
            raise Refused("trailing_dot_or_space")
        if SHORT_NAME.search(part):
            raise Refused("short_name")
        if DEVICE.match(part):
            raise Refused("device_name")
    folded = [p.casefold() for p in parts]
    if folded[0] in ROOT_PROTECTED and len(parts) > 0:
        raise Refused("protected_tree")
    if any(p in NESTED_PROTECTED for p in folded[:-1]):
        raise Refused("protected_tree")
    if is_private_name(parts[-1]):
        raise Refused("private_file")
    return PurePosixPath(rel)


def canonical_root(root: str | os.PathLike[str]) -> Path:
    """One spelling of the copy root. The root itself may not be a link or junction."""
    raw = os.fspath(root)
    if raw.startswith(("\\\\?\\", "//?/")):
        raw = raw[4:]
    candidate = Path(os.path.abspath(raw))
    try:
        st = os.lstat(candidate)
    except OSError as exc:
        raise Refused("root_missing") from exc
    if _is_link_stat(st):
        raise Refused("root_is_link")
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("root_not_directory")
    return Path(os.path.realpath(candidate))


def _is_link_stat(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0) or 0
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


@dataclass
class Report:
    checked: int = 0
    refused: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, object]:
        return {
            "checked": self.checked,
            "refused": dict(sorted(self.refused.items())),
            "skipped": dict(sorted(self.skipped.items())),
        }


def _lstat_chain(root: Path, rel: PurePosixPath) -> os.stat_result:
    """lstat each component from the root down; any link or junction is refused."""
    here = root
    parts = rel.parts
    for index, part in enumerate(parts):
        here = here / part
        try:
            st = os.lstat(here)
        except FileNotFoundError as exc:
            raise Refused("missing") from exc
        except OSError as exc:
            raise Refused("unreadable") from exc
        if _is_link_stat(st):
            raise Refused("link_or_junction")
        last = index == len(parts) - 1
        if not last and not stat.S_ISDIR(st.st_mode):
            raise Refused("not_a_directory")
        if last:
            if not stat.S_ISREG(st.st_mode):
                raise Refused("not_a_regular_file")
            if st.st_nlink != 1:
                raise Refused("hardlinked")
            return st
    raise Refused("empty_or_control")


def read_approved(root: Path, rel: str, scope: Iterable[str] | None = None) -> bytes:
    """The bytes of one approved file, or Refused. Nothing else is opened."""
    path = check_spelling(rel)
    if scope is not None and not _in_scope(path, scope):
        raise Refused("outside_approved_entries")
    expected = _lstat_chain(root, path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(root / path, flags)
    except OSError as exc:
        raise Refused("unreadable") from exc
    try:
        actual = os.fstat(fd)
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise Refused("changed_while_checking")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _in_scope(path: PurePosixPath, scope: Iterable[str]) -> bool:
    text = path.as_posix()
    return any(text == entry or text.startswith(entry + "/") for entry in scope)


# ── the approved list ──────────────────────────────────────────────────────────


def runner_entries(root: Path, profile: str) -> list[str]:
    """The runner's reviewed ALLOWLIST, read as text from the copy's own runner."""
    if profile not in PROFILES:
        raise Refused("unknown_profile")
    text = read_approved(root, RUNNER[profile]).decode("utf-8")
    entries: list[str] = []
    if profile == "backend":
        tree = ast.parse(text)
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "ALLOWLIST" for t in node.targets)
                and isinstance(node.value, ast.Tuple | ast.List)
            ):
                entries = [
                    elt.value
                    for elt in node.value.elts
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                ]
    else:
        match = re.search(r"const ALLOWLIST = \[(.*?)\];", text, re.S)
        if match:
            entries = re.findall(r'"([^"]+)"', match.group(1))
    if not entries:
        raise Refused("runner_allowlist_not_found")
    for entry in entries:
        check_spelling(entry)
    return entries


def approved_files(root: Path, profile: str, report: Report) -> list[str]:
    """Approved files under the runner's entries. Only those entries are ever listed."""
    entries = runner_entries(root, profile)
    found: list[str] = []
    for entry in entries:
        path = PurePosixPath(entry)
        try:
            st = _lstat_chain_dir_or_file(root, path)
        except Refused as refused:
            if refused.category == "missing":
                report.skipped["entry_absent"] += 1
                continue
            raise
        if stat.S_ISREG(st.st_mode):
            found.append(entry)
        else:
            found.extend(_walk_entry(root, path, report))
    return sorted(set(found))


def _lstat_chain_dir_or_file(root: Path, rel: PurePosixPath) -> os.stat_result:
    here = root
    st: os.stat_result | None = None
    for part in rel.parts:
        here = here / part
        try:
            st = os.lstat(here)
        except FileNotFoundError as exc:
            raise Refused("missing") from exc
        if _is_link_stat(st):
            raise Refused("link_or_junction")
    if st is None:
        raise Refused("empty_or_control")
    return st


def _walk_entry(root: Path, start: PurePosixPath, report: Report) -> Iterator[str]:
    stack = [start]
    while stack:
        current = stack.pop()
        with os.scandir(root / current) as listing:
            entries = sorted(listing, key=lambda e: e.name)
        for item in entries:
            rel = current / item.name
            # DirEntry reports links, junctions and (Windows) other reparse points from the
            # listing itself, without following them.
            if (
                item.is_symlink()
                or item.is_junction()
                or _is_link_stat(item.stat(follow_symlinks=False))
            ):
                raise Refused("link_or_junction")
            if item.is_dir(follow_symlinks=False):
                if item.name.casefold() in NESTED_PROTECTED:
                    report.skipped["protected_or_build_folder"] += 1
                    continue
                stack.append(rel)
                continue
            if is_private_name(item.name):
                report.skipped["private_file"] += 1
                continue
            try:
                check_spelling(rel.as_posix())
            except Refused as refused:
                report.skipped[f"name_{refused.category}"] += 1
                continue
            yield rel.as_posix()


def load_list(path: str) -> list[str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused("list_unreadable") from exc
    files = data.get("files") if isinstance(data, dict) else data
    if isinstance(files, dict):
        files = list(files)
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        raise Refused("list_malformed")
    return files


# ── line endings ────────────────────────────────────────────────────────────────


def is_text(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return name in TEXT_NAMES or os.path.splitext(name)[1].lower() in TEXT_SUFFIXES


def ending_style(data: bytes) -> str:
    if b"\x00" in data[:8192]:
        return "binary"
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    cr = data.count(b"\r") - crlf
    if cr:
        return "bare_cr"
    if crlf and lf:
        return "mixed"
    return "crlf" if crlf else "lf" if lf else "none"


def eol_check(
    root: Path,
    files: list[str],
    report: Report,
    expect: dict[str, str] | None = None,
    scope: Iterable[str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    styles: dict[str, str] = {}
    defects: list[str] = []
    for rel in files:
        if not is_text(rel):
            report.skipped["not_text"] += 1
            continue
        try:
            data = read_approved(root, rel, scope)
        except Refused as refused:
            report.refused[refused.category] += 1
            continue
        report.checked += 1
        style = ending_style(data)
        styles[rel] = style
        changed = expect is not None and rel in expect and expect[rel] != style
        if style in ("mixed", "bare_cr") or changed:
            defects.append(rel)
    return styles, defects


# ── manifest and mirror ─────────────────────────────────────────────────────────


def manifest(
    root: Path, files: list[str], report: Report, archive: Path | None = None
) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    zf = zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) if archive else None
    try:
        for rel in files:
            try:
                data = read_approved(root, rel)
            except Refused as refused:
                report.refused[refused.category] += 1
                continue
            report.checked += 1
            out[rel] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            if zf is not None:
                zf.writestr(rel, data)
    finally:
        if zf is not None:
            zf.close()
    return out


def fingerprint(files: dict[str, dict[str, object]]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(f"{rel}\0{files[rel]['sha256']}\n".encode())
    return digest.hexdigest()


MIRROR_MARK = ".dm-mirror"


def mirror(root: Path, files: list[str], dest: Path, report: Report) -> None:
    dest = Path(os.path.abspath(dest))
    if dest == root or root in dest.parents or dest in root.parents:
        raise Refused("mirror_overlaps_copy")
    if dest.exists() and any(dest.iterdir()) and not (dest / MIRROR_MARK).is_file():
        raise Refused("mirror_not_empty")
    dest.mkdir(parents=True, exist_ok=True)
    (dest / MIRROR_MARK).write_text("disposable mirror (DM-04A)\n", encoding="utf-8")
    for rel in files:
        try:
            data = read_approved(root, rel)
        except Refused as refused:
            report.refused[refused.category] += 1
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        report.checked += 1


# ── command line ────────────────────────────────────────────────────────────────


def _files(args: argparse.Namespace, root: Path, report: Report) -> tuple[list[str], list[str]]:
    if args.list:
        files = load_list(args.list)
        scope = runner_entries(root, args.profile) if args.profile else None
        return files, scope or []
    if not args.profile:
        raise Refused("needs_list_or_profile")
    return approved_files(root, args.profile, report), runner_entries(root, args.profile)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dm_source_files.py")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("approved", "eol", "manifest", "mirror"):
        p = sub.add_parser(name)
        p.add_argument("--root", required=True)
        p.add_argument("--profile", choices=PROFILES)
        if name != "approved":
            p.add_argument("--list")
        p.add_argument("--out")
    sub.choices["eol"].add_argument("--expect")
    sub.choices["eol"].add_argument("--write-styles")
    sub.choices["eol"].add_argument("--show", action="store_true")
    sub.choices["manifest"].add_argument("--archive")
    sub.choices["mirror"].add_argument("--dest", required=True)
    args = parser.parse_args(argv)
    report = Report()
    result: dict[str, object] = {"command": args.command}
    code = 0
    try:
        root = canonical_root(args.root)
        if args.command == "approved":
            if not args.profile:
                raise Refused("needs_profile")
            files = approved_files(root, args.profile, report)
            result["approved"] = len(files)
            if args.out:
                Path(args.out).write_text(
                    json.dumps({"profile": args.profile, "files": files}, indent=0) + "\n",
                    encoding="utf-8",
                )
        else:
            files, scope = _files(args, root, report)
            if args.command == "eol":
                expect = None
                if args.expect:
                    expect = json.loads(Path(args.expect).read_text(encoding="utf-8"))["styles"]
                styles, defects = eol_check(root, files, report, expect, scope or None)
                result["styles"] = dict(sorted(Counter(styles.values()).items()))
                result["defects"] = len(defects)
                if args.show:
                    result["defect_files"] = defects
                if args.write_styles:
                    Path(args.write_styles).write_text(
                        json.dumps({"styles": styles}, indent=0, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                code = 1 if defects else 0
            elif args.command == "manifest":
                if not args.out:
                    raise Refused("needs_out")
                archive = Path(args.archive) if args.archive else None
                files_out = manifest(root, files, report, archive)
                Path(args.out).write_text(
                    json.dumps(
                        {"files": files_out, "fingerprint": fingerprint(files_out)},
                        indent=0,
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                result["fingerprint"] = fingerprint(files_out)
            else:
                mirror(root, files, Path(args.dest), report)
        if report.refused:
            code = 2
    except Refused as refused:
        result["refusal"] = refused.category
        code = 2
    result.update(report.as_dict())
    result["exit"] = code
    print(json.dumps(result, indent=1, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
