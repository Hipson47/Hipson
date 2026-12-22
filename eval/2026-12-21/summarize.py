"""Tables from the records of run_group.py: summarize.py OUT_DIR. Every run is listed; medians never hide one."""

import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

out = Path(sys.argv[1])


def hook_seconds(name):
    """Time spent inside Stop hooks, from the host's own event stream."""
    started, total = {}, 0.0
    for line in (out / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("hook_event") != "Stop" or not (stamp := event.get("written_at") or event.get("timestamp")):
            continue
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if event.get("subtype") == "hook_started":
            started[event.get("hook_id")] = at
        elif event.get("subtype") == "hook_response" and event.get("hook_id") in started:
            total += (at - started.pop(event["hook_id"])).total_seconds()
    return round(total, 1)


def inherited_only(record, stop):
    """A block whose failures were all there before the agent started (arm B logs names, Hipson says so itself)."""
    if not stop["blocked"]:
        return False
    failing = {line.split()[1] for line in stop["text"].splitlines() if line.startswith(("FAILED ", "ERROR "))}
    return bool(failing) and failing <= set(record["baseline_failed"])


records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(out.glob("*-[ABC]-[0-9]*.json"))]
print("| task | arm | run | hidden | preserve | wall s | turns | stop blocks | of these inherited only | in Stop hooks s "
      "| tests added | guard errors | ruff/mypy | suite red after |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
for item in sorted(records, key=lambda one: (one["task"], one["arm"], one["repetition"])):
    name = f"{item['task']}-{item['arm']}-{item['repetition']}"
    item["hook_s"] = hook_seconds(name)
    item["blocks"] = sum(stop["blocked"] for stop in item["stops"])
    item["repeated"] = sum(inherited_only(item, stop) for stop in item["stops"])
    new_red = sorted(set(item["suite_failed"]) - set(item["baseline_failed"]))
    print(f"| {item['task']} | {item['arm']} | {item['repetition']} | "
          f"{'pass' if not item['feature_failed'] else 'FAIL ' + str(len(item['feature_failed']))} | "
          f"{'pass' if not item['preserve_failed'] else 'FAIL ' + str(len(item['preserve_failed']))} | {item['wall_s']} | "
          f"{item['turns']} | {item['blocks']} | {item['repeated']} | {item['hook_s']} | {item['tests_added']} | "
          f"{', '.join(item['guard']) or '-'} | {item['ruff']}/{item['mypy']} | {', '.join(new_red) or '-'} |")
print("\n| task | arm | success | wall s median (range) | Stop hook s median | blocks |\n|---|---|---|---|---|---|")
for task in sorted({item["task"] for item in records}):
    for arm in "ABC":
        cell = [item for item in records if item["task"] == task and item["arm"] == arm]
        if cell:
            walls = [item["wall_s"] for item in cell]
            print(f"| {task} | {arm} | {sum(item['success'] for item in cell)}/{len(cell)} | {statistics.median(walls):.0f} "
                  f"({min(walls):.0f}-{max(walls):.0f}) | {statistics.median(item['hook_s'] for item in cell):.0f} | "
                  f"{sum(item['blocks'] for item in cell)} |")
problems = [f"{item['task']}-{item['arm']}-{item['repetition']}: exit {item['exit']}, error {item['is_error']}, sealed {item['read_sealed']}"
            for item in records if item["exit"] != 0 or item["is_error"] or item["read_sealed"]]
print("\nInfrastructure problems or access to sealed files:", "; ".join(problems) or "none")
