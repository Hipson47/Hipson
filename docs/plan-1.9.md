# Plan 1.9: Hipson checks and improves itself

Status: proposal, not started. Base: `main` at `4fbe865` (1.8.1 released). Also covers 1.8.2 (small, first) and
an outline of 2.0 (large, breaking).

## Thesis

Hipson's user is an agent, so its owner cannot find out by hand what works. In 1.8 Hipson learned to talk to
agents well. In 1.9 it learns to produce its own evidence:

1. A fixed benchmark runs real agents through Hipson and says whether a release, a lesson or a routing choice made
   things better or worse.
2. Work mistakes that recur become lead-approved lessons, and a lesson that does not reduce recurrence is retired.
3. Places where Hipson gets in an agent's way are recorded and become a ranked backlog for the owner.
4. Findings and routing decisions carry evidence, so the lead spends repair rounds only on real defects.

Every claim in a 1.9 release note is backed by a benchmark report, not argued. Design of items 2 and 3:
[LEARNING_LOOPS.md](LEARNING_LOOPS.md).

## Baseline (2026-12-05, owner's ledger, hipson 1.8.1)

- **Evaluation.** `scripts/agent_e2e.py` has 10 scenarios (false-green, stale-verify, worker-dies, resume, …) with
  hidden oracles and drivers `fake` and `codex` only (`--driver`, `agent_e2e.py:915`). `scripts/flow_compare.py`
  compares lead procedures with scripted workers ([FLOW_EVAL.md](FLOW_EVAL.md)); it measures what a procedure
  enforces, not how a live model behaves. No suite runs the same tasks on `claude`, `codex` and `agy`, and nothing
  compares two Hipson versions. `hipson quality eval` (`src/hipson/evals.py`) is an unrelated sidecar quality eval.
- **Learning.** The lesson pilot ([LESSON_PILOT.md](LESSON_PILOT.md)) works on fixtures. On the real ledger, 5
  reviewed tasks had a defect that passed checks (9 findings, all now cause-labelled). No cause reaches 3 tasks.
- **Friction.** The lead records `tool-friction` events since 2026-12-05 (a working rule, no code). Coded
  refusals, overrides and timeouts are not counted anywhere.
- **Identity.** Event actors are caller-supplied strings (`add_event`, `ledger.py:1681`). Only lead verifications
  are checked against a recorded lead context (`_lead_verification`, `actor_routing.py:167`). `routed` events are
  written with actor `hipson`.
- **Routing.** `hipson route actor` (1.7) scores actors from a registry and ledger history and records `routed`
  events. It has never been checked against fixed roles on the same tasks.
- **Findings.** Statuses are `open`, `fixed`, `wontfix`, `duplicate`. `update_finding` records a resolution
  event and requires a note only for reopening. A major finding blocks closure until a repair or a lead status
  change; there is no record of whether it was reproduced.
- **Locking.** Status changes build the task view, and with it the project fingerprint, inside the
  `BEGIN IMMEDIATE` write transaction (`ledger.py:1791`), so slow filesystems hold the lock (1.8 known limitation).
- **Usage.** Tokens and elapsed time are recorded per assignment where the runtime reports them and aggregated
  per task on read (1.8).
- **Schema.** Ledger schema 12.

## 1.8.2 (small, ships first)

Each item is independent and small; no ledger schema change.

- **Lesson pilot merged, opt-in**, with evidence grouped by project and cause; scope only narrows a group.
- **`hipson feedback report`** (read-only): `cause` and `tool-friction` events grouped by kind and command,
  with counts, first/last seen, versions and task IDs. Markdown and JSON. Summaries are lead-written and shown
  as untrusted, bounded text.
- **Task token budget, warn only.** `task open --budget-tokens N`; compact reads and `task flow` warn when
  recorded tokens pass it. No enforcement yet.
- **Dismissal notes.** `update_finding` requires a non-empty `resolution_note` for `wontfix` and `duplicate`,
  with a coded refusal and fix on CLI and MCP.

## Ground rules for 1.9

- **Evaluation never gates.** Benchmark and learning outputs inform the owner and the lead; review and done
  gates change only where P1-5 says so.
- **Every quota-using run is approved per run**, bound to the estimate the owner saw.
- **Nothing is promoted automatically.** Lessons, cause texts and routing defaults change only with the owner's
  approval recorded in the ledger.
- **Lead-only writes check the lead context**, the rule `_lead_verification` uses, not just the actor string.
- **No ledger text becomes an instruction.** Only fixed, reviewed texts reach a brief. Worker-written text is
  redacted, bounded and labelled untrusted wherever it is shown.

