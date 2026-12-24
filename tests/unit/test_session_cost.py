"""`turn_cost`: the cost of one turn from a native session's running total."""

from __future__ import annotations

import pytest

from tradewind.application.session_cost import COST_TOTAL_KEY, turn_cost


def test_the_first_turn_costs_the_total() -> None:
    assert turn_cost(0.010, None) == pytest.approx(0.010)


def test_a_later_turn_costs_the_difference() -> None:
    assert turn_cost(0.01056, {COST_TOTAL_KEY: 0.01004}) == pytest.approx(0.00052)


def test_a_total_below_the_last_one_is_a_new_total() -> None:
    assert turn_cost(0.002, {COST_TOTAL_KEY: 0.010}) == pytest.approx(0.002)


def test_meta_without_a_total_costs_the_total() -> None:
    assert turn_cost(0.010, {"other": 1}) == pytest.approx(0.010)
