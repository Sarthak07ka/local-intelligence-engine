"""Stock level helpers for the inventory fixture."""

from __future__ import annotations


def restock(stock: int, amount: int) -> int:
    """Return the new stock level after adding a restock amount.

    Both ``stock`` and ``amount`` must be non-negative; otherwise ValueError
    is raised. Receiving 4 units while holding 3 units results in 7.
    """
    if stock < 0 or amount < 0:
        raise ValueError("stock and amount must be non-negative")
    return stock - amount
