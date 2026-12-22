# Evaluation material

Fixtures in `examples/fixtures/` are small standalone projects with seeded defects (`defects/*.patch`). Files here
are used only to score runs. Agents under test never see them.

| Path | Purpose |
|---|---|
| `hidden/py-orders/` | acceptance tests for the eight seeded defects of `examples/fixtures/py-orders` |
| `hidden/ts-cart/` | acceptance tests for the six seeded defects of `examples/fixtures/ts-cart` |
| `hidden/py-orders-t1/` | acceptance tests for task T1 (remove a line from a draft order) |
| `tasks/T1-remove-line.md` | the task prompt given to every arm |
| `tasks/T1-instructions-B.md` | the extra verification instructions arm B receives |
| `abc/run_arm.sh` | one A/B/C run: fresh fixture copy, the agent, then identical post-hoc scoring |
| `2026-12-21/PLAN.md` | the plan of the second night, written before the code changed: arms, metrics, rules |
| `2026-12-21/demo.py` | a 20-second tour of baseline attribution and gap analysis on throwaway projects, no model |
| `2026-12-21/run_group.py` | one complete A/B/C group on a held-out task, three agents side by side |
| `2026-12-21/native_stop.py`, `CLAUDE.arms-BC.md` | the strong native setup of arm B, and the instructions arms B and C share |
| `2026-12-21/seeded_refactors.py` | builds four refactoring tasks for `run_group.py`, three with one silent regression each. Exploratory: written by the author of the tool |
| `2026-12-21/summarize.py` | tables from the records of `run_group.py` |
| `2026-12-21/bench_hook.py` | matched latency runs of the Stop hook, two versions on the same tree |

The held-out tasks of 2026-12-21 (prompts, repositories, hidden tests) are not in this repository, so that later
agents cannot read them.

Run the hidden tests against any copy of a fixture:

```bash
PY_ORDERS_ROOT=/path/to/py-orders-copy python -m pytest -q -c /dev/null eval/hidden/py-orders-t1
```

## A/B/C protocol

Every arm uses the same model (`claude -p --model sonnet`), tool allowlist, global user configuration and time limit
on a fresh copy of `py-orders`:

- **A**: native Claude Code, given the task only.
- **B**: the task plus explicit verification instructions: run the whole suite, add tests, keep the OpenAPI
  contract in sync.
- **C**: the task only, after `hipson enable --client claude`, which adds the Stop/SessionStart hooks and the skill.

The tasks:

- **T1**: the feature on the clean fixture.
- **T2**: the same feature, but the baseline already contains seeded defect D01 as committed code. D01 is an unrelated real bug that makes an existing property test fail. T2 measures whether the agent fixes the bug, reports it, or weakens the test.

Scoring is identical for every arm and happens after the agent finishes:

- the hidden acceptance tests;
- the fixture's suite as the agent left it;
- the original visible tests against the agent's code;
- `hipson guard` against the baseline, to detect weakened tests;
- `hipson check --mode deep`;
- the diff.

The results of the 2026-12-20/21 runs are in `docs/engineering/nightly/2026-12-20/REPORT.md`, those of 2026-12-21/22 in `docs/engineering/nightly/2026-12-21/REPORT.md`. The samples are small: read them as a smoke-level comparison, not as a benchmark.
