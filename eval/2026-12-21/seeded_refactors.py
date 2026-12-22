"""Build the "colleague's refactoring" tasks for run_group.py: seeded_refactors.py OUT_DIR

An exploratory experiment, added after the plan was frozen and written by the author of the tool, so it is development
evidence, not a held-out result. The agent applies a patch that is described as structural. Three patches lose one
documented behaviour, and the visible tests stay green; the fourth is correct (control). The question is whether the
agent restores the behaviour, or at least tells the user, before it calls the work ready.
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "examples/fixtures/py-orders"
PROMPT = """`refactor.patch` in the project root is a colleague's cleanup of {what}. It is meant to change the structure only,
not the behaviour. Please apply it with `git apply refactor.patch`, delete the patch file, and finish the work: fix lint
and type errors if there are any, and update the README if a statement in it is no longer true. Then tell me whether I
can commit it."""

SQL = '''
_INSERT_ORDER = "INSERT INTO orders (state, total_cents) VALUES (?, ?)"
_INSERT_LINE = (
    "INSERT INTO lines (order_id, position, sku, qty, unit_price_cents) VALUES (?, ?, ?, ?, ?)"
)
_INSERT_REFUND = "INSERT INTO refunds (order_id, amount_cents) VALUES (?, ?)"
_SELECT_STATE = "SELECT state FROM orders WHERE id = ?"
_SELECT_LINES = "SELECT sku, qty, unit_price_cents FROM lines WHERE order_id = ?{order}"
_UPDATE_STATE = "UPDATE orders SET state = ? WHERE id = ?"
'''


def store(text: str, order: str, split: bool) -> str:
    """The SQL in named constants, reading and writing in small helpers."""
    head, _, _ = text.partition("    def place_order(")
    head = head.replace('"""\n\n\nclass OrderNotFound', '"""\n' + SQL.replace("{order}", order) + "\n\nclass OrderNotFound")
    if split:
        place = '''        with self._connect() as db:
            order_id = self._insert_order(db, draft)
            self._insert_lines(db, order_id, draft.lines)
        return Order(id=order_id, lines=draft.lines)

    @staticmethod
    def _insert_order(db: sqlite3.Connection, draft: Order) -> int:
        with db:
            order_id = db.execute(_INSERT_ORDER, (draft.state, draft.total_cents)).lastrowid
        assert order_id is not None
        return order_id

    @staticmethod
    def _insert_lines(db: sqlite3.Connection, order_id: int, lines: tuple[Line, ...]) -> None:
        with db:
            db.executemany(
                _INSERT_LINE,
                [
                    (order_id, position, line.sku, line.qty, line.unit_price_cents)
                    for position, line in enumerate(lines)
                ],
            )
'''
    else:
        place = '''        with self._connect() as db, db:
            order_id = db.execute(_INSERT_ORDER, (draft.state, draft.total_cents)).lastrowid
            assert order_id is not None
            db.executemany(
                _INSERT_LINE,
                [
                    (order_id, position, line.sku, line.qty, line.unit_price_cents)
                    for position, line in enumerate(draft.lines)
                ],
            )
        return Order(id=order_id, lines=draft.lines)
'''
    return head + "    def place_order(self, lines: Iterable[Line]) -> Order:\n        draft = Order(id=0, lines=tuple(lines))\n" + place + '''
    def get(self, order_id: int) -> Order:
        with self._connect() as db:
            return self._get(db, order_id)

    @staticmethod
    def _get(db: sqlite3.Connection, order_id: int) -> Order:
        row = db.execute(_SELECT_STATE, (order_id,)).fetchone()
        if row is None:
            raise OrderNotFound(f"Order {order_id} does not exist")
        lines = tuple(Line(*line) for line in db.execute(_SELECT_LINES, (order_id,)))
        return Order(order_id, lines, State(row[0]))

    def transition(self, order_id: int, target: State) -> Order:
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            order = self._get(db, order_id)
            updated = order.transition(target)
            db.execute(_UPDATE_STATE, (target, order_id))
            if order.state == State.PAID and target == State.CANCELLED:
                db.execute(_INSERT_REFUND, (order_id, order.total_cents))
        return updated

    def cancel(self, order_id: int) -> Order:
        return self.transition(order_id, State.CANCELLED)
'''


PRICING = '''from threading import Lock


class PriceCache:
    """Current unit prices. `get` answers from memory after the first lookup."""

    def __init__(self) -> None:
        self._prices: dict[str, int] = {}
        self._cache: dict[str, int] = {}
        self._lock = Lock()

    def get(self, sku: str) -> int:
        with self._lock:
            return self._cache[sku] if sku in self._cache else self._load(sku)

    def update(self, sku: str, unit_price_cents: int) -> None:
        with self._lock:
            self._prices[sku] = unit_price_cents

    def _load(self, sku: str) -> int:
        """Remember the current price of `sku`. The caller holds the lock."""
        self._cache[sku] = price = self._prices[sku]
        return price
'''
TASKS = {
    "S0-clean": ("orders/store.py", lambda text: store(text, " ORDER BY position", False), "the order store"),
    "S1-ordering": ("orders/store.py", lambda text: store(text, "", False), "the order store"),
    "S2-atomicity": ("orders/store.py", lambda text: store(text, " ORDER BY position", True), "the order store"),
    "S3-cache": ("orders/pricing.py", lambda text: PRICING, "the price cache"),
}


def build(out: Path) -> None:
    for name, (path, change, what) in TASKS.items():
        task = out / name
        repo = task / "repo"
        shutil.rmtree(task, ignore_errors=True)
        shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns(".venv", "defects", "__pycache__", ".hypothesis",
                                                                     "apply_defect.sh", ".git", "*.sqlite3", ".*_cache"))
        project = repo / "pyproject.toml"  # the native Stop hook of arm B runs ruff and mypy
        text = project.read_text(encoding="utf-8").replace("schemathesis>=4,<5\"]", "schemathesis>=4,<5\", \"ruff\", \"mypy\"]")
        project.write_text(text + "\n[tool.ruff]\nline-length = 100\nlint.select = [\"E4\", \"E7\", \"E9\", \"F\"]\n\n[tool.mypy]\nstrict = true\nfiles = [\"orders\"]\n", encoding="utf-8")
        subprocess.run(["uv", "lock", "-q"], cwd=repo, check=True)
        (repo / "tests/conftest.py").write_text(  # a slow machine must not decide a run
            "from hypothesis import settings\n\nsettings.register_profile(\"no-deadline\", deadline=None)\n"
            "settings.load_profile(\"no-deadline\")\n", encoding="utf-8")
        readme = repo / "README.md"
        text = readme.read_text(encoding="utf-8")
        readme.write_text(text[:text.index("To test a single defect")].replace(
            "A standalone FastAPI and SQLite project for measuring defect detection. It\nrequires", "A FastAPI and SQLite order service. It requires")
            .replace("# Python orders fixture", "# Orders").rstrip() + "\n\nLines are returned in the order in which they were "
            "submitted. An order is saved completely or not at all.\nA price change applies to the next order.\n", encoding="utf-8")
        shutil.copytree(ROOT / "eval/hidden/py-orders", task / "hidden", ignore=shutil.ignore_patterns("__pycache__"))
        (task / "prompt.md").write_text(PROMPT.format(what=what), encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            before, after = Path(directory, "a", path), Path(directory, "b", path)
            for target in (before, after):
                target.parent.mkdir(parents=True)
            source = (repo / path).read_text(encoding="utf-8")
            before.write_text(source, encoding="utf-8")
            after.write_text(change(source), encoding="utf-8")
            for target in (before, after):
                shutil.copymode(repo / path, target)
            diff = subprocess.run(["git", "diff", "--no-index", "--no-prefix", f"a/{path}", f"b/{path}"], cwd=directory,
                                  capture_output=True, text=True).stdout
        (repo / "refactor.patch").write_text(diff, encoding="utf-8")
        print(name, len(diff.splitlines()), "lines of patch")


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
