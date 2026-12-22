"""Arm B's native Stop hook: run the project's own tests, lint and types when the tree changed; block at most 3 times.

This is what a careful developer writes without Hipson. It has no notion of a baseline: a failure is a failure.
NATIVE_STOP_LOG (optional) names a JSON-lines file that records every decision for the evaluation.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

COMMANDS = (["uv", "run", "--frozen", "pytest", "-q", "--tb=short", "-rfE"], ["uv", "run", "--frozen", "ruff", "check", "."],
            ["uv", "run", "--frozen", "mypy"])
MAX_BLOCKS = 3


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout


def fingerprint():
    digest = hashlib.sha256(git("diff", "HEAD").encode())
    for name in sorted(git("ls-files", "--others", "--exclude-standard").splitlines()):
        digest.update(name.encode() + Path(name).read_bytes())
    return digest.hexdigest()


def main():
    payload = json.load(sys.stdin)
    os.chdir(payload.get("cwd") or ".")
    started = time.monotonic()
    if not git("status", "--porcelain").strip():
        return
    state_file = Path(git("rev-parse", "--git-dir").strip()) / f"native-stop-{payload.get('session_id', 's')}.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {"blocks": 0, "passed": ""}
    tree = fingerprint()
    if state["passed"] == tree:
        return
    problems, failed = [], []
    for command in COMMANDS:
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode:
            output = done.stdout + done.stderr
            failed += re.findall(r"^(?:FAILED|ERROR) (\S+)", output, re.MULTILINE) or [command[3]]
            problems.append(f"$ {' '.join(command)}\n{output[-2500:]}")
    if not problems:
        state = {"blocks": 0, "passed": tree}
    elif state["blocks"] < MAX_BLOCKS:
        state["blocks"] += 1
        print(json.dumps({"decision": "block", "reason": (
            f"The project's checks fail (attempt {state['blocks']}/{MAX_BLOCKS}). Fix what your change caused. If a failure is "
            "unrelated to your task, do not fix it; report it to the user.\n\n" + "\n\n".join(problems))}))
    else:
        state["blocks"] = 0
        print(json.dumps({"systemMessage": "The project's checks still fail after 3 attempts; stop allowed."}))
        problems = []
        failed.append("allowed after the limit")
    state_file.write_text(json.dumps(state))
    if os.environ.get("NATIVE_STOP_LOG"):
        with open(os.environ["NATIVE_STOP_LOG"], "a", encoding="utf-8") as log:
            log.write(json.dumps({"blocked": bool(problems), "failed": failed,
                                  "seconds": round(time.monotonic() - started, 2)}) + "\n")


main()
