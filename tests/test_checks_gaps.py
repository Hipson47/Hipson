"""Unverified parts of a change (`hipson prove --gaps`), on disposable projects under tmp_path."""

import json
import re
import sys
import time
from unittest import SkipTest
from unittest.mock import patch

from hipson.checks import cli, gaps, gitutil, parsers, regression, runner
from tests.support import each
from tests.test_checks import _commit, _git, _repo
from tests.test_checks_baseline import FILES, _edit, _hook, _project_python

NOTES = '''"""A small note store. Notes are never lost when a tag is removed, and listings are ordered by title."""


class Notes:
    def __init__(self):
        self.rows = {}
        self.cache = {}

    def add(self, title, tag):
        if not title:
            raise ValueError("a title is required")
        self.rows[title] = tag
        self.cache.pop(tag, None)

    def by_tag(self, tag):
        if tag not in self.cache:
            self.cache[tag] = sorted(title for title, value in self.rows.items() if value == tag)
        return self.cache[tag]

    def remove_tag(self, tag):
        for title, value in self.rows.items():
            if value == tag:
                self.rows[title] = ""
        self.cache.pop(tag, None)
'''
TEST_NOTES = '''from shop.notes import Notes


def test_add_and_list():
    notes = Notes()
    notes.add("b", "x")
    assert notes.by_tag("x") == ["b"]


def test_remove_tag():
    notes = Notes()
    notes.add("b", "x")
    notes.remove_tag("x")
    assert notes.by_tag("x") == []
'''
GREEN = {**FILES, "shop/stock.py": FILES["shop/stock.py"].replace("- qty - 1", "- qty"), "shop/notes.py": NOTES,
         "tests/test_notes.py": TEST_NOTES}
CASES = {  # class of defect: (original, defective, focused test written by a person)
    "cache": ("        self.rows[title] = tag\n        self.cache.pop(tag, None)\n", "        self.rows[title] = tag\n",
              "def test_focus():\n    n = Notes()\n    n.add('a', 'x')\n    n.by_tag('x')\n    n.add('b', 'x')\n"
              "    assert n.by_tag('x') == ['a', 'b']\n"),
    "validation": ("        if not title:\n            raise ValueError(\"a title is required\")\n", "",
                   "import pytest\n\n\ndef test_focus():\n    with pytest.raises(ValueError):\n        Notes().add('', 'x')\n"),
    "ordering": ("sorted(title for title, value in self.rows.items() if value == tag)",
                 "[title for title, value in self.rows.items() if value == tag]",
                 "def test_focus():\n    n = Notes()\n    n.add('b', 'x')\n    n.add('a', 'x')\n"
                 "    assert n.by_tag('x') == ['a', 'b']\n"),
}


@each(*CASES)
@_project_python
def test_a_silent_regression_is_named_then_proven_then_resolved(tmp_path, category):
    original, defective, focus = CASES[category]
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", original, defective)
    plan, _ = cli.build_check_plan(project, "standard", "HEAD")
    assert runner.run_plan(plan, project)["status"] == "passed"  # the ordinary suite does not see it

    found = gaps.find(project)
    chosen = gaps.unnoticed(found)
    assert [item["category"] for item in chosen] == [category] and found["status"] == "inconclusive"
    assert "not that the code is wrong" in gaps.render(found)

    (project / "tests" / "test_focus.py").write_text("from shop.notes import Notes\n\n\n" + focus, encoding="utf-8")
    gap = chosen[0]["id"]
    assert gaps.prove_gap(project, gap, ["tests/test_focus.py"])["verdict"] == "regression"
    assert regression.prove(project)["results"][0]["verdict"] == "regression"
    weak = gaps.prove_gap(project, gap, ["tests/test_notes.py"])
    assert weak["verdict"] == "not-detected" and weak["status"] == "failed"

    _edit(project, "shop/notes.py", defective, original) if defective else (
        project / "shop" / "notes.py").write_text(NOTES, encoding="utf-8")
    assert gaps.prove_gap(project, gap, ["tests/test_focus.py"])["verdict"] == "resolved"


