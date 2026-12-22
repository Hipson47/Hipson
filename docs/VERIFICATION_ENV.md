# Verification environment

Hipson's verification layer makes a coding agent (Claude Code, Codex, or a person) check its own change
with the project's real tools before it calls the work done. Hipson adds no model calls, starts no background
service, and needs no lead/worker setup or task ledger.

```
hipson profile                 # what this project uses: components, test/type/lint tools, APIs, formal models
hipson check                   # run the checks that fit this change (fast | standard | deep)
hipson guard                   # find weakened tests, assertions, type checks or specs in the diff
hipson check --baseline        # split failures into new, changed, inherited and uncertain
hipson prove [tests...]        # show that new tests fail on the base revision and pass now
hipson prove --gaps            # name the parts of the change that no test notices
hipson code search|rewrite|impact|refs|symbols   # structural search (ast-grep) and change impact
hipson enable / disable        # project-local hooks + skill for Claude Code and Codex (reversible)
hipson mcp serve --stdio --profile dev           # the same, as six compact MCP tools
```

The task ledger, the `full`/`lead` MCP profiles and the multi-agent commands still work as before. They are
optional.

## Why verification first

Agents tend to stop when the code *looks* finished. The expensive failures are:

- a test suite that was never run, or ran nothing;
- tests that pass because an assertion or a test was removed;
- an API change that breaks the committed contract;
- an edge case that no example test covers.

Hipson cannot write the missing test for the agent. It makes sure that:

1. the checks the project already has are actually run, and only the ones the change touches;
2. their results are honest. A tool that is missing, crashed, timed out or ran nothing is never reported as passed;
3. the agent sees an actionable failure: file:line, the shrunk counterexample, and a `curl` or seed that
   reproduces it;
4. "done" is blocked while a check fails (Stop hook, at most three times, then the user decides);
5. weakening the verification is visible and needs a written reason.

## Quick start

```bash
cd your-repo
hipson profile                 # inspect what was detected
hipson check --plan            # see what would run for the current change
hipson check                   # run it (standard mode)
hipson enable --client claude  # Stop + SessionStart hooks and a skill, in .claude/settings.local.json
hipson enable --client codex   # .codex/hooks.json + .agents/skills (Codex asks you to trust hooks via /hooks)
hipson enable --stop-policy baseline --surface-gaps      # opt in to the behaviour described below; run again to change
hipson disable                 # remove exactly what enable added
```

`enable` never touches global settings, permissions, sandbox modes or MCP servers outside the project.
`--shared` writes the team file `.claude/settings.json` instead of the personal one, `--mcp` registers the
`hipson-dev` MCP server in `.mcp.json`, and `--agents-md` adds a short marked section to `AGENTS.md`. Every
file is backed up under `.git/hipson/backups/<stamp>/` first, and `--dry-run` shows the plan.

## Modes and check selection

| Mode | Use | What runs |
|---|---|---|
| `fast` | Stop hook, inner loop | integrity guard; type/lint on changed files; tests selected by the import graph (Python) or the runner's related-test mode (vitest/jest); API checks only when API files changed |
| `standard` | before handing work back (default) | every applicable checker for the touched components, the full test suite of those components, contract checks |
| `deep` | before a PR or release | everything in standard for all components, plus model checking, Kani proofs, Schemathesis fuzzing and migration checks where configured |

Checks run in tiers. Tier 0 is the integrity guard. Tier 1 holds static checks, which run in parallel. Tier 2 holds tests. Tier 3 holds fuzzing, model checking and proofs. Later tiers are skipped after a failure unless you pass `--keep-going`.

| Detected | Check ids |
|---|---|
| any git repository | `integrity.guard` |
| Python + pytest / Hypothesis | `python.pytest` (fast mode: impacted tests only) |
| Python + mypy / pyright / ruff | `python.mypy`, `python.pyright`, `python.ruff` |
| FastAPI app (module-level or factory) | `python.schemathesis` (contract-first, in-process ASGI, no network), `python.schemathesis-rejects` (input the contract forbids, compared with the base) |
| committed `openapi.json|yaml` | `api.openapi-diff` (breaking changes vs base), `api.openapi-drift` (implementation vs committed contract) |
| TypeScript / JavaScript | `ts.typecheck`, `js.lint`, `js.test` (vitest/jest; fast-check failures carry seed and path) |
| Rust | `rust.check`, `rust.test`, `rust.kani` (standard when a file with proof harnesses changed, always in deep; never in fast) |
| Quint models (`*.qnt`) | `quint.typecheck`, `quint.test`, `quint.run` (simulation), `quint.verify` (deep, needs Java) |
| Alembic / Django migrations | `db.alembic-check`, `db.django-migrations` |
| `[[tool.hipson.checks.check]]` | `custom.<id>` |

