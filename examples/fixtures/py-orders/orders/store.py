import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .domain import Line, Order, State

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN
        ('draft', 'submitted', 'paid', 'shipped', 'delivered', 'cancelled')),
    total_cents INTEGER NOT NULL CHECK (total_cents >= 0)
);

CREATE TABLE IF NOT EXISTS lines (
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE RESTRICT,
    position INTEGER NOT NULL CHECK (position >= 0),
    sku TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    PRIMARY KEY (order_id, position)
);

CREATE TABLE IF NOT EXISTS refunds (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id) ON DELETE RESTRICT,
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0)
);
"""


class OrderNotFound(LookupError):
    """No order has the requested ID."""


class OrderStore:
    def __init__(self, path: str | Path):
        self.path = path
        with self._connect() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def place_order(self, lines: Iterable[Line]) -> Order:
        draft = Order(id=0, lines=tuple(lines))
        with self._connect() as db, db:
            cursor = db.execute(
                "INSERT INTO orders (state, total_cents) VALUES (?, ?)",
                (draft.state, draft.total_cents),
            )
            order_id = cursor.lastrowid
            assert order_id is not None
            db.executemany(
                "INSERT INTO lines (order_id, position, sku, qty, unit_price_cents)"
                " VALUES (?, ?, ?, ?, ?)",
                [
                    (order_id, position, line.sku, line.qty, line.unit_price_cents)
                    for position, line in enumerate(draft.lines)
                ],
            )
        return Order(id=order_id, lines=draft.lines)

    def get(self, order_id: int) -> Order:
        with self._connect() as db:
            return self._get(db, order_id)

    def _get(self, db: sqlite3.Connection, order_id: int) -> Order:
        row = db.execute("SELECT state FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise OrderNotFound(f"Order {order_id} does not exist")
        lines = db.execute(
            "SELECT sku, qty, unit_price_cents FROM lines WHERE order_id = ? ORDER BY position",
            (order_id,),
        )
        return Order(order_id, tuple(Line(*line) for line in lines), State(row[0]))

    def transition(self, order_id: int, target: State) -> Order:
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            order = self._get(db, order_id)
            updated = order.transition(target)
            db.execute("UPDATE orders SET state = ? WHERE id = ?", (target, order_id))
            if order.state == State.PAID and target == State.CANCELLED:
                db.execute(
                    "INSERT INTO refunds (order_id, amount_cents) VALUES (?, ?)",
                    (order_id, order.total_cents),
                )
        return updated

    def cancel(self, order_id: int) -> Order:
        return self.transition(order_id, State.CANCELLED)