@_project_python
def test_a_verified_change_and_edits_without_behaviour_raise_nothing(tmp_path):
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "    def remove_tag(self, tag):\n",
          "    def remove_tag(self, tag: str) -> None:\n        # keeps the notes\n        \"\"\"Forget a tag.\"\"\"\n")
    assert gaps.find(project)["status"] == "not_applicable"
    _edit(project, "shop/stock.py", "return code.upper()", "return code.strip().upper()")
    _edit(project, "tests/test_stock.py", 'label("a") == "A"', 'label(" a") == "A"')
    found = gaps.find(project)
    assert found["status"] == "passed" and not gaps.unnoticed(found)


@_project_python
def test_new_code_is_checked_statement_by_statement(tmp_path):
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "    def remove_tag(self, tag):\n", """    def rename(self, old, new):
        if new in self.rows:
            raise ValueError("title taken")
        self.rows[new] = self.rows.pop(old)
        self.cache.clear()

    def remove_tag(self, tag):
""")
    (project / "tests" / "test_rename.py").write_text(
        "from shop.notes import Notes\n\n\ndef test_rename():\n    n = Notes()\n    n.add('a', 'x')\n"
        "    n.rename('a', 'b')\n    assert n.by_tag('x') == ['b']\n", encoding="utf-8")
    chosen = gaps.unnoticed(gaps.find(project))
    assert {(item["kind"], item["category"]) for item in chosen} == {("drop", "validation"), ("drop", "cache")}
    test = project / "tests" / "test_rename.py"
    test.write_text(test.read_text(encoding="utf-8") + "\n\ndef test_taken():\n    import pytest\n    n = Notes()\n"
                    "    n.add('a', 'x')\n    n.add('b', 'x')\n    with pytest.raises(ValueError):\n"
                    "        n.rename('a', 'b')\n", encoding="utf-8")
    guard = next(item["id"] for item in chosen if item["category"] == "validation")
    assert gaps.prove_gap(project, guard, ["tests/test_rename.py"])["verdict"] == "covered"


@_project_python
def test_an_insertion_inside_an_existing_function_is_one_piece_and_a_new_function_is_not(tmp_path):
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "    def remove_tag(self, tag):\n",
          "    def count(self):\n        return len(self.rows)\n\n    def remove_tag(self, tag):\n"
          "        if tag == 'old':\n            self.rows.clear()\n")
    kinds = [(item.kind, item.added[0].strip()) for item in gaps.pieces(project, "HEAD", ["shop/notes.py"])]
    assert ("undo", "if tag == 'old':") in kinds and not any("def count" in text for _, text in kinds)


@_project_python
def test_a_broken_copy_missing_tests_or_no_time_is_never_reported_as_verified(tmp_path):
    project = _repo(tmp_path, {**GREEN, ".gitignore": "__pycache__/\n.hypothesis/\nlocal.txt\n",
                               "tests/test_local.py": "from pathlib import Path\nimport shop.notes\n\n\ndef test_local():\n"
                                                      "    assert Path('local.txt').read_text()\n"})
    (project / "local.txt").write_text("x", encoding="utf-8")  # ignored, so it is not in the scratch copy
    _edit(project, "shop/notes.py", "self.rows[title] = \"\"", "self.rows[title] = None")
    found = gaps.find(project)
    assert found["status"] == "inconclusive" and "unchanged copy" in found["summary"]
    assert not any(item["verdict"] == "noticed" for item in found["pieces"])
    assert gaps.find(project, budget=0)["status"] == "inconclusive"
    (project / "shop" / "lonely.py").write_text("def f(x):\n    if x:\n        raise ValueError\n", encoding="utf-8")
    assert "no-tests" in {item["verdict"] for item in gaps.find(project)["pieces"]}
    assert gaps.prove_gap(project, "g000000", ["tests/test_notes.py"])["status"] == "not_applicable"


@_project_python
def test_the_working_tree_is_not_modified_and_scratch_copies_are_removed(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "self.rows[title] = \"\"", "self.rows[title] = None")
    before = gitutil.fingerprint(project)
    with patch.object(gaps.tempfile, "tempdir", str(scratch)):
        gaps.find(project)
    assert gitutil.fingerprint(project) == before and not list(scratch.iterdir())


# ---------------------------------------------------------------- once per session in the stop hook

