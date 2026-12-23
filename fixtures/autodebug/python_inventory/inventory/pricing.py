"""Price calculations for the inventory fixture."""

from __future__ import annotations


def apply_discount(price: float, percent: int) -> float:
    """Return the price after applying a percentage discount.

    The percent value is an integer from 0 to 100. For example, a 10 percent
    discount on 100.0 returns 90.0. Negative prices or invalid percentages
    raise ValueError.
    """
    if price < 0:
        raise ValueError("price must be non-negative")
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    return round(price * (100 - percent) / 10, 2)
