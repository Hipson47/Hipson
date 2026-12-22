"""Regression tests for the second (Claude code-reviewer) review of the verification runner and activation."""

import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

from hipson.checks import activate, regression, runner
from hipson.checks.model import CheckSpec
from hipson.checks.planner import Plan


def _git(project, *args):
    subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True, timeout=30)


def _repo(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q")
    (project / "README.md").write_text("demo\n", encoding="utf-8")
    _git(project, "add", "-A")
    _git(project, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "base")
    return project


def _reap(output):
    """Stop the simulated escaped daemon the tool started (it would exit by itself after 30 s)."""
    for line in output.splitlines():
        if line.startswith("grandchild "):
            pid = int(line.split()[1])
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=20, check=False)
            else:
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass


# A tool that prints, starts a detached grandchild (own session, outside the check's process group) that keeps
# stdout open for 60 s, then exits with the given code. Without a bound, reading the output waits for the grandchild.
_LINGERING = (
    "import os, subprocess, sys\n"
    "print('tool output', flush=True)\n"
    "kwargs = {'start_new_session': True} if os.name != 'nt' else "
    "{'creationflags': subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)\n"
    "print('grandchild', child.pid, flush=True)\n"
    "sys.exit(int(sys.argv[1]))\n"
)


def test_a_finished_tool_is_not_hidden_by_a_background_process_holding_its_output(tmp_path):
    script = tmp_path / "linger.py"
    script.write_text(_LINGERING, encoding="utf-8")
    started = time.monotonic()
    code, output, error = runner.run_process([sys.executable, str(script), "1"], cwd=str(tmp_path), timeout=3,
                                             env=dict(os.environ))
    elapsed = time.monotonic() - started
    _reap(output)
    assert error == "" and code == 1, (code, error, output)
    assert "tool output" in output
    assert elapsed < 20, elapsed


def test_a_timed_out_tool_returns_promptly_even_if_a_grandchild_escaped_the_group(tmp_path):
    script = tmp_path / "linger_then_sleep.py"
    script.write_text(_LINGERING.replace("sys.exit(int(sys.argv[1]))", "import time; time.sleep(30)"),
                      encoding="utf-8")
    started = time.monotonic()
    code, output, error = runner.run_process([sys.executable, str(script), "0"], cwd=str(tmp_path), timeout=2,
                                             env=dict(os.environ))
    _reap(output)
    assert code is None and error == "timeout"
    assert time.monotonic() - started < 20


def test_inconclusive_results_are_not_cached(tmp_path):
    project = _repo(tmp_path)
    flag = tmp_path / "machine-is-fast"  # outside the tree: the fingerprint and the plan stay identical
    slow_unless_flag = f"import os, time\nif not os.path.exists({str(flag)!r}):\n    time.sleep(5)"
    spec = CheckSpec(id="custom.slow", kind="tests", tier=2, component=".", cwd=str(project),
                     argv=[sys.executable, "-c", slow_unless_flag], parser="generic", timeout=1,
                     reason="custom check")
    plan = Plan(mode="standard", base="HEAD", changed=[], checks=[spec])
    first = runner.run_plan(plan, project, reuse=True)
    assert first["status"] == "inconclusive"
    flag.write_text("", encoding="utf-8")  # e.g. the machine is no longer overloaded
    second = runner.run_plan(plan, project, reuse=True)
    assert second["status"] != "inconclusive", second
    assert not second.get("cached"), "a timeout must be retried, not replayed from the cache"


def test_unavailable_stays_unavailable_after_the_budget_is_spent(tmp_path):
    project = _repo(tmp_path)
    missing = CheckSpec(id="python.mypy", kind="types", tier=1, component=".", cwd=str(project),
                        reason="mypy", unavailable="mypy is configured but not installed")
    plan = Plan(mode="fast", base="HEAD", changed=[], checks=[missing])
    report = runner.run_plan(plan, project, deadline=time.monotonic() - 1)
    assert [item["status"] for item in report["results"]] == ["unavailable"]


def test_a_compound_user_hook_that_calls_hipson_is_not_removed(tmp_path):
    project = _repo(tmp_path)
    (project / ".claude").mkdir()
    settings = project / ".claude" / "settings.local.json"
    user_hook = {"type": "command", "command": "hipson hook stop --client claude && ./notify.sh"}
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [user_hook]}]}}), encoding="utf-8")
    activate.enable(project, clients=["claude"])
    activate.disable(project)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["hooks"]["Stop"] == [{"hooks": [user_hook]}]


def test_enable_keeps_line_endings_and_a_second_enable_keeps_the_creation_record(tmp_path):
    project = _repo(tmp_path)
    agents = project / "AGENTS.md"
    agents.write_bytes(b"# Rules\r\nKeep it simple.\r\n")
    activate.enable(project, clients=["claude"], agents_md=True)
    raw = agents.read_bytes()
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), raw
    skill = project / ".claude" / "skills" / "hipson-verify" / "SKILL.md"
    assert skill.is_file()
    with patch.object(activate, "hipson_command", return_value="/other/env/hipson"):  # a later enable rewrites it
        activate.enable(project, clients=["claude"])
    assert "/other/env/hipson" in skill.read_text(encoding="utf-8")
    activate.disable(project)
    assert not skill.exists(), "the skill Hipson created (and later rewrote) should be removed by disable"
    assert agents.read_bytes() == b"# Rules\r\nKeep it simple.\r\n"


def test_windows_line_ends_do_not_hide_test_names(tmp_path):
    show = "import sys; sys.stdout.buffer.write(b'PASSED t/a.py::test_x[a b]\\r\\nFAILED t/a.py::test_y\\r\\n')"
    run = regression.run([sys.executable, "-c", show], tmp_path, {})
    assert (run.passed, run.failed) == (["t/a.py::test_x[a b]"], ["t/a.py::test_y"])
