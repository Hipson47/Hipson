# Changelog

## Unreleased

- **Lesson pilot (off by default).** A flow spec may carry an approved `lesson` that adds one fixed line to matching
  builder briefs. `scripts/lesson_pilot.py` runs the learning loop offline; see [docs/LESSON_PILOT.md](docs/LESSON_PILOT.md).

## 1.8.1 - 2026-11-23

A stabilization release from the first real project built with 1.8.0 and an overnight hardening run.
The ledger schema stays at 12. The one contract change is additive: a change observation may carry an
`ignored` count group and `ignored` path attribution, both in `schemas/task.schema.json`. Hipson 1.8.0
reads 1.8.1 ledgers (same schema 12); only strict validation against the 1.8.0 task schema rejects
observations that contain ignored paths.

### Fixes

- **Flow protected-path check fails closed.** The flow records the SHA-256 of each builder's protected-path
  baseline in the ledger; a baseline file that is missing or changed, or a forged `.clean` marker, no
  longer reads as "nothing changed" and stops the flow with `needs_lead`.
- **Pre-migration backups are atomic.** The copy is written to a hidden
  `.<ledger>.v<old>-backup-<ts>-<pid>-<thread>.partial` file and gets its backup name only when complete.
  Before, a writer killed mid-copy left an empty or hot-journal file under a real backup name
  (40 of 40 kills reproduced it), which the rollback steps would have restored.
- **Git-ignored outputs are no longer flagged as out-of-scope writes.** Change observation lists
  them as `ignored` instead of raising a major finding that stopped the flow. Examples are
  Playwright reports, screenshots and test results written by a declared check. The check uses
  only in-tree `.gitignore` files, isolated from the repository's Git directory and global
  excludes. It never applies to read-only assignments, sensitive or redacted paths, incomplete
  snapshots, runs that changed a `.gitignore`, or paths that could run later: executable files and links,
  agent, editor, hook and CI configuration (`.claude/`, `.vscode/`, `.husky/`, `.github/`, `.mcp.json`,
  `conftest.py` and similar), script and binary types (`.sh`, `.ps1`, `.bat`, `.exe`, ...), and files
  tracked in `HEAD` that happen to match an ignore pattern.
- **Native Codex runs record the model.** `hipson agent exec --runtime codex` now reads the model
  from the run's own rollout file into the meta file's `models`.
- **Worker results, findings and event summaries mask secret-named environment variables, as worker
  activity does.** Before, only pattern redaction applied, so an incomplete private-key block (a cut-off
  read) or the value of a secret-named environment variable (`*_TOKEN`, `*_API_KEY`, `*_PASSWORD`,
  ...) in a worker result, a finding or a resolution note was written to the ledger as is. That
  includes the event summaries that quote them. Values shorter than 8 characters are not treated as
  secrets, and neither are path values (activity masks those too): names ending in `_FILE`, `_DIR`, `_DIRECTORY` or `_PATH`, or
  values that are existing absolute paths (`GOOGLE_APPLICATION_CREDENTIALS`). The values come from the
  environment of the process that records (the CLI, the MCP server or the worker supervisor). Records written
  before 1.8.1 are not rewritten.
- **A busy ledger no longer kills or loses a worker.** When another process held the ledger write lock past
  SQLite's 10-second busy timeout (for example a lead opening or closing a task on a large project on a slow
  filesystem: 10-13 s to fingerprint 421 files on `/mnt/c` under WSL), the supervisor treated the failed
  activity heartbeat as a launch failure, stopped the worker with SIGTERM and recorded `failed`
  (`run.launch_failed: database is locked`), and a busy final record left the assignment active. Activity
  heartbeats now skip a busy ledger, and the final result record makes up to six attempts. Other end-of-run
  records (the change observation, the reviewed-tree record) still report a busy ledger and are completed
  by `hipson task reap`. Holding the lock while fingerprinting remains a known limitation.
- **Permission denials say what was denied.** A `permission_denied` runtime failure quotes the
  redacted denial line. For Antigravity it also explains that headless mode auto-denies commands
  outside its allow list.

### Text output

- Done and cancelled tasks no longer show a stale-check count in compact text.
- Usage prints as one readable line in compact and full task text, instead of indented JSON.
  JSON output is unchanged.
- Reviewer runs get a rule to list only defects, risks or open decisions as findings. Confirmations
  that something works belong in the summary.

## 1.8.0 - 2026-11-22

See the measurements and upgrade instructions in the [release notes](docs/release-1.8.md).

### Agent-facing reads and actions

