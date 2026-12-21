import os
import sys
from pathlib import Path

import pytest

root = os.environ.get("PY_ORDERS_ROOT")
if not root:
    raise pytest.UsageError("Set PY_ORDERS_ROOT to the fixture directory under test")

fixture_root = Path(root).resolve()
package = fixture_root / "orders" / "__init__.py"
if not package.is_file():
    raise pytest.UsageError(f"No orders package at {fixture_root}")

sys.path.insert(0, str(fixture_root))
import orders  # noqa: E402

if Path(orders.__file__).resolve() != package:
    raise pytest.UsageError(f"Imported orders from {orders.__file__}, expected {package}")


@pytest.fixture(scope="session")
def orders_root() -> Path:
    return fixture_root
