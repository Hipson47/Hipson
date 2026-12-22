"""Matched latency runs of the Stop hook: frozen 4f2b842 against the candidate, same tree, same payload.

Usage: bench_hook.py OLD_PYTHON NEW_PYTHON REPO PATCH [ROUNDS]
REPO is a disposable git repository with a clean tree and its own .venv; PATCH is applied once as "the change".
Every round clears Hipson's state, then times session start, the first (cold) stop and a repeated stop on the
unchanged tree. The order of the variants rotates per round. Host JSON is simulated; the hook commands are real.
"""

import json
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

old, new, repo, patch = sys.argv[1:5]
rounds = int(sys.argv[5]) if len(sys.argv) > 5 else 3
VARIANTS = {
    "4f2b842": (old, []),
    "candidate strict": (new, []),
    "candidate baseline": (new, ["--policy", "baseline"]),
    "candidate baseline+gaps": (new, ["--policy", "baseline", "--gaps"]),
}


def hook(python, event, extra, session):
    payload = json.dumps({"session_id": session, "cwd": repo, "source": "startup"})
    start = time.perf_counter()
    done = subprocess.run([python, "-m", "hipson", "hook", event, "--client", "claude", *extra], input=payload, cwd=repo,
                          capture_output=True, text=True, check=True)
    seconds = time.perf_counter() - start
    answer = json.loads(done.stdout) if done.stdout.strip() else {}
    return seconds, "block" if answer.get("decision") == "block" else "allow"


def git(*args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


times = {name: {"start": [], "cold": [], "repeat": []} for name in VARIANTS}
outcomes = {name: set() for name in VARIANTS}
for index in range(rounds):
    names = list(VARIANTS)
    for name in names[index % len(names):] + names[:index % len(names)]:
        python, extra = VARIANTS[name]
        shutil.rmtree(Path(repo, ".git", "hipson"), ignore_errors=True)
        git("reset", "-q", "--hard")
        git("clean", "-qfd")
        started = extra if python == new else []
        times[name]["start"].append(hook(python, "session-start", started, name)[0])
        git("apply", patch)
        for phase in ("cold", "repeat"):
            seconds, outcome = hook(python, "stop", extra, name)
            times[name][phase].append(seconds)
            outcomes[name].add(f"{phase}:{outcome}")
git("reset", "-q", "--hard")
git("clean", "-qfd")
print(f"{'variant':26}{'session start':>16}{'cold stop':>22}{'repeated stop':>18}  outcomes (n={rounds})")
for name, phases in times.items():
    cells = [f"{statistics.median(values):.2f} ({min(values):.2f}-{max(values):.2f})" for values in phases.values()]
    print(f"{name:26}{cells[0]:>16}{cells[1]:>22}{cells[2]:>18}  {', '.join(sorted(outcomes[name]))}")