## Items

Each item ships with tests and, where it changes lead behaviour, a benchmark comparison.

### P0-1 Hipson benchmark

The command is `hipson bench`, to stay clear of `hipson quality eval`. Three slices:

- **P0-1a Move, report and compare.** The harness moves from `scripts/agent_e2e.py` into a `src/hipson/bench/`
  package; the script stays as a thin wrapper. `hipson bench run --suite core --runtime fake` writes a `hipson.bench_report`
  (schema in `schemas/`). Metrics per run: oracle pass, false completion (closed but oracle fails), repair rounds,
  real review findings (oracle-confirmed), lead tool calls, bytes read, coded refusals, tokens, wall clock.
  `hipson bench compare A.json B.json` gives the per-metric difference with the spread over repeats, and says "no
  measurable difference" when the gap is inside the spread.
- **P0-1b Live drivers.** `claude` and `agy` drivers next to the existing `codex` one, each its own slice.
  A live run without approval prints an estimate (tasks × repeats × runtime) and a token derived from its hash,
  then exits. `--approve TOKEN` runs only that exact estimate. The lead passes the token only after the
  owner's yes in chat, and live runs are refused from inside an assignment context, so a worker cannot
  approve itself.
- **P0-1c Suite `core`.** The 10 existing scenarios plus 8–12 coding tasks with hidden oracles (edge cases,
  contract parity, test gaps, multi-file refactors), shaped after past tasks with no project content. Oracles
  live outside the fixture repository and its environment and run in the harness after the task closes.

Acceptance:
- On `fake`, the wrapper's output for all 10 existing scenarios is byte-identical to the old script's.
- `--runtime fake` is deterministic: two runs give byte-identical reports.
- A changed suite, runtime or `--repeat` invalidates an approval token, and a live run inside an assignment
  context is refused (tests); nothing launches without a token.
- With the `fake` driver, a fixture Hipson that skips review shows a false completion rate at least 0.5 higher
  than the real one over 10 scripted runs, and `compare` reports it.
- No oracle file is reachable from the worker's tree or environment (test).
- A committed 1.8.1 baseline report for at least one live runtime, recorded with the owner's approval.

### P0-2 Lesson lifecycle in the ledger

- Reserved event types `lesson_approved` and `lesson_retired`, written only by `hipson lesson approve|retire`.
  Both refuse outside a lead context (no worker role, no assignment, as in `_lead_verification`).
- `task flow` loads the project's active lessons itself; the spec field `lesson` stays for experiments.
- Cause texts for `contract-parity`, `test-gap` and `unverified-assumption`, each reviewed by the owner.
- Active lessons are derived from events per project on each `task flow`; the read is timed on the owner's
  ledger, and if it is slow an events index goes into schema 13 (P1-3).
- Expiry (default: 20 tasks or 60 days) and `hipson lesson report`: cause rate per reviewed task before and after,
  plus repair rounds and tokens per task. It abstains below 10 reviewed tasks on each side and never proposes
  retirement from fewer.
- A lesson can be tried on the benchmark (P0-1) before it is approved for real work.

Acceptance:
- Approval is refused from a free-form event, from another actor, and from inside a worker assignment context
  even with the lead's name (tests).
- Retiring the last lesson makes briefs byte-identical to a project without lessons.
- On a fixture ledger, the report abstains below the sample minimum and proposes retiring a lesson whose cause did
  not drop above it.
- One lesson compared on the benchmark with and without it, report committed.

### P1-3 Tool friction from agents and counters

- Optional `tool_feedback` list in the worker result schema: kind, command and one line, length-capped in the
  schema and redacted with `redact_text`.
- It never appears in reviewer briefs or compact reads, and `feedback report` labels it untrusted.
- Opt-in counters, counts only: coded refusals by `code`, gate overrides, timeouts, reaped assignments.
- `hipson feedback resolve --item … --version X`; friction of the same kind and command after X reopens it.
- Ledger schema 13: the counters table and resolved items.

Acceptance:
- Counters hold no free text (schema test).
- `tool_feedback` is absent from reviewer briefs and compact reads, and secrets in it are redacted (tests).
- A refusal raised 3 times in a fixture flow shows as 3 in the report under its code.
- A resolved item that recurs is shown as reopened.

### P1-4 Routing judged on outcomes

- `hipson bench run --routing recommended|fixed` runs the suite with `route actor` choosing the builder, or with
  a fixed role map, and `compare` reports the difference.
