"""The cost of one turn, from the running total a native session reports."""

from __future__ import annotations

from collections.abc import Mapping

COST_TOTAL_KEY = "cost_total_usd"


def turn_cost(total: float, meta: Mapping[str, object] | None) -> float:
    """Cost of one turn: `total` minus the total saved in `meta` after the
    last turn. No saved total, or a `total` below it (the native session
    started again), means `total` is the cost of the turn."""
    last = meta.get(COST_TOTAL_KEY) if meta is not None else None
    if not isinstance(last, int | float) or total < last:
        return total
    return total - last
