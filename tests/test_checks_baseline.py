"""Baseline attribution (`hipson.checks.baseline`) and the opt-in stop policy, on disposable projects under tmp_path.

The shared project starts red: `stock.reserve` has an old bug that `test_reserve` and a property test report.
"""

import io
import json
import os
import re
import subprocess
import sys
import time
from functools import partial
from unittest import SkipTest
from unittest.mock import patch

import pytest

from hipson.checks import baseline, cli, gitutil, hooks, parsers, regression, runner, toolchain
from hipson.checks.model import CheckResult, CheckSpec, Diagnostic, Status
from tests.support import each
from tests.test_checks import _commit, _git, _repo

STOCK = """def reserve(level, qty):
    return level - qty - 1


def split(total, parts):
    if parts == 7:
        return 0
    return total // parts


def label(code):
    return code.upper()
"""
PRICING = "def total(qty, price):\n    return qty * price\n"
TEST_STOCK = """from shop.stock import label, reserve


def test_reserve():
    assert reserve(5, 2) == 3


def test_label():
    assert label("a") == "A"
"""
TEST_PRICING = "from shop.pricing import total\n\n\ndef test_total():\n    assert total(2, 5) == 10\n"
FILES = {
    "pyproject.toml": '[project]\nname = "shop"\nversion = "1"\n[dependency-groups]\ndev = ["pytest", "hypothesis"]\n',
    ".gitignore": "__pycache__/\n.hypothesis/\n",
    "shop/__init__.py": "", "shop/stock.py": STOCK, "shop/pricing.py": PRICING,
    "tests/test_stock.py": TEST_STOCK, "tests/test_pricing.py": TEST_PRICING,
}


# the throwaway projects have no environment of their own; Hipson's dev environment has pytest and Hypothesis
_project_python = patch.object(toolchain, "python_for", lambda component, project: [sys.executable])


def _shop(tmp_path, **extra):
    return _repo(tmp_path, {**FILES, **extra})


def _edit(project, path, old, new):
    target = project / path
    text = target.read_text(encoding="utf-8")
    assert old in text
    target.write_text(text.replace(old, new), encoding="utf-8")


def _compare(project, base="HEAD", **kwargs):
    plan = baseline.prepare(cli.build_check_plan(project, "standard", base)[0])
    report = runner.run_plan(plan, project, keep_going=True)
    assert report["status"] == "failed", report["feedback"]
    compared = baseline.compare(report, plan, project, **kwargs)
    return compared, {re.sub(r"^.*::", "", item["id"]): item["verdict"] for item in compared["items"]}


def _hook(project, event, session="s1", policy="baseline", surface_gaps=False, **payload):
    out = io.StringIO()
    text = json.dumps({"cwd": str(project), "session_id": session, "source": "startup", **payload})
    assert hooks.run(event, client="claude", budget=120, mode="fast", stdin=io.StringIO(text), stdout=out,
                     policy=policy, surface_gaps=surface_gaps) == 0
    return json.loads(out.getvalue()) if out.getvalue().strip() else None


@_project_python
def test_an_old_failure_is_inherited_and_a_new_one_is_not(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    compared, verdicts = _compare(project)
    assert verdicts == {"test_reserve": "inherited"} and compared["verdict"] == "inherited"
    assert "pytest -q tests/test_stock.py::test_reserve" in compared["items"][0]["command"]

    _edit(project, "shop/stock.py", "code.upper()", "code.lower()")
    compared, verdicts = _compare(project)
    assert verdicts == {"test_reserve": "inherited", "test_label": "new"} and compared["verdict"] == "mixed"
    text = baseline.render(compared)
    assert text.index("NEW since the base") < text.index("ALREADY FAILING")


@_project_python
def test_a_different_failure_of_the_same_test_is_not_called_inherited(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/stock.py", "level - qty - 1", "level - qty - 2")
    compared, verdicts = _compare(project)
    assert verdicts == {"test_reserve": "changed"}
    assert "assert 1 == 3" in compared["items"][0]["evidence"]
    assert "assert 2 == 3" in compared["items"][0]["base_evidence"]


@_project_python
def test_changed_tests_and_configuration_are_uncertain(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "tests/test_stock.py", "assert reserve(5, 2) == 3", "assert reserve(5, 2) == 3, 'why'")
    assert _compare(project)[1]["test_reserve"] in ("uncertain", "changed")
    _git(project, "checkout", "-q", ".")
    _edit(project, "tests/test_stock.py", "from shop.stock import label, reserve\n",
          "from shop.stock import label, reserve\n\nEXTRA = 1\n")
    assert _compare(project)[1] == {"test_reserve": "inherited"}  # an addition elsewhere in the file is fine
    (project / "tests" / "conftest.py").write_text("", encoding="utf-8")
    compared, verdicts = _compare(project)
    assert verdicts == {"test_reserve": "uncertain"} and "conftest.py changed" in compared["items"][0]["reason"]


def _first_stop(project, change):
    """What the agent hears at its first stop after `change`, with a session that began on a clean tree."""
    _hook(project, "session-start")
    change()
    return _hook(project, "stop") or {}


@_project_python
def test_a_file_that_never_could_be_imported_does_not_hide_the_other_tests(tmp_path):
    project = _repo(tmp_path, {**FILES, "tests/test_a_broken.py": "import shop.pricing\nraise RuntimeError('config missing')\n",
                               "tests/test_stock.py": "\n"})
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "qty * price", "qty + price"))
    assert answer.get("decision") == "block", answer
    assert re.search(r"NEW since.*test_total.*ALREADY FAILING.*test_a_broken", answer["reason"], re.DOTALL), answer


@_project_python
def test_a_file_that_the_change_made_unimportable_is_new(tmp_path):
    project = _shop(tmp_path)

    def change():
        _edit(project, "shop/pricing.py", "def total", "def amount")
        _edit(project, "shop/stock.py", "code.upper()", "code.lower()")

    answer = _first_stop(project, change)
    assert answer.get("decision") == "block", answer
    fresh = answer["reason"].partition("ALREADY FAILING")[0]
    assert "tests/test_pricing.py" in fresh and "test_label" in fresh and "UNCERTAIN" not in fresh, answer
    _edit(project, "shop/pricing.py", "def amount", "def total")
    answer = _hook(project, "stop")
    assert answer["decision"] == "block" and "test_label" in answer["reason"] and "test_pricing" not in answer["reason"], answer


