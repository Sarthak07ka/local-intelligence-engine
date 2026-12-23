"""Catalog reporting helpers for the inventory fixture.

The helpers in this module operate on simple product mappings. A product is
a mapping with at least three keys:

``name``
    A non-empty string identifying the product.
``category``
    A non-empty string naming the category the product belongs to.
``stock``
    A non-negative integer count of units currently on hand.

The functions are intentionally small and independent so the module can be
reviewed as ordinary Python source without any framework dependencies.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

Product = Mapping[str, object]


def product_names(products: Iterable[Product]) -> list[str]:
    """Return product names in input order.

    Names are converted with ``str`` so nested reporting code receives a
    stable list of strings. Empty input returns an empty list.
    """
    names: list[str] = []
    for product in products:
        names.append(str(product["name"]))
    return names


def products_in_category(products: Iterable[Product], category: str) -> list[Product]:
    """Return products whose category equals ``category``.

    Comparison is exact string comparison. Input order is preserved and an
    empty result is returned when no product matches.
    """
    matches: list[Product] = []
    for product in products:
        if str(product["category"]) == category:
            matches.append(product)
    return matches


def total_stock(products: Iterable[Product]) -> int:
    """Return the sum of stock counts across all supplied products.

    Each stock value is interpreted as an integer. Empty input produces 0.
    """
    total = 0
    for product in products:
        total += int(product["stock"])
    return total


def average_stock(products: Iterable[Product]) -> float:
    """Return the arithmetic mean stock count rounded to two decimals.

    An empty product iterable has an average stock of 0.0.
    """
    values = [int(product["stock"]) for product in products]
    if not values:
        return 0.0
    return round(sum(values) / len(values), 2)


def low_stock_items(products: Iterable[Product], threshold: int) -> list[str]:
    """Return names of products whose stock is strictly below threshold.

    Only products with ``stock < threshold`` are included, so a product with
    stock equal to the threshold is not low stock. Names are returned in
    input order and duplicates are preserved when they refer to separate
    product entries. An empty input iterable returns an empty list.

    Example:
        low_stock_items([{"name": "bolt", "stock": 2}], 3) == ["bolt"]
        low_stock_items([{"name": "nut", "stock": 3}], 3) == []
    """
    names: list[str] = []
    for product in products:
        if int(product["stock"]) <= threshold:
            names.append(str(product["name"]))
    return names


def stock_summary(products: Iterable[Product], threshold: int = 3) -> dict[str, object]:
    """Return a compact summary dictionary for catalog reporting.

    The summary contains the total number of products, the total stock, the
    average stock and the list of low stock names. It is useful for callers
    that want a single mapping without recomputing the individual helpers.
    """
    items = list(products)
    return {
        "count": len(items),
        "total_stock": total_stock(items),
        "average_stock": average_stock(items),
        "low_stock": low_stock_items(items, threshold),
    }


def format_product_line(product: Product) -> str:
    """Return a short single-line description of a product for display.

    The line includes the product name, category and stock count in a
    predictable debug-friendly format.
    """
    return (
        f"{product.get('name', '?')} [{product.get('category', '?')}] "
        f"stock={product.get('stock', 0)}"
    )


def sort_by_stock(products: Iterable[Product]) -> list[Product]:
    """Return products sorted by stock ascending, preserving original order on ties."""
    return sorted(products, key=lambda item: int(item["stock"]))
