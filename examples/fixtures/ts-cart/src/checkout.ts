export type CheckoutState = "cart" | "checkout" | "paid" | "cancelled";

export const ALL_CHECKOUT_STATES: readonly CheckoutState[] = [
  "cart",
  "checkout",
  "paid",
  "cancelled",
] as const;

export class CheckoutTransitionError extends Error {
  readonly from: CheckoutState;
  readonly to: CheckoutState;

  constructor(from: CheckoutState, to: CheckoutState) {
    super(`Illegal checkout transition: ${from} -> ${to}`);
    this.name = "CheckoutTransitionError";
    this.from = from;
    this.to = to;
  }
}

const ALLOWED_TRANSITIONS: Record<CheckoutState, readonly CheckoutState[]> = {
  cart: ["checkout"],
  checkout: ["paid", "cancelled"],
  paid: [],
  cancelled: [],
};

export function canTransition(from: CheckoutState, to: CheckoutState): boolean {
  return ALLOWED_TRANSITIONS[from].includes(to);
}

export function transitionState(from: CheckoutState, to: CheckoutState): CheckoutState {
  if (!canTransition(from, to)) {
    throw new CheckoutTransitionError(from, to);
  }
  return to;
}

export function startCheckout(state: CheckoutState): CheckoutState {
  return transitionState(state, "checkout");
}

export function pay(state: CheckoutState): CheckoutState {
  return transitionState(state, "paid");
}

export function cancelCheckout(state: CheckoutState): CheckoutState {
  return transitionState(state, "cancelled");
}
