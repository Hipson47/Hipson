# Python orders fixture

A standalone FastAPI and SQLite project for measuring defect detection. It
requires Python 3.11 or later. Run these commands from this directory.

```sh
timeout 120s uv run pytest -q
timeout 120s uv run pytest -q tests/test_examples.py
timeout 120s uv run pytest -q tests/test_properties.py
timeout 120s uv run pytest -q tests/test_contract.py
```

Set a SKU's price with `PUT /prices/{sku}` before creating an order.
`POST /orders` creates a draft and saves the price of each line at creation.
`POST /orders/{id}/transition` accepts a JSON body such as
`{"state":"submitted"}`. Cancelling a paid order saves a refund and retains all
line items. The app uses a local `orders.sqlite3` by default. Each test uses
its own temporary database.

The Schemathesis test uses the checked-in OpenAPI snapshot and an in-process
ASGI transport. Regenerate the snapshot after an intentional contract change.

```sh
timeout 120s uv run python scripts/export_openapi.py
```

To test a single defect, copy the fixture and apply its patch in one step.
The destination must be new or empty. The copy gets its own uv environment.

```sh
destination=$(timeout 10s mktemp -d)
timeout 30s scripts/apply_defect.sh D03 "$destination"
(cd "$destination" && timeout 120s uv run pytest -q)
```
