import { describe, expect, it } from "vitest";
import { cancelCheckout, pay, startCheckout } from "../src/checkout.js";

describe("checkout examples (happy paths)", () => {
  it("cart -> checkout -> paid", () => {
    expect(pay(startCheckout("cart"))).toBe("paid");
  });

  it("checkout -> cancelled", () => {
    expect(cancelCheckout(startCheckout("cart"))).toBe("cancelled");
  });
});