REGISTRY = "ITEMS = {}\n\n\ndef setup():\n    ITEMS['a'] = 1\n\n\ndef get():\n    return ITEMS['a']\n"
PREPARED = {
    "tests/test_a.py": "from shop.registry import setup\n\n\ndef test_1():\n    assert setup() is None\n",
    "tests/test_b.py": "from shop.registry import get\n\n\ndef test_2():\n    assert get() == 1\n",
}


@_project_python
def test_what_an_earlier_test_prepared_is_not_an_old_failure(tmp_path):
    project = _repo(tmp_path, {**FILES, **PREPARED, "tests/test_stock.py": "\n", "shop/registry.py": REGISTRY})
    answer = _first_stop(project, lambda: _edit(project, "shop/registry.py", "    ITEMS['a'] = 1", "    pass"))
    assert answer.get("decision") == "block" and "passes together with the other tests" in answer["reason"], answer


@_project_python
def test_many_failures_do_not_make_room_for_more(tmp_path):
    cases = "import pytest\nfrom shop.pricing import total\n\n\n@pytest.mark.parametrize('n', range(60))\ndef test_n(n):\n" \
            "    assert total(n, 1) == n\n"
    project = _repo(tmp_path, {**FILES, "tests/test_stock.py": "from shop.stock import label\n\n\ndef test_label():\n"
                                                              "    assert label('a') == 'A'\n", "tests/test_many.py": cases})
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "qty * price", "qty * price + 1"))
    assert answer.get("decision") == "block", answer
    assert "decision" not in _hook(project, "stop")  # the same failures, already shown
    _edit(project, "shop/stock.py", "code.upper()", "code.lower()")
    assert _hook(project, "stop").get("decision") == "block"


SUBTESTS = """import unittest

from shop.pricing import total


class TestTotal(unittest.TestCase):
    def test_all(self):
        for n in range(4):
            with self.subTest("case", n=n):
                self.assertTrue(total(n, 1) == n)
"""


@_project_python
def test_another_failing_subtest_is_not_the_old_one(tmp_path):
    old = "def total(qty, price):\n    return qty * price if qty != 1 else 0\n"
    project = _repo(tmp_path, {**FILES, "tests/test_stock.py": "\n", "tests/test_pricing.py": SUBTESTS, "shop/pricing.py": old})
    if int(pytest.__version__.split(".")[0]) < 9:
        raise SkipTest("pytest does not report subtests")
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "qty != 1", "qty not in (1,)"))
    assert "decision" not in answer and "already on the base" in answer["systemMessage"], answer
    _edit(project, "shop/pricing.py", "qty not in (1,)", "qty != 2")
    answer = _hook(project, "stop")
    assert answer.get("decision") == "block" and "n=2" in answer["reason"], answer


@_project_python
def test_an_interrupted_run_is_not_an_old_failure(tmp_path):
    # and it keeps blocking: what the tests after it would say stays unknown
    stop = "import pytest\n\nimport shop.pricing\n\n\ndef test_z():\n    pytest.exit('no database')\n"
    project = _repo(tmp_path, {**FILES, "tests/test_a.py": "import shop.pricing\n\n\ndef test_old():\n    assert 0\n",
                               "tests/test_b.py": stop, "tests/test_stock.py": "\n"})
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "qty * price", "qty + price"))
    assert answer.get("decision") == "block" and "interrupted" in answer["reason"], answer
    assert _hook(project, "stop").get("decision") == "block"


@_project_python
def test_a_new_failure_with_an_unusual_name_is_not_hidden_behind_an_old_one(tmp_path):
    old = "import shop.pricing\n\n\ndef test_old():\n    assert 1 == 2\n"
    odd = "import pytest\nfrom shop.pricing import total\n\n\n@pytest.mark.parametrize('text', ['a[0] + 1', 'b - c'])\n" \
          "def test_total(text):\n    assert total(2, 5) == 10\n"
    for number, name in enumerate(("tests/test_b.py", "tests/more tests/test_b.py")):
        (tmp_path / str(number)).mkdir()
        project = _repo(tmp_path / str(number), {**FILES, "tests/test_stock.py": "\n", "tests/test_pricing.py": "\n",
                                                 "tests/test_a.py": old, name: odd})
        answer = _first_stop(project, lambda project=project: _edit(project, "shop/pricing.py", "qty * price", "qty + price"))
        assert answer.get("decision") == "block", (name, answer)
        expected = "2 more failing test(s) could not be read" if " " in name else "test_total[a[0] + 1]"
        assert expected in answer["reason"], answer


@_project_python
def test_a_second_wrong_value_in_a_long_unittest_message_is_not_hidden(tmp_path):
    page = "def page():\n    return 'old title' + ' ' + 'x' * 1500 + ' total: 555 ' + 'y' * 1500\n"
    test = "import unittest\nfrom shop.page import page\n\n\nclass TestPage(unittest.TestCase):\n{}    def test_page(self):\n" \
           "        self.assertEqual(page(), 'title' + ' ' + 'x' * 1500 + ' total: 100 ' + 'y' * 1500)\n"
    many = "import pytest\nfrom shop.page import page\n\n\ndef test_group():\n" \
           "    raise ExceptionGroup('all', [ValueError(n) for n in range(25)] + [ValueError(page()[1520:1524])])\n"
    short = "import reprlib\nfrom shop.page import page\n\n\ndef test_short():\n" \
            "    assert not page(), reprlib.repr(['a', 1, 2, 3, 4, 5, page()])\n"
    for name, setting in (("plain", ""), ("limited", "    maxDiff = 80\n\n"), ("group", many), ("short", short)):
        if name == "group" and sys.version_info < (3, 11):
            continue
        (tmp_path / name).mkdir()
        project = _repo(tmp_path / name, {**FILES, "tests/test_stock.py": "\n", "tests/test_pricing.py": "\n",
                                          "shop/page.py": page, "tests/test_page.py": setting if len(setting) > 99 else test.format(setting)})
        answer = _first_stop(project, lambda project=project: _edit(project, "shop/page.py", "555", "999"))
        assert answer.get("decision") == "block", (name, answer)


@_project_python
def test_a_failed_session_hook_is_seen_above_a_long_output_at_exit(tmp_path):
    conftest = "import atexit\nimport shop.pricing\n\natexit.register(lambda: print('bye\\n' * 100))\n\n\n" \
               "def pytest_sessionfinish(session):\n    if shop.pricing.total(2, 5) != 10:\n        session.exitstatus = 1\n"
    project = _repo(tmp_path, {**FILES, "conftest.py": conftest, "tests/test_pricing.py": "\n",
                               "tests/test_stock.py": "import shop.pricing\n\n\ndef test_old():\n    assert 1 == 2\n"})
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "return qty * price", "return price * qty"))
    assert "decision" not in answer and "already on the base" in answer["systemMessage"], answer
    _edit(project, "shop/pricing.py", "return price * qty", "return price + qty")
    answer = _hook(project, "stop")
    assert answer.get("decision") == "block" and "exit status 1" in answer["reason"], answer