- `route actor` keeps abstaining below `min_sample`; no default changes in 1.9. The comparison uses benchmark
  outcomes, not `routed` events, since those are not authenticated.

Acceptance: a committed comparison report on `fake` and one live runtime; if recommended is not better outside
the spread, the release notes say so.

### P1-5 Finding adjudication

- A finding can carry reproduction evidence: one of the lead's declared checks, or a command the lead writes,
  run in the sandbox on the snapshot. A command written by a reviewer is never executed as is.
- The builder can dispute a finding with evidence; only the lead resolves it (`fixed`, `wontfix` or `duplicate`,
  with a note). A major finding without reproduction still blocks until the lead decides: nothing is dismissed
  automatically.

Acceptance:
- New e2e scenario `false-finding`: a wrong major finding is resolved with one lead decision instead of repair
  rounds, and a real one still blocks.
- A reviewer-supplied command string is never executed (test).
- Reproduced findings count in the benchmark's "real findings" metric.

### P1-6 Fingerprint outside the write lock

- Compute the fingerprint before `BEGIN IMMEDIATE`. Inside the lock, check HEAD and stat the paths the
  fingerprint covered. Any path whose size or mtime changed, or whose mtime is within 2 s of the fingerprint's
  start (timestamp granularity), is re-hashed inside the lock. If anything differs, retry once, then refuse with
  `verify.tree_changed`.
- Residual risk, stated in the docs: an edit that keeps the size and resets the mtime to an older value between
  the two steps passes. Today's in-lock fingerprint catches it; the trade is accepted only if the owner agrees.

Acceptance:
- With an injected slow fingerprint, a second writer is not held for the fingerprint's duration.
- A tree edited between the fingerprint and the lock is refused, including a same-size edit inside the 2 s
  window (tests). The existing gate tests pass unchanged.

### P2-6 Compact default

MCP `task.board`, `task.now`, `task.show` and `lead.resume`, and the matching CLI `--json` output, default to
`compact`. `--detail full` / `detail: "full"` keeps the old shape; CLI text output is unchanged. Golden-output
tests for both defaults, and a changelog and MCP-instructions notice.

### P2-7 Safe retries for lead writes

Idempotency keys on lead writes (`task open`, `status`, `event`, `finding`) so a call retried after a timeout is
not recorded twice. Ledger schema 14. Noted as the next agent-facing gap in the 1.8 plan.

## Order and release

1. P0-1a first: everything else in 1.9 is judged with it. P0-1b and P0-1c follow in parallel worktrees.
2. P0-2 (events only, no migration) in parallel with P0-1b/c.
3. `ledger.py` write paths, one after another: P1-3 (schema 13), then P1-6 (locking), then P2-7 (schema 14),
   with a migration test from 12 to 14.
4. P1-4 and P1-5 after P0-1c.
5. P2-6 last, once the other read shapes are final.

1.9.0 ships when P0 and P1 are done and the 1.8.1 baseline is re-measured on 1.9. Each slice runs as a Hipson task
with declared checks and an independent review. Slices that change gates or locking (P1-5, P1-6), lead-only
writes (P0-2) or MCP exposure also get a security review.

## Not in 1.9

- Changes to review/done gate semantics beyond P1-5's recorded adjudication.
- Automatic lessons, automatic routing defaults, generated cause texts.
- Paid APIs or cloud services; live runs use the owner's existing agent subscriptions.
- A human dashboard.

## 2.0 outline: Hipson runs the work, not only records it

Large and breaking; each theme gets its own plan after 1.9 data is in.

- **Task plans.** A goal splits into tasks with dependencies. Hipson orders them, gives parallel writers their own
  worktrees, and adds an integration step with contracts for shared interfaces (roadmap "delegation contracts").
- **Night mode.** A queue of tasks under one budget that stops on a blocker, writes the ANCHOR and a morning
  report itself.
- **Enforced budgets** for a whole plan: tokens, time and repair rounds.
- **Authenticated actors.** Workers get a per-assignment credential, so lead-only writes stop depending on
  context checks.
- **A smaller core.** Remove the commands deprecated in 1.7 (`autopilot`, `release claim`, `scheduler`, `chat`,
  `learn`, `hermes`), a versioned API v2, and the lead MCP profile as the default.
- **Lessons across projects**, each transfer approved by the owner and checked on the benchmark.

Not planned for 2.0 either: free-form agent swarms instead of the ledger, and automatic promotion of
retrospectives into instructions or skills.
