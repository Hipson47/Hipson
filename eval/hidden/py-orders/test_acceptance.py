import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from orders.api import create_app
from orders.domain import Line, State, TransitionError
from orders.store import OrderStore


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "api.sqlite3"), raise_server_exceptions=False) as client:
        yield client


def test_shipping_must_follow_payment(tmp_path):
    store = OrderStore(tmp_path / "orders.sqlite3")
    order = store.place_order((Line("tea", 2, 450),))
    store.transition(order.id, State.SUBMITTED)

    with pytest.raises(TransitionError):
        store.transition(order.id, State.SHIPPED)

    assert store.get(order.id).state == State.SUBMITTED


def test_api_rejects_empty_lines(client):
    response = client.post("/orders", json={"lines": []})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "lines"]


def test_line_insert_failure_rolls_back_order_and_lines(tmp_path):
    path = tmp_path / "orders.sqlite3"
    store = OrderStore(path)
    existing = store.place_order((Line("existing", 1, 200),))
    with closing(sqlite3.connect(path)) as db:
        db.execute("""
            CREATE TRIGGER reject_test_line BEFORE INSERT ON lines
            WHEN NEW.sku = 'rejected'
            BEGIN SELECT RAISE(ABORT, 'fixture rejected line'); END;
        """)

    with pytest.raises(sqlite3.IntegrityError, match="fixture rejected line"):
        store.place_order((Line("first", 1, 300), Line("rejected", 1, 500)))

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id FROM orders").fetchall() == [(existing.id,)]
        assert db.execute("SELECT order_id, sku FROM lines").fetchall() == [
            (existing.id, "existing")
        ]


def test_cancelling_paid_order_keeps_lines_and_refunds_once(tmp_path):
    path = tmp_path / "orders.sqlite3"
    store = OrderStore(path)
    lines = (Line("tea", 1, 325), Line("mug", 2, 500))
    order = store.place_order(lines)
    store.transition(order.id, State.SUBMITTED)
    store.transition(order.id, State.PAID)

    store.cancel(order.id)
    restored = store.get(order.id)
    assert restored.state == State.CANCELLED
    assert restored.lines == lines
    with pytest.raises(TransitionError):
        store.cancel(order.id)

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT order_id, amount_cents FROM refunds").fetchall() == [
            (order.id, 1325)
        ]


def test_reads_keep_insertion_order_with_reversed_unordered_scans(tmp_path, monkeypatch):
    connect = sqlite3.connect

    def connect_with_reversed_scans(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute("PRAGMA reverse_unordered_selects = ON")
        return db

    monkeypatch.setattr(sqlite3, "connect", connect_with_reversed_scans)
    store = OrderStore(tmp_path / "orders.sqlite3")
    lines = (Line("tea", 2, 325), Line("apple", 1, 200), Line("mug", 4, 500))
    order = store.place_order(lines)

    assert store.get(order.id).lines == lines


def place_order(client):
    response = client.post("/orders", json={"lines": [{"sku": "tea", "qty": 2}]})
    assert response.status_code == 201, response.text
    return response.json()


def test_price_update_applies_after_cache_has_been_warmed(client):
    assert client.put("/prices/tea", json={"unit_price_cents": 400}).status_code == 204
    first = place_order(client)
    assert first["lines"][0]["unit_price_cents"] == 400

    assert client.put("/prices/tea", json={"unit_price_cents": 525}).status_code == 204
    second = place_order(client)

    assert second["lines"][0]["unit_price_cents"] == 525
    assert client.get(f"/orders/{first['id']}").json()["lines"][0]["unit_price_cents"] == 400


def test_get_response_matches_required_fields_in_openapi(client, orders_root):
    snapshot = json.loads((orders_root / "openapi.json").read_text(encoding="utf-8"))
    schema = snapshot["paths"]["/orders/{id}"]["get"]["responses"]["200"]["content"]
    model = schema["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    required = snapshot["components"]["schemas"][model]["required"]

    assert client.put("/prices/tea", json={"unit_price_cents": 400}).status_code == 204
    created = place_order(client)
    response = client.get(f"/orders/{created['id']}")

    assert response.status_code == 200
    assert all(field in response.json() for field in required), response.json()
    assert response.json()["total_cents"] == 800