@_project_python
def test_a_failure_that_only_differs_below_its_first_line_is_not_the_old_one(tmp_path):
    state = "SEEN = ['a']\n\n\ndef visit(name):\n    return None\n\n\ndef check():\n" \
            "    raise ValueError('invalid settings:\\n  field ' + SEEN[-1])\n"
    project = _repo(tmp_path, {**FILES, "tests/test_stock.py": "\n", "shop/state.py": state,
                               "tests/test_a.py": "from shop.state import visit\n\n\ndef test_1():\n    assert not visit('b')\n",
                               "tests/test_b.py": "from shop.state import check\n\n\ndef test_2():\n    check()\n"})
    answer = _first_stop(project, lambda: _edit(project, "shop/state.py", "    return None", "    return  # nothing yet"))
    assert "decision" not in answer and "already on the base" in answer["systemMessage"], answer
    _edit(project, "shop/state.py", "    return  # nothing yet", "    SEEN.append(name)")
    assert _hook(project, "stop").get("decision") == "block"


@_project_python
def test_many_failures_with_long_names_are_told_apart_by_what_they_say(tmp_path):
    cases = "import pytest\nfrom shop.pricing import total\n\n\n@pytest.mark.parametrize('n', range(45))\n" \
            f"def test_{'n' * 90}(n):\n    assert total(n, 1) == n + 1\n"
    project = _repo(tmp_path, {**FILES, "tests/test_stock.py": "\n", "tests/test_pricing.py": cases})
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "qty * price", "qty * price * 1"))
    assert answer.get("decision") == "block", answer
    assert "decision" not in _hook(project, "stop")
    _edit(project, "shop/pricing.py", "return qty * price * 1", "raise KeyError('new defect')")
    assert _hook(project, "stop").get("decision") == "block"


@_project_python
def test_a_conftest_that_the_change_broke_is_a_failure(tmp_path):
    project = _repo(tmp_path, {**FILES, "tests/conftest.py": "from shop.pricing import total\n\nassert total\n"})
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "def total", "def amount"))
    assert answer.get("decision") == "block" and "conftest.py" in answer["reason"], answer
    assert "cannot import name 'total'" in answer["reason"], answer
    text = f"ImportError while loading conftest '{project / 'tests' / 'conftest.py'}'.\nE   {{}}\n"
    for cause in ("ModuleNotFoundError: No module named 'shop.gone'", "NameError: name 'x' is not defined",
                  "SyntaxError: invalid syntax", "ImportError: cannot import name 'a' from 'shop.b' (/x/shop/b.py)"):
        assert parsers.pytest(4, text.format(cause))[0] is Status.FAILED, cause
    for cause in ("ModuleNotFoundError: No module named 'requests'", "ModuleNotFoundError: No module named 'google.cloud'",
                  "KeyError: 'DATABASE_URL'", "ConnectionRefusedError: not running", "OSError: libx.so.1: cannot open",
                  "ImportError: cannot import name 'a' from 'b' (/x/lib/python3.12/site-packages/b.py)"):
        assert parsers.pytest(4, text.format(cause))[0] is Status.INCONCLUSIVE, cause  # the environment, perhaps


@_project_python
def test_an_old_failure_with_a_value_that_varies_is_raised_once(tmp_path):
    names = "{" + ", ".join(repr(name * 5) for name in "abcdefghij") + "}"
    project = _repo(tmp_path, {**FILES, "tests/test_stock.py": "\n", "tests/test_pricing.py": (
        f"import shop.pricing\n\n\ndef test_set():\n    assert {names} == set()\n")})
    answer = _first_stop(project, lambda: _edit(project, "shop/pricing.py", "qty * price", "qty * price  # 1"))
    assert "decision" not in answer and "already on the base" in answer["systemMessage"], answer
    (project / "tests" / "test_pricing.py").write_text(
        "import time\n\nimport shop.pricing\n\n\ndef test_time():\n    assert time.time_ns() == 0\n", encoding="utf-8")
    _commit(project)
    assert _first_stop(project, lambda: _edit(project, "shop/pricing.py", "# 1", "# 2")).get("decision") == "block"
    for number in range(3, 6):
        _edit(project, "shop/pricing.py", f"# {number - 1}", f"# {number}")
        assert "decision" not in _hook(project, "stop")


@_project_python
def test_a_base_that_is_too_slow_to_replay_is_not_replayed_at_every_stop(tmp_path):
    slow = "import time\nfrom shop.pricing import total\n\n\ndef test_slow():\n    time.sleep(3)\n    assert total(1, 1) == 1\n"
    project = _repo(tmp_path, {**FILES, "tests/test_pricing.py": slow + "\n\ndef test_old():\n    assert total(1, 1) == 5\n",
                               "tests/test_stock.py": "\n"})
    _edit(project, "shop/pricing.py", "qty * price", "qty * price * 1")
    plan = baseline.prepare(cli.build_check_plan(project, "standard", "HEAD")[0])
    report = runner.run_plan(plan, project, keep_going=True)
    for limit in (3.0, 0.0):
        started = time.monotonic()
        with patch.object(baseline, "_run_nodes", side_effect=partial(_limited, limit)) as run:
            compared = baseline.compare(report, plan, project, deadline=time.monotonic() + 60)
        assert compared["counts"] == {"uncertain": 1} and not compared["retry"], compared
        assert "takes longer than the hook has" in compared["items"][0]["reason"], compared
        assert len(run.mock_calls) == (3 if limit else 1), run.mock_calls
        assert time.monotonic() - started < 30
    plenty = baseline.compare(report, plan, project, deadline=time.monotonic() + 600)
    assert plenty["counts"] == {"inherited": 1}, plenty


def _limited(seconds, spec, tree, nodes, timeout, **kwargs):
    whole = "::" not in nodes[0] if nodes else True
    return RUN_NODES(spec, tree, nodes, min(timeout, 2.0) if whole and seconds else timeout, **kwargs)


RUN_NODES = baseline._run_nodes


@_project_python
def test_a_renamed_failing_test_is_not_inherited(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "tests/test_stock.py", "def test_reserve", "def test_reservation")
    assert _compare(project)[1]["test_reservation"] == "new"


PROPERTY = """from hypothesis import given, strategies as st
from shop.stock import split


@given(st.integers(0, 50), st.integers(1, 12))
def test_split_is_exact(total, parts):
    assert split(total, parts) == total // parts
"""


