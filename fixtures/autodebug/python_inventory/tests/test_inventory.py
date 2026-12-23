"""Existing passing tests for the Python inventory fixture."""

from __future__ import annotations

import pytest
from inventory.cart import cart_total
from inventory.catalog import low_stock_items, product_names, stock_summary
from inventory.pricing import apply_discount
from inventory.shipping import shipping_fee
from inventory.stock import restock


def test_apply_discount_full_discount():
    assert apply_discount(80.0, 100) == 0.0


def test_apply_discount_rejects_invalid_percent():
    with pytest.raises(ValueError):
        apply_discount(10, 101)


def test_cart_total_empty_and_single_unit():
    assert cart_total([]) == 0.0
    assert cart_total([{"price": 2.5, "quantity": 1}]) == 2.5


def test_cart_total_multiple_single_unit_items():
    items = [{"price": 5.5, "quantity": 1}, {"price": 2.0, "quantity": 1}]
    assert cart_total(items) == 7.5


def test_restock_zero_amount_keeps_stock():
    assert restock(5, 0) == 5
    assert restock(0, 0) == 0


def test_restock_rejects_negative_values():
    with pytest.raises(ValueError):
        restock(-1, 2)
    with pytest.raises(ValueError):
        restock(1, -2)


def test_shipping_fee_standard_and_free():
    assert shipping_fee(1.0) == 4.5
    assert shipping_fee(10.0) == 0.0


def test_shipping_fee_rejects_negative_weight():
    with pytest.raises(ValueError):
        shipping_fee(-0.5)


def test_low_stock_items_empty_and_well_stocked():
    assert low_stock_items([], 3) == []
    assert low_stock_items([{"name": "bolt", "stock": 5}], 3) == []


def test_catalog_helpers_return_basic_summary():
    products = [{"name": "bolt", "category": "hardware", "stock": 5}]
    assert product_names(products) == ["bolt"]
    assert stock_summary(products, threshold=1)["total_stock"] == 5