@_project_python
def test_the_stop_hook_asks_about_gaps_once_and_only_when_enabled(tmp_path):
    project = _repo(tmp_path, GREEN)
    _hook(project, "session-start")
    _edit(project, "shop/notes.py", "        self.rows[title] = tag\n        self.cache.pop(tag, None)\n",
          "        self.rows[title] = tag\n")
    assert "decision" not in _hook(project, "stop")
    asked = _hook(project, "stop", surface_gaps=True)
    assert asked["decision"] == "block" and "not a bug report" in asked["reason"]
    assert "one complete answer to their task" in asked["reason"]
    assert re.search(r"g[0-9a-f]{6} \[cache\] shop/notes.py", asked["reason"])
    again = _hook(project, "stop", surface_gaps=True)
    assert "decision" not in again and "passed" in again["systemMessage"]


@_project_python
def test_the_stop_hook_does_not_repeat_the_analysis_of_an_unchanged_tree(tmp_path):
    project = _repo(tmp_path, GREEN)
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "return code.upper()", "return code.strip().upper()")
    _edit(project, "tests/test_stock.py", 'label("a") == "A"', 'label(" a") == "A"')
    assert "decision" not in _hook(project, "stop", surface_gaps=True)
    with patch.object(gaps, "find", side_effect=AssertionError("ran again")):
        assert "decision" not in _hook(project, "stop", surface_gaps=True)


@_project_python
def test_links_out_of_the_project_and_secrets_stay_out_of_the_report(tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("def f(x):\n    if x:\n        raise ValueError('elsewhere')\n", encoding="utf-8")
    project = _repo(tmp_path, GREEN)
    try:
        (project / "shop" / "linked.py").symlink_to(outside)
    except OSError:
        raise SkipTest("Windows symlinks require Developer Mode or SeCreateSymbolicLinkPrivilege") from None
    _edit(project, "shop/notes.py", "self.rows[title] = \"\"", "self.rows[title] = api_key = \"abcdef-0123456789\"")
    found = gaps.find(project)
    state = (gitutil.state_dir(project) / gaps.STATE_FILE).read_text(encoding="utf-8")
    assert gaps.unnoticed(found) and "elsewhere" not in str(found) + state
    assert "abcdef-0123456789" not in str(found) + gaps.render(found) + state


@_project_python
def test_a_test_that_leaves_files_behind_does_not_look_like_proof(tmp_path):
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "self.rows[title] = \"\"", "self.rows[title] = \"-\"")
    leftover = ("from pathlib import Path\nfrom shop.notes import Notes\n\n\ndef test_once():\n    Notes().add('a', 'x')\n"
                "    marker = Path(__file__).with_name('marker')\n    assert not marker.exists()\n    marker.write_text('x')\n")
    (project / "tests" / "test_once.py").write_text(leftover, encoding="utf-8")
    gap = gaps.find(project)["pieces"][0]["id"]
    assert gaps.prove_gap(project, gap, ["tests/test_once.py"])["verdict"] == "not-detected"


@_project_python
def test_nothing_is_left_behind_when_the_tree_cannot_be_copied(tmp_path):
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "self.rows[title] = \"\"", "self.rows[title] = \"-\"")
    gap = gaps.find(project)["pieces"][0]["id"]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with patch.object(gaps.tempfile, "tempdir", str(scratch)), patch.object(gaps, "MAX_COPY_FILES", 1):
        assert "too many to copy" in gaps.find(project)["summary"]
        assert gaps.prove_gap(project, gap, ["tests/test_notes.py"])["verdict"] == "not-run"
    assert not list(scratch.iterdir())


@_project_python
def test_tests_that_import_the_working_tree_judge_nothing(tmp_path):
    project = _repo(tmp_path, {**GREEN, "tests/conftest.py": "import sys\nfrom pathlib import Path\n\n"
                                                             "sys.path.insert(0, Path('where').read_text())\n"})
    (project / "where").write_text(str(project), encoding="utf-8")
    _edit(project, "shop/notes.py", "self.rows[title] = \"\"", "self.rows[title] = \"-\"")
    found = gaps.find(project)
    assert found["status"] == "inconclusive" and not gaps.unnoticed(found) and "outside the copy" in found["summary"]