@_project_python
def test_a_second_defect_behind_the_same_counterexample_stays_visible(tmp_path):
    project = _shop(tmp_path, **{"tests/test_split.py": PROPERTY})
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    assert _compare(project)[1]["test_split_is_exact"] == "inherited"
    # Hypothesis still reports the old example (parts=7) first, or shrinks to it; the new failing inputs need parts=11
    _edit(project, "shop/stock.py", "    return total // parts", "    return total // parts if parts != 11 else -1")
    compared, verdicts = _compare(project)
    assert verdicts["test_split_is_exact"] in ("changed", "uncertain")
    assert compared["counts"].get("inherited") == 1  # test_reserve


@_project_python
def test_a_failing_input_with_a_very_long_message_is_compared_whole(tmp_path):
    long = PROPERTY.replace("def test_split_is_exact(total, parts):\n    assert split(total, parts) == total // parts",
                            "def test_long(total, parts):\n    assert parts != 7\n    if parts == 11:\n"
                            "        raise ValueError('x' * 3000 + str(split(22, 11)))")
    assert "test_long" in long
    project = _shop(tmp_path, **{"tests/test_long.py": long})
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    assert _compare(project)[1]["test_long"] == "inherited"
    _edit(project, "shop/stock.py", "    return total // parts", "    return total // parts if parts != 11 else -1")
    assert _compare(project)[1]["test_long"] in ("changed", "uncertain")


@_project_python
def test_a_counterexample_with_an_irrelevant_argument_is_recognised(tmp_path):
    # Hypothesis then prints one argument per line, with "# or any other generated value" behind the irrelevant one
    states = PROPERTY.replace("def test_split_is_exact(total, parts):\n    assert split(total, parts) == total // parts",
                              "def test_states(total, parts):\n    label(str(total))\n    assert parts < 5").replace("split", "label")
    project = _shop(tmp_path, **{"tests/test_states.py": states})
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    report, verdicts = _compare(project)
    assert verdicts["test_states"] == "inherited", report


@_project_python
def test_unstable_and_order_dependent_failures_are_uncertain(tmp_path):
    unstable = ("import itertools, pathlib\n\n\ndef test_unstable():\n"
                "    path = pathlib.Path(__file__).with_name('count.txt')\n"
                "    seen = int(path.read_text()) if path.exists() else 0\n    path.write_text(str(seen + 1))\n"
                "    assert seen == -1\n")
    order = ("STATE = []\n\n\ndef test_first():\n    STATE.append(1)\n\n\ndef test_second():\n    assert not STATE\n")
    project = _shop(tmp_path, **{".gitignore": "__pycache__/\ncount.txt\n", "tests/test_unstable.py": unstable,
                                 "tests/test_order.py": order})
    _edit(project, "shop/pricing.py", "qty * price", "price * qty")
    verdicts = _compare(project)[1]
    assert verdicts["test_unstable"] == "uncertain" and verdicts["test_second"] == "uncertain"
    assert verdicts["test_reserve"] == "inherited"


