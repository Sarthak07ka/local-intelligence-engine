/** Shipping rules for the shop fixture. */

export const FREE_SHIPPING_THRESHOLD_KG = 5.0;
export const STANDARD_SHIPPING_FEE = 4.5;

/**
 * Return the shipping fee for an order weight in kilograms.
 *
 * Orders weighing 5 kg or more ship free; lighter orders cost 4.5. Negative
 * weights throw RangeError.
 */
export function shippingFee(weightKg: number): number {
  if (weightKg < 0) {
    throw new RangeError("weight must be non-negative");
  }
  if (weightKg > FREE_SHIPPING_THRESHOLD_KG) {
    return 0.0;
  }
  return STANDARD_SHIPPING_FEE;
}