@_project_python
def test_renamed_local_variables_are_not_a_change_of_behaviour(tmp_path):
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "        for title, value in self.rows.items():\n            if value == tag:\n"
          "                self.rows[title] = \"\"\n", "        for name, found in self.rows.items():\n            # keep the note\n"
          "            if found == tag:\n                self.rows[name] = \"\"\n")
    assert gaps.pieces(project, "HEAD", ["shop/notes.py"]) == []
    _edit(project, "shop/notes.py", "if found == tag", "if found != tag")
    assert len(gaps.pieces(project, "HEAD", ["shop/notes.py"])) == 1
    _edit(project, "shop/notes.py", "if found != tag", "if name == tag")  # another variable, not another name
    assert len(gaps.pieces(project, "HEAD", ["shop/notes.py"])) == 1


@each(
    ("def f(a, b):\n    return a - b\n", "def f(b, a):\n    return b - a\n", False),  # keyword callers can tell
    ("def f():\n    x = 1\n    y = 2\n    return x\n", "def f():\n    x = 1\n    y = 2\n    return y\n", False),
    ("def f():\n    a = 1\n    b = 2\n    return lambda: a\n", "def f():\n    a = 1\n    b = 2\n    return lambda: b\n", False),
    ("def f(n):\n    k = n\n    return lambda: k\n", "def f(n):\n    z = n\n    return lambda: z\n", True),
    ("WAIT = 60 * 60\n", "WAIT = 3600\n", True), ("class A:\n    x = 1\n", "class A:\n    y = 1\n", False),
)
def test_what_counts_as_the_same_behaviour(_tmp_path, old, new, same):
    assert (gaps._meaning(old) == gaps._meaning(new)) is same


@_project_python
def test_an_effect_the_base_already_had_is_not_an_addition(tmp_path):
    project = _repo(tmp_path, GREEN)
    _edit(project, "shop/notes.py", "sorted(title for title, value", "sorted(title.strip() for title, value")
    assert [item.kind for item in gaps.pieces(project, "HEAD", ["shop/notes.py"])] == ["undo"]


@each(
    "E   Failing test case: test_x(\nE       rows=[(\nE           'a',  # or any other generated value\nE           'x',\n"
    "E       )],\nE   )\nE   more", "Falsifying example: test_x(\n    rows=[(\n        'a',\n        'x',\n    )],\n)\n",
    "    | Falsifying example: test_x(\n    |     rows=[('a',\n    |         'x',\n    |     )],\n    | )\n",
)
def test_a_counterexample_over_several_lines_is_read_whole(_tmp_path, output):
    assert [text.replace(" ", "") for text in parsers.hypothesis_examples(output)] == ["test_x(rows=[('a','x',)],)"]


# ---------------------------------------------------------------- findings of the review on 2026-12-22

ACCESS = """def login_required(function):
    def checked(user):
        if not user:
            raise PermissionError("log in first")
        return function(user)
    return checked


@login_required
def secret(user):
    return 42


def page(items, limit=10):
    return items[:limit]


def label(value):
    return "v" + str(value)
"""
TEST_ACCESS = """from shop import access


def test_all():
    assert access.secret("bob") == 42
    assert access.page([1, 2]) == [1, 2]
    assert access.label(1) == "v1"
"""


@_project_python
def test_a_removed_decorator_and_a_changed_default_are_changes_of_behaviour(tmp_path):
    project = _repo(tmp_path, {**GREEN, "shop/access.py": ACCESS, "tests/test_access.py": TEST_ACCESS})
    _edit(project, "shop/access.py", "@login_required\ndef secret", "def secret")
    _edit(project, "shop/access.py", "limit=10", "limit=10000")
    _edit(project, "shop/access.py", "\"v\" + str(value)", "f\"v{value}\"")
    removed = [line for item in gaps.unnoticed(gaps.find(project)) for line in item["removed"]]
    assert "@login_required" in removed and "def page(items, limit=10):" in removed


@_project_python
def test_pieces_beyond_the_limit_are_not_reported_as_verified(tmp_path):
    project = _repo(tmp_path, {**GREEN, "shop/access.py": ACCESS, "tests/test_access.py": TEST_ACCESS})
    _edit(project, "shop/access.py", "return 42", "return 43")
    _edit(project, "tests/test_access.py", "== 42", "== 43")
    _edit(project, "shop/access.py", "\"v\" + str(value)", "\"w\" + str(value)")
    _edit(project, "tests/test_access.py", "\"v1\"", "\"w1\"")
    assert gaps.find(project)["status"] == "passed"
    report = gaps.find(project, limit=1)
    assert report["status"] == "inconclusive" and "1 not run" in report["summary"], report["summary"]


