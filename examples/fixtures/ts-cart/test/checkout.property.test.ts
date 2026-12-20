import fc from "fast-check";
import { describe, expect, it } from "vitest";
import { ALL_CHECKOUT_STATES, transitionState, type CheckoutState } from "../src/checkout.js";

const LEGAL = new Set(["cart>checkout", "checkout>paid", "checkout>cancelled"]);
const stateArb = fc.constantFrom<CheckoutState>(...ALL_CHECKOUT_STATES);

describe("checkout properties", () => {
  it("illegal transitions always throw, legal ones succeed", () => {
    fc.assert(
      fc.property(stateArb, stateArb, (from, to) => {
        if (LEGAL.has(`${from}>${to}`)) {
          expect(transitionState(from, to)).toBe(to);
        } else {
          expect(() => transitionState(from, to)).toThrow();
        }
      }),
    );
  });
});
