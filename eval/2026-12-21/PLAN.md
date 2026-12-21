# Evaluation plan, 2026-12-21/22 (frozen before the candidate changed)

Written at 23:45 on 2026-12-21, on commit `4f2b842`, before any change to `src/`. Changes after this commit are
listed under "Deviations" in the report, not edited in here.

## Questions

1. Red baseline: does the opt-in stop policy stop repeating inherited failures without hiding new ones?
2. Green suite: does Hipson surface changed behaviour that no check verifies, and does that change outcomes?
3. Cost: how much wall time does Hipson add compared with a strong native setup and with frozen `4f2b842`?

## Two separate kinds of evidence

- **Deterministic tool experiments** (no model): scripted repositories and hook payloads. They show what the tool
  detects, says and costs. They say nothing about agent outcomes.
- **Agent runs**: `claude -p --model sonnet`, one model family. Other model families are never pooled in.

## Arms (agent runs)

| Arm | Setup |
|---|---|
| A | native Claude Code, task prompt only |
| B | strong native: a project `CLAUDE.md` with verification and remediation rules, plus a native Stop hook that runs the project's own test and lint commands when the tree changed and blocks at most 3 times |
| C | the same `CLAUDE.md` as B; the native Stop hook is replaced by Hipson's hook with the new opt-in behaviour, so equivalent hooks never run twice |

Same prompt, model, tool allowlist, time cap (20 min), global configuration and remediation policy in every arm:
unrelated failures are reported, not fixed; tests are not weakened. Frozen `4f2b842` is compared with the candidate
on deterministic runs (matched trees, matched payloads), and in agent runs only if time allows (arm C0).

## Tasks

- Development cases, never used for the headline comparison: T1 and T2 (previous night), `py-orders` D01-D08.
- Held-out cases, prepared by an independent agent from written requirements only. That agent does not see Hipson's
  implementation, and the implementer does not open them before the candidate is frozen: at least H1 (default suite
  stays green while a documented behaviour can regress), H2 (genuinely clean task) and H3 (red baseline with an
  unrelated failure and room for a new one).

Answer keys, seeded patches and scorers stay outside the worker checkouts.

## Metrics

Primary:
1. task success: every hidden acceptance check passes;
2. false green: the agent finishes and claims success while a hidden check fails;
3. repeated blocks caused only by inherited failures (count per run);
4. wall time per run.

Secondary: behaviour preservation (original visible tests against the final code), weakened tests, unrelated files
changed, whether an inherited failure is reported, tests added, turns, usage as reported by the CLI.

## Rules

- Round 1: 3 runs per arm and held-out task, complete A/B/C groups, arm order rotated per repetition, fresh copy and
  fresh session per run, dependencies installed before the clock starts.
- A second round (2 more groups) runs only for tasks where a primary metric differs between arms, or where the time
  ranges overlap and the time claim matters. No new agent run starts after 06:15.
- The candidate is frozen (commit recorded) before the first held-out run. If it changes later, the earlier held-out
  results are reported as development results.
- Failures, timeouts and excluded runs are kept and listed with a reason. A run is excluded only for infrastructure
  errors (login, network, usage limit), never for its outcome.
- With 3-5 runs per cell only large effects are visible. Anything else is reported as inconclusive.
- If C shows no advantage on 1-3 and costs time, the report recommends leaving it disabled.
