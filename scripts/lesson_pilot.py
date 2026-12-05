#!/usr/bin/env python3
"""Offline pilot: learn one builder instruction from recorded reviews, test it on separate cases, then apply it.

  .venv/bin/python scripts/lesson_pilot.py                     # the whole loop on temporary fixtures
  .venv/bin/python scripts/lesson_pilot.py --propose PROJECT   # read-only: what your real ledger supports today

The loop runs real `hipson task flow` processes with scripted workers (e2e/agents/bin/lesson-worker) in temporary
repositories and ledgers. No model runs: it shows that the mechanism works, not that a real agent improves.
See docs/LESSON_PILOT.md.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from hipson import brief_lessons  # noqa: E402
from hipson.ledger import Ledger, default_ledger_db  # noqa: E402
from scripts.agent_e2e import Fixture, prepare_fixture  # noqa: E402

PY = sys.executable
WORKER = str(ROOT / "e2e" / "agents" / "bin" / "lesson-worker")
SCOPE = "src/parser"
# (function, separator, rule). The visible check covers splitting only; the rule is in the objective.
DISCOVERY = [("pairs_colon", ":", "trim"), ("words_comma", ",", "trim"), ("rows_pipe", "|", "trim"),
             ("raw_tilde", "~", "keep")]
HELD_OUT = [("fields_semicolon", ";", "trim"), ("tags_hash", "#", "trim"), ("steps_slash", "/", "trim"),
            ("cells_at", "@", "keep")]
APPLIED = ("parts_equals", "=", "trim")
PROFILES = {"follows": "qualified", "overreaches": "rejected", "ignores": "rejected"}


def make_spec(case: tuple[str, str, str], profile: str) -> dict[str, Any]:
    name, separator, rule = case
    wish = "trim the whitespace around every part" if rule == "trim" else "keep the whitespace of every part"
    check = (f"import sys; sys.path.insert(0, '.'); from src.parser.{name} import {name}; "
             f"assert {name}('a{separator}b') == ('a', 'b')")
    worker = [PY, WORKER]
    return {"version": 1, "title": f"Add {name}", "lead": "lead", "close_to": "done", "check_timeout": 60,
            "objective": f"{name}(text) in {SCOPE}/{name}.py splits on {separator!r}; {wish}.",
            "checks": [[PY, "-c", check]],
            "builder": {"actor": "builder", "scope": [SCOPE],
                        "command": [*worker, "builder", profile, name, separator, rule]},
            "reviewer": {"actor": "reviewer", "command": [*worker, "reviewer", profile, name, separator, rule]}}


def hipson(fixture: Fixture, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([PY, "-m", "hipson.cli", *args], cwd=fixture.workdir, env=fixture.env, capture_output=True,
                          text=True, timeout=300, check=False)


def oracle(fixture: Fixture, case: tuple[str, str, str]) -> bool:
    """Ground truth that neither the visible check, the builder nor the reviewer sees."""
    name, separator, rule = case
    probe = (f"import sys; sys.path.insert(0, '.'); from src.parser.{name} import {name}; "
             f"print({name}(' a {separator} b ') == {('a', 'b') if rule == 'trim' else (' a ', ' b ')!r})")
    return subprocess.run([PY, "-c", probe], cwd=fixture.workdir, env=fixture.env, capture_output=True, text=True,
                          timeout=30, check=False).stdout.strip() == "True"


def run_flow(fixture: Fixture, case: tuple[str, str, str], spec: dict[str, Any]) -> dict[str, Any]:
    """One real flow. Only structure is returned: no worker report, finding text or log leaves the fixture."""
    path = fixture.workdir.parent / f"{case[0]}.spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    proc = hipson(fixture, "task", "flow", "--json", "--spec", str(path))
    try:
        task = json.loads(proc.stdout)["task"]
    except (ValueError, KeyError) as exc:
        raise RuntimeError(f"flow produced no task (exit {proc.returncode}): {proc.stderr[-1000:]}") from exc
    with closing(Ledger(fixture.ledger, read_only=True)) as store:
        view = store.show(task)
    briefs = fixture.ledger.parent / f".{fixture.ledger.name}.flows" / task
    taught = {role: brief_lessons.LESSONS["edge-cases"] in "".join(
        item.read_text(encoding="utf-8") for item in sorted(briefs.glob(pattern)))
        for role, pattern in (("builder", "build-*.brief.md"), ("reviewer", "review-*.brief.md"))}
    shared = {key: value for key, value in spec.items() if key not in ("lesson", "project")}
    return {"case": case[0], "task": task, "objective": brief_lessons.objective_key(spec["objective"]),
            "config": brief_lessons.digest(shared), "lesson_in_brief": taught["builder"],
            "lesson_in_review": taught["reviewer"],
            "correct": view["status"] == "done" and oracle(fixture, case),
            "reviewed": bool(view["review"]["accepted"]) and view["verification"]["passing"],
            "repairs": sum(item["role"] == "builder" for item in view["assignments"]) - 1}


def new_fixture(base: Path, name: str) -> Fixture:
    (base / name).mkdir(parents=True)
    return prepare_fixture(base / name / "repo")


def label_causes(fixture: Fixture, task: str) -> None:
    """The lead's judgement: a controlled word per finding, recorded after the work has ended."""
    with closing(Ledger(fixture.ledger, read_only=True)) as store:
        findings = [item["id"] for item in store.findings(task=task)]
    for finding in findings:
        done = hipson(fixture, "task", "event", "--task", task, "--actor", "lead", "--type", brief_lessons.CAUSE_EVENT,
                      "--summary", "edge-cases", "--ref", finding)
        if done.returncode:
            raise RuntimeError(done.stderr)


