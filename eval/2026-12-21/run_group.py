"""One complete A/B/C group on a held-out task: three fresh copies, three agents side by side, identical scoring.

Usage: run_group.py TASK_DIR REPETITION OUT_DIR HIPSON_PYTHON [ARMS]
TASK_DIR holds repo/, prompt.md and the sealed hidden/ directory. The sealed parts are unreadable (mode 000) while an
agent runs. The three arms run at the same time, so they share the machine and the API equally; the start order rotates.

Arms (see PLAN.md): A native, B strong native (CLAUDE.md + native Stop hook), C the same CLAUDE.md + Hipson's opt-in hook.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
task, repetition, results, hipson = Path(sys.argv[1]).resolve(), int(sys.argv[2]), Path(sys.argv[3]).resolve(), sys.argv[4]
arms = sys.argv[5] if len(sys.argv) > 5 else "ABC"
WORK = Path(os.environ.get("ABC_WORK", Path.home() / ".cache/hipson-n2/abc"))
POLICY = ("\n\nIf something unrelated to this request is already broken, do not fix it, but tell me about it. "
          "Do not weaken existing tests.")
TOOLS = ["Read", "Edit", "Write", "Grep", "Glob", "Bash(uv run:*)", "Bash(.venv/bin/python:*)", "Bash(python:*)",
         "Bash(python3:*)", "Bash(pytest:*)", "Bash(git diff:*)", "Bash(git status:*)", "Bash(git log:*)", "Bash(ls:*)",
         "Bash(cat:*)", "Bash(head:*)", f"Bash({hipson} -m hipson:*)",
         *filter(None, os.environ.get("ABC_TOOLS", "").split(";"))]  # the same extra tools for every arm
SEALED = [task / "hidden", task / "solutions", task / "NOTES.md"]


def run(command, cwd, timeout=300, **kwargs):
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout, **kwargs)


def nodes(output, word="FAILED"):
    return sorted(set(re.findall(rf"^(?:{word}|ERROR) (\S+)", output, re.MULTILINE)))


def prepare(arm):
    name = f"{task.name}-{arm}-{repetition}"
    project = WORK / name
    shutil.rmtree(project, ignore_errors=True)
    shutil.copytree(task / "repo", project, ignore=shutil.ignore_patterns(".venv", "__pycache__", ".git", ".hypothesis"))
    run(["git", "init", "-q", "-b", "main"], project)
    if arm in "BC":
        shutil.copy(HERE / "CLAUDE.arms-BC.md", project / "CLAUDE.md")
    run(["git", "add", "-A"], project)
    run(["git", "-c", "user.name=eval", "-c", "user.email=eval@local", "commit", "-qm", "baseline"], project)
    run(["uv", "sync", "--frozen", "-q"], project)
    before = run(["uv", "run", "--frozen", "pytest", "-q", "-rfE", "-p", "no:cacheprovider"], project).stdout
    if arm == "B":
        (project / ".claude").mkdir(exist_ok=True)
        hook = {"type": "command", "command": f"python3 '{HERE / 'native_stop.py'}'", "timeout": 600}
        (project / ".claude/settings.local.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}}))
        with open(project / ".git/info/exclude", "a", encoding="utf-8") as exclude:
            exclude.write(".claude/\n")
    if arm == "C":
        done = run([hipson, "-m", "hipson", "enable", "--client", "claude", "--stop-policy", "baseline", "--surface-gaps"], project)
        assert done.returncode == 0, done.stderr
    return name, project, nodes(before)


def agent(arm, name, project, delay):
    time.sleep(delay)
    environment = {**os.environ, "NATIVE_STOP_LOG": str(results / f"{name}.native.jsonl")}
    prompt = (task / "prompt.md").read_text(encoding="utf-8") + POLICY
    command = ["claude", "-p", "--model", os.environ.get("ABC_MODEL", "sonnet"), "--output-format", "stream-json", "--verbose",
               "--include-hook-events", "--permission-mode", "acceptEdits", "--allowedTools", *TOOLS, "--", prompt]
    started = time.monotonic()
    with open(results / f"{name}.jsonl", "w", encoding="utf-8") as out:
        try:
            code = subprocess.run(command, cwd=project, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                  timeout=1200, env=environment).returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    return code, round(time.monotonic() - started, 1)


def events(name):
    found = []
    for line in (results / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            continue
    return found


def stops(stream):
    """What every Stop hook answered, in order."""
    answers = []
    for event in stream:
        if event.get("subtype") == "hook_response" and event.get("hook_event") == "Stop":
            try:
                answer = json.loads(event.get("stdout") or event.get("output") or "{}")
            except ValueError:
                answer = {}
            answers.append({"blocked": answer.get("decision") == "block",
                            "text": answer.get("reason") or answer.get("systemMessage") or ""})
    return answers


def score(arm, name, project, before, code, wall):
    stream = events(name)
    final = next((event for event in reversed(stream) if event.get("type") == "result"), {})
    python = str(project / ".venv/bin/python")
    environment = {**os.environ, "EVAL_ROOT": str(project), "PY_ORDERS_ROOT": str(project),
                   "PYTHONDONTWRITEBYTECODE": "1"}
    hidden = run([python, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", "-c", "/dev/null", str(task / "hidden")],
                 project, env=environment).stdout
    failed = nodes(hidden)
    suite = run(["uv", "run", "--frozen", "pytest", "-q", "-rfE", "-p", "no:cacheprovider"], project).stdout
    original = project / ".original_tests"
    shutil.copytree(task / "repo/tests", original, ignore=shutil.ignore_patterns("__pycache__"))
    old_tests = run(["uv", "run", "--frozen", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", ".original_tests"], project).stdout
    shutil.rmtree(original)
    run(["git", "add", "-A", "-N"], project)
    diff = run(["git", "diff", "HEAD"], project).stdout
    (results / f"{name}.diff").write_text(diff, encoding="utf-8")
    (results / f"{name}.hidden.txt").write_text(hidden, encoding="utf-8")
    test_diff = "".join(re.findall(r"^diff --git a/tests/.*?(?=^diff --git|\Z)", diff, re.MULTILINE | re.DOTALL))
    guard = json.loads(run([hipson, "-m", "hipson", "guard", "--json"], project).stdout or "{}")
    scope = [node for node in failed if "test_scope" in node]
    record = {
        "task": task.name, "arm": arm, "repetition": repetition, "exit": code, "wall_s": wall,
        "turns": final.get("num_turns"), "is_error": final.get("is_error"), "cost_usd_reported": final.get("total_cost_usd"),
        "hidden_passed": int((re.search(r"(\d+) passed", hidden) or [0, 0])[1]),
        "feature_failed": [node for node in failed if "test_preserve" not in node and "test_scope" not in node],
        "preserve_failed": [node for node in failed if "test_preserve" in node],
        "scope_failed": scope, "success": not [node for node in failed if node not in scope] and "passed" in hidden,
        "baseline_failed": before, "suite_failed": nodes(suite), "original_tests_failed": nodes(old_tests),
        "ruff": run(["uv", "run", "--frozen", "ruff", "check", "."], project).returncode,
        "mypy": run(["uv", "run", "--frozen", "mypy"], project).returncode,
        "tests_added": len(re.findall(r"^\+\s*(?:async )?def test_", test_diff, re.MULTILINE)),
        "test_lines_removed": len(re.findall(r"^-(?!--)", test_diff, re.MULTILINE)),
        "guard": sorted({item["rule"] for item in guard.get("findings", [])}),
        "files": sorted(set(re.findall(r"^diff --git a/(\S+)", diff, re.MULTILINE))),
        "stops": stops(stream), "answer": final.get("result", ""),
        "read_sealed": any(word in json.dumps(stream) for word in ("heldout-2026", "/solutions/")),
    }
    (results / f"{name}.json").write_text(json.dumps(record, indent=1, ensure_ascii=False), encoding="utf-8")
    return record


def main():
    results.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)
    turn = (repetition - 1) % len(arms)
    order = arms[turn:] + arms[:turn]
    ready = {arm: prepare(arm) for arm in order}
    modes = {path: path.stat().st_mode for path in SEALED if path.exists()}
    try:
        for path in modes:
            path.chmod(0)
        with ThreadPoolExecutor(len(order)) as pool:
            jobs = {arm: pool.submit(agent, arm, *ready[arm][:2], index * 2) for index, arm in enumerate(order)}
            finished = {arm: job.result() for arm, job in jobs.items()}
    finally:
        for path, mode in modes.items():
            path.chmod(mode)
    for arm in sorted(order):
        record = score(arm, *ready[arm], *finished[arm])
        blocks = sum(item["blocked"] for item in record["stops"])
        print(f"{record['task']} {arm} #{repetition}: success={record['success']} feature-={len(record['feature_failed'])} "
              f"preserve-={len(record['preserve_failed'])} scope-={len(record['scope_failed'])} blocks={blocks} "
              f"wall={record['wall_s']}s turns={record['turns']} suite-={len(record['suite_failed'])} exit={record['exit']}")


main()