## Statuses and what a pass means

| Status | Meaning | `hipson check` exit |
|---|---|---|
| `passed` | the check ran and found nothing, within the guarantee below | 0 |
| `failed` | the check ran and found a problem | 1 |
| `inconclusive` | it ran but proves nothing: timeout, crash, zero tests ran, tree changed during the run | 3 |
| `unavailable` | the tool is not installed or cannot run here (the fix is shown) | 3 |
| `skipped` | not run by selection (an earlier tier failed, or the mode leaves it out) | 0 |
| `not_applicable` | nothing to check (no code of that kind) | 0 |

The same exit code 3 is used by `check`, `guard`, `prove` and `code` when git cannot read the repository (damaged,
owned by another user, git missing), and by `guard` and `prove` when the base named with `--base` does not exist. In CI,
fetch the base first (`fetch-depth: 0`): the shallow checkout of a pull request does not contain `origin/main`.

Overall status follows a fixed precedence. `failed` beats everything. Any `inconclusive` or `unavailable` then makes the run inconclusive. `passed` comes next, then `skipped`, then `not_applicable`. Results are bound to a fingerprint of the tree. If the tree changes while checks run, the run is inconclusive. `--reuse` returns cached results only for an identical tree, base commit, plan and `--keep-going`. Only definite outcomes (passed, failed, not applicable) are cached, so a timeout, a missing tool or a tree change is retried on the next run. When no file changed against the base, `check` reports `not_applicable`, not `passed`, and says how to run everything (`--all` or `--mode deep`).

Every pass prints what it guarantees. The guarantee depends on the kind of check:

| Kind | Guarantee |
|---|---|
| example tests | the selected tests passed on this exact tree; behaviour they do not exercise is unknown |
| property-based tests (Hypothesis, fast-check, proptest) | no counterexample in the sampled inputs; not a proof |
| contract fuzzing (Schemathesis) | no server error or schema violation in the generated cases; sampled, stateless |
| model simulation (`quint run`) | no invariant violation in the sampled traces; not exhaustive |
| bounded model checking (`quint verify`, Kani) | no violation in any execution up to the configured bound; nothing beyond it |
| integrity | no unacknowledged weakening in the diff |
| regression proof | the test fails on the base tree and passes now |

## A suite that was already failing (`--baseline`)

By default the Stop hook blocks on every failure, also on one that existed before the change. That is safe, but on a
red baseline it repeats the same failure up to three times. `hipson check --baseline` and the opt-in Stop policy
`hipson enable --stop-policy baseline` replay each failure on a copy of the base revision (`git archive` in a
temporary directory) and attribute it:

| Verdict | Meaning | Opt-in Stop hook |
|---|---|---|
| new | it does not fail on the base | blocks (at most three times) |
| changed | it fails on the base too, but differently | blocks (at most three times) |
| inherited | the unchanged test, with unchanged configuration, fails with the same complete evidence on the base: once alone and once together with every test the check selects | shown once with the command to reproduce it, then allowed |
| uncertain | anything else | blocks once per distinct set of failures; up to three times if the run did not say what failed |

An inherited failure is still a failure. The status stays `failed`, the exit code stays 1, and the hook says
"checks still FAIL, stop allowed".

What counts as uncertain: a changed test, conftest, lock file or tool configuration; a failure that files already edited
when the session began could cause (Python tests: through imports); a missing tool; no time left; a test that gives another result alone than among the others,
on the base or now; a run that also failed outside its tests (coverage threshold, session hook, interruption); a base run that imported the current code; and any test runner
other than pytest, because its report names the failing test but not how it failed. Linters and type checkers are
compared finding by finding, including the source line and the enclosing definitions.

The second base run covers the whole selection because a test can depend on an earlier one: if the change breaks what
that one prepared, the test fails alone on the base as well, with the same message. It costs about as much as the check
itself, only when a failure also exists on the base, and the result is cached for that base and selection.

A property test stops at its first counterexample, so an old failure can hide a second defect. For these tests both
trees are run through the same generated inputs and the sets of failing inputs are compared.

Limits:

