"""Pytest plugin that lists every failing Hypothesis example instead of stopping at the first one.

`hipson.checks.baseline` copies this file next to a comparison run and loads it with `-p`; it is not imported by
Hipson itself. A property test that already failed on the base stops at one shrunk example, so a second defect
behind it stays invisible: the shrunk example is the same before and after. With the same seed both trees generate
the same inputs, so the sets of failing inputs can be compared directly.

It uses the documented `test.hypothesis.inner_test` hook. HIPSON_EXAMPLES names the JSON file to write;
HIPSON_EXAMPLES_MODE is `detect` (only name the property tests) or `collect` (also record failing inputs).
"""

from __future__ import annotations

import functools
import inspect
import json
import os
from typing import Any

_found: dict[str, dict[str, Any]] = {}
_current: list[str] = [""]
LIMIT = 2000


def _record() -> dict[str, Any]:
    return _found.setdefault(_current[0], {"supported": True, "inputs": [], "failures": []})


def _wrap(inner: Any) -> Any:
    import pytest
    from hypothesis.errors import HypothesisException

    failures = (Exception, pytest.fail.Exception)  # pytest.raises() reports a missing error outside Exception

    @functools.wraps(inner)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        record = _record()
        shown = ", ".join(f"{name}={value!r}" for name, value in sorted(kwargs.items()))[:LIMIT]
        record["inputs"].append(shown)
        try:
            return inner(*args, **kwargs)
        except HypothesisException:  # assume(), health checks and the like steer the generation
            raise
        except failures as exc:
            record["failures"].append([shown, f"{type(exc).__name__}: {exc}"[:LIMIT]])
            return None

    return wrapper


def pytest_collection_modifyitems(items: list[Any]) -> None:
    collect = os.environ.get("HIPSON_EXAMPLES_MODE") == "collect"
    for item in items:
        function = getattr(item, "obj", None)
        if not getattr(function, "is_hypothesis_test", False):
            continue
        handle = getattr(function, "hypothesis", None)
        inner = getattr(handle, "inner_test", None)
        supported = inner is not None and not inspect.iscoroutinefunction(inner)
        _found[item.nodeid] = {"supported": supported, "inputs": [], "failures": []}
        if collect and supported and not getattr(inner, "_hipson_probe", False):
            wrapped = _wrap(inner)
            wrapped._hipson_probe = True
            handle.inner_test = wrapped  # type: ignore[union-attr]


def pytest_runtest_setup(item: Any) -> None:
    _current[0] = item.nodeid


def pytest_sessionfinish() -> None:
    target = os.environ.get("HIPSON_EXAMPLES")
    if target:
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(_found, handle)
