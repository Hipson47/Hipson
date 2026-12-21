<div align="center">

# Hipson

**One lead agent. Many workers. One ledger of who did what, with evidence.**

[![CI](https://github.com/Hipson47/Hipson/actions/workflows/ci.yml/badge.svg)](https://github.com/Hipson47/Hipson/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab)
![Runtime dependencies: none](https://img.shields.io/badge/runtime%20deps-none-2ea043)
![Tests: 1225, zero Linux CI skips](https://img.shields.io/badge/tests-1225%20%7C%200%20Linux%20CI%20skips-2ea043)
![Bounded mutation score: 68.66%](https://img.shields.io/badge/bounded%20mutation-68.66%25-yellow)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/Hipson47/Hipson/blob/main/LICENSE)

[Verify a change](#verify-an-agents-change) · [Why](#why-it-exists) · [Built with itself](#built-with-itself) · [How it works](#how-it-works) · [Quick start](#quick-start) · [MCP](#use-it-from-a-lead-agent-mcp) · [Docs](https://github.com/Hipson47/Hipson/blob/main/docs/README.md)

</div>

## Verify an agent's change

`hipson check` runs the checks your project already has, and only the ones the change touches. It covers tests, property-based tests,
types, lint, API contracts, Quint models and Kani proofs. Every result is one of six honest statuses: a missing tool,
a crash or a run that tested nothing is never a pass. `hipson guard` flags weakened tests, assertions and checker
configuration in the diff. `hipson prove` shows that a new test fails on the base revision and passes now.
`hipson enable` adds project-local, reversible Stop/SessionStart hooks for Claude Code and Codex, so the agent
cannot call the work done while a check fails. Hipson makes no model calls and runs no daemon. The ledger and
orchestration below stay optional.

```bash
hipson check --plan          # what would run for this change
hipson check                 # fast | standard (default) | deep
hipson enable --client claude --client codex   # hooks + skill; `hipson disable` undoes it
```

Details, guarantees, measured overhead and limits: [docs/VERIFICATION_ENV.md](https://github.com/Hipson47/Hipson/blob/main/docs/VERIFICATION_ENV.md).

## Lead quick reference

- After context loss: `hipson lead resume`
- What needs attention now: `hipson task now`
- Start with acceptance checks: `hipson task open --project . --title T --objective O --check 'pytest -q' --start`
- Run workers: `hipson task run --task T-0001 --actor codex --role builder --mode rw --scope src -- COMMAND [ARGS...]`
- Acknowledge deliveries: `hipson task ack --assignment A-0001`
- Verify and close (runs the checks): `hipson task close --task T-0001`
- One shot (open, run one worker, verify, close): `hipson task do --title T --check 'pytest -q' --actor codex --scope src -- COMMAND [ARGS...]`
- Ad-hoc verification: `hipson task verify --task T-0001 -- COMMAND [ARGS...]`
- Build, verify, independent review, bounded repair (resumable): `hipson task flow --spec flow.json` ([TASK_LEDGER](https://github.com/Hipson47/Hipson/blob/main/docs/TASK_LEDGER.md#implementation-flow-and-the-review-gate-17))
- Which agent CLIs are installed, logged in and verified: `hipson agent runtimes` ([AGENT_RUNTIMES](https://github.com/Hipson47/Hipson/blob/main/docs/AGENT_RUNTIMES.md))

<table>
<tr>
<td width="44%" align="center">
<img src="https://raw.githubusercontent.com/Hipson47/Hipson/main/.github/readme/demo.webp" width="320" alt="28-second demo: the real ledger prints line by line, an overlapping write claim is refused with exit 75, a dead run's claim is reaped, and the counters 7 tasks, 11 assignments, 48 events and 404 tests land">
</td>
<td width="56%">

**A control plane for the coordination layer, not another agent.**

A lead (for example Claude Code) opens tasks and hands bounded pieces to workers: Codex, Antigravity,
subagents. Every task, assignment, path claim and result lands in one transactional SQLite ledger on your
machine, next to a hash-chained evidence log linked by task id.

- **No silent overlap:** a second writer on the same paths is refused before it starts (`exit 75`).
- **No zombie locks:** a dead run's claims are reaped automatically.
- **Evidence, not confidence:** worker results are process results; only the lead says `done`.
- **Local-first:** no cloud service, zero runtime dependencies, Apache-2.0.

<sub>The film on the left was produced by an agent pipeline (Claude directing and animating, Codex reviewing
frames and running QA) from facts in this repository only. Silent excerpt, 28 s.</sub>

</td>
</tr>
</table>

<div align="center">

<img src="https://raw.githubusercontent.com/Hipson47/Hipson/main/.github/readme/ledger-events.svg" width="100%" alt="Real hipson task events output: a lead opens a task, a Codex builder and a separate reviewer run, the lead verifies and closes it">

<sub>Rendered from the real `hipson task events --json` record of building Hipson's own evidence hardening (task T-0003; long summaries shortened): builder → independent reviewer → builder with fixes → lead verification → done.</sub>

</div>

---

## Why it exists

Agents drift when each one keeps its own notes, its own plan and its own idea of "done". Two writers edit the
same files. A crashed run keeps a lock forever. A worker's "all tests pass" gets taken as proof.

Hipson fixes the coordination layer, not the agents:

- **One source of truth per task.** Status, assignments, path claims and an append-only event log in one SQLite store.
- **No silent overlap.** A writer must claim its paths; an overlapping live claim is refused before the worker starts.
- **No zombie locks.** Runs launched through the wrapper record their owner (process group, boot id, host); when
  that owner is gone, its claims are reaped. Assignments recorded by hand can carry a lease instead.
- **Evidence, not confidence.** Worker results are recorded as process results; only the lead moves a task to `done`.
- **Workers stay workers.** Agents launched by a lead switch to *worker mode*: no own orchestration, no own notes, no commits.

## Built with itself

The task ledger in this repository was built by Claude Code as lead with Codex as builder and reviewer and
Antigravity as a second reviewer; once the ledger existed, the rest of the work ran through it. Numbers from
branch `feat/task-ledger`, 2026-10-25:

| What | Result |
|---|---|
| Work recorded in the ledger | 7 tasks, 11 worker assignments (5 builder, 4 reviewer, 2 explorer), 48 events |
| Independent review rounds | Each code slice reviewed by a fresh read-only Codex run before commit (15 findings); a final whole-branch review by Codex and Antigravity (12 findings, 9 fixed, 3 judged non-issues); one more concurrency bug found by a stress test and fixed with a regression test |
| Test suite | 1,225 tests in 1.8.1 (1,195 in the 1.8.0 RC), up from 404 when the ledger landed. Both `pytest` and the dependency-free `scripts/run_tests.py` run them. CI requires zero skips on Linux and checks a skip allowlist on macOS and Windows. A clean-wheel smoke runs on all three |
| Mutation gate | Four modules (approvals, evidence, redaction, sandbox) have a committed baseline of 68.66% (1,593 / 2,320 killed, at most 727 survivors, 0 without tests, 0 timeouts). The ledger-core gate (`ledger.py`, `task_verification.py`) has a committed baseline of 80.28% (2,744 / 3,418 killed, at most 667 survivors). The 1.8.0 RC ledger-core run passed at 84.03% on Python 3.13 (3,426 / 4,077 killed, 644 survivors, 7 without tests, 0 timeouts). The 1.8.1 release-candidate CI run passed both gates: the four-module gate killed 1,812 of 2,458 (646 survivors, cap 727), and the ledger-core gate killed 3,478 of 4,108 (84.66%, 623 survivors, 0 timeouts). The committed baselines stay at 68.66% and 80.28%. Both gates run on Linux with Python 3.12 in CI |
| Agent e2e | Ten offline missions include false completion, altered tests, stale verification and declared acceptance checks, with reference and broken solutions. Published live Codex baseline (gpt-6.1-sol): 3/3 original missions; new live measurements are lead-run. [docs/AGENT_E2E.md](https://github.com/Hipson47/Hipson/blob/main/docs/AGENT_E2E.md) |
| Static gates | `ruff`, `mypy`, `bandit`, `pip-audit`, `compileall`, wheel build (CI on Python 3.11 and 3.12) |
| Runtime dependencies | none (`dependencies = []`) |

Failure cases that are covered by tests, not just described: two processes racing for the same claim, a worker
whose runner is `SIGKILL`ed while the worker survives (claims stay), a dead process group (claims released),
a worker that ignores `SIGTERM` and its leftover child processes, readers racing writers, twelve concurrent
evidence writers keeping one hash chain, and secrets nested
inside evidence payloads.

## How it works

```mermaid
flowchart LR
  L([Lead<br/><sub>Claude Code</sub>]) -->|task open| T[(Task ledger<br/><sub>SQLite</sub>)]
  L -->|brief + task id| R[hipson task run<br/><sub>worker runner</sub>]
  R -->|assign + owner + claims| T
  R --> W[Worker<br/><sub>Codex · agy · subagent</sub>]
  W -->|report, diff| L
  R -->|finish: exit code, model, report path| T
  L -->|verify, then review → done| T
  T -.->|dead owner| X[reap<br/><sub>release claims</sub>]
```

| Who | Does |
|---|---|
| **Lead** | Plans, opens the task, briefs workers, verifies results itself, closes the task. The only one that sets `done`. |
| **Runner** (`hipson task run`) | Records the assignment with owner and claims, contains the worker tree in a POSIX process group or Windows Job Object, forwards signals, records the result. |
| **Worker** | Does the bounded job in worker mode and returns evidence. Never writes the ledger, never talks to other workers. |
| **Hipson** | Ledger, claims, reaping, evidence chain, MCP tools, and the existing local workflow (scan, packets, verify, audit). |

## Quick start

Requires Git and Python 3.11+; [uv](https://docs.astral.sh/uv/getting-started/installation/)
can install Python for you. Install for your OS, then run `hipson init` from your project.

| OS | Support |
|---|---|
| Linux | Full CLI, ledger, MCP, evidence and native worker runner |
| macOS | Full CLI, ledger, MCP, evidence and native worker runner |
| Windows native | Full CLI, ledger, MCP, evidence and native worker runner |
| Windows WSL2 | Full Linux support |

### Linux

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv tool install --python 3.12 hipson
uv tool update-shell
cd /path/to/your/project
hipson init
```

### macOS

Install Git first (`xcode-select --install` if missing). In Terminal:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv tool install --python 3.12 hipson
uv tool update-shell
cd /path/to/your/project
hipson init
```

The native runner uses Python for process containment; no Bash or GNU utilities are required.

### Windows native (PowerShell)

Install Git for Windows, then install uv:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Reopen PowerShell, then:

```powershell
uv tool install --python 3.12 hipson
uv tool update-shell
$env:Path = "$(uv tool dir --bin);$env:Path"
Set-Location C:\path\to\your\project
hipson init
```

Run workers directly with `hipson task run` (example below). It records the assignment and
process outcome, forwards console interrupts and contains descendants in a Windows Job Object.
No WSL or Bash is needed; only the optional Bash wrapper example and the Linux deep-evaluation harnesses
use them. Per-platform evidence and limits: [docs/PLATFORMS.md](https://github.com/Hipson47/Hipson/blob/main/docs/PLATFORMS.md).

### Windows WSL2

In an administrator PowerShell, install Ubuntu with `wsl --install -d Ubuntu` and restart if prompted.
Open Ubuntu and follow the **Linux** commands above. Keep projects in `~/code`, with the lead client,
Hipson and workers in that same WSL distro.

`hipson init` checks prerequisites, creates or migrates the ledger, registers MCP with Claude Code
and/or Codex found on PATH, and verifies MCP with an initialize/tools-list handshake. It shows the
plan and asks before making changes. Use `--dry-run` to preview, `--yes` for unattended setup,
`--client claude|codex` to select a client (with Claude Code as the lead, `--client claude`), or
`--client none` for the ledger only.
Claude defaults to project scope (`.mcp.json`); `--scope user` selects its user config. Codex uses
`$CODEX_HOME/config.toml` (default `~/.codex/config.toml`). Existing registrations are left alone;
config edits get unique backups first. Restart the lead client after setup, then open your first task below.

### Upgrade from 1.8.0 or 1.7

From 1.8.0 to 1.8.1, run `uv tool upgrade hipson` (or `pip install --upgrade hipson`). The ledger schema stays at 12, so no migration is needed.

From 1.7:

```bash
uv tool upgrade hipson        # or: pip install --upgrade hipson
hipson init --client none     # backs up the ledger and migrates schema 11 to 12
```

Any 1.8 write open of an older ledger backs it up first, to `<ledger>.v<old>-backup-<timestamp>` next to it
(from 1.6 the migration is schema 10 to 12). `hipson init` keeps its own backup too. Delete the backups once
the upgrade has settled; they hold the same task evidence as the ledger.
Hipson 1.7.0 refuses a schema 12 ledger, so upgrade every Hipson that shares it, including other environments
and machines and the installation your MCP client starts; a machine still on 1.7 reports
`ledger.schema_unsupported` until it upgrades. Sync only the closed ledger file, never its `-wal` or `-shm`
files. Restart the lead client after upgrading.
For rollback steps, see the [1.8 release notes](https://github.com/Hipson47/Hipson/blob/main/docs/release-1.8.md#upgrade-from-17).

### Run from a clone instead

On any OS, after installing uv and Git, clone once and run Hipson **from your project directory**:

```text
git clone https://github.com/Hipson47/Hipson.git ~/tools/Hipson
uv sync --project ~/tools/Hipson --python 3.12 --no-dev
cd /path/to/your/project
uv run --project ~/tools/Hipson --no-dev hipson init
```

Use `uv run --project ~/tools/Hipson --no-dev hipson` (an absolute path to the clone) in place of `hipson`
below. For virtualenv activation, MCP registration from a clone, PATH troubleshooting and verification
commands, see [docs/INSTALL.md](https://github.com/Hipson47/Hipson/blob/main/docs/INSTALL.md).

Run a coordination smoke test (the same command syntax works in PowerShell). It needs a Git
repository with at least one commit; the worker only prints a line, so the check is a whitespace check.
Use the task id printed by `task open` in place of `T-0001` when your ledger already has tasks.

```bash
hipson task open --project . --title "Smoke test" --objective "Ledger records a worker and a lead check" --check "git diff --check" --start
hipson task run --task T-0001 --actor codex --role builder --mode rw --scope src/parser -- python -c "print('worker check')"
hipson task now
hipson task ack --assignment A-0001 --note "Read worker outcome and independently checked the change"
hipson task close --task T-0001
hipson task events --task T-0001
```

`--check` declares an acceptance check: a command (split like a shell would, but never run through one)
that the lead runs on the current tree. `review` and `done` need **every** declared check to pass after the
latest worker result, on the same HEAD and working-tree content; any other passing command does not count.
Replace `git diff --check` with the command that actually proves your acceptance criteria, for example
`--check "pytest -q"`, and repeat `--check` for more. `task close` runs the checks that are not yet fresh,
then moves the task to `review` and `done`; if anything blocks (a failing check, an unread result, an open
major finding) it changes nothing and prints the command that clears each blocker. `hipson task checks`
changes the checks later (replacing them needs `--reason`, and workers cannot), `hipson task verify --task T`
without a command runs them all, and `--force --reason` on `task status` stays the audited override.

Agents can request compact board, now, resume and task reads. Compact now and resume suggest ranked
`next_actions`, and coded refusals suggest fix calls where available. Compact reads flag stale tasks,
`task cleanup` checks a project before removal, and task show reports per-task usage by runtime source.
The opt-in `lead` MCP profile gives a lead 14 tools and defaults these reads to compact detail.
See the [1.8 release notes](https://github.com/Hipson47/Hipson/blob/main/docs/release-1.8.md); 1.8.1 fixes are in the
[changelog](https://github.com/Hipson47/Hipson/blob/main/CHANGELOG.md).

To let Hipson drive a coding agent through build, your checks, an independent review of exactly the verified
tree and bounded repairs, see `hipson task flow` in
[docs/AGENT_RUNTIMES.md](https://github.com/Hipson47/Hipson/blob/main/docs/AGENT_RUNTIMES.md#first-workflow).
It works with a single agent: the same runtime can build and, under another actor label, review.

For one bounded job, `task do` does it all in one command: open with checks, run the worker, acknowledge
its result, run the checks and close. If the worker fails or reports partial work, the task stays
`in_progress` for you to inspect.

```bash
hipson task do --title "Fix parser" --check "pytest -q" --actor codex --scope src/parser -- codex exec -s workspace-write "Fix the parser"
```

Use `hipson task now --project .` for pending results, activity ages, blockers, review decisions
and cleanup. After context loss, `hipson lead resume --project .` restores objectives, acceptance,
decisions, failed attempts, findings, verification freshness and Git state in bounded text.
Both use sidecar-free ledger snapshots and refuse stores with a nonempty WAL or rollback journal until the
writable owner checkpoints/closes the store. Git dirty state uses index/stat observations; tracked
content and submodule contents are not inspected. Add `--json` for the full view. Use the assignment id printed by your runner
in place of `A-0001` when acknowledging its result.

Wrap real workers so the ledger fills itself. The brief tells the worker its objective, scope, the
checks the lead will run and the result it must return; review it before launching:

```bash
set -e
TASK=$(hipson task open --project . --title "Add rate limit" --objective "API returns 429 over quota" \
  --check "python -m pytest -q" --start --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
hipson task brief --task "$TASK" --role builder --scope src/api > brief.md
hipson task run --task "$TASK" --actor codex --role builder --mode rw --scope src/api --rollout codex \
  -- codex exec -s workspace-write < brief.md
hipson task now
```

The runner exits with the worker's code, **75** for an assignment refusal, **76** for a project
mismatch, or **64** for invalid arguments. Use `--result-file PATH` to ingest a structured worker
report. The process outcome is recorded even if the report is rejected.

The ledger lives at `$HIPSON_LEDGER` or `~/.config/hipson/ledger.sqlite`
(`$env:USERPROFILE\.config\hipson\ledger.sqlite` on native Windows).
`HIPSON_HOME` and `XDG_CONFIG_HOME` can change its config directory. Details, recovery rules and limits:
[docs/TASK_LEDGER.md](https://github.com/Hipson47/Hipson/blob/main/docs/TASK_LEDGER.md).

## Use it from a lead agent (MCP)

Hipson ships a stdio MCP server; its `initialize` response carries the lead lifecycle as instructions.
Start and recover: `lead.resume`, `task.now`. Read tools: `task.show`, `task.brief`, `task.context`,
`task.events`, `task.activity`, `task.list`, `task.board`, `task.findings`, `task.cleanup`.
Write tools (each requires `approved=true`): `task.open`, `task.status`, `task.checks`, `task.verify`,
`task.close`, `task.ack`, `task.assign`, `task.finish`, `task.event`, `task.reap`, `task.finding_add`,
`task.finding_update`. Workers are launched by `hipson task run`, not through MCP.

```bash
hipson init --client claude
# Or: hipson init --client codex
```

The server only uses the configured ledger, never a caller-supplied database path, and read tools never create
or migrate the store.

## More than the ledger

The ledger sits on top of Hipson's existing local workflow layer:

| Area | Commands |
|---|---|
| Work planning | `hipson work`, `hipson route`, `hipson contract show` |
| Bounded packets for agents | `hipson packet review / exec`, `hipson packet preflight` |
| Acceptance checks and revision-bound verification | `hipson task open --check`, `hipson task checks`, `hipson task verify`, `hipson task close`, `hipson task do` |
| Local verification and evidence | `hipson verify run`, `hipson evidence append / show / verify`, `hipson audit show` |
| Run bundles | `hipson kit review`, `hipson run status / validate / handoff` |
| Memory and sessions | `hipson memory`, `hipson session` |
| Agent integration | `hipson install agents`, `hipson agent bootstrap`, `hipson mcp serve` |
| Optional AI second opinions | `hipson sidecar route / run`, `hipson quality report / eval` (explicit, advisory) |

Deprecated since 1.7 and hidden (removed in 2.0): `autopilot`, `release`, `scheduler`, `chat`, `learn`,
`hermes`; see [docs/DEPRECATIONS.md](https://github.com/Hipson47/Hipson/blob/main/docs/DEPRECATIONS.md).

Full command reference and workflows: [docs/USAGE.md](https://github.com/Hipson47/Hipson/blob/main/docs/USAGE.md). All docs: [docs/README.md](https://github.com/Hipson47/Hipson/blob/main/docs/README.md).

## Safety in short

- **Provider-free by default.** Core commands make no network calls; provider sidecars are explicit and advisory.
- **Repository content is data, not instructions.** Packets are bounded; sensitive files are skipped or summarized.
- **Redaction before persistence.** Evidence, work plans and release claims are redacted recursively, including
  any value under a credential-named key. Ledger text and MCP error messages get pattern-based redaction.
- **Write gates.** Every MCP write needs `approved=true`; invalid arguments are rejected before a database is opened.
- **Honest limits.** Actor names are recorded labels, not authenticated identities. Path claims coordinate
  cooperating agents; they are not filesystem permissions. Worker mode is an instruction, not a sandbox.

Hipson is a **beta coordination tool for cooperating agents**, not a security boundary or an enforced
release gate. A task reaching `done` checks ledger closure, not the truth of its evidence or release readiness.

Keep real provider keys in `~/.config/hipson/agents.env` or your shell, never in git.

## Development

```bash
uv sync --all-extras
uv run ruff check .
uv run mypy src/hipson
uv run bandit -q -r src -c pyproject.toml
uv run python scripts/run_tests.py
uv run python -m pytest -q
uv build
```

CI runs Linux on Python 3.11/3.12 and macOS/Windows on Python 3.12, including installed CLI ledger
commands and MCP initialize/tools-list over stdio. Mutation testing and `pip-audit` run on Linux.
On Linux with `CI` set, both test runners fail on any skip, including pytest collection skips.
The standalone runner reports passed, skipped and failed counts separately. Outside CI,
missing prerequisites produce explicit skips, including the pytest-policy probe when pytest is unavailable.
Wrapper tests resolve the installed CLI
through `HIPSON_BIN`, then `PATH`, then the checkout's `.venv/bin/hipson`
(`.venv\Scripts\hipson.exe` on Windows); missing prerequisites fail Linux CI.
The agent e2e harness stays Linux/WSL2-only; other platforms report explicit skips.
Artifact tests validate every keyword currently used in `schemas/`, including nested array items,
additional properties, references, nullable types, patterns and bounds. Unsupported schema keywords
fail even in unused branches.

Python 3.12 CI also enforces a bounded mutation baseline within a 20-minute step:

```bash
uv run mutmut run --max-children 2
uv run mutmut export-cicd-stats
uv run python scripts/mutation_gate.py
```

The mutated paths are `approvals.py`, `evidence.py`, `redaction.py` and `sandbox.py`; the test selection,
including `tests/test_evidence.py`, is in `pyproject.toml`.

A second gate covers the review/done gates of the ledger core (`ledger.py`, `task_verification.py`) with the
fast, in-process contracts in `tests/test_gate_contracts.py`:

```bash
uv run python scripts/mutation_profile.py ledger-core   # swaps [tool.mutmut]; restore with git checkout
uv run mutmut run --max-children 2
uv run mutmut export-cicd-stats
git checkout -- pyproject.toml
uv run python scripts/mutation_gate.py --section mutation-gate-ledger-core
```

It mutates only lines those contracts execute (`mutate_only_covered_lines`); the CLI, runner and Git paths of the
same modules are exercised by subprocess tests that mutmut cannot attribute. The score is **killed / total**, counting only
test-killed mutants as kills. The gate enforces the committed minimum score and population and caps
survivors, mutants without tests and timeouts. It rejects missing, malformed or incomplete results,
skipped mutants, suspicious outcomes, interruptions and segfaults.

To update `[tool.hipson.mutation-gate]` in `pyproject.toml`, start from a fresh checkout or move `mutants/`
aside, run the three commands above with the recorded mutmut/Python versions, inspect `uv run mutmut results`,
and review changed survivors before editing the baseline counts, minimum score (rounded down to two decimals), date,
versions and elapsed time. Baseline updates require a reviewed diff; the gate never learns a new threshold automatically.
Changes are listed in [CHANGELOG.md](https://github.com/Hipson47/Hipson/blob/main/CHANGELOG.md).

## Project layout

```text
src/hipson/      CLI, ledger, evidence, MCP server, runtime, packaged assets
schemas/         JSON schemas for every artifact kind
tests/           pytest suite (also runnable without pytest)
examples/        agent-run.sh worker wrapper
skills/          Hipson's own agent skills; third-party skills are fetched on demand into skills/external/
docs/            live documentation; docs/archive/ holds historical plans and audits
```

## License

Apache License 2.0. See [LICENSE](https://github.com/Hipson47/Hipson/blob/main/LICENSE).