@_project_python
def test_no_time_unknown_base_and_tree_changes_never_become_inherited(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/pricing.py", "qty * price", "price * qty")
    plan, _ = cli.build_check_plan(project, "standard", "HEAD")
    report = runner.run_plan(plan, project, keep_going=True)
    assert baseline.compare(report, plan, project, deadline=0)["verdict"] == "uncertain"
    with patch.object(runner, "run_process", return_value=(None, "", "missing")):
        assert baseline.compare(report, plan, project)["verdict"] == "uncertain"
    with patch.object(runner, "run_process", return_value=(None, "", "timeout")):
        assert baseline.compare(report, plan, project)["verdict"] == "uncertain"
    assert baseline.compare({**report, "fingerprint": "other"}, plan, project)["verdict"] == "uncertain"
    plan.base = "no-such-revision"
    assert baseline.compare(report, plan, project)["verdict"] == "uncertain"


@_project_python
def test_files_edited_before_the_session_are_not_blamed_on_the_change(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/pricing.py", "qty * price", "qty + price")
    compared, verdicts = _compare(project, dirty_at_start=["shop/pricing.py"])
    assert verdicts == {"test_reserve": "inherited", "test_total": "uncertain"}
    assert "already had uncommitted edits" in next(item["reason"] for item in compared["items"]
                                                   if item["verdict"] == "uncertain")


@_project_python
def test_lint_findings_are_compared_one_by_one(tmp_path):
    files = {"pyproject.toml": FILES["pyproject.toml"].replace('"hypothesis"', '"ruff"') + "[tool.ruff]\nline-length = 100\n",
             "shop/old.py": "import os\n", "tests/test_stock.py": TEST_STOCK.replace("== 3", "== 2")}
    project = _shop(tmp_path, **files)
    (project / "shop" / "old.py").write_text("X = 1\n\nimport os\nimport sys\n", encoding="utf-8")
    compared, _ = _compare(project)
    found = {(item["verdict"], re.sub(r":\d+", "", item["id"])) for item in compared["items"]}
    assert any(verdict == "inherited" and "os" in name for verdict, name in found), found
    assert any(verdict == "new" and "sys" in name for verdict, name in found), found


# ---------------------------------------------------------------- the stop hook

@_project_python
def test_default_policy_still_blocks_on_an_inherited_failure(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start", policy="strict")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    decisions = [_hook(project, "stop", policy="strict") for _ in range(4)]
    assert [item.get("decision") for item in decisions] == ["block", "block", "block", None]


@_project_python
def test_baseline_policy_shows_an_inherited_failure_once_and_never_as_passed(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    first, second = _hook(project, "stop"), _hook(project, "stop")
    assert "decision" not in first and "decision" not in second
    assert "still FAIL" in first["systemMessage"] and "test_reserve" in first["systemMessage"]
    assert "still FAIL" in second["systemMessage"] and "reported earlier" in second["systemMessage"]
    assert "passed" not in first["systemMessage"] + second["systemMessage"]


@_project_python
def test_baseline_policy_blocks_new_failures_until_fixed_and_keeps_the_loop_guard(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.lower()")
    decisions = [_hook(project, "stop") for _ in range(4)]
    assert [item.get("decision") for item in decisions] == ["block", "block", "block", None]
    assert "test_label" in decisions[0]["reason"] and "older than this change" in decisions[0]["reason"]
    assert "NEW failure(s) remain" in decisions[3]["systemMessage"]
    _edit(project, "shop/stock.py", "code.lower()", "str(code).upper()")
    fixed = _hook(project, "stop")
    assert "decision" not in fixed and "still FAIL" in fixed["systemMessage"]


@_project_python
def test_baseline_policy_raises_an_uncertain_failure_once(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start")
    (project / "tests" / "conftest.py").write_text("", encoding="utf-8")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    first, second = _hook(project, "stop"), _hook(project, "stop")
    assert first["decision"] == "block" and "could not be attributed" in first["reason"]
    assert "decision" not in second and "could not be attributed" in second["systemMessage"]


@_project_python
def test_baseline_policy_compares_with_the_session_start_across_commits_and_sessions(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start", session="one")
    _edit(project, "shop/stock.py", "code.upper()", "code.lower()")
    _commit(project, "the agent commits its defect")
    _hook(project, "session-start", session="two")
    assert _hook(project, "stop", session="one")["decision"] == "block"
    # the second session began after the defect was committed: for it the failure is old
    _edit(project, "shop/stock.py", "code.lower()", "code.lower()  # tidy")
    second = _hook(project, "stop", session="two")
    assert "decision" not in second and "test_label" in second["systemMessage"]


@_project_python
def test_dirty_files_are_recorded_when_the_session_starts(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/pricing.py", "qty * price", "qty + price")
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    first = _hook(project, "stop")
    assert first["decision"] == "block" and "already had uncommitted edits" in first["reason"]
    assert "decision" not in _hook(project, "stop")


@_project_python
def test_cache_and_state_files_are_replaced_atomically(tmp_path):
    project = _shop(tmp_path)
    target = gitutil.state_dir(project) / "x.json"
    gitutil.write_atomic(target, "one")
    gitutil.write_atomic(target, "two")
    assert target.read_text(encoding="utf-8") == "two" and [p.name for p in target.parent.glob("x.json*")] == ["x.json"]


@each("strict", "baseline")
@_project_python
def test_enable_writes_the_chosen_policy(tmp_path, policy):
    from hipson.checks import activate

    project = _shop(tmp_path)
    activate.enable(project, clients=["claude"], stop_policy=policy)
    text = (project / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    assert ("--policy baseline" in text) is (policy == "baseline")
    activate.enable(project, clients=["claude"])
    assert "--policy" not in (project / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    activate.disable(project)
    assert not (project / ".claude").exists()


@_project_python
def test_a_time_limit_that_only_the_full_run_exceeds_is_shown_but_does_not_block(tmp_path):
    slow = ("import pathlib, time\nfrom hypothesis import given, settings, strategies as st\n"
            "from shop.stock import label\nMARK = pathlib.Path(__file__).with_name(\"slow.txt\")\n\n\n"
            "@settings(max_examples=3, deadline=200)\n@given(st.just(\"a\"))\ndef test_slow(code):\n"
            "    if MARK.exists():\n        time.sleep(0.4)\n    assert label(code)\n\n\n"
            "def test_after():\n    MARK.unlink(missing_ok=True)\n")
    project = _shop(tmp_path, **{".gitignore": "__pycache__/\n.hypothesis/\nslow.txt\n", "tests/test_slow.py": slow,
                                 "shop/stock.py": STOCK.replace("- qty - 1", "- qty")})
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    (project / "tests" / "slow.txt").write_text("", encoding="utf-8")
    answer = _hook(project, "stop")
    assert "decision" not in answer, answer
    assert "still FAIL" in answer["systemMessage"] and "time limit" in answer["systemMessage"]


@_project_python
def test_a_time_limit_that_hypothesis_itself_calls_unreliable_does_not_block(tmp_path):
    slow = ("import pathlib, time\nfrom hypothesis import given, settings, strategies as st\n"
            "from shop.stock import label\nMARK = pathlib.Path(__file__).with_name(\"slow.txt\")\nCALLS = []\n\n\n"
            "@settings(max_examples=3, deadline=200)\n@given(st.just(\"a\"))\ndef test_slow(code):\n    CALLS.append(code)\n"
            "    if len(CALLS) == 1 and MARK.exists():\n        time.sleep(0.4)\n    assert label(code)\n")
    project = _shop(tmp_path, **{".gitignore": "__pycache__/\n.hypothesis/\nslow.txt\n", "tests/test_slow.py": slow,
                                 "shop/stock.py": STOCK.replace("- qty - 1", "- qty")})
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    (project / "tests" / "slow.txt").write_text("", encoding="utf-8")
    answer = _hook(project, "stop")
    assert "decision" not in answer, answer
    assert "still FAIL" in answer["systemMessage"] and "not when repeated" in answer["systemMessage"]


# ---------------------------------------------------------------- hostile or sensitive text in test output

@_project_python
def test_text_printed_by_a_test_never_becomes_a_pytest_option(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    noisy = ("from shop.stock import label\n\n\ndef test_noisy():\n"
             f"    print('FAILED --junitxml={victim.as_posix()}')\n    print('FAILED ../outside.py::test_x')\n"
             "    assert label('a') == 'b'\n")
    project = _shop(tmp_path, **{"tests/test_noisy.py": noisy})
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    compared, verdicts = _compare(project)
    assert victim.read_text(encoding="utf-8") == "keep"
    assert set(verdicts) == {"test_reserve", "test_noisy"} and "junitxml" not in json.dumps(compared)


@_project_python
def test_secrets_are_redacted_but_two_different_ones_are_not_the_same_failure(tmp_path):
    leak = "from shop.stock import label\n\n\ndef test_leak():\n    assert label('x') == 'password = \"hunter2-old\"'\n"
    project = _shop(tmp_path, **{"tests/test_leak.py": leak, "shop/stock.py": STOCK.replace(
        "code.upper()", "'password = \"hunter2-' + code + 'aa\"'")})
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "'aa\"'", "'bb\"'")
    answer = _hook(project, "stop")
    state = "".join(path.read_text(encoding="utf-8") for path in gitutil.state_dir(project).rglob("*.json"))
    assert answer["decision"] == "block" and "CHANGED" in answer["reason"]
    assert "hunter2" not in answer["reason"] + state


@_project_python
def test_an_unknown_tool_with_the_same_output_is_uncertain(tmp_path):
    config = FILES["pyproject.toml"] + ('[[tool.hipson.checks.check]]\nid = "smoke"\nargv = ["{python}", "-c", '
                                        '"raise SystemExit(\'broken\')"]\nmodes = ["standard"]\n')
    project = _shop(tmp_path, **{"pyproject.toml": config, "shop/stock.py": STOCK.replace("- qty - 1", "- qty")})
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    compared, _ = _compare(project)
    assert [item["verdict"] for item in compared["items"]] == ["uncertain"]


# ---------------------------------------------------------------- an old failure must not hide a new one

def _tidy(project):
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")


@_project_python
def test_values_that_pytest_would_shorten_are_compared(tmp_path):
    rows = "def rows():\n    out = list(range(100))\n    out[50] = -1\n    return out\n"
    check = "from shop.rows import rows\n\n\ndef test_rows():\n    assert rows() == list(range(100))\n"
    project = _shop(tmp_path, **{"shop/rows.py": rows, "tests/test_rows.py": check})
    _tidy(project)
    assert _compare(project)[1]["test_rows"] == "inherited"
    _edit(project, "shop/rows.py", "    return out", "    out[70] = -5\n    return out")
    assert _compare(project)[1]["test_rows"] == "changed"


ROWS = "def rows():\n    return [1, 2, 3, 4, 5, 6, 7, 8, 9]\n"
_CUT = "reprlib.repr(rows())"
REPORTS = {  # how a test fails, and the verdict when the last row changes
    "group": (f"raise ExceptionGroup('g', [ValueError({_CUT})])", "uncertain"),
    "message only": (f"pytest.fail({_CUT}, pytrace=False)", "uncertain"),
    "ellipsis character": ("raise ValueError(str(rows())[:12] + chr(0x2026))", "uncertain"),
    "beside a teardown error": (f"pytest.fail({_CUT}, pytrace=False)", "uncertain"),
    "whole group": ("raise ExceptionGroup('g', [ValueError(str(rows()))])", "changed"),
    "dots in the source only": ("value: tuple[int, ...] = tuple(rows())\n    assert value == ()", "changed"),
}


@each(*REPORTS)
@_project_python
def test_a_message_cut_anywhere_in_the_report_is_uncertain(tmp_path, kind):
    statement, expected = REPORTS[kind]
    check = f"import reprlib\n\nimport pytest\nfrom shop.rows import rows\n\n\ndef test_rows():\n    {statement}\n"
    if kind == "beside a teardown error":
        check = check.replace("def test_rows():", "@pytest.fixture\ndef broken():\n    yield\n    assert False\n\n\n"
                              "def test_rows(broken):")
    project = _shop(tmp_path, **{"shop/rows.py": ROWS, "tests/test_rows.py": check})
    _tidy(project)
    assert _compare(project)[1]["test_rows"] == ("inherited" if expected == "changed" else "uncertain")
    _edit(project, "shop/rows.py", "8, 9]", "8, 999]")
    assert _compare(project)[1]["test_rows"] == expected


INPUTS = """import reprlib
from hypothesis import given, strategies as st
from shop.rows import rows


class Box:
    pass


@given(st.sampled_from([0, 1, 2]).map(lambda n: (n, "x" * 2100, Box())))
def test_inputs(value):
    if value[0] == 0:
        raise ValueError("old")
    if value[0] == 2:
        raise %s
"""


@each(("ExceptionGroup('g', [ValueError(str(rows()))])", "changed"), ("ValueError(reprlib.repr(rows()))", "uncertain"))
@_project_python
def test_a_later_failing_input_is_compared_by_all_it_says(tmp_path, raised, expected):
    # the first input fails as before; Box prints its address, behind the cut of a long input
    project = _shop(tmp_path, **{"shop/rows.py": ROWS, "tests/test_inputs.py": INPUTS % raised})
    _tidy(project)
    assert _compare(project)[1]["test_inputs"] == ("inherited" if expected == "changed" else "uncertain")
    _edit(project, "shop/rows.py", "8, 9]", "8, 999]")
    assert _compare(project)[1]["test_inputs"] == expected


@each(("retry in 10s", "retry in 70s"), ("mask 0xdeadbeef", "mask 0xdeadbee0"),
                                           ("error on line 7", "error on line 9"))
@_project_python
def test_values_that_look_like_noise_are_compared(tmp_path, before, after):
    check = "from shop.text import text\n\n\ndef test_text():\n    assert text() == 'fine'\n"
    project = _shop(tmp_path, **{"shop/text.py": f"def text():\n    return '{before}'\n", "tests/test_text.py": check})
    _edit(project, "shop/text.py", before, after)
    assert _compare(project)[1]["test_text"] == "changed"


@_project_python
def test_a_project_that_stops_at_the_first_failure_still_shows_the_second(tmp_path):
    config = FILES["pyproject.toml"] + '[tool.pytest.ini_options]\naddopts = "-x"\n'
    order = TEST_STOCK.replace("test_reserve", "test_a_reserve")
    project = _shop(tmp_path, **{"pyproject.toml": config, "tests/test_stock.py": order})
    _edit(project, "shop/stock.py", "code.upper()", "code.lower()")
    assert _compare(project)[1] == {"test_a_reserve": "inherited", "test_label": "new"}


GATES = {
    "hook": "def pytest_sessionfinish(session, exitstatus):\n    if LIMIT < 5:\n        session.exitstatus = 1\n",
    "count": "import pytest\n\n\n@pytest.hookimpl(wrapper=True)\ndef pytest_runtestloop(session):\n    result = yield\n"
             "    if LIMIT < 5:\n        session.testsfailed += 1\n    return result\n",
}


@each(*GATES)
@_project_python
def test_a_run_that_also_fails_outside_its_tests_is_not_inherited(tmp_path, gate):
    project = _shop(tmp_path, **{"shop/limits.py": "LIMIT = 9\n",
                                 "tests/conftest.py": "from shop.limits import LIMIT\n\n\n" + GATES[gate]})
    _hook(project, "session-start")
    _tidy(project)
    assert "stop allowed" in _hook(project, "stop")["systemMessage"]
    _edit(project, "shop/limits.py", "9", "3")
    _edit(project, "shop/stock.py", "# tidy", "# tidier")
    answer = _hook(project, "stop")
    assert answer["decision"] == "block" and "failed outside its tests" in answer["reason"]


LIB = {"lib/store/__init__.py": "", "lib/store/core.py": "def size(items):\n    return len(items) + 1\n",
       "tests/test_core.py": "from store.core import size\n\n\ndef test_size():\n    assert size([1]) == 1\n"}


@_project_python
def test_an_editable_install_does_not_make_the_base_run_test_the_new_code(tmp_path):
    project = _shop(tmp_path, **LIB)
    _edit(project, "lib/store/core.py", "+ 1", "+ 2")
    with patch.dict(os.environ, PYTHONPATH=str(project / "lib")):  # what an editable install's .pth file does
        assert _compare(project)[1]["test_size"] == "changed"


@_project_python
def test_a_base_run_that_imports_the_current_code_anyway_is_uncertain(tmp_path):
    files = {**LIB, "tests/conftest.py": "import json, pathlib, sys\n\n"
             "sys.path.insert(0, json.loads(pathlib.Path(__file__).with_name('where.json').read_text()))\n"}
    project = _shop(tmp_path, **files, **{"tests/where.json": json.dumps(str(tmp_path / "project" / "lib"))})
    where = json.loads((project / "tests" / "where.json").read_text(encoding="utf-8"))
    assert where == str(project / "lib"), "the helper creates the project elsewhere now"
    _edit(project, "lib/store/core.py", "+ 1", "+ 2")
    compared, verdicts = _compare(project)
    assert verdicts["test_size"] == "uncertain" and "current code" in str(compared["items"])


@_project_python
def test_a_failure_that_only_the_full_run_shows_is_not_covered_by_an_older_one(tmp_path):
    check = ("from shop.stock import reserve\nfrom shop.state import seen\n\n\ndef test_a_first():\n    seen.append(1)\n\n\n"
             "def test_b_second():\n    assert not (seen and seen.count(1) > LIMIT), 'state leaks'\n    assert reserve(5, 2) == 3\n")
    project = _shop(tmp_path, **{"shop/state.py": "seen = []\nLIMIT = 1\n", "tests/test_state.py": check.replace(
        "import seen", "import LIMIT, seen")})
    _tidy(project)
    assert _compare(project)[1]["test_b_second"] == "inherited"
    _edit(project, "shop/state.py", "LIMIT = 1", "LIMIT = 0")
    assert _compare(project)[1]["test_b_second"] == "uncertain"


@_project_python
def test_a_test_runner_that_only_names_the_failing_test_is_uncertain(tmp_path):
    config = FILES["pyproject.toml"] + ('[[tool.hipson.checks.check]]\nid = "ui"\nargv = ["{python}", "ui.py"]\n'
                                        'modes = ["standard"]\nparser = "jsunit"\n')
    ui = "print(' FAIL  ui/cart.test.ts > adds')\nprint('Tests  1 failed | 2 passed')\nraise SystemExit(1)\n"
    project = _shop(tmp_path, **{"pyproject.toml": config, "ui.py": ui, "shop/stock.py": STOCK.replace("- qty - 1", "- qty")})
    _tidy(project)
    assert [item["verdict"] for item in _compare(project)[0]["items"]] == ["uncertain"]


@_project_python
def test_the_same_lint_message_for_other_code_is_not_inherited(tmp_path):
    config = FILES["pyproject.toml"].replace('"pytest",', '"pytest", "ruff",') + "[tool.ruff]\nline-length = 100\n"
    unused = "def a():\n    x = 1\n\n\ndef b():\n    return 2\n"
    project = _shop(tmp_path, **{"pyproject.toml": config, "shop/unused.py": unused,
                                 "shop/stock.py": STOCK.replace("- qty - 1", "- qty")})
    (project / "shop" / "unused.py").write_text("LIMIT = 3\n\n\n" + unused, encoding="utf-8")
    assert [item["verdict"] for item in _compare(project)[0]["items"]] == ["inherited"]  # only moved down
    (project / "shop" / "unused.py").write_text("def a():\n    return 1\n\n\ndef b():\n    x = 1\n    return 2\n",
                                                encoding="utf-8")
    assert [item["verdict"] for item in _compare(project)[0]["items"]] == ["changed"]


@_project_python
def test_without_a_known_session_start_the_policy_falls_back_to_strict(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/stock.py", "code.upper()", "code.lower()")
    _commit(project, "regression committed before Hipson saw the session")
    _edit(project, "shop/pricing.py", "qty * price", "price * qty")
    _edit(project, "shop/stock.py", "level - qty - 1", "level - qty - 1  # noted")
    answer = _hook(project, "stop", session="never-started")
    assert answer["decision"] == "block" and "session start is unknown" in answer["reason"]


@_project_python
def test_a_comparison_that_breaks_never_allows_the_stop(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start")
    _tidy(project)
    with patch.object(baseline, "compare", lambda *a, **k: 1 / 0):
        answer = _hook(project, "stop")
    assert answer["decision"] == "block" and "ZeroDivisionError" in answer["reason"]


@_project_python
def test_an_error_while_the_base_is_copied_is_uncertain_and_blocks(tmp_path):
    project = _repo(tmp_path, FILES)
    _hook(project, "session-start")
    _tidy(project)
    with patch.object(regression, "extract_base", side_effect=RuntimeError("disk full")):
        answer = _hook(project, "stop")
    assert answer.get("decision") == "block" and "could not be replayed" in answer["reason"], answer


@_project_python
def test_a_base_that_cannot_be_copied_is_uncertain_and_blocks(tmp_path):
    project = _repo(tmp_path, FILES)
    try:
        (project / "data").symlink_to("/nowhere/at/all")
    except OSError:
        raise SkipTest("Windows symlinks require Developer Mode or SeCreateSymbolicLinkPrivilege") from None
    _commit(project, "absolute link")
    _hook(project, "session-start")
    _tidy(project)
    answer = _hook(project, "stop")
    if sys.platform == "win32" and "verification inconclusive" in answer.get("systemMessage", ""):
        # On GitHub's Windows runner pytest stops with a usage error in a tree with such a link. That must not be our doing.
        plain = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_stock.py"], cwd=project,
                               capture_output=True, text=True, timeout=60)
        plan, _ = cli.build_check_plan(project, "fast", "HEAD")
        ours = runner.run_plan(plan, project)["results"]
        assert plain.returncode == 4, (plain.returncode, plain.stdout, plain.stderr, ours)
        return
    assert answer.get("decision") == "block" and "could not be replayed" in answer["reason"], answer


@_project_python
def test_another_uncertain_failure_is_raised_again(tmp_path):
    project = _shop(tmp_path, **{"requirements.txt": "a\n"})
    _hook(project, "session-start")
    (project / "requirements.txt").write_text("b\n", encoding="utf-8")
    _tidy(project)
    assert _hook(project, "stop")["decision"] == "block"
    _edit(project, "shop/stock.py", "# tidy", "# tidier")
    assert "decision" not in _hook(project, "stop")
    _edit(project, "shop/stock.py", "    return level - qty - 1", "    return {}[qty]")
    assert _hook(project, "stop")["decision"] == "block"


@each(("passed", "inconclusive", True), ("failed", "failed", False), ("inconclusive", "failed", False))
def test_a_failure_beside_the_contract_check_is_never_lost(_tmp_path, alone, expected, says):
    suite = CheckSpec("python.pytest", "tests", 2, ".", "")
    fuzz = CheckSpec("python.schemathesis", "tests", 2, ".", "", internal="schemathesis")
    answers = {"python.pytest": iter(["failed", alone]), "python.schemathesis": iter(["passed"])}

    def run_check(spec):
        return CheckResult(id=spec.id, kind=spec.kind, status=Status(next(answers[spec.id])), summary="1 failed")

    suites, fuzzed = runner._run_beside_fuzzers([suite, fuzz], run_check)
    assert suites.status.value == expected and (runner.UNSTABLE in suites.summary) is says
    assert fuzzed.status is Status.PASSED


# ---------------------------------------------------------------- one test, more than one failure

@each(True, False)
@_project_python
def test_a_new_teardown_error_is_not_covered_by_the_old_failure_of_the_same_test(tmp_path, breaks):
    fixture = ("import pytest\nfrom shop import pricing\nfrom shop.stock import reserve\n\n\n@pytest.fixture\n"
               "def till():\n    yield 1\n    pricing.close()\n\n\ndef test_reserve(till):\n    assert reserve(5, 2) == 3\n")
    project = _shop(tmp_path, **{"shop/pricing.py": PRICING + "\n\ndef close():\n    pass\n", "tests/test_till.py": fixture})
    _hook(project, "session-start")
    _edit(project, "shop/pricing.py", "    pass\n", "    raise RuntimeError(\"data lost\")\n" if breaks else "    return\n")
    compared, verdicts = _compare(project)
    assert compared["verdict"] == ("mixed" if breaks else "inherited"), verdicts
    answer = _hook(project, "stop")
    assert ("decision" in answer) is breaks and ("data lost" in answer.get("reason", "")) is breaks


@_project_python
def test_a_test_that_is_unstable_because_of_shared_state_is_not_a_slow_test(tmp_path):
    first = "import shop\nfrom shop.stock import label\n\n\ndef test_first():\n    shop.USED = label(\"a\")\n    assert shop.USED\n"
    shared = ("import shop\nfrom hypothesis import given, settings, strategies as st\nfrom shop.stock import label\nCALLS = []\n"
              "\n\n@settings(database=None)\n@given(st.just(\"a\"))\ndef test_shared(code):\n    CALLS.append(label(code))\n"
              "    assert not hasattr(shop, \"USED\") or len(CALLS) > 1\n")  # fails once, and only after the other test
    project = _shop(tmp_path, **{"tests/test_a_first.py": first, "tests/test_shared.py": shared,
                                 "shop/stock.py": STOCK.replace("- qty - 1", "- qty")})
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    answer = _hook(project, "stop")
    assert answer["decision"] == "block" and "test_shared" in answer["reason"], answer


@each(("hypothesis.errors.Flaky: Hypothesis test_x(a=1) produces unreliable results", "", False),
      ("hypothesis.errors.FlakyFailure: Hyp...", "FlakyFailure: Hypothesis test_x(a=1) produces unreliable results", False),
      ("hypothesis.errors.FlakyFailure: Unr...", "FlakyFailure: Unreliable test timings! On an initial run", True),
      ("hypothesis.errors.DeadlineExceeded: Test took 400ms", "", True))
def test_only_a_time_limit_counts_as_slow(_tmp_path, message, tail, slow):
    found = [Diagnostic(tool="pytest", node="tests/test_x.py::test_x", message=f"failed test_x: {message}")]
    result = CheckResult(id="python.pytest", kind="tests", status=Status.FAILED, summary="", diagnostics=found, tail=tail)
    assert baseline._only_timed(result, "tests/test_x.py::test_x") is slow
    found.append(Diagnostic(tool="pytest", node="tests/test_x.py::test_x", message="error test_x: RuntimeError: closed"))
    assert not baseline._only_timed(result, "tests/test_x.py::test_x")


@_project_python
def test_an_unrelated_file_edited_before_the_session_does_not_soften_new_failures(tmp_path):
    project = _shop(tmp_path, **{"shop/other.py": "X = 1\n"})
    _edit(project, "shop/other.py", "X = 1", "X = 2")
    _hook(project, "session-start")
    _edit(project, "shop/pricing.py", "qty * price", "qty + price")
    for _ in range(2):
        answer = _hook(project, "stop")
        assert answer["decision"] == "block" and "NEW since the base" in answer["reason"]


def test_long_words_and_open_brackets_do_not_stall_the_comparison(tmp_path):
    started = time.monotonic()
    baseline.normalize("E   " + "A" * 200_000 + "/pytest-of-x " + "file " * 20_000)
    parsers.hypothesis_examples("Falsifying example: f(\n" * 4000 + "Falsifying example: " + "(" * 50_000)
    assert time.monotonic() - started < 5
    assert baseline.normalize("in /tmp/pytest-of-me/pytest-12/x0") == "in <tmp>/x0"


@_project_python
def test_a_secret_in_the_name_of_a_test_is_not_repeated(tmp_path):
    secret = "sk-" + "a1B2" * 6
    project = _shop(tmp_path, **{"tests/test_key.py": "import pytest\nfrom shop.pricing import total\n\n\n"
                                 f"@pytest.mark.parametrize(\"key\", [\"{secret}\"])\ndef test_key(key):\n"
                                 "    assert total(2, 5) == 10\n"})
    _hook(project, "session-start")
    _edit(project, "shop/pricing.py", "qty * price", "qty + price")
    answer = _hook(project, "stop")
    assert "test_key" in answer["reason"] and secret not in answer["reason"]


# ---------------------------------------------------------------- a check that breaks does not allow the stop

@each("integrity", "openapi-drift")
def test_a_check_that_breaks_is_never_a_pass(tmp_path, internal):
    spec = CheckSpec("some.check", "integrity", 0, ".", str(tmp_path), internal=internal)
    with patch.object(runner, "execute_spec", side_effect=OverflowError("too large")):
        result = runner.execute(spec, tmp_path, None)
    assert result.status is (Status.FAILED if internal == "integrity" else Status.INCONCLUSIVE)
    assert "OverflowError" in result.summary


@each("strict", "baseline")
@_project_python
def test_a_file_name_that_is_not_utf8_does_not_allow_the_stop(tmp_path, policy):
    if sys.platform != "linux":
        raise SkipTest("requires a filesystem that accepts file names that are not UTF-8 and FIFOs")
    project = _shop(tmp_path)
    _hook(project, "session-start", policy=policy)
    with open(os.fsencode(project / "tests") + b"/test_\xff.py", "w", encoding="utf-8") as out:
        out.write("def test_always():\n    assert True\n")
    answer = _hook(project, "stop", policy=policy)
    assert answer["decision"] == "block", answer