- A test that fails for an old reason is blind to anything new that produces exactly the same failure. Every report
  with an inherited failure says so. If the message marks that it left something out ("...", "…", "and 3 more exceptions"),
  the verdict is uncertain: one block. A helper or `__repr__` that leaves a value out without a mark hides the difference.
  `...` in a source line of an exception group's traceback counts as such a mark, so an unchanged failure can be uncertain.
- Two agents in one working tree share their changes: each sees the other's failures as new.
- Without a recorded session start the hook uses the strict policy.
- Replaying costs time: see "Measured overhead". If the selected tests take longer on the base than the hook has, the
  verdict stays uncertain: one block, then allowed. `hipson check --baseline` takes the time it needs.
- An error in the teardown of a session fixture lands on whichever test ran last. It can turn "new" into "uncertain".
- A `conftest.py` that cannot be loaded fails the check only if the project's own code is the reason (a syntax or name
  error, a name or module missing from the project). A missing package, service or variable stays inconclusive.
- Test runs of the baseline policy use `PYTHONHASHSEED=0` unless you set it, so that sets print in the same order.

## Behaviour that no test notices (`hipson prove --gaps`)

A green suite says that the tests agree with the code. `prove --gaps` undoes each separable piece of the change in a
scratch copy and runs the tests that import the file. It lists the pieces whose absence no test notices, for example
a removed cache invalidation, a dropped `ORDER BY`, a new `DELETE`, or an input check that is gone.

This is a statement about the tests, not a bug report. Decide for each piece: is it wanted? If not, undo it. If yes,
add a focused test and check it. The id stays valid after you commit the change:

```bash
hipson prove --gaps                                  # g47028e [cache] orders/pricing.py:19 ...
hipson prove --gap g47028e tests/test_prices.py      # does this test notice the piece?
```

| `--gap` verdict | Meaning |
|---|---|
| covered | the test passes now and fails without the piece |
| regression | the test fails now and passes without the piece: if it states what you want, the change broke it |
| not-detected | the test passes with and without the piece |
| resolved | the piece is gone from the code and the test passes |

`hipson enable --surface-gaps` lets the Stop hook ask about such pieces, at most once per session. Python with pytest
only. Comments, docstrings, annotations, imports, log calls and renamed local variables are ignored. A piece the rest
of the change depends on cannot be judged alone and is counted as such. At most 16 pieces are tried per run (12 in the
hook). If there are more, the result is `inconclusive` and says how many were not tried. The tool does not know the
requirements: it finds the unverified line, a person or an agent has to say what should be true.

Without the line that ends a loop the tests may never finish. A trial that takes at least ten seconds and five times as
long as in an unchanged copy is stopped and counts as noticed. On Linux it is also limited to 4 GB of data, or 2 GB
when six run side by side. Tests that need more than that in an unchanged copy give no verdict.

A restructuring that no test covers in detail raises several questions at once, most of them about code that does the
same as before. Expect that when you turn the hook on for such work, or run `prove --gaps` yourself when you want it.

Standard and deep mode also run `python.schemathesis-rejects` when a contract is committed. It reports operations that
accept input the contract forbids, if the base rejected it.

A runnable tour of both features on throwaway projects: `uv run --extra dev python eval/2026-12-21/demo.py`.

## Verification integrity (`hipson guard`)

The guard reads the diff against the base and reports these findings:

- deleted test files, removed tests, and assertions removed from a test that still exists. A renamed, moved or split Python test is recognised by its body, or by its assertions together with the setup and cases they depend on. A test in a class that pytest does not collect counts as removed. Literal cases count: removing a row of `parametrize` or of a loop over a literal list is a removed assertion;
- Python assertions that state less than before: `== 5` that became truthiness, `> 0`, `in (...)`, `isinstance` or `... or True`, a broader exception or a dropped `match`, a wider tolerance or an exact value that became a wide one, less than half of the generated examples. A new expected value for the same expression is not reported;
- a Python test file that can no longer be read (nested too deep, not valid Python), because its tests can no longer be compared;
- added skips (`@pytest.mark.skip`, `pytestmark = ...skip`, `it.skip`, `#[ignore]`) and `.only`;
- trivial asserts and exit hacks (`assert True`, `sys.exit(0)` in tests);
- blanket suppressions (`# type: ignore`, `# noqa`, `@ts-ignore`, `eslint-disable`). Scoped suppressions are only warnings;
- weakened checker or CI configuration, compared by value: `strict` true→false, a lower `fail_under`, `continue-on-error`, new `exclude`/`ignore`/`omit` entries, and disabled Hipson checks;
- removed constraints from OpenAPI/JSON Schema/Quint specifications;
- mocks that force a verifier to succeed (warning).

