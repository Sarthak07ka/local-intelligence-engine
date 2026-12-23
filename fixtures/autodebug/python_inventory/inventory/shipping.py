"""Shipping rules for the inventory fixture."""

from __future__ import annotations

FREE_SHIPPING_THRESHOLD_KG = 5.0
STANDARD_SHIPPING_FEE = 4.5


def shipping_fee(weight_kg: float) -> float:
    """Return the shipping fee for an order weight in kilograms.

    Orders weighing 5 kg or more ship free; lighter orders cost 4.5.
    Negative weights raise ValueError.
    """
    if weight_kg < 0:
        raise ValueError("weight must be non-negative")
    if weight_kg > FREE_SHIPPING_THRESHOLD_KG:
        return 0.0
    return STANDARD_SHIPPING_FEE
