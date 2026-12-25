"""Typed Today, calculation and evidence responses (DM-03).

Every response carries its scope (outlet, trading date, timezone, currency), the
snapshot it was built from, and where each figure came from. Money is a decimal
string plus an ISO 4217 code; there are no floats anywhere. Timestamps are UTC.
A figure that cannot be computed is ``unavailable`` with a fixed reason, never zero.

DM-03 serves these shapes only from the isolated preview harness, with synthetic
data. No route in the normal application uses them yet (DM-06 does).
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.datamatic.today.calculations import UnavailableReason

DecimalText = Annotated[str, StringConstraints(pattern=r"^-?[0-9]+(\.[0-9]+)?$")]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Subject = Annotated[str, StringConstraints(pattern=r"^(metric|exception):[a-z0-9_-]{1,64}$")]
RecordId = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2,4}-[0-9]{3,6}$")]
SnapshotId = Annotated[str, StringConstraints(pattern=r"^snap-[a-z0-9-]{1,80}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=200)]

RecordType = Literal[
    "pos_daily_close",
    "purchase_order",
    "goods_receipt",
    "supplier_message",
    "opening_checklist",
    "stock_count",
]
GapCode = Literal[
    "comparison_day_missing",
    "source_not_current",
    "promise_date_unsupported",
    "figures_stale",
    "no_trading_recorded",
]
FigureStatus = Literal["available", "unavailable"]
DataLabel = Literal["sample", "live"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MoneyValue(Strict):
    amount: DecimalText
    currency: CurrencyCode


class RecordRef(Strict):
    """A source record and, when the reference is to one line, that line."""

    record_type: RecordType
    record_id: RecordId
    revision: int = Field(ge=1)
    line: int | None = Field(default=None, ge=1)


class Scope(Strict):
    outlet_id: Identifier
    outlet_name: Label
    market: Label
    timezone: Label
    #: The outlet's local date when the snapshot was read ("today").
    business_date: date
    #: The trading day the figures describe (yesterday, in the outlet's timezone).
    trading_date: date
    currency: CurrencyCode


class SnapshotRef(Strict):
    """An immutable published snapshot. A changed snapshot gets a new ID."""

    snapshot_id: SnapshotId
    revision: int = Field(ge=1)
    published_at: AwareDatetime


class SourceStatus(Strict):
    source_id: Identifier
    name: Label
    #: ``stale``: synced, but longer ago than the freshness window allows.
    status: Literal["current", "stale", "missing"]
    synced_at: AwareDatetime | None


class SourceCoverage(Strict):
    """Sources this outlet's Today depends on, and how many are current."""

    current: int = Field(ge=0)
    expected: int = Field(ge=0)
    sources: list[SourceStatus]


class OutletCoverage(Strict):
    """Outlets in the selected scope, and how many have reported (separate from sources)."""

    reporting: int = Field(ge=0)
    in_scope: int = Field(ge=0)


class Freshness(Strict):
    status: Literal["fresh", "stale"]
    as_of: AwareDatetime
    last_synced_at: AwareDatetime | None
    stale_after_hours: int = Field(ge=1)


class Gap(Strict):
    """Something known to be missing. Shown to people; never filled in."""

    code: GapCode
    subject: Subject | None = None


class MoneyFigure(Strict):
    subject: Subject
    status: FigureStatus
    value: MoneyValue | None
    reason: UnavailableReason | None


class CountFigure(Strict):
    subject: Subject
    status: FigureStatus
    value: int | None
    reason: UnavailableReason | None


class ChartDay(Strict):
    trading_date: date
    status: Literal["available", "missing"]
    net_sales: MoneyValue | None
    is_current: bool


class ComparisonFigure(Strict):
    subject: Subject
    status: FigureStatus
    change_percent: DecimalText | None
    difference: MoneyValue | None
    mean: MoneyValue | None
    days_expected: int = Field(ge=1)
    days_available: int = Field(ge=0)
    reason: UnavailableReason | None


class Performance(Strict):
    net_sales: MoneyFigure
    covers: CountFigure
    average_check: MoneyFigure
    comparison: ComparisonFigure
    #: The trading day and the four comparison days, oldest first.
    chart: list[ChartDay]


class Owner(Strict):
    key: Identifier
    role: Label
    team: Label


class Deadline(Strict):
    """When something is due, and the record that says so. ``unknown`` has no basis."""

    status: Literal["promised", "due", "overdue", "unknown"]
    due_at: AwareDatetime | None
    #: A date with no time, in the outlet's timezone (a promise "on Thursday").
    due_date: date | None
    basis: RecordRef | None


class QuantityFact(Strict):
    key: Literal["ordered", "accepted", "outstanding", "expected", "counted", "variance"]
    value: int


class AttentionItem(Strict):
    item_id: Identifier
    subject: Subject
    rank: int = Field(ge=1)
    kind: Literal["purchase_order", "checklist", "stock_count"]
    title: Label
    record: RecordRef
    summary: Label
    owner: Owner
    next_step: Label
    deadline: Deadline
    facts: list[QuantityFact]
    supporting_records: list[RecordRef]


class OwnerOption(Strict):
    key: Identifier
    label: Label


class TodayResponse(Strict):
    data_label: DataLabel
    #: The versioned synthetic set this preview response came from; null for live data.
    sample_set: Label | None
    status: Literal["ready", "partial", "stale", "empty"]
    scope: Scope
    #: Null when the figures are stale: there is no current snapshot to show.
    snapshot: SnapshotRef | None
    freshness: Freshness
    source_coverage: SourceCoverage
    outlet_coverage: OutletCoverage
    #: Null when stale or when no trading was recorded.
    performance: Performance | None
    attention: list[AttentionItem]
    owners: list[OwnerOption]
    gaps: list[Gap]


class CalculationInput(Strict):
    key: Identifier
    label: Label
    trading_date: date | None
    money: MoneyValue | None
    count: int | None
    source: RecordRef


class CalculationStep(Strict):
    key: Literal["mean", "difference", "result"]
    label: Label
    money: MoneyValue | None
    count: int | None
    percent: DecimalText | None


class Calculation(Strict):
    subject: Subject
    kind: Literal["definition", "formula"]
    definition: Label
    formula: Label | None
    inputs: list[CalculationInput]
    steps: list[CalculationStep]
    status: FigureStatus
    reason: UnavailableReason | None


class SourceLine(Strict):
    line: int = Field(ge=1)
    label: Label
    money: MoneyValue | None
    count: int | None
    text: Annotated[str, StringConstraints(max_length=500)] | None
    highlighted: bool


class SourceRecord(Strict):
    ref: RecordRef
    title: Label
    outlet_id: Identifier
    business_date: date
    synced_at: AwareDatetime
    lines: list[SourceLine]


class EvidenceResponse(Strict):
    data_label: DataLabel
    sample_set: Label | None
    scope: Scope
    snapshot: SnapshotRef
    subject: Subject
    subject_label: Label
    calculation: Calculation
    records: list[SourceRecord]
    gaps: list[Gap]


class Viewer(Strict):
    display_name: Label
    role: Label


class OutletOption(Strict):
    outlet_id: Identifier
    name: Label
    market: Label
    timezone: Label
    currency: CurrencyCode


class OutletsResponse(Strict):
    data_label: DataLabel
    sample_set: Label | None
    viewer: Viewer
    outlets: list[OutletOption]
    default_outlet_id: Identifier
