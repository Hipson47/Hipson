export type CartErrorCode =
  | "INVALID_SKU"
  | "INVALID_QUANTITY"
  | "INVALID_PRICE"
  | "PRICE_MISMATCH"
  | "ITEM_NOT_FOUND"
  | "INVALID_COUPON"
  | "COUPON_ALREADY_APPLIED";

export class CartError extends Error {
  readonly code: CartErrorCode;

  constructor(code: CartErrorCode, message: string) {
    super(message);
    this.name = "CartError";
    this.code = code;
  }
}

export interface CartLine {
  readonly sku: string;
  readonly qty: number;
  readonly unitPriceCents: number;
}

export interface Cart {
  readonly lines: CartLine[];
  readonly coupon: number | null;
}

function assertValidSku(sku: string): void {
  if (typeof sku !== "string" || sku.trim().length === 0) {
    throw new CartError("INVALID_SKU", "SKU must be a non-empty string.");
  }
}

function assertPositiveQuantity(qty: number): void {
  if (!Number.isSafeInteger(qty) || qty <= 0) {
    throw new CartError("INVALID_QUANTITY", "Quantity must be a positive integer.");
  }
}

function assertNonNegativeQuantity(qty: number): void {
  if (!Number.isSafeInteger(qty) || qty < 0) {
    throw new CartError("INVALID_QUANTITY", "Quantity must be a non-negative integer.");
  }
}

function assertValidUnitPriceCents(unitPriceCents: number): void {
  if (!Number.isSafeInteger(unitPriceCents) || unitPriceCents < 0) {
    throw new CartError(
      "INVALID_PRICE",
      "Unit price must be a non-negative integer number of cents.",
    );
  }
}

export function createCart(): Cart {
  return { lines: [], coupon: null };
}

export function addItem(
  cart: Cart,
  sku: string,
  qty: number,
  unitPriceCents: number,
): Cart {
  assertValidSku(sku);
  assertPositiveQuantity(qty);
  assertValidUnitPriceCents(unitPriceCents);

  const existingIndex = cart.lines.findIndex((line) => line.sku === sku);
  if (existingIndex === -1) {
    return {
      lines: [...cart.lines, { sku, qty, unitPriceCents }],
      coupon: cart.coupon,
    };
  }

  const existing = cart.lines[existingIndex]!;
  if (existing.unitPriceCents !== unitPriceCents) {
    throw new CartError(
      "PRICE_MISMATCH",
      `SKU "${sku}" already exists in cart with unit price ${existing.unitPriceCents} cents.`,
    );
  }

  const nextLines = cart.lines.map((line, index) =>
    index === existingIndex ? { ...line, qty: line.qty + qty } : line,
  );
  return {
    lines: nextLines,
    coupon: cart.coupon,
  };
}

export function removeItem(cart: Cart, sku: string): Cart {
  assertValidSku(sku);
  return {
    lines: cart.lines.filter((line) => line.sku !== sku),
    coupon: cart.coupon,
  };
}

export function setQuantity(cart: Cart, sku: string, qty: number): Cart {
  assertValidSku(sku);
  assertNonNegativeQuantity(qty);

  if (qty === 0) {
    return {
      lines: cart.lines.filter((line) => line.sku !== sku),
      coupon: cart.coupon,
    };
  }

  const existingIndex = cart.lines.findIndex((line) => line.sku === sku);
  if (existingIndex === -1) {
    throw new CartError("ITEM_NOT_FOUND", `SKU "${sku}" is not in the cart.`);
  }

  const nextLines = cart.lines.map((line, index) =>
    index === existingIndex ? { ...line, qty } : line,
  );
  return {
    lines: nextLines,
    coupon: cart.coupon,
  };
}

export function applyCoupon(cart: Cart, percent: number): Cart {
  if (!Number.isInteger(percent) || percent < 1 || percent > 100) {
    throw new CartError(
      "INVALID_COUPON",
      "Coupon percent must be an integer between 1 and 100.",
    );
  }
  if (cart.coupon !== null) {
    throw new CartError(
      "COUPON_ALREADY_APPLIED",
      "Only one coupon may be applied to a cart.",
    );
  }
  return {
    lines: [...cart.lines],
    coupon: percent,
  };
}

/**
 * Money is stored and computed as integer cents.
 *
 * Rounding rule: round half up per line.
 * When a percentage coupon is active, each line's discounted total is rounded
 * independently to the nearest cent with exact .5 ties rounded up:
 *   floor((qty * unitPriceCents * (100 - couponPercent) + 50) / 100)
 * The cart total is the sum of these per-line rounded cent totals.
 */
export function lineTotal(line: CartLine, couponPercent: number | null = null): number {
  const grossCents = line.qty * line.unitPriceCents;
  if (couponPercent === null) {
    return grossCents;
  }
  return Math.floor((grossCents * (100 - couponPercent) + 50) / 100);
}

export function total(cart: Cart): number {
  let sum = 0;
  for (const line of cart.lines) {
    sum += lineTotal(line, cart.coupon);
  }
  return sum;
}

export function lineCount(cart: Cart): number {
  return cart.lines.length;
}
