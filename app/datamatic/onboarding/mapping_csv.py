"""The bounded source-mapping import: parse a small CSV and classify every row.

Documented format (UTF-8, comma-separated, one header line, at most ``MAX_ROWS`` rows and
``MAX_BYTES`` bytes)::

    source_code,destination_kind,destination_key,effective_from,effective_to,exclude_reason
    POS-T-01,outlet,tampines,2026-12-01,,
    POS-X-99,,,2026-12-01,,
    POS-STAFF,,,2026-12-01,,staff_meal

The source and its account are chosen in the request, never in a row. A row maps a code to
one destination by **kind and key** (never by a display name: nothing is guessed), leaves it
unmapped (no destination: it goes to the accountable reviewer), or excludes it with a reason.

Every cell is data. Nothing is evaluated, opened, fetched or looked up by path; a cell that a
spreadsheet would treat as a formula is refused as a value, not interpreted. Classification:

``mapped``     a permitted, known destination with a valid period (``apply`` is false when the
               same mapping already exists: confirming it again changes nothing)
``unmapped``   no destination given
``ambiguous``  the same code points at different destinations in overlapping periods
``invalid``    malformed, out of bounds, unknown or unavailable destination, bad period,
               duplicate, or in conflict with a current mapping
``excluded``   deliberately left out, with a reason
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import date

HEADER = (
    "source_code",
    "destination_kind",
    "destination_key",
    "effective_from",
    "effective_to",
    "exclude_reason",
)
MAX_BYTES = 32_768
MAX_ROWS = 200
CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
REASON = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
DESTINATION_KINDS = ("outlet", "kitchen", "project")
#: Leading characters a spreadsheet would execute. Such a cell is refused as a value.
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")

Status = str  # one of: mapped, unmapped, ambiguous, invalid, excluded


class MappingFileError(ValueError):
    """The file as a whole cannot be previewed. ``code`` is fixed text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Destination:
    kind: str
    key: str
    name: str
    status: str


@dataclass(frozen=True)
class Current:
    """A current mapping for this source and account."""

    source_code: str
    decision: str
    destination_kind: str | None
    destination_key: str | None
    effective_from: date
    effective_to: date | None


@dataclass
class Row:
    line: int
    source_code: str
    destination_kind: str | None
    destination_key: str | None
    destination_name: str | None
    effective_from: str | None
    effective_to: str | None
    exclude_reason: str | None
    status: Status
    reason: str
    apply: bool = False


def _cell(value: str) -> str:
    return value.strip()


def _date(value: str) -> date | None:
    if not value:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError
    return date.fromisoformat(value)


def _overlaps(a_from: date, a_to: date | None, b_from: date, b_to: date | None) -> bool:
    return (b_to is None or a_from <= b_to) and (a_to is None or b_from <= a_to)


def parse(text: str) -> list[list[str]]:
    """Rows of cells (header removed). Raises ``MappingFileError`` for the whole file."""
    raw = text.encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise MappingFileError("file_too_large")
    if "\x00" in text:
        raise MappingFileError("not_text")
    text = text.removeprefix("\ufeff")
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except csv.Error:
        raise MappingFileError("malformed_csv") from None
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise MappingFileError("empty_file")
    if tuple(c.strip().lower() for c in rows[0]) != HEADER:
        raise MappingFileError("unexpected_header")
    body = rows[1:]
    if not body:
        raise MappingFileError("no_rows")
    if len(body) > MAX_ROWS:
        raise MappingFileError("too_many_rows")
    return body


def classify(
    body: Iterable[list[str]],
    destinations: Mapping[tuple[str, str], Destination],
    current: Iterable[Current],
) -> list[Row]:
    """Classify every row. ``destinations`` holds only those the reviewer may map to."""
    out: list[Row] = []
    periods: dict[str, list[tuple[int, date, date | None, tuple[str, str] | None]]] = {}
    existing = list(current)
    for index, cells in enumerate(body, start=2):
        if len(cells) != len(HEADER):
            out.append(
                Row(index, "", None, None, None, None, None, None, "invalid", "malformed_row")
            )
            continue
        code, kind, key, start, end, exclude = (_cell(c) for c in cells)
        row = Row(
            index,
            code,
            kind or None,
            key or None,
            None,
            start or None,
            end or None,
            exclude or None,
            "invalid",
            "",
        )
        out.append(row)
        if any(c.startswith(FORMULA_START) for c in cells if c):
            row.reason = "formula_like_value"
            continue
        if not CODE.fullmatch(code):
            row.reason = "invalid_code"
            continue
        try:
            d_from = _date(start)
            d_to = _date(end)
        except ValueError:
            row.reason = "invalid_date"
            continue
        if d_from is None:
            row.reason = "missing_effective_from"
            continue
        if d_to is not None and d_to < d_from:
            row.reason = "invalid_period"
            continue
        if exclude:
            if kind or key:
                row.reason = "excluded_with_destination"
                continue
            if not REASON.fullmatch(exclude):
                row.reason = "invalid_exclude_reason"
                continue
            row.status, row.reason, row.apply = "excluded", "excluded_by_file", True
            periods.setdefault(code, []).append((index, d_from, d_to, None))
            continue
        if not kind and not key:
            row.status, row.reason = "unmapped", "no_destination"
            continue
        if kind not in DESTINATION_KINDS or not KEY.fullmatch(key):
            row.reason = "invalid_destination"
            continue
        found = destinations.get((kind, key))
        if found is None:
            # Unknown, and outside the reviewer's scope, look the same. No name matching.
            row.reason = "destination_not_available"
            continue
        if found.status == "inactive":
            row.reason = "destination_inactive"
            continue
        row.destination_name = found.name
        row.status, row.reason, row.apply = "mapped", "valid", True
        periods.setdefault(code, []).append((index, d_from, d_to, (kind, key)))

    by_line = {r.line: r for r in out}
    # Inside the file: the same code twice.
    for entries in periods.values():
        for i, (line_a, from_a, to_a, dest_a) in enumerate(entries):
            for line_b, from_b, to_b, dest_b in entries[i + 1 :]:
                if not _overlaps(from_a, to_a, from_b, to_b):
                    continue
                a, b = by_line[line_a], by_line[line_b]
                if dest_a == dest_b:
                    b.status, b.reason, b.apply = "invalid", "duplicate_row", False
                else:
                    for r in (a, b):
                        r.status, r.reason, r.apply = "ambiguous", "ambiguous_code", False
    # Against the current mappings.
    for row in out:
        if row.status not in ("mapped", "excluded") or not row.apply:
            continue
        d_from = date.fromisoformat(row.effective_from or "")
        d_to = date.fromisoformat(row.effective_to) if row.effective_to else None
        for cur in existing:
            if cur.source_code != row.source_code or not _overlaps(
                d_from, d_to, cur.effective_from, cur.effective_to
            ):
                continue
            same = (
                cur.decision == row.status
                and cur.destination_kind == row.destination_kind
                and cur.destination_key == row.destination_key
                and cur.effective_from == d_from
                and cur.effective_to == d_to
            )
            if same:
                row.reason, row.apply = "already_mapped", False
            else:
                row.status, row.reason, row.apply = "invalid", "conflicts_with_current", False
            break
    return out


def summary(rows: Iterable[Row]) -> dict[str, int]:
    counts = dict.fromkeys(("mapped", "unmapped", "ambiguous", "invalid", "excluded"), 0)
    for row in rows:
        counts[row.status] += 1
    return counts


def digest(source: str, account: str, rows: Iterable[Row]) -> str:
    payload = {"source": source, "account": account, "rows": [asdict(r) for r in rows]}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