- CLI and MCP now offer compact board, now, resume, and task reads with versioned, bounded JSON
  that marks worker evidence and offers executable list continuations with resolved project paths.
  Task show can page verification, assignment, finding, or event records in 64,000-byte JSON section
  pages in every output mode, with up to 20 files per verification record. Section pages identify
  invalid verification records and sections unavailable on older schemas. Compact resume text
  includes result and finding IDs, project counts, and truncation details. The CLI and full MCP profile
  default to full detail in 1.8 and move to compact detail in 1.9.
- Compact task now and lead resume suggest up to ten ranked next actions with executable MCP
  arguments and CLI commands. The views suggest direct acknowledgment when they show the complete
  result summary and the assignment has no extra activity or journal.
- Opt in to the 14-tool lead MCP profile with `hipson mcp serve --stdio --profile lead` or
  register it with `hipson init --mcp-profile lead`. It defaults board, now, resume and task show
  to compact detail and returns a coded refusal for known tools outside the profile.
  The full tool profile remains the default in 1.8.

### Refusals and cleanup

- Ledger refusals expose stable codes and can suggest fix calls. MCP appends an
  `error_schema: 1` JSON item beside the human message, and CLI `--json` writes the same
  object to stderr. CLI text shows a `fix:` line for each suggested call.
- Lifecycle refusals suggest recovery calls for blocked gates, mismatched flow specs and runner
  setup. Acknowledgment records an explicit actor when supplied, and timed-out checks suggest
  a retry with twice the per-check timeout up to the supported maximum.
- Compact task reads flag stale open or in-progress tasks after seven days of ledger inactivity.
  Compact now and resume accept a custom threshold and suggest inspecting each stale task.
  Read-only task cleanup reports tasks, assignments and claims before a project or worktree is
  removed. It refuses with `cleanup.tasks_open` when unfinished work remains, counts omitted
  records and reserves room for close and cancel templates.

### Usage and ledger upgrade

- Record runtime-reported tokens and ledger elapsed time per assignment in schema 12. Full and compact
  task show and the assignments section report attempts by role, repair rounds, token totals per
  runtime source and missing-usage reasons. Native probes and flow comparisons include the usage evidence;
  the live probes of 2026-11-22 recorded runtime-reported usage on Codex, Antigravity and Claude Code.
  New flow comparison reports group arm totals by runtime source.
- Any write open of an older ledger backs it up next to the ledger
  (`<ledger>.v<old>-backup-<timestamp>`) before migrating. `hipson init` also keeps its own backup.
  Hipson 1.7.0 refuses a v12 ledger, so upgrade every Hipson that shares a ledger together.

### Runtime and review fixes

- Antigravity gives rate-limit and login evidence priority over model rejection and reports a bounded, redacted
  model diagnostic from the CLI's error channels. A private temporary settings file preserves user allow rules
  when granting declared checks to builders. Flow review briefs include bounded, redacted contents of new
  in-scope text files and report any unexamined paths after the 200-file limit. Resolution notes identify the
  accepted re-review and record which finding fields the flow compared.
- Review snapshots accept new editable-install metadata and a top-level virtual environment from reviewer tooling,
  record the tolerated files, and name unexpected additions. Required reviewers need `--result-file` before launch.

## 1.7.0 - 2026-11-19

Release notes: [docs/release-1.7.md](docs/release-1.7.md). Upgrading from 1.6: `hipson init` migrates the
ledger to schema 11 after a backup; 1.6 cannot open it afterwards.

- Fix: `hipson init --client claude` on a machine where Claude Code had never run reported "Configuration
  changed since planning" although the registration succeeded: `claude mcp add` creates Claude Code's own
  `~/.claude.json` on its first run. A user config that was absent when planned may now be created by that
  step; one that existed is still guarded against concurrent edits.
- Cross-platform: `scripts/platform_smoke.py` replaces the Bash-only platform smoke (the `.sh` file stays as a
  wrapper) and runs in CI on Linux, macOS and Windows from a clean wheel install, in a work directory with a
  space and non-ASCII characters: ledger lifecycle, `task run` claims, refusal, hard-kill and reap, `task do`,
  `task flow` with a snapshot review, MCP stdio and `agent runtimes`.
- `hipson agent runtimes` reports each runtime's execution context (`native`, `batch-shim`, `wsl-forwarded`);
  `agent exec` runs npm-style Windows `.cmd` launchers as their interpreter and script (no cmd.exe), other
  launchers through `batch_command` (refusing arguments cmd.exe cannot carry), and refuses WSL-forwarding launchers (Windows and WSL keep separate logins, configuration and paths). Runtime output
  is decoded as UTF-8; Codex config values are passed unquoted. See [docs/PLATFORMS.md](docs/PLATFORMS.md).
