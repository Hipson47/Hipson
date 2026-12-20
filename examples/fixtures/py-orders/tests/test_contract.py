import json
from pathlib import Path

import schemathesis
from hypothesis import given, settings

from orders.api import create_app
from orders.domain import Line
from orders.store import OrderStore


def test_order_get_matches_openapi(tmp_path):
    database = tmp_path / "contract.sqlite3"
    order = OrderStore(database).place_order((Line("tea", 2, 350),))
    app = create_app(database)
    snapshot = Path(__file__).resolve().parents[1] / "openapi.json"
    app.openapi_schema = json.loads(snapshot.read_text(encoding="utf-8"))
    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
    operation = schema["/orders/{id}"]["GET"]

    operation.Case(path_parameters={"id": order.id}).call_and_validate()

    @settings(derandomize=True, max_examples=15, deadline=None)
    @given(case=operation.as_strategy())
    def check_generated_case(case):
        case.call_and_validate()

    check_generated_case()
