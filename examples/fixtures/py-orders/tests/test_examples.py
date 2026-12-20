from fastapi.testclient import TestClient

from orders.api import create_app
from orders.domain import Line, Order, State
from orders.store import OrderStore


def test_order_moves_through_fulfillment():
    order = Order(id=1, lines=(Line("tea", 2, 350),))

    for state in (State.SUBMITTED, State.PAID, State.SHIPPED, State.DELIVERED):
        order = order.transition(state)

    assert order.state == State.DELIVERED
    assert order.total_cents == 700


def test_store_saves_one_line(tmp_path):
    store = OrderStore(tmp_path / "store.sqlite3")
    created = store.place_order((Line("tea", 1, 350),))
    assert store.get(created.id) == created


def test_api_creates_and_fetches_a_draft(tmp_path):
    with TestClient(create_app(tmp_path / "api.sqlite3")) as client:
        assert client.put("/prices/tea", json={"unit_price_cents": 350}).status_code == 204
        created = client.post("/orders", json={"lines": [{"sku": "tea", "qty": 2}]})
        assert created.status_code == 201

        fetched = client.get(f"/orders/{created.json()['id']}")

    assert fetched.status_code == 200
    assert fetched.json()["state"] == "draft"