If the guard itself breaks on a change, the check fails: it never passes by accident. Patterns inside string literals do not count. Python uses `tokenize`, other languages use a literal strip. An intended weakening is acknowledged with a reason. The reason goes in a code comment on an added line of the same file:

```python
# hipson: allow skip-added -- flaky on CI until #123 lands
```

You can also add a line to `.hipson/allow`: `<rule> <path-glob> -- <reason>`. A missing reason is reported. Acknowledged findings are listed and do not block.

## Regression proof (`hipson prove`)

`prove` extracts the base revision with `git archive` into a scratch directory. The base must be part of the history of
`HEAD`: code of a branch that was never merged here is not run, and the answer names the common ancestor to use instead. It does not check out anything or change the repository. It overlays the current test files and `conftest.py`, runs the selected tests there, and then runs them on the current tree. The verdicts:

- `detects`: the tests fail on the base with an assertion-level failure and pass now;
- `not-detected`: they also pass on the base;
- `current-fails`: they fail now;
- `regression`: they pass on the base and fail now, so the change breaks what they state;
- `inconclusive`: on the base they never reached an assertion (import, collection, setup or compile error, or a missing function), or no test ran.

Tests are given as files or as pytest node ids (`tests/test_x.py::test_y`). For Python, the report also lists
selected tests that pass on the base too. Those tests detect nothing, which is normal for tests that cover existing
behaviour, but they are named so that a "detects" verdict is never read as "every new test detects".

Python imports are checked to resolve inside the base copy, before and during the run. This stops an editable install of the current tree from making the "base" run test the new code.

## Code intelligence

`hipson code` does not replace a language server. Agents with native LSP support (Claude Code plugins,
editors) or Serena should use it for type-resolved definitions and references. Hipson adds what an LSP does
not:

- `code search PATTERN [--lang]` and `code rewrite PATTERN --to REPLACEMENT` use ast-grep for structural
  search and rewrite. A rewrite is a dry run unless you pass `--apply`;
- `code impact` lists changed symbols, dependent modules from the Python import graph, and the tests that
  exercise them. Fast mode uses it to select tests;
- `code refs NAME` is a word-boundary `git grep`. It is labelled as textual and not type-resolved.

## MCP (`--profile dev`)

`hipson mcp serve --stdio --profile dev --project .` exposes six tools: `project.profile`, `check.run`,
`check.guard`, `check.prove`, `code.search` and `code.impact`. The `tools/list` response is under 3 KB, and the
test suite asserts this. The ledger tools stay in the `full` and `lead` profiles.

## Configuration

Put the settings in `pyproject.toml` under `[tool.hipson.checks]`, or in `.hipson/checks.toml` with the same keys:

```toml
[tool.hipson.checks]
exclude = ["examples/fixtures/*"]      # paths the profile ignores
asgi_app = "myapp.api:create_app()"    # when the ASGI app cannot be detected
schemathesis_checks = "default"        # or "all" (adds negative-data checks; noisy with lax validation)

[tool.hipson.checks.override."python.pytest"]
modes = ["standard", "deep"]
argv = ["{python}", "scripts/run_tests.py"]
parser = "generic"
timeout = 1200

[[tool.hipson.checks.check]]
id = "smoke"
argv = ["make", "smoke"]
modes = ["deep"]

[[tool.hipson.checks.check]]            # e.g. a CI step that should also run locally
id = "bandit"
argv = ["{python}", "-m", "bandit", "-q", "-r", "src", "-c", "pyproject.toml"]
kind = "lint"
tier = 1
modes = ["standard", "deep"]
```

`{python}` is replaced by the project's interpreter (its virtualenv when there is one), both in overrides and in custom
checks.

A change that disables or empties a check here is reported by the guard.

## Optional tools

Nothing below is required. A missing tool shows up as `unavailable` with an install hint. It is never shown as passed.

| Tool | Used for | Install |
|---|---|---|
| ast-grep (`ast-grep-cli`) | structural search/rewrite | `uv add --dev ast-grep-cli` |
| Hypothesis / fast-check / proptest | property-based tests | project dev dependency |
| Schemathesis | API contract fuzzing | `uv add --dev schemathesis` |
| Quint | model typecheck/test/simulation | `npm i -D @informalsystems/quint` |
| Java 17+ (Apalache) | `quint verify` bounded model checking | a JRE |
| Kani | Rust bounded proofs | `cargo install --locked kani-verifier && cargo kani setup` |

