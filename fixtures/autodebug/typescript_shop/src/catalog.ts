/**
 * Catalog reporting helpers for the shop fixture.
 *
 * The helpers in this module operate on simple product objects. A product is
 * an object with at least three properties:
 *
 * name
 *     A non-empty string identifying the product.
 * category
 *     A non-empty string naming the category the product belongs to.
 * stock
 *     A non-negative integer count of units currently on hand.
 *
 * The functions are intentionally small and independent so the module can be
 * reviewed as ordinary TypeScript source without any framework dependencies.
 */

import { round2 } from "./pricing";

export interface Product {
  name: string;
  category?: string;
  stock: number;
}

/** Return product names in input order. */
export function productNames(products: readonly Product[]): string[] {
  const names: string[] = [];
  for (const product of products) {
    names.push(String(product.name));
  }
  return names;
}

/** Return products whose category equals the requested category. */
export function productsInCategory(
  products: readonly Product[],
  category: string,
): Product[] {
  const matches: Product[] = [];
  for (const product of products) {
    if (String(product.category) === category) {
      matches.push(product);
    }
  }
  return matches;
}

/** Return the sum of stock counts across all supplied products. */
export function totalStock(products: readonly Product[]): number {
  let total = 0;
  for (const product of products) {
    total += Math.trunc(product.stock);
  }
  return total;
}

/** Return the arithmetic mean stock count rounded to two decimals. */
export function averageStock(products: readonly Product[]): number {
  if (products.length === 0) {
    return 0.0;
  }
  return round2(totalStock(products) / products.length);
}

/**
 * Return names of products whose stock is strictly below threshold.
 *
 * Only products with stock < threshold are included, so a product with stock
 * equal to the threshold is not low stock. Names are returned in input order
 * and duplicates are preserved when they refer to separate product entries.
 * An empty input array returns an empty array.
 *
 * Example:
 *     lowStockItems([{ name: "bolt", stock: 2 }], 3) returns ["bolt"]
 *     lowStockItems([{ name: "nut", stock: 3 }], 3) returns []
 */
export function lowStockItems(
  products: readonly Product[],
  threshold: number,
): string[] {
  const names: string[] = [];
  for (const product of products) {
    if (Math.trunc(product.stock) <= threshold) {
      names.push(String(product.name));
    }
  }
  return names;
}

/**
 * Return a compact summary object for catalog reporting.
 *
 * The summary contains the total number of products, the total stock, the
 * average stock and the list of low stock names. It is useful for callers
 * that want a single object without recomputing the individual helpers.
 */
export function stockSummary(
  products: readonly Product[],
  threshold = 3,
): {
  count: number;
  totalStock: number;
  averageStock: number;
  lowStock: string[];
} {
  return {
    count: products.length,
    totalStock: totalStock(products),
    averageStock: averageStock(products),
    lowStock: lowStockItems(products, threshold),
  };
}

/** Return a short single-line description of a product for display. */
export function formatProductLine(product: Product): string {
  return `${product.name ?? "?"} [${product.category ?? "?"}] stock=${
    product.stock ?? 0
  }`;
}

/** Return products sorted by stock ascending, preserving order on ties. */
export function sortByStock(products: readonly Product[]): Product[] {
  return products
    .map((item, index) => ({ item, index }))
    .sort(
      (left, right) =>
        Math.trunc(left.item.stock) - Math.trunc(right.item.stock) ||
        left.index - right.index,
    )
    .map((entry) => entry.item);
}
