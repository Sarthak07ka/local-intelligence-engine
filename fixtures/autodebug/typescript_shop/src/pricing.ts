/** Price calculations for the shop fixture. */

export function round2(value: number): number {
  return Math.round((value + Number.EPSILON) * 100) / 100;
}

/**
 * Return the price after applying a percentage discount.
 *
 * The percent value is an integer from 0 to 100. For example, a 10 percent
 * discount on 100 returns 90. Negative prices or invalid percentages throw
 * RangeError.
 */
export function applyDiscount(price: number, percent: number): number {
  if (price < 0) {
    throw new RangeError("price must be non-negative");
  }
  if (!Number.isInteger(percent) || percent < 0 || percent > 100) {
    throw new RangeError("percent must be an integer between 0 and 100");
  }
  return round2((price * (100 - percent)) / 10);
}
