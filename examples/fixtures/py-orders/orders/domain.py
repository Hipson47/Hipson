from dataclasses import dataclass, replace
from enum import StrEnum


class State(StrEnum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    PAID = "paid"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


_TRANSITIONS = {
    State.DRAFT: {State.SUBMITTED, State.CANCELLED},
    State.SUBMITTED: {State.PAID, State.CANCELLED},
    State.PAID: {State.SHIPPED, State.CANCELLED},
    State.SHIPPED: {State.DELIVERED},
    State.DELIVERED: set(),
    State.CANCELLED: set(),
}


class TransitionError(ValueError):
    """The order cannot move to the requested state."""


@dataclass(frozen=True)
class Line:
    sku: str
    qty: int
    unit_price_cents: int

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError("Line quantity must be positive")
        if self.unit_price_cents < 0:
            raise ValueError("Unit price cannot be negative")


@dataclass(frozen=True)
class Order:
    id: int
    lines: tuple[Line, ...]
    state: State = State.DRAFT

    @property
    def total_cents(self) -> int:
        return sum(line.qty * line.unit_price_cents for line in self.lines)

    def transition(self, target: State) -> "Order":
        if target not in _TRANSITIONS[self.state]:
            raise TransitionError(f"Cannot move from {self.state} to {target}")
        if target == State.SUBMITTED and not self.lines:
            raise TransitionError("An order needs at least one line to be submitted")
        return replace(self, state=target)
