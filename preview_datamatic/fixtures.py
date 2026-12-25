"""Load the versioned synthetic set and build each outlet's Today for a named scenario.

Every scenario that changes data has its own snapshot ID, so evidence can never be
attached to a value from a different version. The clock is frozen at the set's
``frozen_at`` (Tuesday 19 January 2027, 08:00 Asia/Singapore).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Literal, get_args
from zoneinfo import ZoneInfo

from app.datamatic.today import models as m
from app.datamatic.today.briefing import (
    AttentionInput,
    Built,
    ChecklistInput,
    DayInputs,
    Line,
    OwnerInput,
    PurchaseOrderInput,
    Record,
    SourceInput,
    StockCountInput,
    build,
)
from app.datamatic.today.calculations import Money, parse_amount

SET_DIR = Path(__file__).resolve().parent / "fixtures" / "v1"

#: Data scenarios. Each is a different synthetic dataset with its own snapshot ID.
DataScenario = Literal["normal", "no_message", "stale", "empty", "revised", "zero_covers"]
DATA_SCENARIOS: tuple[str, ...] = get_args(DataScenario)


def _utc(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("Fixture timestamps must be UTC.")
    return value.astimezone(UTC)


def _read(name: str) -> Any:
    return json.loads((SET_DIR / name).read_text(encoding="utf-8"))


@dataclass(frozen=True)
class SampleSet:
    sample_set: str
    frozen_at: datetime
    viewer: m.Viewer
    listed: tuple[m.OutletOption, ...]
    granted: frozenset[str]
    default_outlet_id: str

    def outlet(self, outlet_id: str) -> m.OutletOption | None:
        return next((o for o in self.listed if o.outlet_id == outlet_id), None)


@cache
def sample_set() -> SampleSet:
    raw = _read("set.json")
    listed = tuple(m.OutletOption.model_validate(o) for o in raw["listed_outlets"])
    granted = frozenset(raw["granted_outlets"])
    if not granted <= {o.outlet_id for o in listed}:
        raise ValueError("A granted outlet must be listed.")
    return SampleSet(
        sample_set=raw["sample_set"],
        frozen_at=_utc(raw["frozen_at"]),
        viewer=m.Viewer.model_validate(raw["viewer"]),
        listed=listed,
        granted=granted,
        default_outlet_id=raw["default_outlet_id"],
    )


def _record(raw: dict[str, Any]) -> Record:
    lines = []
    for line in raw["lines"]:
        money = Money(parse_amount(line["amount"]), line["currency"]) if "amount" in line else None
        lines.append(
            Line(
                line=line["line"],
                label=line["label"],
                money=money,
                count=line.get("count"),
                text=line.get("text"),
            )
        )
    return Record(
        record_type=raw["record_type"],
        record_id=raw["record_id"],
        revision=raw["revision"],
        title=raw["title"],
        business_date=date.fromisoformat(raw["business_date"]),
        synced_at=_utc(raw["synced_at"]),
        lines=tuple(lines),
    )


def _owner(raw: dict[str, Any]) -> OwnerInput:
    return OwnerInput(key=raw["key"], role=raw["role"], team=raw["team"])


def _attention(raw: dict[str, Any], records: dict[str, Record]) -> AttentionInput:
    common = {
        "item_id": raw["item_id"],
        "rank": raw["rank"],
        "owner": _owner(raw["owner"]),
        "next_step": raw["next_step"],
    }
    if raw["kind"] == "purchase_order":
        message = records.get(raw["message"]) if raw.get("message") else None
        return PurchaseOrderInput(
            **common,
            order=records[raw["order"]],
            ordered_line=raw["ordered_line"],
            receipt=records[raw["receipt"]],
            accepted_line=raw["accepted_line"],
            message=message,
            message_line=raw.get("message_line") if message else None,
            promised_date=date.fromisoformat(raw["promised_date"]) if message else None,
        )
    if raw["kind"] == "checklist":
        return ChecklistInput(
            **common,
            checklist=records[raw["checklist"]],
            due_at=_utc(raw["due_at"]),
            incomplete_lines=tuple(raw["incomplete_lines"]),
        )
    if raw["kind"] == "stock_count":
        return StockCountInput(
            **common,
            count=records[raw["count"]],
            expected_line=raw["expected_line"],
            counted_line=raw["counted_line"],
            due_at=_utc(raw["due_at"]),
        )
    raise ValueError("Unknown attention kind in the fixture.")


def _revise(record: Record, revision: int, synced_at: datetime, **lines: Line) -> Record:
    changed = {line.line: line for line in lines.values()}
    return replace(
        record,
        revision=revision,
        synced_at=synced_at,
        lines=tuple(changed.get(line.line, line) for line in record.lines),
    )


@cache
def day_inputs(outlet_id: str, scenario: DataScenario = "normal") -> DayInputs:
    """One outlet's inputs for one scenario. Raises KeyError for an outlet with no data."""
    if scenario not in DATA_SCENARIOS:
        raise ValueError("Unknown scenario.")
    meta = sample_set()
    outlet = meta.outlet(outlet_id)
    if outlet is None or outlet_id not in meta.granted:
        raise KeyError(outlet_id)
    raw = _read(f"{outlet_id}.json")
    records = {r["record_id"]: _record(r) for r in raw["records"]}
    zone = ZoneInfo(outlet.timezone)
    business_date = meta.frozen_at.astimezone(zone).date()
    trading_date = date.fromisoformat(raw["trading_date"])
    if trading_date != business_date - timedelta(days=1):
        raise ValueError("The fixture's trading day must be the outlet's previous local day.")
    revision = raw["snapshot"]["revision"]
    published_at = _utc(raw["snapshot"]["published_at"])
    sources = [
        SourceInput(
            source_id=s["source_id"],
            name=s["name"],
            synced_at=_utc(s["synced_at"]) if s["synced_at"] else None,
        )
        for s in raw["sources"]
    ]
    pos_close: Record | None = records[raw["pos_close"]]
    pos_last_synced_at = pos_close.synced_at if pos_close else None
    closed = False
    attention_raw = list(raw["attention"])
    suffix = ""

    if scenario == "revised" and pos_close is not None:
        # The POS close was corrected after first publication: a new record revision and a
        # new snapshot. Evidence for the first snapshot stays exactly as it was.
        revision = 2
        published_at = published_at + timedelta(minutes=3)
        net = pos_close.get(7)
        if net.money is None:
            raise ValueError("The fixture's POS close must state net sales.")
        corrected = replace(net, money=Money(parse_amount("12520.00"), net.money.currency))
        pos_close = _revise(pos_close, 2, pos_close.synced_at + timedelta(minutes=2), net=corrected)
        records[pos_close.record_id] = pos_close
    elif scenario == "no_message":
        # The supplier's message is withdrawn: the promise date goes, the quantities stay.
        suffix = "-nomsg"
        message_keys = {"message", "message_line", "promised_date"}
        attention_raw = [
            (
                {k: v for k, v in a.items() if k not in message_keys}
                if a["kind"] == "purchase_order"
                else a
            )
            for a in attention_raw
        ]
    elif scenario == "stale":
        # Monday's close never arrived; the POS source last synced Sunday's close.
        pos_close = None
        pos_last_synced_at = datetime(2027, 1, 17, 23, 54, tzinfo=UTC)
        sources = [
            replace(s, synced_at=pos_last_synced_at) if s.source_id == "pos" else s for s in sources
        ]
    elif scenario == "empty" and pos_close is not None:
        suffix = "-closed"
        closed = True
        pos_close = replace(
            pos_close,
            lines=(
                Line(7, "Net sales", money=Money(parse_amount("0.00"), outlet.currency)),
                Line(8, "Trading day", text="Outlet closed (synthetic)"),
                Line(9, "Covers", count=0),
            ),
        )
        records[pos_close.record_id] = pos_close
        attention_raw = []
    elif scenario == "zero_covers" and pos_close is not None:
        suffix = "-zerocovers"
        pos_close = _revise(
            pos_close, pos_close.revision, pos_close.synced_at, covers=Line(9, "Covers", count=0)
        )
        records[pos_close.record_id] = pos_close

    snapshot_id = f"snap-{outlet_id}-{trading_date.strftime('%Y%m%d')}{suffix}-r{revision}"
    prior = tuple(
        (date.fromisoformat(day), records[rid] if rid else None) for day, rid in raw["prior_closes"]
    )
    return DayInputs(
        outlet_id=outlet_id,
        outlet_name=outlet.name,
        market=outlet.market,
        timezone=outlet.timezone,
        currency=outlet.currency,
        as_of=meta.frozen_at,
        business_date=business_date,
        trading_date=trading_date,
        snapshot_id=snapshot_id,
        snapshot_revision=revision,
        published_at=published_at,
        pos_close=pos_close,
        pos_last_synced_at=pos_last_synced_at,
        closed=closed,
        prior_closes=prior,
        sources=tuple(sources),
        attention=tuple(_attention(a, records) for a in attention_raw),
        data_label="sample",
        sample_set=meta.sample_set,
    )


@cache
def built(outlet_id: str, scenario: DataScenario = "normal") -> Built:
    return build(day_inputs(outlet_id, scenario))
