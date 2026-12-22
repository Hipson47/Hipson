"""Pytest plugin for runs that Hipson compares with each other. Pytest loads it by name; Hipson never imports it.

It reports what pytest's own output leaves open:

- outside: the run failed, or stopped early, for a reason that is no test (coverage threshold, session hook, `-x`).
  Printed as the last line, so a run without a report file says it too;
- how many tests failed, because an unusual test id can be unreadable in pytest's list. Also printed;
- foreign: a module that was loaded from HIPSON_PROBE_FOREIGN instead of the tree under test. An editable install of
  the current tree could otherwise make a run "on the base" test the new code;
- tests: which tests are property tests and, with HIPSON_PROBE_COLLECT, every failing input. A property test that
  already failed on the base stops at one shrunk example, so a second defect behind it stays invisible. With the same
  seed both trees generate the same inputs, so the sets of failing inputs can be compared. This uses the documented
  `test.hypothesis.inner_test` hook.

HIPSON_PROBE_OUT names the JSON file to write. HIPSON_PROBE_MEMORY limits the data of the process, in bytes.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import json
import os
import re
import sys
import unittest
from pathlib import Path
from typing import Any

import pytest

NAME = "hipson_pytest_probe"
LIMIT = 2000
ALL_TESTS = "--maxfail=0 --continue-on-collection-errors -o verbosity_assertions=2"  # what baseline.prepare adds
OUT, FOREIGN, TREE, COLLECT, MEMORY = (
    os.environ.pop(f"HIPSON_PROBE_{name}", "") for name in ("OUT", "FOREIGN", "TREE", "COLLECT", "MEMORY"))
for _name, _ours in (("PYTEST_PLUGINS", NAME), ("PYTEST_ADDOPTS", ALL_TESTS)):  # not for pytest runs inside tests
    _rest = os.environ.pop(_name, "").removesuffix(_ours).rstrip(", ")
    if _rest:
        os.environ[_name] = _rest

# Code without the line that ends a loop can also fill the memory of the machine. The limit is enforced on Linux.
if MEMORY and sys.platform != "win32":
    try:
        import resource

        _soft, _hard = resource.getrlimit(resource.RLIMIT_DATA)
        _most = int(MEMORY) if _hard == resource.RLIM_INFINITY else min(int(MEMORY), _hard)
        resource.setrlimit(resource.RLIMIT_DATA, (_most, _hard))
    except (ImportError, OSError, ValueError):
        pass

unittest.TestCase.maxDiff = None  # like verbosity_assertions: two failures that differ must not print the same text
with contextlib.suppress(AttributeError):
    unittest.util._MAX_LENGTH = sys.maxsize  # type: ignore[attr-defined]

_tests: dict[str, dict[str, Any]] = {}
_current: list[str] = [""]
_failures: list[str] = []


# ---------------------------------------------------------------------------- failures that are no test

@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report: Any) -> None:
    if report.failed and not hasattr(report, "wasxfail"):
        _failures.append(str(report.nodeid))


pytest_collectreport = pytest_runtest_logreport


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_sessionfinish(session: Any) -> Any:
    reasons = []
    if session.testsfailed > len(_failures):
        reasons.append("a plugin counted a failure that is no test (for example a coverage threshold)")
    if stopped := session.shouldfail or session.shouldstop:
        reasons.append(f"stopped before every selected test ran ({stopped})")
    before = session.exitstatus
    if int(before) in (2, 3) and not reasons:  # Ctrl+C, pytest.exit(), an internal error
        reasons.append("interrupted before every selected test ran")
    session.exitstatus = pytest.ExitCode.OK  # a hook that sets it to 1 is invisible while a test already did
    yield
    if int(session.exitstatus) != 0:
        reasons.append(f"a session hook set exit status {int(session.exitstatus)}")
    session.exitstatus = session.exitstatus or before
    if hasattr(session.config, "workerinput"):  # an xdist worker; the controller reports
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        if _failures:
            reporter.write_line(f"hipson: failing tests: {len(set(_failures))}")
        if reasons:
            reporter.write_line(f"hipson: this run also failed outside its tests: {'; '.join(reasons)}")
    if OUT:
        Path(OUT).write_text(json.dumps({"tests": _tests, "outside": "; ".join(reasons), "foreign": _foreign()}),
                             encoding="utf-8")


def _foreign() -> str:
    if not FOREIGN:
        return ""
    other, tree, prefix = (os.path.normcase(os.path.realpath(path)) + os.sep for path in (FOREIGN, TREE, sys.prefix))
    for module in list(sys.modules.values()):
        file = getattr(module, "__dict__", {}).get("__file__")
        if not isinstance(file, str):
            continue
        path = os.path.normcase(os.path.realpath(file))
        if (path.startswith(other) and not path.startswith((tree, prefix))
                and not {"site-packages", "dist-packages", "node_modules"} & set(Path(path).parts)):
            return file
    return ""


# ---------------------------------------------------------------------------- all failing inputs of property tests

def _cut(text: str) -> str:
    """Long values are cut, but two that differ only behind the cut must stay different.

    What differs between two runs of the same code (parsers.normalize) must go before that: a hash cannot be cleaned.
    """
    for root in sorted({TREE, os.path.realpath(TREE)}, key=len, reverse=True) if TREE else ():
        text = text.replace(root.rstrip("/\\") + os.sep, "").replace(root, ".")
    text = re.sub(r"\bat 0x[0-9a-fA-F]+\b", "at 0x..", text)
    if "pytest-of-" in text:
        text = re.sub(r"(?<![^\s'\"])[^\s'\"]*[/\\]pytest-of-[^/\\\s]+[/\\]+pytest-\d+", "<tmp>", text)
    return text if len(text) <= LIMIT else f"{text[:LIMIT]}... {hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()[:12]}"


def _say(exc: BaseException) -> str:
    """Type, message and notes, also of every exception inside a group: its own message only counts them."""
    inner = getattr(exc, "exceptions", ())
    return "\n".join([f"{type(exc).__name__}: {exc}", *map(str, getattr(exc, "__notes__", ())),
                      *(_say(one) for one in (inner if isinstance(inner, (list, tuple)) else ())
                        if isinstance(one, BaseException))])


def _wrap(inner: Any) -> Any:
    from hypothesis.errors import HypothesisException

    failures = (Exception, pytest.fail.Exception)  # pytest.raises() reports a missing error outside Exception

    @functools.wraps(inner)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        record = _tests.setdefault(_current[0], {"supported": True, "inputs": [], "failures": []})
        shown = _cut(", ".join(f"{name}={value!r}" for name, value in sorted(kwargs.items())))
        record["inputs"].append(shown)
        try:
            return inner(*args, **kwargs)
        except HypothesisException:  # assume(), health checks and the like steer the generation
            raise
        except failures as exc:
            record["failures"].append([shown, _cut(_say(exc))])
            return None

    return wrapper


def pytest_collection_modifyitems(items: list[Any]) -> None:
    if not OUT:
        return
    for item in items:
        function = getattr(item, "obj", None)
        if not getattr(function, "is_hypothesis_test", False):
            continue
        handle: Any = getattr(function, "hypothesis", None)
        inner = getattr(handle, "inner_test", None)
        supported = inner is not None and not inspect.iscoroutinefunction(inner)
        _tests[item.nodeid] = {"supported": supported, "inputs": [], "failures": []}
        if COLLECT and supported and not getattr(inner, "_hipson_probe", False):
            wrapped = _wrap(inner)
            wrapped._hipson_probe = True
            handle.inner_test = wrapped


def pytest_runtest_setup(item: Any) -> None:
    _current[0] = item.nodeid
