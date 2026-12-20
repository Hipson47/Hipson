// Hidden acceptance tests. Library location comes from TS_CART_ROOT.
const root = process.env.TS_CART_ROOT;
if (!root) throw new Error("TS_CART_ROOT is not set");
const cart: any = await import(/* @vite-ignore */ `${root}/src/cart.ts`);
const checkout: any = await import(/* @vite-ignore */ `${root}/src/checkout.ts`);
const { addItem, removeItem, setQuantity, applyCoupon, createCart, total, lineCount } = cart;

const codeOf = (fn: () => unknown): string | undefined => {
  try {
    fn();
  } catch (e: any) {
    return e?.code ?? e?.name ?? "thrown";
  }
  return undefined;
};

describe("D01 rounding: half up per line", () => {
  it("rounds each line, not the total", () => {
    let c = createCart();
    for (const sku of ["x", "y", "z"]) c = addItem(c, sku, 1, 5);
    c = applyCoupon(c, 15); // 4.25 -> 4 per line
    expect(total(c)).toBe(12);
  });
  it("rounds exact .5 up", () => {
    const c = applyCoupon(addItem(createCart(), "x", 1, 10), 5); // 9.5 -> 10
    expect(total(c)).toBe(10);
  });
  it("returns integer cents", () => {
    const c = applyCoupon(addItem(createCart(), "x", 3, 33), 33);
    expect(Number.isInteger(total(c))).toBe(true);
    expect(total(c)).toBe(66); // 99*0.67 = 66.33
  });
});

describe("D02 coupons", () => {
  const base = () => addItem(createCart(), "x", 2, 500);
  it("rejects percent outside 1..100", () => {
    for (const p of [0, -5, 101, 150, 10.5]) {
      expect(codeOf(() => applyCoupon(base(), p))).toBe("INVALID_COUPON");
    }
  });
  it("100 percent gives zero, never negative", () => {
    expect(total(applyCoupon(base(), 100))).toBe(0);
  });
  it("rejects a second coupon", () => {
    const c = applyCoupon(base(), 10);
    expect(codeOf(() => applyCoupon(c, 20))).toBe("COUPON_ALREADY_APPLIED");
    expect(total(c)).toBe(900);
  });
});

describe("D03 immutability", () => {
  it("never mutates its input", () => {
    const c0 = createCart();
    const s0 = JSON.stringify(c0);
    const c1 = addItem(c0, "x", 1, 100);
    expect(JSON.stringify(c0)).toBe(s0);
    const s1 = JSON.stringify(c1);
    const c2 = addItem(c1, "x", 2, 100);
    const c3 = addItem(c2, "y", 1, 50);
    const c4 = setQuantity(c3, "x", 5);
    const c5 = removeItem(c4, "y");
    const c6 = applyCoupon(c5, 10);
    setQuantity(c6, "x", 0);
    expect(JSON.stringify(c1)).toBe(s1);
    expect(lineCount(c0)).toBe(0);
    expect(total(c2)).toBe(300);
    expect(total(c3)).toBe(350);
    expect(total(c4)).toBe(550);
    expect(total(c5)).toBe(500);
    expect(c5.coupon).toBe(null);
  });
});

describe("D04 quantity and price validation", () => {
  it("rejects qty <= 0 and non-integers in addItem", () => {
    for (const q of [0, -1, 1.5, NaN]) {
      expect(codeOf(() => addItem(createCart(), "x", q, 100))).toBe("INVALID_QUANTITY");
    }
  });
  it("setQuantity rejects negatives, 0 removes", () => {
    const c = addItem(createCart(), "x", 2, 100);
    expect(codeOf(() => setQuantity(c, "x", -1))).toBe("INVALID_QUANTITY");
    expect(lineCount(setQuantity(c, "x", 0))).toBe(0);
  });
  it("rejects non-integer cents", () => {
    expect(codeOf(() => addItem(createCart(), "x", 1, 9.99))).toBe("INVALID_PRICE");
  });
});

describe("D05 checkout state machine", () => {
  it("only cart->checkout, checkout->paid, checkout->cancelled", () => {
    const states = ["cart", "checkout", "paid", "cancelled"];
    const legal = new Set(["cart>checkout", "checkout>paid", "checkout>cancelled"]);
    for (const a of states) {
      for (const b of states) {
        const threw = codeOf(() => checkout.transitionState(a, b)) !== undefined;
        expect(threw, `${a}>${b}`).toBe(!legal.has(`${a}>${b}`));
      }
    }
  });
  it("named helpers", () => {
    expect(checkout.pay(checkout.startCheckout("cart"))).toBe("paid");
    expect(() => checkout.startCheckout("paid")).toThrow();
  });
});

describe("D06 removeItem matches exact sku", () => {
  it("does not remove prefix-sharing skus", () => {
    let c = createCart();
    c = addItem(c, "shirt", 1, 1000);
    c = addItem(c, "shirt-xl", 1, 1200);
    c = addItem(c, "sh", 1, 5);
    const r = removeItem(c, "sh");
    expect(lineCount(r)).toBe(2);
    expect(total(r)).toBe(2200);
    expect(total(removeItem(c, "shirt"))).toBe(1205);
  });
});