@_project_python
def test_the_same_edit_in_two_places_has_two_ids_and_a_commit_does_not_resolve_it(tmp_path):
    source = "def save_a(db):\n    return \"a\"\n\n\ndef save_b(db):\n    return \"b\"\n"
    tests = ("from shop.saves import save_a, save_b\n\n\nclass DB:\n    count = 0\n\n    def commit(self):\n"
             "        self.count += 1\n\n\ndef test_a():\n    db = DB()\n    save_a(db)\n    assert db.count == 1\n\n\n"
             "def test_b():\n    assert save_b(DB()) == \"b\"\n")
    project = _repo(tmp_path, {**GREEN, "shop/saves.py": source, "tests/test_saves.py": tests})
    (project / "shop" / "saves.py").write_text(source.replace("(db):\n", "(db):\n    db.commit()\n"), encoding="utf-8")
    found = gaps.find(project)["pieces"]
    assert len({item["id"] for item in found}) == len(found) == 2
    untested = next(item["id"] for item in found if item["verdict"] == "unnoticed")
    assert gaps.prove_gap(project, untested, ["tests/test_saves.py"])["verdict"] == "not-detected"
    _commit(project)
    assert gaps.prove_gap(project, untested, ["tests/test_saves.py"])["verdict"] == "not-detected"


@_project_python
def test_an_id_never_moves_to_another_piece(tmp_path):
    source = "def save(db):\n    db.add(1)\n    db.add(2)\n    db.close()\n    db.add(3)\n    return db\n"
    project = _repo(tmp_path, {**GREEN, "shop/saves.py": source, "tests/test_saves.py": "from shop.saves import save\n"})
    target = project / "shop" / "saves.py"

    def listed(text):
        target.write_text(text, encoding="utf-8")
        return {item["line"]: item["id"] for item in gaps.find(project)["pieces"]}

    first = source.replace("db.add(1)\n", "db.add(1)\n    db.commit()\n")
    both = listed(first.replace("db.add(3)\n", "db.add(3)\n    db.commit()\n"))
    second = listed(source.replace("db.add(3)\n", "db.add(3)\n    db.commit()\n"))
    assert list(second.values()) == [both[7]] and both[3] != both[7]
    # other code of the function changed: the piece is still found; its neighbour changed: nobody calls it resolved
    only = listed(first)
    target.write_text(first.replace("db.close()", "db.close(1)"), encoding="utf-8")
    assert gaps.prove_gap(project, only[3], ["tests/test_saves.py"])["verdict"] not in ("resolved", "unknown")
    target.write_text(first.replace("db.add(2)", "db.add(20)"), encoding="utf-8")
    assert "changed; list the pieces again" in gaps.prove_gap(project, only[3], ["tests/test_saves.py"])["summary"]


WALK = """def reachable(links, start):
    found = [start]
    for name in found:
        for other in links.get(name, []):
            found.append(other)
    return found
"""


@_project_python
def test_a_piece_without_which_the_tests_never_finish_is_noticed_soon(tmp_path):
    project = _repo(tmp_path, {**GREEN, "shop/walk.py": WALK})
    (project / "shop" / "walk.py").write_text(WALK.replace(
        "            found.append(other)\n", "            if other in found:\n                continue\n            found.append(other)\n"),
        encoding="utf-8")
    (project / "tests" / "test_walk.py").write_text(
        "from shop.walk import reachable\n\n\ndef test_cycle():\n"
        "    assert reachable({'a': ['b'], 'b': ['a']}, 'a') == ['a', 'b']\n", encoding="utf-8")
    started = time.monotonic()
    with patch.object(gaps, "HANG_SECONDS", 3.0):
        found = gaps.find(project, budget=60)
        assert [item["verdict"] for item in found["pieces"]] == ["noticed"], found
        assert "do not finish" in found["pieces"][0]["detail"] and found["status"] == "passed", found
        proven = gaps.prove_gap(project, found["pieces"][0]["id"], ["tests/test_walk.py"])
    assert proven["verdict"] == "covered" and "does not finish" in proven["summary"], proven
    assert time.monotonic() - started < 30


