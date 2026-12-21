"""Baseline attribution (`hipson.checks.baseline`) and the opt-in stop policy, on disposable projects under tmp_path.

The shared project starts red: `stock.reserve` has an old bug that `test_reserve` and a property test report.
"""

import io
import json
import re
import sys
from unittest.mock import patch

import pytest

from hipson.checks import baseline, cli, gitutil, hooks, runner, toolchain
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


@pytest.fixture(autouse=True)
def _project_python(monkeypatch):
    # the throwaway projects have no environment of their own; Hipson's dev environment has pytest and Hypothesis
    monkeypatch.setattr(toolchain, "python_for", lambda component, project: [sys.executable])


def _shop(tmp_path, **extra):
    return _repo(tmp_path, {**FILES, **extra})


def _edit(project, path, old, new):
    target = project / path
    text = target.read_text(encoding="utf-8")
    assert old in text
    target.write_text(text.replace(old, new), encoding="utf-8")


def _compare(project, base="HEAD", **kwargs):
    plan, _ = cli.build_check_plan(project, "standard", base)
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


def test_a_different_failure_of_the_same_test_is_not_called_inherited(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/stock.py", "level - qty - 1", "level - qty - 2")
    compared, verdicts = _compare(project)
    assert verdicts == {"test_reserve": "changed"}
    assert "assert 1 == 3" in compared["items"][0]["evidence"]
    assert "assert 2 == 3" in compared["items"][0]["base_evidence"]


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


def test_a_second_defect_behind_the_same_counterexample_stays_visible(tmp_path):
    project = _shop(tmp_path, **{"tests/test_split.py": PROPERTY})
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    assert _compare(project)[1]["test_split_is_exact"] == "inherited"
    # Hypothesis still reports the old example (parts=7) first, or shrinks to it; the new failing inputs need parts=11
    _edit(project, "shop/stock.py", "    return total // parts", "    return total // parts if parts != 11 else -1")
    compared, verdicts = _compare(project)
    assert verdicts["test_split_is_exact"] in ("changed", "uncertain")
    assert compared["counts"].get("inherited") == 1  # test_reserve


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


def test_files_edited_before_the_session_are_not_blamed_on_the_change(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/pricing.py", "qty * price", "qty + price")
    compared, verdicts = _compare(project, dirty_at_start=["shop/pricing.py"])
    assert verdicts == {"test_reserve": "inherited", "test_total": "uncertain"}
    assert "already had uncommitted edits" in next(item["reason"] for item in compared["items"]
                                                   if item["verdict"] == "uncertain")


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

def test_default_policy_still_blocks_on_an_inherited_failure(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start", policy="strict")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    decisions = [_hook(project, "stop", policy="strict") for _ in range(4)]
    assert [item.get("decision") for item in decisions] == ["block", "block", "block", None]


def test_baseline_policy_shows_an_inherited_failure_once_and_never_as_passed(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    first, second = _hook(project, "stop"), _hook(project, "stop")
    assert "decision" not in first and "decision" not in second
    assert "still FAIL" in first["systemMessage"] and "test_reserve" in first["systemMessage"]
    assert "still FAIL" in second["systemMessage"] and "reported earlier" in second["systemMessage"]
    assert "passed" not in first["systemMessage"] + second["systemMessage"]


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


def test_baseline_policy_raises_an_uncertain_failure_once(tmp_path):
    project = _shop(tmp_path)
    _hook(project, "session-start")
    (project / "tests" / "conftest.py").write_text("", encoding="utf-8")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    first, second = _hook(project, "stop"), _hook(project, "stop")
    assert first["decision"] == "block" and "could not be attributed" in first["reason"]
    assert "decision" not in second and "could not be attributed" in second["systemMessage"]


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


def test_dirty_files_are_recorded_when_the_session_starts(tmp_path):
    project = _shop(tmp_path)
    _edit(project, "shop/pricing.py", "qty * price", "qty + price")
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper()  # tidy")
    first = _hook(project, "stop")
    assert first["decision"] == "block" and "already had uncommitted edits" in first["reason"]
    assert "decision" not in _hook(project, "stop")


def test_cache_and_state_files_are_replaced_atomically(tmp_path):
    project = _shop(tmp_path)
    target = gitutil.state_dir(project) / "x.json"
    gitutil.write_atomic(target, "one")
    gitutil.write_atomic(target, "two")
    assert target.read_text(encoding="utf-8") == "two" and [p.name for p in target.parent.glob("x.json*")] == ["x.json"]


@pytest.mark.parametrize("policy", ["strict", "baseline"])
def test_enable_writes_the_chosen_policy(tmp_path, policy):
    from hipson.checks import activate

    project = _shop(tmp_path)
    activate.enable(project, clients=["claude"], stop_policy=policy)
    text = (project / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    assert ("--policy baseline" in text) is (policy == "baseline")
    activate.enable(project, clients=["claude"])
    assert "--policy" not in (project / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    activate.disable(project)
    assert "hipson" not in (project / ".claude" / "settings.local.json").read_text(encoding="utf-8")


def test_a_time_limit_that_only_the_full_run_exceeds_is_shown_but_does_not_block(tmp_path):
    slow = ("import pathlib, time\nfrom hypothesis import given, settings, strategies as st\n"
            "from shop.stock import label\nMARK = pathlib.Path(__file__).with_name(\"slow.txt\")\n\n\n"
            "@settings(max_examples=3)\n@given(st.just(\"a\"))\ndef test_slow(code):\n"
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
