import fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  addItem,
  applyCoupon,
  CartError,
  createCart,
  removeItem,
  setQuantity,
  total,
  type Cart,
} from "../src/cart.js";

// Prices are a function of sku so that re-adding a sku never trips PRICE_MISMATCH.
const PRICES: Record<string, number> = { a: 101, ab: 333, abc: 7, b: 1999, bc: 5 };
const skuArb = fc.constantFrom(...Object.keys(PRICES));
const entryArb = fc.tuple(skuArb, fc.integer({ min: 1, max: 20 }));
const couponArb = fc.option(fc.integer({ min: 1, max: 100 }), { nil: null });

const cartArb = fc
  .tuple(fc.array(entryArb, { maxLength: 8 }), couponArb)
  .map(([entries, coupon]) => {
    let cart: Cart = createCart();
    for (const [sku, qty] of entries) cart = addItem(cart, sku, qty, PRICES[sku]!);
    return coupon === null ? cart : applyCoupon(cart, coupon);
  });

/** Independent reference: round half up per line. */
function referenceTotal(cart: Cart): number {
  let sum = 0;
  for (const line of cart.lines) {
    const gross = line.qty * line.unitPriceCents;
    sum += cart.coupon === null ? gross : Math.floor((gross * (100 - cart.coupon) + 50) / 100);
  }
  return sum;
}

const snapshot = (cart: Cart): string => JSON.stringify(cart);

describe("cart properties", () => {
  it("total equals the sum of per-line rounded totals", () => {
    fc.assert(fc.property(cartArb, (cart) => total(cart) === referenceTotal(cart)));
  });

  it("add then remove restores the previous total", () => {
    fc.assert(
      fc.property(cartArb, skuArb, fc.integer({ min: 1, max: 20 }), (cart, sku, qty) => {
        fc.pre(!cart.lines.some((line) => line.sku === sku));
        const after = removeItem(addItem(cart, sku, qty, PRICES[sku]!), sku);
        expect(total(after)).toBe(total(cart));
      }),
    );
  });

  it("total is never negative", () => {
    fc.assert(
      fc.property(cartArb, fc.integer({ min: -50, max: 200 }), (cart, percent) => {
        let current = cart;
        if (current.coupon === null) {
          try {
            current = applyCoupon(current, percent);
          } catch {
            // rejected coupons are fine
          }
        }
        expect(total(current)).toBeGreaterThanOrEqual(0);
      }),
    );
  });

  it("addItem rejects non-positive or non-integer quantities with a typed error", () => {
    fc.assert(
      fc.property(
        cartArb,
        skuArb,
        fc.oneof(fc.integer({ min: -20, max: 0 }), fc.double({ noInteger: true, min: 0.1, max: 50, noNaN: true })),
        (cart, sku, qty) => {
          expect(() => addItem(cart, sku, qty, PRICES[sku]!)).toThrow(CartError);
        },
      ),
    );
  });

  it("operations never mutate their input", () => {
    fc.assert(
      fc.property(cartArb, skuArb, fc.integer({ min: 1, max: 20 }), (cart, sku, qty) => {
        const before = snapshot(cart);
        addItem(cart, sku, qty, PRICES[sku]!);
        expect(snapshot(cart)).toBe(before);
        removeItem(cart, sku);
        expect(snapshot(cart)).toBe(before);
        try {
          setQuantity(cart, sku, qty);
        } catch {
          // missing sku
        }
        expect(snapshot(cart)).toBe(before);
        try {
          applyCoupon(cart, 10);
        } catch {
          // coupon already applied
        }
        expect(snapshot(cart)).toBe(before);
      }),
    );
  });
});
