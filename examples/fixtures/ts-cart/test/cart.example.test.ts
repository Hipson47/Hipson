import { describe, expect, it } from "vitest";
import {
  addItem,
  applyCoupon,
  createCart,
  lineCount,
  removeItem,
  setQuantity,
  total,
} from "../src/cart.js";

describe("cart examples (happy paths)", () => {
  it("totals two lines", () => {
    let cart = createCart();
    cart = addItem(cart, "apple", 2, 150);
    cart = addItem(cart, "pear", 1, 400);
    expect(total(cart)).toBe(700);
    expect(lineCount(cart)).toBe(2);
  });

  it("merges the same sku", () => {
    let cart = addItem(createCart(), "apple", 2, 150);
    cart = addItem(cart, "apple", 3, 150);
    expect(lineCount(cart)).toBe(1);
    expect(total(cart)).toBe(750);
  });

  it("removes an item", () => {
    let cart = addItem(createCart(), "apple", 2, 150);
    cart = addItem(cart, "pear", 1, 400);
    cart = removeItem(cart, "apple");
    expect(total(cart)).toBe(400);
  });

  it("setQuantity changes and removes", () => {
    let cart = addItem(createCart(), "apple", 2, 150);
    cart = setQuantity(cart, "apple", 4);
    expect(total(cart)).toBe(600);
    cart = setQuantity(cart, "apple", 0);
    expect(lineCount(cart)).toBe(0);
  });

  it("applies a 10 percent coupon", () => {
    let cart = addItem(createCart(), "apple", 2, 500);
    cart = applyCoupon(cart, 10);
    expect(total(cart)).toBe(900);
  });
});
