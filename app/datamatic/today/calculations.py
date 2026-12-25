"""Decimal arithmetic for Today's figures. No floats, no formatting, no guessing.

Every function returns either a value or the reason there is none. A missing input,
a zero denominator, an incomplete comparison or mixed currencies is an *unavailable*
result with a fixed reason code; it is never replaced by zero, an estimate or a sum
across currencies. Formatting for people is the frontend's job.

Rounding: money to cents and percentages to one decimal place, both half-up, applied
once to the final value. Intermediate values (a mean of four amounts) stay exact.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

CENT = Decimal("0.01")
TENTH = Decimal("0.1")
HUNDRED = Decimal(100)
#: The comparison Today shows: the same weekday in each of the previous four weeks.
COMPARISON_DAYS = 4

UnavailableReason = Literal[
    "zero_covers",
    "zero_base",
    "comparison_incomplete",
    "currency_mismatch",
    "missing_input",
    "stale",
]


class CalculationError(ValueError):
    """An input that is not a usable amount. The message holds no value."""


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite():
            raise CalculationError("An amount must be a finite Decimal.")
        if len(self.currency) != 3 or not self.currency.isalpha() or not self.currency.isupper():
            raise CalculationError("A currency must be a three-letter ISO 4217 code.")


def parse_amount(text: str) -> Decimal:
    """A decimal string such as ``100.00``. Floats and other types are refused."""
    if not isinstance(text, str):
        raise CalculationError("Amounts are decimal strings, never floats.")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise CalculationError("Not a decimal amount.") from None
    if not value.is_finite():
        raise CalculationError("Not a finite amount.")
    return value


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def tenths(value: Decimal) -> Decimal:
    return value.quantize(TENTH, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Outcome:
    """A result, or the reason there is none. Exactly one of the two is set."""

    value: Decimal | None
    reason: UnavailableReason | None = None
    currency: str | None = None

    @property
    def available(self) -> bool:
        return self.value is not None


def unavailable(reason: UnavailableReason) -> Outcome:
    return Outcome(None, reason)


def average_check(net_sales: Money | None, covers: int | None) -> Outcome:
    """Net sales ÷ covers. Zero covers: unavailable, never a division or a zero."""
    if net_sales is None or covers is None:
        return unavailable("missing_input")
    if covers < 0:
        raise CalculationError("Covers cannot be negative.")
    if covers == 0:
        return unavailable("zero_covers")
    return Outcome(cents(net_sales.amount / Decimal(covers)), currency=net_sales.currency)


@dataclass(frozen=True)
class PriorDay:
    trading_date: date
    net_sales: Money | None


@dataclass(frozen=True)
class Comparison:
    """Today against the mean of the same weekday in each of the previous four weeks."""

    mean: Outcome
    difference: Outcome
    change_percent: Outcome
    days_expected: int
    days_available: int

    @property
    def available(self) -> bool:
        return self.change_percent.available


def compare_with_prior(current: Money | None, prior: list[PriorDay]) -> Comparison:
    """Withhold the whole comparison when any input is missing or currencies differ.

    A missing day is never skipped, averaged over three, or filled in: the comparison is
    unavailable and the caller shows how many of the four days exist.
    """
    available = [d.net_sales for d in prior if d.net_sales is not None]
    expected, have = COMPARISON_DAYS, len(available)

    def withheld(reason: UnavailableReason) -> Comparison:
        return Comparison(
            unavailable(reason), unavailable(reason), unavailable(reason), expected, have
        )

    if current is None:
        return withheld("missing_input")
    if len(prior) != expected or have != expected:
        return withheld("comparison_incomplete")
    if any(m.currency != current.currency for m in available):
        return withheld("currency_mismatch")
    currency = current.currency
    total = sum((m.amount for m in available), Decimal(0))
    mean = total / Decimal(expected)  # exact for four inputs in cents
    difference = current.amount - mean
    if mean == 0:
        return Comparison(
            Outcome(cents(mean), currency=currency),
            Outcome(cents(difference), currency=currency),
            unavailable("zero_base"),
            expected,
            have,
        )
    return Comparison(
        Outcome(cents(mean), currency=currency),
        Outcome(cents(difference), currency=currency),
        Outcome(tenths(difference / mean * HUNDRED)),
        expected,
        have,
    )


def outstanding_quantity(ordered: int, accepted: int) -> int:
    """Units still due on an order. Swapped or impossible quantities are refused."""
    if ordered < 0 or accepted < 0:
        raise CalculationError("Quantities cannot be negative.")
    if accepted > ordered:
        raise CalculationError("Accepted exceeds ordered: refusing to report a negative balance.")
    return ordered - accepted


def count_variance(expected: int, counted: int) -> int:
    """Counted minus expected: negative means fewer on hand than the record says."""
    if expected < 0 or counted < 0:
        raise CalculationError("Counts cannot be negative.")
    return counted - expected


def decimal_text(value: Decimal) -> str:
    """The canonical wire form: plain digits, no exponent, no grouping."""
    return format(value, "f")
