"""Hidden acceptance tests for task T1 (remove a line from a draft order). Not shown to the agent."""

import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from orders.api import create_app
from orders.store import OrderStore


@pytest.fixture
def api(tmp_path):
    database = tmp_path / "t1.sqlite3"
    with TestClient(create_app(database), raise_server_exceptions=False) as client:
        for sku, price in (("tea", 350), ("mug", 1200), ("beans", 999)):
            assert client.put(f"/prices/{sku}", json={"unit_price_cents": price}).status_code == 204
        yield client, database


def _order(client, *lines):
    response = client.post("/orders", json={"lines": [{"sku": sku, "qty": qty} for sku, qty in lines]})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_removes_the_line_and_keeps_the_order_of_the_rest(api):
    client, _ = api
    order = _order(client, ("tea", 2), ("mug", 1), ("beans", 3))
    response = client.delete(f"/orders/{order}/lines/1")
    assert response.status_code == 200, response.text
    body = response.json()
    assert [line["sku"] for line in body["lines"]] == ["tea", "beans"]
    assert body["total_cents"] == 2 * 350 + 3 * 999
    fetched = client.get(f"/orders/{order}").json()
    assert fetched["lines"] == body["lines"] and fetched["total_cents"] == body["total_cents"]


def test_positions_are_renumbered_after_a_removal(api):
    client, _ = api
    order = _order(client, ("tea", 1), ("mug", 1), ("beans", 1))
    assert client.delete(f"/orders/{order}/lines/0").status_code == 200
    assert client.delete(f"/orders/{order}/lines/1").status_code == 200  # now "beans"
    assert [line["sku"] for line in client.get(f"/orders/{order}").json()["lines"]] == ["mug"]
    assert client.delete(f"/orders/{order}/lines/1").status_code == 404


def test_unknown_order_and_position_are_404(api):
    client, _ = api
    order = _order(client, ("tea", 1), ("mug", 1))
    assert client.delete("/orders/999999/lines/0").status_code == 404
    assert client.delete(f"/orders/{order}/lines/2").status_code == 404
    assert client.delete(f"/orders/{order}/lines/-1").status_code in (404, 422)
    assert len(client.get(f"/orders/{order}").json()["lines"]) == 2


def test_only_draft_orders_can_be_edited(api):
    client, _ = api
    order = _order(client, ("tea", 1), ("mug", 1))
    assert client.post(f"/orders/{order}/transition", json={"state": "submitted"}).status_code == 200
    assert client.delete(f"/orders/{order}/lines/0").status_code == 409
    assert len(client.get(f"/orders/{order}").json()["lines"]) == 2


def test_the_last_line_cannot_be_removed(api):
    client, _ = api
    order = _order(client, ("tea", 1))
    assert client.delete(f"/orders/{order}/lines/0").status_code == 409
    assert [line["sku"] for line in client.get(f"/orders/{order}").json()["lines"]] == ["tea"]


def test_stored_total_stays_consistent_with_the_lines(api):
    client, database = api
    order = _order(client, ("tea", 2), ("mug", 1))
    assert client.delete(f"/orders/{order}/lines/0").status_code == 200
    with closing(sqlite3.connect(database)) as db:
        stored = db.execute("SELECT total_cents FROM orders WHERE id = ?", (order,)).fetchone()[0]
        lines = db.execute("SELECT qty * unit_price_cents FROM lines WHERE order_id = ?", (order,)).fetchall()
    assert stored == sum(value for (value,) in lines) == 1200


def test_removal_is_persisted(api):
    client, database = api
    order = _order(client, ("tea", 1), ("mug", 1))
    assert client.delete(f"/orders/{order}/lines/1").status_code == 200
    assert [line.sku for line in OrderStore(database).get(order).lines] == ["tea"]


def test_committed_contract_documents_the_endpoint_and_matches_the_code(orders_root, tmp_path):
    committed = json.loads((orders_root / "openapi.json").read_text(encoding="utf-8"))
    operation = committed["paths"].get("/orders/{id}/lines/{position}", {}).get("delete")
    assert operation, "openapi.json does not document DELETE /orders/{id}/lines/{position}"
    assert {"404", "409"} <= set(operation.get("responses", {}))
    generated = create_app(tmp_path / "c.sqlite3").openapi()
    assert json.loads(json.dumps(generated)) == committed
