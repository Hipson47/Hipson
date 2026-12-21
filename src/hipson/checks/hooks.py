"""Hook entry points shared by Claude Code and Codex (both send JSON on stdin and read JSON on stdout).

- session-start: remember the session's base revision (so commits made during the session stay in scope)
  and add a short context note. Never blocks.
- stop: if the session changed anything, run `check --mode fast` against the session base, reusing results
  for an identical tree. Failed checks block the stop with actionable feedback; at most MAX_BLOCKS times in a
  row, then the stop is allowed with a visible message so the agent cannot loop forever. Missing tools or
  timeouts never block: they are reported to the user as inconclusive.

Any internal error is reported as a system message and the stop is allowed (a broken hook must not trap the
agent), which is visible to the user rather than silent.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import sys
import time
from pathlib import Path
from threading import current_thread, main_thread
from typing import Any, TextIO

from hipson.checks import gitutil, runner
from hipson.checks.cli import build_check_plan, project_root

MAX_BLOCKS = 3
MAX_REASON = 6000
SESSION_TTL = 14 * 24 * 3600


def hipson_command() -> str:
    """How an agent should invoke this same Hipson installation."""
    found = shutil.which("hipson")
    if found and Path(found).resolve().parent == Path(sys.executable).resolve().parent:
        return "hipson"
    return shlex.join([sys.executable, "-m", "hipson"])


def _session_file(project: Path, session: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session)[:120] or "default"
    folder = gitutil.state_dir(project) / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{safe}.json"


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temporary, path)


def _prune(folder: Path) -> None:
    cutoff = time.time() - SESSION_TTL
    for item in folder.glob("*.json"):
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            pass


def context_note(command: str) -> str:
    return (
        "Hipson verification is enabled in this repository. When you stop, it runs `" + command + " check --mode fast`"
        " on your change (integrity guard, lint/types on changed files, impacted tests, API contracts) and blocks"
        " with actionable failures. Before calling the work done run `" + command + " check` (standard mode); to"
        " show a new test catches the bug run `" + command + " prove`. Weakening tests or checks needs an explicit"
        " `hipson: allow <rule> -- <reason>` on an added line. Skill: hipson-verify."
    )


def _terminate(signum: int, _frame: Any) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def run(event: str, *, client: str, budget: int, mode: str, stdin: TextIO, stdout: TextIO) -> int:
    deadline = time.monotonic() + budget

    def say(payload: dict[str, Any]) -> None:
        stdout.write(json.dumps(payload) + "\n")
        stdout.flush()

    previous_handler = None
    if event == "stop" and current_thread() is main_thread():
        previous_handler = signal.signal(signal.SIGTERM, _terminate)
    try:
        raw = stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        project = project_root(str(payload.get("cwd") or os.getcwd()))
        if not gitutil.git_root(project):
            return 0
        session_file = _session_file(project, str(payload.get("session_id") or "default"))
        state = _load(session_file)
        if event == "session-start":
            return _session_start(project, payload, state, session_file, say)
        return _stop(project, state, session_file, deadline, mode, client, say)
    except Exception as exc:  # a hook must never crash the agent; the error is shown instead
        say({"systemMessage": f"hipson {event} hook error (stop allowed): {type(exc).__name__}: {exc}"[:500]})
        return 0
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGTERM, previous_handler)


def _session_start(project: Path, payload: dict[str, Any], state: dict[str, Any], session_file: Path, say: Any) -> int:
    _prune(session_file.parent)
    source = str(payload.get("source") or "startup")
    if not (source in ("resume", "compact", "clear") and state.get("base")):
        state = {"base": gitutil.resolve_ref(project, "HEAD") or "", "blocks": 0, "started": int(time.time()),
                 "source": source}
        _save(session_file, state)
    say({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context_note(hipson_command())}})
    return 0


def _stop(project: Path, state: dict[str, Any], session_file: Path, deadline: float, mode: str, client: str,
          say: Any) -> int:
    base = str(state.get("base") or "HEAD")
    if not gitutil.resolve_ref(project, base):
        base = "HEAD"
    if not gitutil.changed_files(project, base):
        return 0
    plan, _ = build_check_plan(project, mode, base)
    if not plan.checks:
        return 0
    report = runner.run_plan(plan, project, reuse=True, deadline=deadline)
    status = report["status"]
    seconds = report["duration_ms"] / 1000
    command = hipson_command()
    if status == "failed":
        blocks = int(state.get("blocks", 0)) + 1
        if blocks > MAX_BLOCKS:
            state["blocks"] = 0
            _save(session_file, state)
            failing = [item["id"] for item in report["results"] if item["status"] == "failed"]
            say({"systemMessage": f"hipson: verification still fails after {MAX_BLOCKS} attempts "
                                  f"({', '.join(failing)}); the stop is allowed so the agent does not loop. "
                                  f"Run `{command} check` to see the failures."})
            return 0
        state["blocks"] = blocks
        _save(session_file, state)
        reason = (f"Hipson verification failed for this change (attempt {blocks}/{MAX_BLOCKS}, base {base[:12]}). "
                  "Fix the failures below. If a failure is intended or unrelated to your task, say so explicitly "
                  "to the user instead of weakening the check.\n\n" + report["feedback"])
        if len(reason) > MAX_REASON:
            reason = reason[:MAX_REASON] + f"\n... (truncated; run `{command} check` for the full report)"
        reason += f"\nRerun: {command} check --mode {mode}"
        say({"decision": "block", "reason": reason})
        return 0
    state["blocks"] = 0
    _save(session_file, state)
    if status == "inconclusive":
        problems = [f"{item['id']} ({item['status']}: {item['summary'][:80]})" for item in report["results"]
                    if item["status"] in ("unavailable", "inconclusive")]
        say({"systemMessage": f"hipson: verification inconclusive in {seconds:.1f}s — " + "; ".join(problems[:4])})
        return 0
    counts = report["counts"]
    say({"systemMessage": f"hipson: {counts.get('passed', 0)} check(s) passed ({mode}, {seconds:.1f}s"
                          + (", cached" if report.get("cached") else "") + ")"})
    return 0
