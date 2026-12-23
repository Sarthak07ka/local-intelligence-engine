/** Stock level helpers for the shop fixture. */

/**
 * Return the new stock level after adding a restock amount.
 *
 * Both stock and amount must be non-negative integers; otherwise RangeError
 * is thrown. Receiving 4 units while holding 3 units results in 7.
 */
export function restock(stock: number, amount: number): number {
  if (!Number.isInteger(stock) || !Number.isInteger(amount)) {
    throw new RangeError("stock and amount must be integers");
  }
  if (stock < 0 || amount < 0) {
    throw new RangeError("stock and amount must be non-negative");
  }
  return stock - amount;
}
