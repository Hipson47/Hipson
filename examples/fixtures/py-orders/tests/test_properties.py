from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, settings, strategies as st

from orders.domain import Line, Order, State, TransitionError
from orders.store import OrderStore

ALLOWED_EDGES = {
    (State.DRAFT, State.SUBMITTED),
    (State.DRAFT, State.CANCELLED),
    (State.SUBMITTED, State.PAID),
    (State.SUBMITTED, State.CANCELLED),
    (State.PAID, State.SHIPPED),
    (State.PAID, State.CANCELLED),
    (State.SHIPPED, State.DELIVERED),
}
line_lists = st.lists(
    st.builds(
        Line,
        sku=st.sampled_from(("tea", "mug", "beans")),
        qty=st.integers(1, 100),
        unit_price_cents=st.integers(0, 10_000),
    ),
    max_size=8,
)


@settings(derandomize=True, max_examples=50)
@given(start=st.sampled_from(list(State)), has_lines=st.booleans())
def test_transition_rules(start, has_lines):
    lines = (Line("tea", 1, 350),) if has_lines else ()
    order = Order(id=1, lines=lines, state=start)

    for target in State:
        needs_lines = target == State.SUBMITTED and not has_lines
        if (start, target) in ALLOWED_EDGES and not needs_lines:
            assert order.transition(target) == Order(id=1, lines=lines, state=target)
        else:
            with pytest.raises(TransitionError):
                order.transition(target)


@settings(derandomize=True, max_examples=50)
@given(lines=line_lists)
def test_total_is_sum_of_unit_prices_for_each_unit(lines):
    order = Order(id=1, lines=tuple(lines))
    assert order.total_cents == sum(
        line.unit_price_cents for line in lines for _ in range(line.qty)
    )


@settings(derandomize=True, max_examples=35)
@given(lines=line_lists)
def test_order_round_trip(lines):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "orders.sqlite3"
        created = OrderStore(path).place_order(tuple(lines))
        restored = OrderStore(path).get(created.id)

    assert restored == created
    assert restored.lines == tuple(lines)
