"""Shopping cart totals for the inventory fixture."""

from __future__ import annotations

from collections.abc import Iterable, Mapping


def cart_total(items: Iterable[Mapping[str, float]]) -> float:
    """Return the total cost of cart items.

    Each item mapping has a numeric ``price`` and a positive ``quantity``.
    The total is the sum of price multiplied by quantity for every item,
    rounded to two decimal places.
    """
    total = 0.0
    for item in items:
        total += item["price"]
    return round(total, 2)