- Immutable review snapshots: a reviewer now reads a private, read-only copy of the exact candidate lead
  verification accepted (a Git checkout of the base commit through alternates, with every covered modified and
  untracked file copied from the bytes the fingerprint hashes). `task run --role reviewer` snapshots by default
  (`--snapshot DIR` takes the flow's prepared copy, `--live-tree` opts out; when no snapshot can be made, a task without required review
  falls back to the live tree with a warning, a required one refuses), re-hashes it when the reviewer starts
  and ends, and records `source=snapshot`; a required review of the live tree, or of a snapshot that changed,
  never qualifies. The flow builds the reviewer's diff from the same copy and refuses to review a tree that is not
  the verified one. Snapshots are removed when the reviewer ends and swept after an interruption.
- `task flow` protects acceptance and runtime configuration: check-named paths outside the builder's scope,
  `.claude`, `.codex`, `.agents`, `.gemini`, `.mcp.json`, `CLAUDE.md`, `AGENTS.md`, `GEMINI.md` and the spec's new
  `protected` list (for tests inside the scope). A builder that changes one, even inside its scope, stops the flow
  with `needs_lead` before verification or review.
- `hipson agent exec` hardening: runtime state files (schema, result, meta) are never written through a symlink;
  `--continue-session` uses only regular meta files whose assignment passed in the ledger for the same task and
  role, and identifies the project by `HIPSON_PROJECT` (stable across review snapshots); a launch `OSError` is a
  `provider_error` with meta; an Antigravity prompt over 100,000 bytes, or a batch-script `agy` on Windows, is refused before launch (argv); controlled
  Claude refuses projects with `.claude/settings*.json` (`--setting-sources project` would load them); a runtime
  whose status command reports logged out is refused before launch (`auth_required`).
- `hipson init` lists the agent CLIs found on PATH (`checks.runtimes`) and ends with `hipson agent runtimes` and
  `hipson task flow --spec flow.json --check`.
- `hipson task flow --spec flow.json [--resume T] [--retry]`: one deterministic implementation workflow over the
  ledger: builder, lead verification of the declared checks, an independent read-only reviewer, at most
  `max_repairs` (default 2) evidence-driven repairs, resolution of review findings after a clean re-review, and
  close (to `review` by default, leaving final acceptance to the lead). Every decision is derived from the
  ledger, so a resume reconciles instead of repeating; the spec digest and declared checks are locked; stops are
  machine-readable states with exit codes (`schemas/task-flow.schema.json`, `hipson.task_flow_result`).
- Review gate: `task open --require-review` (MCP `require_review`) sets `review_policy: required` at open (ledger
  schema v11, reserved `review_policy` and `flow` events). `done` then needs a passed, read-only, structured
  review by a label other than the lead and every builder, assigned after the latest builder and the accepted
  verification. Shown as `review` in `task show` and the JSON views.
- Fix: with `TMPDIR` inside the project, `task run --observe` attributed the runner's own progress file to the
  worker as an out-of-scope change, blocking `done` for correct work.
- `hipson agent runtimes` / `hipson agent exec`: evidence-backed inventory of Claude Code, Codex and Antigravity
  and a native-first worker adapter for `task run` / `task flow` ([docs/AGENT_RUNTIMES.md](docs/AGENT_RUNTIMES.md)).
- Workers can no longer acknowledge results, update findings or change task status: `task ack`, `task finding
  update` and `task status` (CLI and MCP) refuse a known worker context, like `task checks/verify/close`.
- `task run` keeps its progress files in `.<ledger file>.runs/` beside the ledger instead of `TMPDIR`, so they never
  enter a fingerprint, an observation or a checkpoint.
- `task run` records the tree a reviewer saw (reserved `reviewed` event). Upgrade note: `flow`, `review_policy`
  and `reviewed` are now reserved event types; custom `task event --type` calls using them are refused.
- Fix: `task board` (and MCP `task.board`) no longer fingerprints the project of every task in history; a
  finished task is skipped unless an assignment is live or unacknowledged, and one board or lead snapshot
  fingerprints each project folder once. A project outside Git is walked for at most 20,000 paths or 20 s and
  then fails closed with an actionable error. One old task on a 226k-file folder under `/mnt/c` hung the board.
- Opt-in change observation for `task run` / `task do` (`--observe`, or `observe_changes` in project policy):
  a bounded pre-run snapshot of the project tree (path, size, mtime, content hash; never contents) is compared
  after every exit path, including `task reap`. Changes are classified against the assignment's scope and mode
  (`in_scope`, `out_of_scope`, `unattributed` for paths claimed by overlapping writers); out-of-scope changes
  and any write by a read-only assignment raise one major finding per kind, and a capped observation is
  `incomplete`, never clean. Ledger schema v8 adds `assignments.changes` and the reserved `observed` event;
  shown in `task show`, `task now`, `lead resume` and the MCP JSON ([docs/TASK_LEDGER.md](docs/TASK_LEDGER.md)).
