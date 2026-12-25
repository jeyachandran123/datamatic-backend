"""DM-03 Today arithmetic: decimals only, explicit unavailability, no guessing."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.datamatic.today.calculations import (
    CalculationError,
    Money,
    PriorDay,
    average_check,
    compare_with_prior,
    count_variance,
    decimal_text,
    outstanding_quantity,
    parse_amount,
)

SGD = "SGD"


def sgd(text: str) -> Money:
    return Money(parse_amount(text), SGD)


MONDAYS = [date(2026, 12, 21), date(2026, 12, 28), date(2027, 1, 4), date(2027, 1, 11)]
PRIOR = ["11400.00", "12300.00", "11700.00", "12600.00"]


def prior(values: list[str | None], currency: str = SGD) -> list[PriorDay]:
    return [
        PriorDay(day, Money(parse_amount(v), currency) if v is not None else None)
        for day, v in zip(MONDAYS, values, strict=True)
    ]


def test_the_specified_tampines_figures() -> None:
    avg = average_check(sgd("12480.00"), 312)
    assert avg.value == Decimal("40.00") and avg.currency == SGD
    comparison = compare_with_prior(sgd("12480.00"), prior(PRIOR))
    assert comparison.mean.value == Decimal("12000.00")
    assert comparison.difference.value == Decimal("480.00")
    assert comparison.change_percent.value == Decimal("4.0")
    assert (comparison.days_expected, comparison.days_available) == (4, 4)
    assert decimal_text(comparison.change_percent.value) == "4.0"


def test_zero_covers_makes_the_average_unavailable_not_zero() -> None:
    avg = average_check(sgd("12480.00"), 0)
    assert avg.value is None and avg.reason == "zero_covers"
    assert average_check(None, 312).reason == "missing_input"
    with pytest.raises(CalculationError):
        average_check(sgd("1.00"), -1)


def test_a_zero_base_makes_the_percentage_unavailable() -> None:
    comparison = compare_with_prior(sgd("480.00"), prior(["0.00"] * 4))
    assert comparison.change_percent.value is None
    assert comparison.change_percent.reason == "zero_base"
    assert comparison.difference.value == Decimal("480.00")  # the difference is still exact


def test_a_missing_day_withholds_the_whole_comparison() -> None:
    comparison = compare_with_prior(
        sgd("12480.00"), prior(["11400.00", None, "11700.00", "12600.00"])
    )
    assert not comparison.available
    for outcome in (comparison.mean, comparison.difference, comparison.change_percent):
        assert outcome.value is None and outcome.reason == "comparison_incomplete"
    assert (comparison.days_expected, comparison.days_available) == (4, 3)


def test_currencies_are_never_summed_together() -> None:
    mixed = prior(PRIOR)[:3] + [PriorDay(MONDAYS[3], Money(parse_amount("12600.00"), "MYR"))]
    comparison = compare_with_prior(sgd("12480.00"), mixed)
    assert comparison.change_percent.reason == "currency_mismatch"
    assert comparison.mean.value is None


def test_rounding_is_half_up_once_on_the_final_value() -> None:
    assert average_check(sgd("100.00"), 8).value == Decimal("12.50")
    assert average_check(sgd("0.05"), 2).value == Decimal("0.03")  # 0.025 → 0.03, half-up
    up = compare_with_prior(sgd("10045.00"), prior(["10000.00"] * 4))
    assert up.change_percent.value == Decimal("0.5")  # 0.45 → 0.5
    down = compare_with_prior(sgd("11000.00"), prior(["12000.00"] * 4))
    assert down.change_percent.value == Decimal("-8.3")


@pytest.mark.parametrize("bad", [12480.0, "12,480.00", "NaN", "Infinity", "twelve"])
def test_amounts_must_be_finite_decimal_strings(bad: object) -> None:
    with pytest.raises(CalculationError):
        parse_amount(bad)  # type: ignore[arg-type]


def test_money_needs_a_currency_code() -> None:
    with pytest.raises(CalculationError):
        Money(Decimal("1.00"), "sgd")
    with pytest.raises(CalculationError):
        Money(1.0, SGD)  # type: ignore[arg-type]


def test_quantities_refuse_swapped_or_negative_inputs() -> None:
    assert outstanding_quantity(10, 8) == 2
    with pytest.raises(CalculationError):
        outstanding_quantity(8, 10)  # swapped: never a negative balance
    with pytest.raises(CalculationError):
        outstanding_quantity(-1, 0)
    assert count_variance(14, 12) == -2
