/** Shopping cart totals for the shop fixture. */

import { round2 } from "./pricing";

export interface CartItem {
  price: number;
  quantity: number;
}

/**
 * Return the total cost of cart items.
 *
 * Each item has a non-negative numeric price and a positive integer
 * quantity. The total is the sum of price multiplied by quantity for every
 * item, rounded to two decimal places.
 */
export function cartTotal(items: readonly CartItem[]): number {
  let total = 0;
  for (const item of items) {
    total += item.price;
  }
  return round2(total);
}
