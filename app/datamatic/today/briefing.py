"""Build Today and its evidence from one outlet's source records for one trading day.

The builder never invents a value. Each figure is either computed from named source
lines (see :mod:`app.datamatic.today.calculations`) or reported unavailable with its
reason. Evidence is built from the same inputs in the same pass, so a figure and its
evidence always describe the same snapshot. Stale figures are suppressed entirely.

Quantities come from the order and the receipt; a promise date comes only from a
supplier message. Without the message the date is unknown and the quantities stay.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Literal

from app.datamatic.today import models as m
from app.datamatic.today.calculations import (
    Money,
    Outcome,
    PriorDay,
    average_check,
    compare_with_prior,
    count_variance,
    decimal_text,
    outstanding_quantity,
)

#: A required source older than this makes the figures stale.
STALE_AFTER = timedelta(hours=24)
NET_SALES_LINE = 7
COVERS_LINE = 9

SUBJECT_LABELS = {
    "metric:net_sales": "Net sales",
    "metric:covers": "Covers",
    "metric:average_check": "Average check",
    "metric:change_vs_prior_mondays": "Change against the previous four Mondays",
}


@dataclass(frozen=True)
class Line:
    line: int
    label: str
    money: Money | None = None
    count: int | None = None
    text: str | None = None


@dataclass(frozen=True)
class Record:
    record_type: m.RecordType
    record_id: str
    revision: int
    title: str
    business_date: date
    synced_at: datetime
    lines: tuple[Line, ...]

    def get(self, number: int) -> Line:
        for line in self.lines:
            if line.line == number:
                return line
        raise KeyError(f"{self.record_id} has no line {number}")

    def ref(self, line: int | None = None) -> m.RecordRef:
        return m.RecordRef(
            record_type=self.record_type,
            record_id=self.record_id,
            revision=self.revision,
            line=line,
        )


@dataclass(frozen=True)
class OwnerInput:
    key: str
    role: str
    team: str


@dataclass(frozen=True)
class PurchaseOrderInput:
    item_id: str
    rank: int
    owner: OwnerInput
    next_step: str
    order: Record
    ordered_line: int
    receipt: Record
    accepted_line: int
    #: The supplier's message, if any, and the date it promises (its only source).
    message: Record | None = None
    message_line: int | None = None
    promised_date: date | None = None


@dataclass(frozen=True)
class ChecklistInput:
    item_id: str
    rank: int
    owner: OwnerInput
    next_step: str
    checklist: Record
    due_at: datetime
    incomplete_lines: tuple[int, ...]


@dataclass(frozen=True)
class StockCountInput:
    item_id: str
    rank: int
    owner: OwnerInput
    next_step: str
    count: Record
    expected_line: int
    counted_line: int
    due_at: datetime


AttentionInput = PurchaseOrderInput | ChecklistInput | StockCountInput


@dataclass(frozen=True)
class SourceInput:
    source_id: str
    name: str
    synced_at: datetime | None


@dataclass(frozen=True)
class DayInputs:
    """Everything Today needs for one outlet and one trading day."""

    outlet_id: str
    outlet_name: str
    market: str
    timezone: str
    currency: str
    as_of: datetime
    business_date: date
    trading_date: date
    snapshot_id: str
    snapshot_revision: int
    published_at: datetime
    #: The POS daily close for the trading day; None when it has not arrived.
    pos_close: Record | None
    #: When the POS source last synced anything (the last close, possibly an older day).
    pos_last_synced_at: datetime | None
    #: The close says the outlet did not trade that day.
    closed: bool
    #: The previous four same-weekday closes, oldest first; None where one is missing.
    prior_closes: tuple[tuple[date, Record | None], ...]
    sources: tuple[SourceInput, ...]
    attention: tuple[AttentionInput, ...] = ()
    data_label: m.DataLabel = "sample"
    sample_set: str | None = None
    outlets_in_scope: int = 1


@dataclass
class Built:
    today: m.TodayResponse
    evidence: dict[str, m.EvidenceResponse] = field(default_factory=dict)


NUMBER_WORDS = ("No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine")


def _count_words(n: int) -> str:
    return NUMBER_WORDS[n] if 0 <= n < len(NUMBER_WORDS) else str(n)


def _money(value: Money | None) -> m.MoneyValue | None:
    if value is None:
        return None
    return m.MoneyValue(amount=decimal_text(value.amount), currency=value.currency)


def _money_outcome(outcome: Outcome, currency: str) -> m.MoneyValue | None:
    if outcome.value is None:
        return None
    return m.MoneyValue(amount=decimal_text(outcome.value), currency=outcome.currency or currency)


def _source_lines(record: Record, highlight: Sequence[int], outlet_id: str) -> m.SourceRecord:
    return m.SourceRecord(
        ref=record.ref(),
        title=record.title,
        outlet_id=outlet_id,
        business_date=record.business_date,
        synced_at=record.synced_at,
        lines=[
            m.SourceLine(
                line=line.line,
                label=line.label,
                money=_money(line.money),
                count=line.count,
                text=line.text,
                highlighted=line.line in highlight,
            )
            for line in record.lines
        ],
    )


class _Evidence:
    """Collects evidence documents for one snapshot."""

    def __init__(self, inputs: DayInputs, scope: m.Scope, snapshot: m.SnapshotRef) -> None:
        self.inputs, self.scope, self.snapshot = inputs, scope, snapshot
        self.documents: dict[str, m.EvidenceResponse] = {}

    def add(
        self,
        subject: str,
        label: str,
        calculation: m.Calculation,
        records: Sequence[tuple[Record, Sequence[int]]],
        gaps: Sequence[m.Gap] = (),
    ) -> None:
        self.documents[subject] = m.EvidenceResponse(
            data_label=self.inputs.data_label,
            sample_set=self.inputs.sample_set,
            scope=self.scope,
            snapshot=self.snapshot,
            subject=subject,
            subject_label=label,
            calculation=calculation,
            records=[
                _source_lines(record, highlight, self.inputs.outlet_id)
                for record, highlight in records
            ],
            gaps=list(gaps),
        )


def _status(outcome: Outcome) -> m.FigureStatus:
    return "available" if outcome.available else "unavailable"


def build(inputs: DayInputs) -> Built:
    scope = m.Scope(
        outlet_id=inputs.outlet_id,
        outlet_name=inputs.outlet_name,
        market=inputs.market,
        timezone=inputs.timezone,
        business_date=inputs.business_date,
        trading_date=inputs.trading_date,
        currency=inputs.currency,
    )
    sources = [
        m.SourceStatus(
            source_id=s.source_id,
            name=s.name,
            status=(
                "missing"
                if s.synced_at is None
                else "stale" if inputs.as_of - s.synced_at > STALE_AFTER else "current"
            ),
            synced_at=s.synced_at,
        )
        for s in inputs.sources
    ]
    source_coverage = m.SourceCoverage(
        current=sum(1 for s in sources if s.status == "current"),
        expected=len(sources),
        sources=sources,
    )
    gaps = [m.Gap(code="source_not_current") for s in sources if s.status != "current"]
    stale = inputs.pos_close is None and (
        inputs.pos_last_synced_at is None or inputs.as_of - inputs.pos_last_synced_at > STALE_AFTER
    )
    last_synced = (
        inputs.pos_close.synced_at if inputs.pos_close is not None else inputs.pos_last_synced_at
    )
    freshness = m.Freshness(
        status="stale" if stale else "fresh",
        as_of=inputs.as_of,
        last_synced_at=last_synced,
        stale_after_hours=int(STALE_AFTER.total_seconds() // 3600),
    )
    outlet_coverage = m.OutletCoverage(
        reporting=0 if (stale or inputs.pos_close is None) else 1,
        in_scope=inputs.outlets_in_scope,
    )

    def response(**fields: Any) -> m.TodayResponse:
        return m.TodayResponse(
            data_label=inputs.data_label,
            sample_set=inputs.sample_set,
            scope=scope,
            freshness=freshness,
            source_coverage=source_coverage,
            outlet_coverage=outlet_coverage,
            **fields,
        )

    if stale or inputs.pos_close is None:
        # Nothing current to show: suppress every figure; say when the last sync was.
        return Built(
            response(
                status="stale",
                snapshot=None,
                performance=None,
                attention=[],
                owners=[],
                gaps=[*gaps, m.Gap(code="figures_stale")],
            )
        )

    snapshot = m.SnapshotRef(
        snapshot_id=inputs.snapshot_id,
        revision=inputs.snapshot_revision,
        published_at=inputs.published_at,
    )
    evidence = _Evidence(inputs, scope, snapshot)
    attention = [_attention(item, inputs, evidence) for item in inputs.attention]
    attention.sort(key=lambda a: a.rank)
    owners: dict[str, m.OwnerOption] = {}
    for item in attention:
        owners.setdefault(item.owner.key, m.OwnerOption(key=item.owner.key, label=item.owner.role))
    for item in attention:
        if item.deadline.status == "unknown" and item.kind == "purchase_order":
            gaps.append(m.Gap(code="promise_date_unsupported", subject=item.subject))

    if inputs.closed:
        return Built(
            response(
                status="empty",
                snapshot=snapshot,
                performance=None,
                attention=attention,
                owners=list(owners.values()),
                gaps=[*gaps, m.Gap(code="no_trading_recorded")],
            ),
            evidence.documents,
        )

    performance, perf_gaps = _performance(inputs, inputs.pos_close, evidence)
    gaps.extend(perf_gaps)
    figures = (
        performance.net_sales,
        performance.covers,
        performance.average_check,
        performance.comparison,
    )
    incomplete = bool(gaps) or any(f.status == "unavailable" for f in figures)
    status: Literal["ready", "partial"] = "partial" if incomplete else "ready"
    return Built(
        response(
            status=status,
            snapshot=snapshot,
            performance=performance,
            attention=attention,
            owners=list(owners.values()),
            gaps=gaps,
        ),
        evidence.documents,
    )


def _performance(
    inputs: DayInputs, close: Record, evidence: _Evidence
) -> tuple[m.Performance, list[m.Gap]]:
    currency = inputs.currency
    sales_line, covers_line = close.get(NET_SALES_LINE), close.get(COVERS_LINE)
    net_sales, covers = sales_line.money, covers_line.count
    gaps: list[m.Gap] = []

    sales_input = m.CalculationInput(
        key="net-sales",
        label="Net sales",
        trading_date=inputs.trading_date,
        money=_money(net_sales),
        count=None,
        source=close.ref(NET_SALES_LINE),
    )
    covers_input = m.CalculationInput(
        key="covers",
        label="Covers",
        trading_date=inputs.trading_date,
        money=None,
        count=covers,
        source=close.ref(COVERS_LINE),
    )
    evidence.add(
        "metric:net_sales",
        SUBJECT_LABELS["metric:net_sales"],
        m.Calculation(
            subject="metric:net_sales",
            kind="definition",
            definition="Net sales for the trading day, as recorded on the POS daily close.",
            formula=None,
            inputs=[sales_input],
            steps=[],
            status="available" if net_sales is not None else "unavailable",
            reason=None if net_sales is not None else "missing_input",
        ),
        [(close, [NET_SALES_LINE])],
    )
    evidence.add(
        "metric:covers",
        SUBJECT_LABELS["metric:covers"],
        m.Calculation(
            subject="metric:covers",
            kind="definition",
            definition="Covers (guests served) for the trading day, from the POS daily close.",
            formula=None,
            inputs=[covers_input],
            steps=[],
            status="available" if covers is not None else "unavailable",
            reason=None if covers is not None else "missing_input",
        ),
        [(close, [COVERS_LINE])],
    )

    avg = average_check(net_sales, covers)
    evidence.add(
        "metric:average_check",
        SUBJECT_LABELS["metric:average_check"],
        m.Calculation(
            subject="metric:average_check",
            kind="formula",
            definition="Average spend per cover on the trading day.",
            formula="Net sales ÷ covers",
            inputs=[sales_input, covers_input],
            steps=(
                [
                    m.CalculationStep(
                        key="result",
                        label="Average check",
                        money=_money_outcome(avg, currency),
                        count=None,
                        percent=None,
                    )
                ]
                if avg.available
                else []
            ),
            status=_status(avg),
            reason=avg.reason,
        ),
        [(close, [NET_SALES_LINE, COVERS_LINE])],
    )

    prior = [
        PriorDay(day, record.get(NET_SALES_LINE).money if record is not None else None)
        for day, record in inputs.prior_closes
    ]
    comparison = compare_with_prior(net_sales, prior)
    missing_days = [day for day, record in inputs.prior_closes if record is None]
    if missing_days:
        gaps.append(m.Gap(code="comparison_day_missing", subject="metric:change_vs_prior_mondays"))
    prior_inputs = [
        m.CalculationInput(
            key=f"prior-{day.isoformat()}",
            label="Net sales",
            trading_date=day,
            money=_money(record.get(NET_SALES_LINE).money),
            count=None,
            source=record.ref(NET_SALES_LINE),
        )
        for day, record in inputs.prior_closes
        if record is not None
    ]
    steps: list[m.CalculationStep] = []
    if comparison.mean.available:
        steps.append(
            m.CalculationStep(
                key="mean",
                label="Mean of the previous four Mondays",
                money=_money_outcome(comparison.mean, currency),
                count=None,
                percent=None,
            )
        )
        steps.append(
            m.CalculationStep(
                key="difference",
                label="Difference",
                money=_money_outcome(comparison.difference, currency),
                count=None,
                percent=None,
            )
        )
    if comparison.change_percent.available and comparison.change_percent.value is not None:
        steps.append(
            m.CalculationStep(
                key="result",
                label="Change",
                money=None,
                count=None,
                percent=decimal_text(comparison.change_percent.value),
            )
        )
    evidence.add(
        "metric:change_vs_prior_mondays",
        SUBJECT_LABELS["metric:change_vs_prior_mondays"],
        m.Calculation(
            subject="metric:change_vs_prior_mondays",
            kind="formula",
            definition=(
                "Net sales compared with the mean of the same weekday in each of the "
                "previous four weeks at this outlet. Withheld unless all four days exist."
            ),
            formula="(Net sales − mean of the previous four Mondays) ÷ that mean",
            inputs=[sales_input, *prior_inputs],
            steps=steps,
            status=_status(comparison.change_percent),
            reason=comparison.change_percent.reason,
        ),
        [(close, [NET_SALES_LINE])]
        + [(record, [NET_SALES_LINE]) for _, record in inputs.prior_closes if record is not None],
        (
            [m.Gap(code="comparison_day_missing", subject="metric:change_vs_prior_mondays")]
            if missing_days
            else []
        ),
    )

    chart = [
        m.ChartDay(
            trading_date=day,
            status="available" if record is not None else "missing",
            net_sales=_money(record.get(NET_SALES_LINE).money) if record is not None else None,
            is_current=False,
        )
        for day, record in inputs.prior_closes
    ] + [
        m.ChartDay(
            trading_date=inputs.trading_date,
            status="available" if net_sales is not None else "missing",
            net_sales=_money(net_sales),
            is_current=True,
        )
    ]
    performance = m.Performance(
        net_sales=m.MoneyFigure(
            subject="metric:net_sales",
            status="available" if net_sales is not None else "unavailable",
            value=_money(net_sales),
            reason=None if net_sales is not None else "missing_input",
        ),
        covers=m.CountFigure(
            subject="metric:covers",
            status="available" if covers is not None else "unavailable",
            value=covers,
            reason=None if covers is not None else "missing_input",
        ),
        average_check=m.MoneyFigure(
            subject="metric:average_check",
            status=_status(avg),
            value=_money_outcome(avg, currency),
            reason=avg.reason,
        ),
        comparison=m.ComparisonFigure(
            subject="metric:change_vs_prior_mondays",
            status=_status(comparison.change_percent),
            change_percent=(
                decimal_text(comparison.change_percent.value)
                if comparison.change_percent.value is not None
                else None
            ),
            difference=_money_outcome(comparison.difference, currency),
            mean=_money_outcome(comparison.mean, currency),
            days_expected=comparison.days_expected,
            days_available=comparison.days_available,
            reason=comparison.change_percent.reason,
        ),
        chart=chart,
    )
    return performance, gaps


def _deadline_for(due_at: datetime, as_of: datetime, basis: m.RecordRef) -> m.Deadline:
    return m.Deadline(
        status="overdue" if due_at <= as_of else "due",
        due_at=due_at,
        due_date=None,
        basis=basis,
    )


def _attention(item: AttentionInput, inputs: DayInputs, evidence: _Evidence) -> m.AttentionItem:
    owner = m.Owner(key=item.owner.key, role=item.owner.role, team=item.owner.team)
    subject = f"exception:{item.item_id}"
    if isinstance(item, PurchaseOrderInput):
        ordered = item.order.get(item.ordered_line).count
        accepted = item.receipt.get(item.accepted_line).count
        if ordered is None or accepted is None:
            raise ValueError("An order and its receipt must state quantities.")
        due = outstanding_quantity(ordered, accepted)
        has_promise = (
            item.message is not None
            and item.message_line is not None
            and item.promised_date is not None
        )
        deadline = (
            m.Deadline(
                status="promised",
                due_at=None,
                due_date=item.promised_date,
                basis=item.message.ref(item.message_line),  # type: ignore[union-attr]
            )
            if has_promise
            else m.Deadline(status="unknown", due_at=None, due_date=None, basis=None)
        )
        records: list[tuple[Record, Sequence[int]]] = [
            (item.order, [item.ordered_line]),
            (item.receipt, [item.accepted_line]),
        ]
        if has_promise and item.message is not None and item.message_line is not None:
            records.append((item.message, [item.message_line]))
        evidence.add(
            subject,
            f"{item.order.record_id} · units still due",
            m.Calculation(
                subject=subject,
                kind="formula",
                definition=(
                    "Units still due on the order. The order and the receipt set the "
                    "quantities; only a supplier message can set a promise date."
                ),
                formula="Ordered − accepted",
                inputs=[
                    m.CalculationInput(
                        key="ordered",
                        label="Ordered",
                        trading_date=None,
                        money=None,
                        count=ordered,
                        source=item.order.ref(item.ordered_line),
                    ),
                    m.CalculationInput(
                        key="accepted",
                        label="Accepted",
                        trading_date=None,
                        money=None,
                        count=accepted,
                        source=item.receipt.ref(item.accepted_line),
                    ),
                ],
                steps=[
                    m.CalculationStep(
                        key="result", label="Still due", money=None, count=due, percent=None
                    )
                ],
                status="available",
                reason=None,
            ),
            records,
            [] if has_promise else [m.Gap(code="promise_date_unsupported", subject=subject)],
        )
        return m.AttentionItem(
            item_id=item.item_id,
            subject=subject,
            rank=item.rank,
            kind="purchase_order",
            title=f"{_count_words(due)} unit{'s' if due != 1 else ''} still due",
            record=item.order.ref(),
            summary=f"{accepted} of {ordered} accepted",
            owner=owner,
            next_step=item.next_step,
            deadline=deadline,
            facts=[
                m.QuantityFact(key="ordered", value=ordered),
                m.QuantityFact(key="accepted", value=accepted),
                m.QuantityFact(key="outstanding", value=due),
            ],
            supporting_records=[record.ref() for record, _ in records],
        )
    if isinstance(item, ChecklistInput):
        incomplete = len(item.incomplete_lines)
        deadline = _deadline_for(item.due_at, inputs.as_of, item.checklist.ref())
        evidence.add(
            subject,
            f"{item.checklist.record_id} · opening checklist",
            m.Calculation(
                subject=subject,
                kind="definition",
                definition=(
                    "Items on the opening checklist not yet marked done, against the time "
                    "the checklist is due."
                ),
                formula=None,
                inputs=[],
                steps=[],
                status="available",
                reason=None,
            ),
            [(item.checklist, list(item.incomplete_lines))],
        )
        overdue = deadline.status == "overdue"
        return m.AttentionItem(
            item_id=item.item_id,
            subject=subject,
            rank=item.rank,
            kind="checklist",
            title="Opening checklist overdue" if overdue else "Opening checklist due",
            record=item.checklist.ref(),
            summary=f"{_count_words(incomplete)} item{'s' if incomplete != 1 else ''} incomplete",
            owner=owner,
            next_step=item.next_step,
            deadline=deadline,
            facts=[],
            supporting_records=[item.checklist.ref()],
        )
    expected = item.count.get(item.expected_line).count
    counted = item.count.get(item.counted_line).count
    if expected is None or counted is None:
        raise ValueError("A stock count must state expected and counted quantities.")
    variance = count_variance(expected, counted)
    evidence.add(
        subject,
        f"{item.count.record_id} · stock count",
        m.Calculation(
            subject=subject,
            kind="formula",
            definition="Difference between the counted quantity and the quantity on record.",
            formula="Counted − expected",
            inputs=[
                m.CalculationInput(
                    key="expected",
                    label="Expected",
                    trading_date=None,
                    money=None,
                    count=expected,
                    source=item.count.ref(item.expected_line),
                ),
                m.CalculationInput(
                    key="counted",
                    label="Counted",
                    trading_date=None,
                    money=None,
                    count=counted,
                    source=item.count.ref(item.counted_line),
                ),
            ],
            steps=[
                m.CalculationStep(
                    key="result", label="Variance", money=None, count=variance, percent=None
                )
            ],
            status="available",
            reason=None,
        ),
        [(item.count, [item.expected_line, item.counted_line])],
    )
    return m.AttentionItem(
        item_id=item.item_id,
        subject=subject,
        rank=item.rank,
        kind="stock_count",
        title="Stock count needs review",
        record=item.count.ref(),
        summary=f"{expected} expected, {counted} counted",
        owner=owner,
        next_step=item.next_step,
        deadline=_deadline_for(item.due_at, inputs.as_of, item.count.ref()),
        facts=[
            m.QuantityFact(key="expected", value=expected),
            m.QuantityFact(key="counted", value=counted),
            m.QuantityFact(key="variance", value=variance),
        ],
        supporting_records=[item.count.ref()],
    )
