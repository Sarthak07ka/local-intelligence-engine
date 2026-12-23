/** Existing passing tests for the TypeScript shop fixture. */

import test from "node:test";
import assert from "node:assert/strict";

import { cartTotal } from "../src/cart";
import { lowStockItems, productNames, stockSummary } from "../src/catalog";
import { applyDiscount } from "../src/pricing";
import { shippingFee } from "../src/shipping";
import { restock } from "../src/stock";

test("applyDiscount handles a full discount", () => {
  assert.equal(applyDiscount(80, 100), 0);
});

test("applyDiscount rejects invalid percent", () => {
  assert.throws(() => applyDiscount(10, 101), RangeError);
});

test("cartTotal handles empty and single-unit carts", () => {
  assert.equal(cartTotal([]), 0);
  assert.equal(cartTotal([{ price: 2.5, quantity: 1 }]), 2.5);
});

test("cartTotal adds multiple single-unit items", () => {
  const items = [
    { price: 5.5, quantity: 1 },
    { price: 2, quantity: 1 },
  ];
  assert.equal(cartTotal(items), 7.5);
});

test("restock with zero amount keeps stock", () => {
  assert.equal(restock(5, 0), 5);
  assert.equal(restock(0, 0), 0);
});

test("restock rejects negative values", () => {
  assert.throws(() => restock(-1, 2), RangeError);
  assert.throws(() => restock(1, -2), RangeError);
});

test("shippingFee handles standard and clearly free weights", () => {
  assert.equal(shippingFee(1), 4.5);
  assert.equal(shippingFee(10), 0);
});

test("shippingFee rejects a negative weight", () => {
  assert.throws(() => shippingFee(-0.5), RangeError);
});

test("lowStockItems handles empty and well-stocked inputs", () => {
  assert.deepEqual(lowStockItems([], 3), []);
  assert.deepEqual(lowStockItems([{ name: "bolt", stock: 5 }], 3), []);
});

test("catalog helpers return a basic summary", () => {
  const products = [{ name: "bolt", category: "hardware", stock: 5 }];
  assert.deepEqual(productNames(products), ["bolt"]);
  assert.equal(stockSummary(products, 1).totalStock, 5);
});