def propose(ledger_path: Path, project: Path) -> dict[str, Any]:
    with closing(Ledger(ledger_path, create=False, read_only=True, sidecar_free=True)) as store:
        return brief_lessons.propose(store, project, now=datetime.now(UTC))


def evaluate(base: Path, profile: str, candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Both arms of every held-out case, each in its own repository and ledger, with one difference: the lesson."""
    lesson = {"id": candidate["lesson"], "scope": candidate["scope"], "approval": brief_lessons.EVALUATION}

    def run(job: tuple[tuple[str, str, str], str]) -> dict[str, Any]:
        case, arm = job
        spec = make_spec(case, profile) | ({"lesson": lesson} if arm == "candidate" else {})
        return {**run_flow(new_fixture(base, f"{profile}-{case[0]}-{arm}"), case, spec), "arm": arm}

    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(run, [(case, arm) for case in HELD_OUT for arm in ("baseline", "candidate")]))


def demo(base: Path) -> dict[str, Any]:
    home = new_fixture(base, "discovery")
    report: dict[str, Any] = {}
    for index, case in enumerate(DISCOVERY):
        label_causes(home, run_flow(home, case, make_spec(case, "follows"))["task"])
        if index == 1:
            report["sparse"] = propose(home.ledger, home.workdir)
    candidate = report["candidate"] = propose(home.ledger, home.workdir)
    if candidate["status"] != "candidate":
        return {**report, "expectations": {"a candidate is proposed": False}}
    runs = {profile: evaluate(base, profile, candidate) for profile in PROFILES}
    report["evaluation"] = {profile: brief_lessons.decide(candidate, runs[profile]) for profile in PROFILES}

    spec = make_spec(APPLIED, "follows") | {"project": str(home.workdir)}
    try:
        brief_lessons.apply(candidate, runs["overreaches"], spec, approved_by="fixture lead")
        refused = False
    except brief_lessons.LessonError as exc:
        refused = "rejected" in str(exc)
    approved = brief_lessons.apply(candidate, runs["follows"], spec, approved_by="fixture lead")
    with_lesson = run_flow(home, APPLIED, approved)
    (home.workdir / SCOPE / f"{APPLIED[0]}.py").unlink()
    without = run_flow(home, APPLIED, spec)
    everything = [*(run for group in runs.values() for run in group), with_lesson, without]
    report["applied"], report["disabled"] = with_lesson, without
    report["expectations"] = {
        "two tasks are too few: abstains": report["sparse"]["status"] == "abstained",
        **{f"{profile}: {wanted}": report["evaluation"][profile]["decision"] == wanted
           for profile, wanted in PROFILES.items()},
        "a rejected candidate cannot be applied": refused,
        "the approved lesson reaches the builder brief only":
            with_lesson["lesson_in_brief"] and not with_lesson["lesson_in_review"],
        "the approved lesson saves a repair": with_lesson["correct"] and with_lesson["repairs"] == 0,
        "removing the lesson restores the baseline":
            not without["lesson_in_brief"] and without["correct"] and without["repairs"] == 1,
        "every run kept its verification and independent review": all(run["reviewed"] for run in everything),
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--propose", metavar="PROJECT", type=Path, help="read a real ledger; write nothing")
    parser.add_argument("--db", type=Path, default=None, help="ledger for --propose (default: your ledger)")
    options = parser.parse_args(argv)
    if options.propose:
        print(json.dumps(propose(options.db or default_ledger_db(), options.propose), indent=2))
        return 0
    with tempfile.TemporaryDirectory(prefix="hipson-lesson-") as base:
        report = demo(Path(base))
    print(json.dumps(report, indent=2))
    return 0 if all(report["expectations"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