@_project_python
def test_slow_tests_that_check_nothing_are_not_taken_for_a_hang(tmp_path):
    slow = "import time\nfrom shop.slow import f\n\n\ndef test_f():\n    time.sleep(2.5)\n    assert f(1)\n"
    project = _repo(tmp_path, {**GREEN, "shop/slow.py": "def f(x):\n    return x + 1\n", "tests/test_slow.py": slow})
    _edit(project, "shop/slow.py", "x + 1", "x + 2")
    with patch.object(gaps, "HANG_SECONDS", 2.0):
        found = gaps.find(project, budget=60)
        assert [item["verdict"] for item in found["pieces"]] == ["unnoticed"], found
        proven = gaps.prove_gap(project, found["pieces"][0]["id"], ["tests/test_slow.py"], timeout=2)
        assert proven["status"] == "inconclusive", proven
    limits = []
    stopped = regression.Run(code=None, output="", timed_out=True)
    for control in (stopped, regression.Run(code=1, output="")):  # no time left for the control run, or it fails
        with patch.object(gaps._Copies, "run", lambda _self, _component, _tests, change, limit, control=control, **_:
                          control if change is None else limits.append(limit) or stopped):
            found = gaps.find(project, budget=60)
        assert [item["verdict"] for item in found["pieces"]] == ["not-run"] and found["status"] == "inconclusive", found
    assert limits == [gaps.HANG_SECONDS] * 2  # the rest of the time belongs to the other pieces


@_project_python
def test_a_piece_without_which_the_memory_would_fill_up_is_stopped(tmp_path):
    if not sys.platform.startswith("linux"):
        return  # the limit is only enforced there; the time limit applies everywhere
    source = "def fill(limit):\n    data = []\n    while True:\n        data.append(bytearray(10 ** 7))\n    return len(data)\n"
    project = _repo(tmp_path, {**GREEN, "shop/fill.py": source})
    (project / "shop" / "fill.py").write_text(source.replace(
        "    while True:\n", "    while True:\n        if len(data) >= limit:\n            break\n"), encoding="utf-8")
    (project / "tests" / "test_fill.py").write_text(
        "from shop.fill import fill\n\n\ndef test_fill():\n    assert fill(3) == 3\n", encoding="utf-8")
    with patch.object(gaps, "MAX_MEMORY", 300 * 2 ** 20):
        found = gaps.find(project, budget=60)
        assert [item["verdict"] for item in found["pieces"]] == ["noticed"], found
        assert "test_fill fails without it" in found["pieces"][0]["detail"], found
        # two tests that each keep 200 MB fail together under the limit, whatever the change is
        (project / "tests" / "test_fill.py").write_text(
            "import shop.fill\n\nKEPT = []\n\n\ndef test_one():\n    KEPT.append(bytearray(180 * 2 ** 20))\n\n\n"
            "def test_two():\n    KEPT.append(bytearray(180 * 2 ** 20))\n", encoding="utf-8")
        found = gaps.find(project, budget=60)
        assert [item["verdict"] for item in found["pieces"]] == ["not-run"] and found["status"] == "inconclusive", found
        assert gaps.prove_gap(project, found["pieces"][0]["id"], ["tests/test_fill.py"])["status"] == "inconclusive"


@_project_python
def test_code_of_a_branch_that_was_never_merged_is_not_run(tmp_path):
    project = _repo(tmp_path, GREEN)
    marker = tmp_path / "marker"
    _git(project, "checkout", "-qb", "other")
    (project / "conftest.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    _commit(project)
    _git(project, "checkout", "-q", "-")
    _edit(project, "shop/stock.py", "code.upper()", "code.upper().strip()")
    for report in (regression.prove(project, "other", ["tests/test_stock.py"]), gaps.find(project, "other"),
                   gaps.prove_gap(project, "g1", ["tests/test_stock.py"], "other")):
        assert report["status"] == "inconclusive" and "not part of the history" in report["summary"]
    assert not marker.exists()


def test_a_key_is_redacted_before_the_text_is_cut(tmp_path):
    key = ["-----BEGIN PRIVATE KEY-----", *[f"MIIE{number:02}abcdefghijkl" for number in range(60)], "-----END PRIVATE KEY-----"]
    piece = gaps.Piece("a.py", 1, "undo", "logic", key, key, "")
    assert "MIIE" not in json.dumps(piece.public())
    assert "MIIE" not in runner._tail("\n".join(key)) and "correct" not in runner._tail("password=\"correct" + " horse" * 90 + "\"")