## Measured overhead

These numbers were measured locally on WSL Ubuntu (Hipson on Python 3.13, fixtures on 3.12) on 2026-12-20/22. They are not benchmarks from other machines.

| What | Time |
|---|---|
| `hipson profile` on Hipson (402 files) | ~21 ms |
| plan construction on Hipson | ~38 ms (`check --plan` 0.19 s wall incl. interpreter start) |
| Stop hook, no change since session start | 0.17 s, silent |
| Session start hook (2026-12-22) | 0.07 s |
| Stop hook, first stop after a change, green Python fixture (2026-12-22, median of 4) | 3.8 s; 6.8 s before 2026-12-21 |
| the same with `--stop-policy baseline` | 3.9 s |
| the same with `--surface-gaps` as well | 10.1 s, asks once |
| Stop hook, first stop, suite already red on the base (2026-12-22, median of 4) | 7.1 s `strict`, 12.0 s `baseline`, 18.3 s with `--surface-gaps` |
| Stop hook, repeated on the same tree (2026-12-22) | 0.11 s (cached result) |
| Stop hook inside a real Claude Code session on the Python fixture (A/B/C eval, fast mode, passing) | 6.9–8.8 s per stop |
| `check --mode deep` on the Python fixture | 8–11 s |
| `check` on the TypeScript fixture | 1.7–2.9 s |
| `check --mode deep` on the Quint fixture | 2.5 s |
| `check --mode standard` on Hipson (full suite via override) | ~650 s |

## Fixtures and what they show

`examples/fixtures/` holds small standalone projects with seeded defects. `eval/hidden/` holds acceptance tests
used only to score evaluations. The results below come from `hipson check` on fresh copies with real tools:

| Fixture | Caught | Not caught (no existing check covers it) |
|---|---|---|
| `py-orders` (FastAPI + SQLite, 8 defects), deep | invalid transition (Hypothesis), missing validation (Schemathesis, input the base rejected), broken contract (OpenAPI drift), empty input crash (Schemathesis) | data loss on cancel (D04), missing `ORDER BY` (D05), stale cache (D06), and inconsistent state (D03) in about half of the runs, because its property test needs a lucky input. `prove --gaps` names the line of each as a change that no test notices |
| `ts-cart` (vitest + fast-check, 6 defects) | 6/6, each with a shrunk counterexample and replay seed | none |
| `quint-orders` (2 defects) | 2/2, with a counterexample trace | none (`quint verify` unavailable without Java) |
| `rust-kani` (2 defects) | both by Kani; `cargo test` passes on both | none |

The uncaught Python defects need new tests. Hipson's part there is to name the unverified line (`prove --gaps`), and to
prove with `hipson prove --gap` that a newly written test detects the bug. A person or an agent still has to write it.

## Limitations

- Stop hooks are cooperative. An agent or a user can ignore a block after three attempts, edit settings or run
  outside the hook. The guard and statuses make that visible; they do not enforce it.
- Pattern-based guard rules are heuristics. They can miss creative weakening, for example narrower Hypothesis strategies or a changed helper function, and an intended change needs an acknowledgement. Weaker assertions are compared for Python only; for other languages the guard counts assertion lines.
- `api.openapi-diff` does not follow references to other files. A contract that is split over files is "inconclusive", not
  passed; compare the bundled document.
- A contract selects a component when a file of the component names it. A change of the producer alone does not select its consumers.
- Schemathesis runs statelessly. Operations that need prior state (an existing order, a known SKU) are only
  covered by the drift check and by tests.
- Fast mode's Python test selection follows static imports. Dynamic imports and plugin registries can hide a dependency. Standard mode runs the full suites of touched components.
- Codex hooks run only after you trust them with `/hooks`. Without that, Codex has the skill and the CLI.

## Rollback

`hipson disable` removes the hook entries, skills, MCP entry and AGENTS.md section that `enable` added, and files that
`enable` created if nothing else is left in them. To go back only to the default Stop policy, run `hipson enable`
without `--stop-policy` and `--surface-gaps`. `disable` keeps
user hooks that share a matcher group, skill files you edited or that Hipson has no creation record for, and anything
that existed before. The `.git/info/exclude` line that keeps `.claude/settings.local.json` out of commits stays; it is
local to the clone and harmless. The backups stay
in `.git/hipson/backups/`. The verification commands write only under `.git/hipson/` (session base, last-check
cache, backups). Deleting that directory removes all state.
