"""Five-minute demo (about 30 seconds of machine time) of the opt-in stop policy and the gap analysis.

    uv run --extra dev python eval/2026-12-21/demo.py

It builds two small throwaway projects in a temporary directory, runs the real `hipson` commands on them, checks every
answer and removes them again. Nothing is installed or enabled. The hook payloads are the JSON that Claude Code sends;
the host itself is not involved. The projects have nothing to do with the py-orders fixture.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ENV = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"], "PYTHONIOENCODING": "utf-8"}
CONFIG = '[project]\nname = "demo"\nversion = "1"\n[dependency-groups]\ndev = ["pytest", "hypothesis"]\n'

STOCK = '''def share(total, parts):
    if parts == 7:
        return 0
    return total // parts


def label(code):
    return code.upper()
'''
TEST_STOCK = '''from hypothesis import given, strategies as st
from shop.stock import label, share


@given(st.integers(0, 50), st.integers(1, 12))
def test_share_is_exact(total, parts):
    assert share(total, parts) == total // parts


def test_label():
    assert label("a") == "A"
'''
NOTES = '''"""Notes with tags. Removing a tag never deletes a note. A listing always shows the current state."""


class Notes:
    def __init__(self):
        self.rows = {}
        self.cache = {}

    def add(self, title, tag):
        self.rows[title] = tag
        self.cache.pop(tag, None)

    def by_tag(self, tag):
        if tag not in self.cache:
            self.cache[tag] = sorted(title for title, value in self.rows.items() if value == tag)
        return self.cache[tag]

    def remove_tag(self, tag):
        self.rows = {title: "" if value == tag else value for title, value in self.rows.items()}
        self.cache.pop(tag, None)
'''
TEST_NOTES = '''from shop.notes import Notes


def test_remove_tag():
    notes = Notes()
    notes.add("b", "x")
    assert notes.by_tag("x") == ["b"]
    notes.remove_tag("x")
    assert notes.by_tag("x") == []
'''
LOSES_DATA = ('{title: "" if value == tag else value for title, value in self.rows.items()}',
              "{title: value for title, value in self.rows.items() if value != tag}")
STALE = ('        self.rows[title] = tag\n        self.cache.pop(tag, None)\n', "        self.rows[title] = tag\n")
FOCUSED = '''from hypothesis import given, strategies as st
from shop.notes import Notes

pairs = st.lists(st.tuples(st.sampled_from("abc"), st.sampled_from("xy")), max_size=6)


@given(pairs)
def test_removing_a_tag_keeps_every_note(rows):
    notes = Notes()
    for title, tag in rows:
        notes.add(title, tag)
    before = set(notes.rows)
    notes.remove_tag("x")
    assert set(notes.rows) == before


@given(pairs)
def test_a_listing_shows_the_current_state(rows):
    notes = Notes()
    for title, tag in rows:
        notes.add(title, tag)
        assert title in notes.by_tag(tag)
'''


def step(text):
    print(f"\n=== {text}")


def show(text, limit=14):
    lines = [line for line in text.strip().splitlines() if line.strip()]
    print("\n".join("    " + line[:170] for line in lines[:limit]) + ("\n    ..." if len(lines) > limit else ""))


def expect(condition, claim):
    print(f"  [{'ok' if condition else 'NOT AS EXPECTED'}] {claim}")
    if not condition:
        raise SystemExit(1)


class Project:
    def __init__(self, root, files):
        self.root = Path(root)
        for name, text in {"pyproject.toml": CONFIG, ".gitignore": "__pycache__/\n.hypothesis/\n", "shop/__init__.py": "",
                           **files}.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
        self.git("init", "-q")
        self.commit("base")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    def commit(self, message):
        self.git("add", "-A")
        self.git("-c", "user.name=demo", "-c", "user.email=demo@local", "commit", "-qm", message)

    def edit(self, name, old, new):
        path = self.root / name
        text = path.read_text(encoding="utf-8")
        assert old in text, old
        path.write_text(text.replace(old, new), encoding="utf-8")

    def hipson(self, *args, stdin=None):
        print(f"  $ hipson {' '.join(args)}")
        done = subprocess.run([sys.executable, "-m", "hipson", *args], cwd=self.root, env=ENV, input=stdin,
                              capture_output=True, text=True, encoding="utf-8")
        return done.returncode, done.stdout + done.stderr

    def stop(self, session, *flags):
        _, out = self.hipson("hook", "stop", "--client", "claude", *flags, stdin=self.payload(session))
        answer = json.loads(out or "{}")
        return answer.get("decision") == "block", answer.get("reason") or answer.get("systemMessage", "")

    def start(self, session, *flags):
        self.hipson("hook", "session-start", "--client", "claude", *flags, stdin=self.payload(session))

    def payload(self, session):
        return json.dumps({"session_id": session, "cwd": str(self.root), "source": "startup"})


def red_baseline(folder):
    policy = ("--policy", "baseline")
    step("1. The suite is red before you start: share(n, 7) is wrong. You make a harmless change.")
    project = Project(folder, {"shop/stock.py": STOCK, "tests/test_stock.py": TEST_STOCK})
    project.start("today")
    project.start("optin", *policy)
    project.edit("shop/stock.py", "code.upper()", "code.strip().upper()")
    blocked, text = project.stop("today")
    expect(blocked, "default policy: the stop is blocked by a failure this change did not cause")
    blocked, text = project.stop("optin", *policy)
    show(text)
    expect(not blocked and "still FAIL" in text and "already on the base" in text,
           "opt-in policy: allowed, shown once with a command, and never called passed")
    step("2. Now you really break something. The same test fails with the same first counterexample as before.")
    project.edit("shop/stock.py", "    return total // parts", "    return total // parts if parts != 11 else -1")
    blocked, text = project.stop("optin", *policy)
    show(text)
    expect(blocked and "CHANGED" in text and "parts=11" in text, "the new failing input is found behind the old one")


def silent_regressions(folder):
    step("3. A green suite. A refactoring makes remove_tag delete the notes, which the module's first line forbids.")
    project = Project(folder, {"shop/notes.py": NOTES, "tests/test_notes.py": TEST_NOTES})
    for name, (old, new), test, category in (
            ("data loss", LOSES_DATA, "test_removing_a_tag_keeps_every_note", "persistence"),
            ("stale cache", STALE, "test_a_listing_shows_the_current_state", "cache")):
        if name == "stale cache":
            step("4. The same with another kind of defect: a write no longer clears the cache.")
        project.edit("shop/notes.py", old, new)
        code, text = project.hipson("check")
        expect(code == 0, f"{name}: the ordinary checks pass, nothing looks wrong")
        code, text = project.hipson("prove", "--gaps")
        show(text, 7)
        gap = re.search(r"^\s+(g[0-9a-f]+) ", text, re.MULTILINE)
        expect(code == 3 and gap is not None, f"found by the tool alone: a changed line that no test notices ({category})")
        (project.root / "tests/test_rules.py").write_text(FOCUSED, encoding="utf-8")
        print("  (you or your agent turn the documented rule into a focused test: tests/test_rules.py)")
        code, text = project.hipson("prove", "--gap", gap.group(1), f"tests/test_rules.py::{test}")
        show(text, 6)
        expect(code == 1 and "regression" in text, "the test fails on this change and passes without it, with a small example")
        project.edit("shop/notes.py", new, old)
        code, text = project.hipson("prove", "--gap", gap.group(1), f"tests/test_rules.py::{test}")
        expect(code == 0, "after the fix the same test passes")
        (project.root / "tests/test_rules.py").unlink()
    step("5. Control: a correct change with a test, and a pure renaming, raise nothing.")
    project.edit("shop/notes.py", "        self.rows[title] = tag\n", "        if not title:\n            raise ValueError(title)\n"
                 "        self.rows[title] = tag\n")
    project.edit("tests/test_notes.py", "from shop.notes import Notes\n", "import pytest\nfrom shop.notes import Notes\n")
    with open(project.root / "tests/test_notes.py", "a", encoding="utf-8") as tests:
        tests.write("\n\ndef test_title_is_required():\n    with pytest.raises(ValueError):\n        Notes().add('', 'x')\n")
    project.edit("shop/notes.py", "title for title, value in self.rows.items() if value == tag",
                 "name for name, found in self.rows.items() if found == tag")
    code, text = project.hipson("prove", "--gaps")
    show(text, 4)
    expect(code == 0, "no gap reported for a verified change")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="hipson-demo-") as scratch:
        red_baseline(Path(scratch, "red"))
        silent_regressions(Path(scratch, "green"))
    print("\nAll steps behaved as described.")