- Opt-in worker environment allowlist: `task run` / `task do --env minimal` (or `worker_env` in project policy)
  passes workers only login, locale, proxy, CA-bundle, Windows/WSL and agent-home variables plus every
  `HIPSON_*`; credentials in variables need `--env-allow NAME` or `worker_env_allow`. The default stays
  `inherit`, and lead verification always inherits. The assignment records the mode and variable names,
  never values (ledger schema v9 adds `assignments.environment`).
- Actor routing recommendation: `hipson route actor --needs TAGS [--role] [--mode] [--task T] --json` (and MCP
  `route.actor`) ranks the actors in your registry (`~/.config/hipson/actors.json`; `--print-example` gives a
  neutral one, Hipson ships no vendor ranking) by per-capability priors corrected by ledger history once it
  reaches `min_sample`, with hard rejections and reasons (missing capability, role/mode, sensitivity,
  unavailable, a reviewer from the builder's vendor). Recommendation only, deterministic, recorded as a
  `routed` event with `--task`. Capability tags on work: `task open` / `task do` / `task run --needs`
  (ledger schema v10 adds `tasks.needs` and `assignments.needs`); output schema `schemas/actor-route.schema.json`.
- Opt-in pre-run checkpoints for rw assignments: `task run` / `task do --checkpoint` copies the claimed scope
  into private state beside the ledger after the claim and before launch (bounded by `--checkpoint-max-files` /
  `--checkpoint-max-bytes`; an oversize or link-traversing scope is refused before any assignment). `hipson task
  restore --assignment A` is a dry run listing what would be restored, re-created and deleted; `--apply`
  restores the scope exactly (content, permissions, mtimes, links) and verifies it, never touches anything
  outside the scope, sensitive files or excluded directories, never writes through links, and is refused while
  the assignment or an overlapping write claim is live. `checkpointed` / `restored` events record counts;
  `hipson task checkpoints [--prune]` lists and applies the retention policy (terminal tasks, older than 14 days).
- Write claims now conflict case-insensitively on Windows and macOS (`SRC/x` and `src` are the same files on
  their default filesystems); Linux keeps case-sensitive claims.

- Deprecate and hide `autopilot`, `release`, `scheduler`, `chat`, `learn` and `hermes`: absent from
  `hipson --help`, the quick reference and the agent contract, still callable with a stderr warning,
  removed in 2.0 ([docs/DEPRECATIONS.md](docs/DEPRECATIONS.md)). MCP no longer offers `release.claim`.
- The agent contract and bootstrap lead with the ledger lifecycle (`lead_task_ledger` workflow, first
  command `hipson lead resume`, default policy workflow `lead_task_ledger`); `AGENTS.md` and the
  packaged Codex instructions point at the ledger instead of the Hermes bridge.
- Fix `hipson init` refusing a ledger at any schema the `Ledger` already migrates: setup accepted only
  v1-v3 and the current version, so every store written by an earlier release (v4-v9, for example a v6
  ledger from 1.5.0) stopped setup with "Unsupported task ledger schema; setup has made no changes."
  while every other command worked. Both guards now read one `ledger.SUPPORTED_SCHEMA_VERSIONS`, and the
  refusal names the version it found and the one this build expects.
- Fix `task verify`, `task close` and `task do` in projects with a top-level module named like the standard
  library (e.g. `json.py`): the supervisors Hipson spawns in the project directory now run with `python -P`.
- A `task close` refusal for a check that ran out of time names the per-check timeout and `--timeout`.
- Worker briefs show a readable gate summary (one line per acceptance check) instead of raw verification
  JSON; CLI JSON and MCP keep the full `verification` field and add `verification_summary`.
- Fix the kept workflow primitives from the 1.6 stabilization review ([docs/STABILIZATION-1.6.md](docs/archive/STABILIZATION-1.6.md)):
  evidence and audit gates derive from the work's own command results and the human decision (a bare
  `status: passed`, another work's verification or an old quality report no longer pass); `run status` is
  blocked after a failed packet preflight and recommends only supported commands; `kit review` (and resume)
  applies the project policy's `denied_paths` and approvals and enforces packet preflight before a sidecar;
  resume records a changed decision; legacy `verify run` contains the process tree, keeps timeout output and
  accepts quoted shell characters as data; verification profiles never start dev servers; work plans record
  absolute packet paths; session readers are read-only and message bodies bounded; clearer packet/scan errors;
  evals keep hidden and absolute paths; provider doctor needs a configured provider and agent.
- Setup: config writes keep a concurrent editor save (rename-aside compare, no-clobber install, an interrupted
  write is reported instead of a missing config); `install agents` / `install codex` use the same locked
  atomic write; the Claude registration records `HIPSON_LEDGER`, `HIPSON_HOME` and `XDG_CONFIG_HOME`
  overrides; sidecar packets cannot close their `<packet>` frame.

## 1.6.0 - 2026-10-27

Release notes: [docs/release-1.6.md](docs/release-1.6.md).

- Declare acceptance checks per task (`task open --check`, `task checks`, MCP `checks` / `task.checks`):
  argv lists without a shell, audited `checks_set` events, reason required to replace, refused in worker
  contexts. With checks declared, review/done need the latest lead verification of each check to pass fresh;
  ledger schema v7 adds `tasks.checks`.
- Add `task close` / MCP `task.close` (verify pending checks or one command, then review and done; a refusal
  changes nothing and names each blocker's fix) and `task do` (open, run one worker, acknowledge, verify,
  close). `task verify` without a command runs all declared checks; `task open --start`.
- Cold-start fixes: executable INSTALL first task, clone route bound to the target project, auto-mode init
  no longer blocked by a Codex registration for another project, warnings for repositories without commits,
  MCP package version and lifecycle instructions, next-command hints in refusals, resume classification of
  unstructured passed workers, `CLAUDE.md`, lead-neutral wording.
- Agent e2e scenario `checks-close` with a check-weakening broken solution.

## 1.5.0 - 2026-10-27

Release notes: [docs/release-1.5.md](docs/release-1.5.md).

- Require fresh passing lead-run verification for `review` and `done`, bound to full HEAD,
  raw working-tree/untracked content and the latest builder finish. Add `task verify`
  and approved MCP `task.verify` with shell-free contained execution, timeouts, timing, redacted
  bounded output and immutable v6 ledger evidence. Explicit force reasons preserve exceptions.
- Keep verification bound to its pre-command candidate; new non-cache untracked files require a rerun.
  Report changed paths with before/after content hashes;
  a newer failed verification cannot reuse an older pass.
- Preserve verification freshness when staging identical covered content, including untracked source.
  Keep index metadata diagnostic; content edits and HEAD movement still invalidate verification.
- Reject CLI/MCP verification in known worker contexts and retain actor/context provenance;
  only evidence attributed to the task lead satisfies closure. Recheck the final status snapshot
  inside the transaction and roll back status and events if freshness changed.
- Exclude known untracked tool caches even without Git ignore rules, so failed-check bytecode
  cannot stale a later passing verification. Keep tracked files and non-cache source covered;
  `build/` and `target/` require Git ignore rules to exclude their untracked contents.
- Preserve Git's built-in text/EOL normalization for clean-checkout detection while disabling
  configured filter helpers; verification freshness still covers raw bytes. Compare lead-resume
  index timestamps at Git for Windows' whole-second precision. Make bytecode fixtures explicit
  and freeze activity ages for CLI/MCP equality checks on slower runners.
- Rehash tracked content independently of Git's stat cache, with a deterministic same-size/restored-mtime
  regression and a newer index. Bound raw reads to 16 MiB per file and 128 MiB per snapshot, recording
  metadata fallback paths and limits in verification evidence; partial coverage requires an audited
  force reason to close. Validate fallback states against the published schema. Preserve clean CRLF
  detection and helper isolation.
- Show verification freshness in task/lead views and reviewer briefs. Add offline false-green,
  altered-tests and stale-verification missions with reference and broken solutions; retain
  executable README and platform smoke lifecycles with an explicit verification step.
- Bind the stale-verification oracle to the scenario task and ordered pass/change/refusal/rerun/closure;
  normalize parent CLI options, reject cross-task decoys and keep future evidence out of historical closure checks.

## 1.4.0 - 2026-10-27

Release notes: [docs/release-1.4.md](docs/release-1.4.md).

- Judge worker-death, busy-lead and resume agent missions by preserved evidence, acknowledgement,
  verified repairs and held-scope safety. Report command choices, resume/now usage and lookups as
  metrics. Add a lead quick reference to CLI/task help, README and task-ledger documentation.
- Add read-only `task now` / MCP `task.now` for pending deliveries, blockers, active-worker
  activity ages, review decisions and terminal cleanup, with project-local full commit SHAs and subjects.
  Add deterministic `lead resume` / MCP `lead.resume` for context recovery: objectives, acceptance,
  decisions, failures, findings, verification revision freshness and project Git state. Text is bounded
  to 4,096 UTF-8 bytes with untrusted evidence boundaries and explicit omissions. Open work comes
  first; terminal tasks collapse to a count with cleanup IDs (`--all` / MCP `all: true` expands them).
  `--all --json` retains the full view. Pre-v5 finished assignments and deliveries predating task closure
  require no acknowledgment; deliveries arriving after closure remain pending in default views.
  Add an offline resume mission with reference and broken solutions for acknowledgement, live-scope
  preservation and finding repair.
- Harden lead views against Git clean/process filters and SQLite sidecar writes: use Git index/stat
  observations and in-memory ledger snapshots, refusing WAL/journal states until their writable owner
  completes recovery and checkpoints/closes. Reserve text space for atomic pending-result, severe-finding
  and held-scope records before descriptions. Cover both helper types, CLI/MCP filesystem preservation,
  late deliveries and the executable README quick start; acknowledge results in the platform smoke lifecycle.
- Record bounded, redacted assignment activity and progress-file observations in `task run`,
  with exit journals for missing/rejected results and unknown-outcome journals after owner death.
  Activity never releases claims. Add `task activity` and explicit `task ack` (also MCP tools);
  unacknowledged deliveries remain visible on board/context and block `done` unless overridden.
  Migrate ledgers transactionally to v5; add offline worker-death and busy-lead agent scenarios.
- Suppress UTF-16/binary activity observations before redaction, mask overlapping environment
  credentials longest-first, and drain final progress through the observed EOF in bounded batches
  so fast-exiting workers retain their actual final observations and failure-journal tail.

## 1.3.0 - 2026-10-27

Release notes: [docs/release-1.3.md](docs/release-1.3.md).

- Replace the progress-template `hipson init` with consent-gated lead setup on Linux, macOS and
  Windows: check prerequisites, initialize/migrate the task ledger, register Claude Code and/or Codex
  MCP idempotently, verify initialize/tools-list, and print first-task commands. Add exact dry-run
  plans, JSON reports, unique backups, byte-preserving Codex config appends and Windows `.cmd`
  handling. Offline fake-client tests run in both test runners on every CI OS; platform smoke
  previews setup without editing client config.
- Match existing init MCP registrations by scope, resolved executable and full project-bound arguments.
  Plan consent-gated Claude project overrides for conflicting user entries; stop before writes for
  conflicting target/higher-scope Claude entries and Codex tables, including disabled entries.
- Keep init conflict paths readable with literal Windows backslashes, and reject unsupported
  platforms before platform-dependent executable discovery.
- Make init planning file-only, independent of Claude's human-readable discovery responses.
  Serialize config transactions with OS locks, identity/hash checks, private exclusive backups,
  atomic Codex replacement and recovery of failing actions. Inspect Codex project layers and
  effective environment/tool filters before success; stop client/MCP processes remaining in their
  POSIX process group or Windows Job on timeout or interruption. Detached POSIX descendants are
  outside this cleanup guarantee. Add offline regressions
  for concurrency, partial writes, backup permissions, overrides and descendant cleanup.
- Fix native Windows init snapshot checks when path and descriptor stats report different
  meanings for `st_ctime_ns`. Retain full before/after checks within each stat API, file
  identity checks and content hashes; test timestamp-preserving edits and replacements.
- Preserve Claude config changes with unknown ownership after registration failures, timeout or
  interruption; retain backups and report manual recovery steps. Bind new Codex registrations to
  the absolute CLI ledger, verify with Codex's forwarded environment and server working directory,
  reject missing working directories, and detect Claude's per-project Hipson disablement.
- Add `hipson task run`: a stdlib worker runner for Linux, macOS and native Windows with
  project binding, owner identity, atomic claims, signal forwarding, structured-result fallback,
  and Codex rollout facts. POSIX process groups preserve orphan claims; Windows inherits guardian
  Job membership during worker creation and kills the entire tree on runner death. Native runner tests
  run in the existing Ubuntu/macOS/Windows CI matrix; platform smoke includes runner checks.
- Report Windows console signal delivery errors while preserving Job cleanup. Correct native
  runner tests for JSON path escaping, venv launcher PIDs and CPython's deferred SIGBREAK
  dispatch during long sleeps; require the worker to record the exact forwarded signal.
- Isolate group-leading POSIX runners through a private supervisor, preserving caller-group
  siblings. Track detached descendants with Linux subreaping and macOS process snapshots;
  Linux orphan recovery also checks inherited worker identity markers. Reject oversized or
  parser-limit result files while recording the worker's original process outcome.

## 1.2.1 - 2026-10-26

- **PyPI release workflow**: `.github/workflows/release.yml` publishes version tags through PyPI
  Trusted Publishing (no stored token) after checking that the tag matches the package version,
  `twine check --strict` and a wheel smoke test; maintainer setup in `docs/RELEASING.md`.
- **Package metadata**: current description, keywords and project URLs; README links and images are
  absolute so the PyPI page renders them.

## 1.2.0 - 2026-10-26

Release notes: [docs/release-1.2.md](docs/release-1.2.md).

- **External audit 2026-10-26**
  - Refuse `done` with active assignments, claims, or open blocking/major findings
    in CLI and MCP. Require a reason for an audited force override and record
    remaining minor/info findings on closure.
    Atomically reopen done tasks when severe findings are added or reopened,
    including reviewer-result ingestion, with a finding-linked `reopened` event.
  - Keep verified live owners' claims beyond lease expiry; retain lease recovery
    for owner-less and unverifiable assignments.
  - Bind the Bash wrapper to the task project before assignment, with exit 76 for
    mismatches and an explicit recorded `--allow-project-mismatch` escape hatch.
    Scrub inherited Git overrides during discovery and check actual cwd containment.
  - Redact actor/lead labels, refs and other ledger metadata before persistence
    and mask legacy text on reads without rewriting stored evidence.
  - Check git arguments for branch mutations, output writes and helper execution;
    create installer backups exclusively so same-second saves cannot overwrite.
    Harden allowlisted Git execution against implicit diff/textconv, pager and
    filesystem-monitor helpers; require the executor guarantee for read-only grants.
  - Clarify beta coordination limits and the four-module mutation scope.

- **Cross-platform installation**
  - Support macOS CLI, ledger, MCP, evidence and the Bash worker wrapper, including
    Python session/UUID fallbacks, BSD utilities and boot-session identity.
  - Support native Windows CLI, ledger, MCP and evidence with lease-based worker
    recovery. Query PID liveness through read-only Windows process handles; never
    call `os.kill(pid, 0)` on Windows. Keep PID namespaces Linux-only.
  - Use UTF-8 CLI/MCP stdio with LF responses and portable relative paths.
    Add macOS/Windows Python 3.12 CI, real CLI/ledger/MCP smoke and platform regressions;
    retain Ubuntu mutation/audit gates and Linux CI's zero-skip policy.
  - Write generated packets/reports with UTF-8 LF bytes, close session connections after
    failed initialization and test-created SQLite connections deterministically, and resolve
    native CLI executables for MCP tests. Enforce exact macOS/Windows CI skip allowlists.
  - Add per-OS global/clone quick starts and Claude Code MCP registration in
    README and `docs/INSTALL.md`; recommend WSL2 for Windows worker execution.

- Add an opt-in agent e2e harness with Codex and offline fake drivers, parser
  lead-flow/conflict/recovery missions, state/event oracles, and friction reports.
  Isolate HOME and login-shell PATH; report recorder bypasses as invalid
  measurements outside agent pass rates. Make `agent-run.sh --help` exit 0.
  Clean surviving worker groups after runner exit; avoid bypass errors for skipped
  shell branches; reject deleted parser files and builders claiming unrelated
  scopes. Filter inherited credentials, redact retained logs/reports, and support
  offline replay of saved observations with current oracles.

- **Task ledger and recovery**
  - Let findings resolve through another task's assignment in CLI and MCP; record
    the fixing assignment and task together in resolution events while preserving
    same-task resolution and source-assignment validation.
  - Record the launcher's PID namespace and skip PID/group liveness probes across
    namespaces. Add transactional v3→v4 migration and CLI/MCP/schema support;
    legacy rows keep their prior behavior and leases remain available for recovery.
  - Generate bounded worker briefs and running-worker context from the ledger
    through read-only CLI commands and MCP tools (S5a-2), including findings,
    failed approaches, worker rules, and the structured return contract. Let
    agent-run ingest result files with a fallback that preserves process outcomes
    when worker evidence is invalid.
    Separate findings and assignment summaries from trusted brief instructions
    with an explicit evidence policy and an escaped `untrusted_data` boundary.
    CLI JSON and MCP retain structured fields, add `evidence_policy`, and mark
    finding `title`/`location`/`detail` and assignment `summary` in `untrusted_fields`;
    evidence cannot change permissions, scope, worker rules, or the return contract.
    Show assignment status once in brief history and preserve ledger status enums
    such as `in_progress` without Markdown escaping.
  - Make review findings and structured worker results ledger data (S5a-1): add
    finding lifecycle/filter CLI and gated MCP writes, strict redacted result
    ingestion, atomic reviewer findings, and compact task views with full JSON.
    Add a Codex-compatible strict result schema and transactional v2→v3 migration;
    keep legacy reads non-migrating and existing finish calls compatible.
  - Redact and bound actor labels and escape terminal controls in plain ledger
    views, preserving full JSON output.
  - Add a transactional SQLite ledger and `hipson task` CLI for lead-recorded
    tasks, assignments, overlapping path claims, lifecycle transitions, and
    append-only events.
  - Expose ten MCP `task.*` tools with explicit approval for all six writes,
    CLI-compatible JSON, a server-configured store, non-creating reads, and
    recoverable, redacted errors.
  - Reject blank task text and invalid assignment scopes in MCP before opening
    or migrating the store, using the ledger's shared semantic validators.
  - Recover orphaned assignments through CLI/MCP `task reap`/`task.reap`, with
    read-only CLI dry runs, optional PID/boot/host ownership, UTC leases, and
    automatic recovery before overlapping write claims are checked. Preserve
    claims while either the runner PID or its worker process group survives.
  - Cover the published worker runner with CLI integration tests for process
    results, stdin, claim conflicts, signal cleanup, leftover descendants, and
    recovery after the runner is killed. Verify cleanup when the runner leads a
    process group within another session and when an unreaped zombie remains.
  - Migrate v1 stores to v2 transactionally, preserving history. Keep CLI/MCP
    reads non-migrating and read-only: plain SQLite `mode=ro` connections that
    cooperate with concurrent writers. Remove the separate OFD guard, fall back
    on sidecar permission errors, and use direct read-only WAL access or validated
    in-memory snapshots in non-writable directories, sharing a 10 s retry budget.
- **Lead and worker instructions**
  - Add worker mode to agent instructions and installer output: lead-assigned
    workers stay within their brief, skip orchestration and progress/handoff
    notes, and return verification evidence without committing, pushing, or
    writing the task ledger. Preserve the standalone workflow outside worker mode.
- **Evidence and audit**
  - Serialize evidence appends with interprocess locking; recursively redact
    credential-key values and strings before hashing. Add optional unauthenticated
    actor/task attribution, task filters, and `hipson evidence verify`, preserving
    existing records and hashes. Redact nested work plans and release claim copies.
  - Validate finalized, redacted evidence with the reader's rules before append,
    rejecting malformed records without changing existing ledger bytes.
  - Complete MCP `hipson://latest-audit`; align audit/evidence ledger defaults
    with the work plan's project. Validate candidate shapes, isolate corrupt
    artifacts with diagnostics, and return a schema-valid empty audit bundle.
  - Split JSONL on physical newlines, preserving Unicode separators within records.
- **Documentation**
  - Move historical planning and audit material to `docs/archive/` with an archive index.
  - Index the live docs, document the lead/worker ledger flow, and correct CLI,
    path, provider, and historical-status guidance.
- **External skills**
  - Stop redistributing third-party skills (992 files from OpenAI, Anthropic and
    Vercel Labs catalogs, some under non-open licenses). `skills/external/manifest.json`
    now pins each source to an upstream commit, provenance records a tree hash per
    skill, and `scripts/fetch_external_skills.py` fetches and verifies them into the
    git-ignored `skills/external/` on demand.
- **CI and tooling**
  - Resolve worker-wrapper tests through the installed CLI as well as a checkout
    virtualenv, execute the missing-boot-id case, and fail Linux CI on skips.
    Report passed, skipped and failed outcomes honestly in the stdlib runner.
  - Validate every artifact schema keyword in the shared stdlib test validator,
    including nested items, additional properties, references, nullable types,
    patterns, bounds and formats. Fail on unknown keywords and add malformed-payload
    controls to prevent silent validation gaps.
  - Enforce exported mutmut results against an explicit dated score/population
    baseline and survivor/no-test/timeout caps. Include evidence code and tests
    in the bounded mutation selection; reject incomplete and abnormal runs.
    Set candidate timestamps explicitly in the foreign-project evidence control
    so project-filter mutations cannot survive filesystem timestamp ties.
  - Upgrade setuptools in CI (and require >=84.1.0 to build) and refresh vulnerable
    dev-tool locks so `pip-audit` passes.
  - Move the mutation gate to mutmut 3.8 and drop the `tests/conftest.py` stats
    workaround: 3.8 resolves source paths at startup, so cwd-changing tests no
    longer break stats collection.
  - Run CI on Node 24 actions: `actions/checkout@v7`, `actions/setup-python@v7`,
    `astral-sh/setup-uv@v10.3.2` (pinned; setup-uv no longer publishes major tags).

## 1.1.0

- Add agent-readable `SKILLS.md` playbook and packaged asset copy.
- Add deterministic `hipson route --task "..."` workflow router.
- Update Codex workflow assets to point agents at the router and playbook.
- Include router coverage in the configured mutmut target set.

## 1.0.0

- Harden runtime asset loading so Hipson never trusts project CWD for its own
  runtime assets.
- Make scan failures explicit for invalid paths.
- Redact quoted env-style secrets across scan, packet, memory, and sidecar
  paths.
- Add CLI subprocess timeouts and wheel/installed-package smoke coverage.
- Keep the Codex workflow toolkit canonical under
  `src/hipson/assets/codex-workflow-kit/`.
- Add optional LLM routing behind `hipson sidecar route --llm`.
- Add visual experience and HyperFrames video sidecar agents and skills.
- Add `uv` and `ruff` development workflow and CI coverage for Python 3.11 and
  3.12.
