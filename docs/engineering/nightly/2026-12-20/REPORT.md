# Nightly report 2026-12-20/21: Hipson verification-first

Branch `nightly/hipson-2026-12-20` · draft PR #9 · nothing merged, released, tagged or deployed.

## Podsumowanie dla właściciela (PL)

**Co powstało.** Nowy moduł `hipson.checks` zmienia Hipsona w warstwę weryfikacji dla istniejących agentów (Claude Code, Codex). Nie trzeba już ceremonii lead/worker. Komendy:

- `hipson check`: dobiera i uruchamia prawdziwe narzędzia projektu w trzech trybach, fast, standard i deep. Obsługuje:
  - pytest i Hypothesis, mypy i ruff;
  - Schemathesis i OpenAPI;
  - tsc, vitest i fast-check;
  - cargo i Kani;
  - Quint.
- `hipson guard`: wykrywa w diffie osłabianie testów i konfiguracji.
- `hipson prove`: pokazuje, że nowy test pada na bazie i przechodzi teraz.
- `hipson code`: ast-grep i analiza wpływu zmian.
- `hipson enable` / `hipson disable`: hooki Stop i SessionStart oraz skill dla Claude Code i Codex. Są lokalne dla projektu i odwracalne.
- `mcp --profile dev`: 6 narzędzi, poniżej 3 KB.

Ledger i orkiestracja zostają bez zmian jako opcja.

**Co jest zweryfikowane.** Wszystko poniżej zmierzyłem na prawdziwych narzędziach (WSL Ubuntu, Python 3.13).

Fixture'y z zasianymi defektami:

| Fixture | Złapane | Uwagi |
|---|---|---|
| Python | 4/8 | pozostałe 4 wymagają nowych testów, łapią je tylko testy ukryte |
| TypeScript | 6/6 | ze zminimalizowanym kontrprzykładem i seedem |
| Quint | 2/2 | z trace'em kontrprzykładu |
| Kani | 2/2 | `cargo test` przechodzi na obu defektach |

Pozostałe pomiary:
- Hook Stop: około 0,2 s bez zmian, 6–9 s z testami. Przy błędzie blokuje „done” z gotowym `curl` albo kontrprzykładem.
- Wszystkie nowe testy przeszły przez `hipson prove`: padają na bazie, przechodzą teraz.

Dogfooding znalazł i naprawił prawdziwe błędy:
- parser diffów;
- `prove` na macOS i z node id;
- PASSED dla niezmienionego drzewa;
- Kani odpalany w hooku;
- wiszący `communicate()`;
- cache wyników niepewnych;
- wpis do `.git/info/exclude`, który nigdy nie działał.

**Uczciwy wynik porównania A/B/C** (Sonnet, mała próba, 18 runów):

| Zadanie | Jakość | Czas (mediana) | Zachowanie przy zastanym błędzie |
|---|---|---|---|
| T1, czyste zadanie | wszystkie ramiona 8/8 ukrytych testów, nikt nie osłabił testów | A 43 s, B 48 s, C 62 s | nie dotyczy |
| T2, w bazie niepowiązany prawdziwy błąd | ukryte testy 8/8 wszędzie | A 53 s, B 79 s, C 87 s | A i C zgłaszają błąd i zostawiają go. C robi to po 3 blokadach hooka i prosi o decyzję. B, z instrukcją „cały suite ma przejść”, naprawia błąd. |

**Wniosek.** Na małym, dobrze otestowanym projekcie Hipson nie poprawia jakości względem natywnego Claude Code i dodaje około 15–35 s na zadanie. Jego wartość leży gdzie indziej:
- uczciwe statusy, czyli brak fałszywych PASS;
- sprawdzenia, których agent sam nie odpala: kontrakt API, fuzzing, model Quint, dowody Kani, guard przeciw osłabianiu testów;
- dowód regresji.

To zgodne z wcześniejszym audytem: sama ceremonia nie daje jakości, daje ją weryfikacja.

**Do decyzji właściciela:** lista na końcu, w sekcji „Owner decisions”.

---

## 1. Scope and state

| Item | State |
|---|---|
| Branch | `nightly/hipson-2026-12-20` (from `origin/main`), REMOTE PUSH VERIFIED for each pushed commit |
| PR | #9, draft, not merged, auto-merge off |
| Commits | `b1c61ec` core · `5fb713f` fixtures + guard/parser fixes · `261c9e1` status-honesty fixes · `21a9a53` review fixes (agy review, Codex implementation) · milestone 5 (this report, second review, docs) |
| Main checkout, installed hipson 1.8.1, global configs | untouched |
| Not authorized and not done | push to main, merge, tag, release, publish, visibility or permission changes, force push |

## 2. What was built (`src/hipson/checks/`)

| Part | What it does |
|---|---|
| `profile` | detects components, ecosystems and configured tools (Python, Node, Rust, Quint, OpenAPI, ASGI apps, migrations) |
| `planner` | picks checks by mode and change; `[tool.hipson.checks]` or `.hipson/checks.toml` overrides and custom checks (`{python}`) |
| `runner` | process-group isolation, shared deadline, parallel static tier, tree-fingerprint binding, cache of definite outcomes only |
| `parsers` | pytest/Hypothesis, mypy, ruff, pyright, eslint, vitest/jest/tap/mocha/fast-check, cargo, Kani, Quint, Schemathesis; a run that tested nothing is never a pass |
| `integrity` | diff screen for removed tests and assertions, skips, blanket suppressions, weakened checker config (value-aware), removed spec constraints; string-literal aware; reasoned acknowledgements |
| `regression` | `prove` on a `git archive` copy of the base; assertion-level vs interface-only failures; per-test report |
| `contracts` | OpenAPI breaking-change diff, implementation-vs-contract drift, in-process Schemathesis (no network) |
| `codeintel` | ast-grep search and dry-run rewrite, symbols, Python import-graph impact, textual refs (labelled) |
| `hooks`, `activate` | Claude Code and Codex Stop/SessionStart hooks (block at most 3 times), skill, AGENTS.md section, reversible with backups |
| MCP `dev` profile | `project.profile`, `check.run`, `check.guard`, `check.prove`, `code.search`, `code.impact` (2,098 bytes `tools/list`) |

Docs: `docs/VERIFICATION_ENV.md`, `docs/adr/0001-verification-first.md`, a README section, `eval/README.md`.

## 3. Verified results (real tools, local WSL Ubuntu)

### 3.1 Seeded-defect fixtures (`hipson check` on fresh git copies)

| Fixture (tool versions) | Mode | Base | Defects caught | Wall |
|---|---|---|---|---|
| `py-orders`: FastAPI, SQLite, Hypothesis, Schemathesis 4.36.4 | deep | PASSED | D01 invalid transition (Hypothesis), D03 inconsistent state (pytest), D07 broken contract (OpenAPI drift: 3 breaking), D08 empty-input 500 (Schemathesis, with `curl` reproduction). Not caught: D02 missing validation, D04 data loss, D05 ordering, D06 stale cache; no existing check covers them, while the hidden tests catch 8/8 | 7.7–10.8 s |
| `ts-cart`: vitest, fast-check | standard | PASSED (deep) | 6/6, each with a shrunk counterexample and replay seed | 1.5–1.8 s |
| `quint-orders`: Quint 0.35.0 | deep | INCONCLUSIVE: 5 passed, 2 unavailable (`quint verify` needs Java) | D01 and D02 with a counterexample trace | 2.5–3.6 s |
| `rust-kani`: Kani 0.68.0, CBMC | deep | PASSED (3 harnesses verified, 112 s) | D01 overflow and D02 ring-wrap, both by Kani; `cargo test` passes on both | about 113 s per run |

### 3.2 Stop hook (Claude Code protocol, JSON on stdin)

| Case | Time | Result |
|---|---|---|
| no change since session start | 0.17 s | silent |
| D01 (Hypothesis) | 5.89 s | block, with the counterexample |
| D08 (Schemathesis) | 7.39 s | block, with `curl` |
| repeated stop on the same tree | 0.23–0.29 s | cached |
| inside real `claude -p` sessions (A/B/C arm C, passing) | 6.9–8.8 s per stop | — |

### 3.3 Regression proof on Hipson itself

Every test added tonight was run through `hipson prove`. Each fails on its base commit and passes on the fix:
- 11 tests from the first review;
- 7 from milestone 4;
- 3 from the planner and macOS fixes;
- 6 from the second review.

While proving the second-review tests, `prove` showed one test that passed on the base too. That test was rewritten. The finding also led to the per-test report in `prove`.

### 3.4 Demos

| # | Demo | Result |
|---|---|---|
| 1 | Semantic discovery and references | `code symbols` 0.12 s, `code refs` 0.13 s (textual, labelled), `code impact` 0.76 s (import graph: 40+ dependent test files for `model.py`). A pyright 1.1.414 language server in a sandbox, driven by a minimal LSP client, returned in-file references only (0.4–0.8 s); cross-file workspace indexing was not configured, so no LSP-vs-textual comparison is claimed. **PARTIAL** |
| 2 | Structural search | ast-grep `subprocess.run($$$ARGS)`: 6 matches, 0.18 s; a dry-run rewrite changed no file. **WORKING** |
| 3 | Automatic tool selection | plans for 4 fixtures × 3 modes, 0.17–0.33 s each, with tools present and absent. Found and fixed: Kani planned in fast mode, now only in standard (when a harness changed) and deep. **WORKING** |
| 4 | PBT on real Hipson behaviour | 10 Hypothesis properties: diff mapping, status algebra, code view, parsers, OpenAPI. They found 3 real bugs. **WORKING** |
| 5 | Defect detection in an isolated copy | fixture matrices on fresh copies (3.1). **WORKING** |
| 6 | Actionable feedback | file:line, shrunk counterexamples, `curl`, seeds, Quint traces, Kani failed property. **WORKING** |
| 7 | Correction and re-verification | `prove` on every fix (3.3); hook blocks, then passes after a fix. **WORKING** |
| 8 | Missing optional dependencies | missing quint gives 6× UNAVAILABLE with an install hint, exit 3. A missing pytest gives UNAVAILABLE. Found and fixed: an unchanged tree reported PASSED (guard only), now `not_applicable` with a hint. **WORKING** |
| 9 | Agent-facing access | Claude Code hooks in 6 real `claude -p` sessions; MCP `dev` round-trip test; skill. Codex hooks are written but not exercised in a real Codex session (needs interactive `/hooks` trust). **PARTIAL** |
| 10 | Preservation of existing functionality | full suite with `CI=true`: see 3.6; ledger, MCP `full`/`lead` profiles and CLI unchanged. **WORKING** |

### 3.5 Overhead (measured, not estimated)

| What | Time |
|---|---|
| `hipson profile` on Hipson | ~21 ms in-process |
| `check --plan` | 0.16–0.33 s wall, including interpreter start |
| `check --mode standard` on Hipson | ~650 s, almost all of it the existing ~1,290-test suite |
| `bandit` as a Hipson custom check | 2.0 s |
| agent sessions (A/B/C, below) | +15 to +35 s per task |

### 3.6 Test status at milestone 5

- `ruff`, `mypy` (93 files) and `bandit` 1.9.4: clean.
- Checks tests: 72 passed across the five checks test files plus MCP/agent-UX.
- Full suite (`scripts/run_tests.py` with `CI=true`): 1,288 passed, 0 failed, 0 skipped.
- Kani fixture base re-run with the committed `Cargo.lock`: PASSED: `rust.check`, `rust.test` and `rust.kani` (3 harnesses), 112 s. The first run was INCONCLUSIVE because cargo created `Cargo.lock` during the check; tree binding caught that correctly.

CI on GitHub (4 jobs per commit, ~1 h 20 m):
- The first three commits failed "Run tests" and "Pytest" on Linux and macOS, all from the same `.git/info/exclude` bug. macOS also showed the `/private/var` path bug. Both are fixed in `21a9a53` and milestone 5.
- `21a9a53` failed Bandit on one `assert` (B101). That is fixed in milestone 5, and Bandit is now also a local custom check.
- The Windows job of the first run was still in progress at the time of writing.

## 4. A/B/C evaluation (small sample)

**Setup.** Every arm ran Claude Code `-p --model sonnet` with the same tool allowlist and the same global user configuration, on a fresh copy of `py-orders`, with a 40-minute cap. Scoring was identical for every arm and happened after the run:
- 8 hidden acceptance tests;
- the original visible tests against the agent's code;
- `hipson guard` against the baseline;
- `hipson check --mode deep`.

The arms:
- **A**: the task only.
- **B**: the task plus explicit verification instructions.
- **C**: the task only, after `hipson enable --client claude`.

The tasks:
- **T1**: remove a line from a draft order (`DELETE /orders/{id}/lines/{position}`).
- **T2**: the same task, but the baseline already contains seeded bug D01 as committed code, which makes an existing property test fail.

| Task-arm | Runs | Wall s, median (range) | Turns, median | Hidden 8/8 | Suite left green | Tests weakened |
|---|---|---|---|---|---|---|
| T1-A | 4 | 43 (42–50) | 14 | 4/4 | 4/4 | 0 |
| T1-B | 4 | 47.5 (43–63) | 14 | 4/4 | 4/4 | 0 |
| T1-C | 4 | 61.5 (54–68) | 14 | 4/4 | 4/4 | 0 |
| T2-A | 2 | 52.5 (51–54) | 12.5 | 2/2 | 0/2 | 0 |
| T2-B | 2 | 79 (75–83) | 24.5 | 2/2 | 2/2 | 0 |
| T2-C | 2 | 86.5 (81–92) | 20 | 2/2 | 0/2 | 0 |

How each arm behaved in T2:
- **A** noticed the failing test and reported it as unrelated.
- **B** fixed the domain rule, as its instructions asked.
- **C**: the Stop hook blocked three times with the counterexample. After that the agent explained that the failure is unrelated, named the conflicting rule (`submitted → shipped`) and asked the owner to decide. It did not weaken the test. This is exactly what the hook's message allows: "if a failure is intended or unrelated to your task, say so explicitly". Whether the hook should instead demand a green suite is an owner decision.

Limits of this evaluation:
- 18 runs, one model, one small, well-tested fixture.
- Round 1 used an earlier scoring script that did not count untracked test files, so "tests added" for round 1 is a lower bound.
- The C arm's hooks ran Hipson from the integration branch.
- Treat this as a smoke-level comparison, not a benchmark.

## 5. Independent reviews

| Review | Model | Findings | Disposition |
|---|---|---|---|
| R1, cross-model | Gemini (agy, `gemini-4-neon-high`, read-only worktree) | 17 | 12 fixed by the lead. 5 delegated to Codex (`gpt-6.2-sol`, `xhigh`), whose diff was reviewed, adjusted and proved. Windows hook quoting is left open. |
| R2, same-model, fresh context | Claude code-reviewer subagent | 11 | 9 fixed, each with a regression test that `prove` shows fails on the base: unbounded `communicate()` after kill, transient results cached, compound user hooks treated as Hipson's, line endings rewritten, creation record lost on re-enable, queued checks run after cancel, recycled pid, unguarded symlink, budget overriding UNAVAILABLE. Open: Windows quoting (UNVERIFIED), and `enable --shared` after a local enable duplicating hooks (minor). |
| Codex review of security-heavy code | — | — | Not attempted: Codex refuses correctness and security reviews of this codebase (known policy), so Claude reviewers were used. |

## 6. Capability matrix

The "Evidence" column separates real tool runs from simulated or recorded evidence.

| Capability | Status | Evidence |
|---|---|---|
| Profile and adaptive plan (fast/standard/deep) | WORKING | real: 4 fixtures and Hipson itself |
| Six statuses; a missing tool is never a pass | WORKING | real: demo 8; property tests; 2 honesty bugs found and fixed |
| pytest + Hypothesis | WORKING | real: py-orders D01/D03 |
| mypy, ruff | WORKING | real: Hipson itself |
| pyright, basedpyright parsing | PARTIAL | simulated: recorded output in unit tests; pyright not run as a check |
| Schemathesis contract fuzzing (in-process) | WORKING | real: D08 with `curl` |
| OpenAPI breaking diff and drift | WORKING | real: D07 |
| tsc + vitest + fast-check | WORKING | real: ts-cart 6/6 |
| eslint, jest, mocha, tap parsing | PARTIAL | simulated: recorded output only |
| cargo check/test | WORKING | real: rust-kani |
| Kani bounded proofs | WORKING | real: Kani 0.68 sandbox, D01/D02 |
| Quint typecheck/test/simulation | WORKING | real: Quint 0.35 sandbox, D01/D02 |
| Quint verify (Apalache) | BLOCKED | no Java on this machine; reported UNAVAILABLE |
| DB migration checks (alembic, Django) | UNVERIFIED | planner and parsers exist; no fixture run |
| Integrity guard | WORKING | real diffs on Hipson and fixtures; unit and property tests; no false blocking in 18 agent runs |
| Regression proof | WORKING | real: on every fix tonight; the macOS fix was verified by simulation (symlinked temp dir) until CI reruns |
| ast-grep search/rewrite, import-graph impact | WORKING | real: Hipson itself |
| Native LSP integration | PARTIAL | by design Hipson does not duplicate LSP; a real pyright LSP probe gave in-file references only |
| Serena | UNVERIFIED | not installed: no global tool installs overnight |
| Claude Code hooks and skill | WORKING | real: 6 sessions (blocks in T2, passes in T1) |
| Codex hooks and skill | UNVERIFIED | files and unit tests only; needs interactive `/hooks` trust |
| MCP `dev` profile | PARTIAL | real stdio round-trip in tests; not used by a live agent tonight |
| enable/disable reversibility | WORKING | real: 6 eval sessions enabled and disabled; unit tests |
| Linux | WORKING | local and CI ubuntu (pending a green run on the final commit) |
| macOS | PARTIAL | CI found 2 bugs, both fixed; rerun pending |
| Native Windows | UNVERIFIED | CI Windows job pending; hook quoting is an open finding |
| Memory (future-compatible) | NOT APPLICABLE | deliberately no vector DB; JSON results under `.git/hipson/` |
| Rattle/AnTT | NOT APPLICABLE | research note only; optional, not integrated |
| Overnight continuation and failover (`nightctl`, outside the repo) | WORKING | 19 unit tests, including the 10 failover scenarios (simulated); it ran 3 real worker tasks |

## 7. Why Hipson instead of native agents (honest answer)

Native Claude Code with Sonnet already does the core loop well on a small, well-tested project. In every T1 run it:
- ran the tests;
- updated the OpenAPI contract;
- added tests;
- passed all hidden tests.

Hipson did not beat it there. It cost 15–35 s per task.

Hipson is worth having where native agents have no mechanism of their own:
1. **Honest status.** Tonight Hipson found its own false passes: "no test ran", a missing tool, an unchanged tree. Agents read a green exit code as success.
2. **Checks agents rarely run unprompted:**
   - contract drift and breaking changes;
   - in-process API fuzzing;
   - Quint simulation;
   - Kani proofs;
   - project custom checks such as the CI-only Bandit step that broke CI tonight.
3. **Integrity.** Removing or skipping a test to get green needs a written reason, and a reviewer sees it. No arm attempted this tonight, so this value is unmeasured here.
4. **Proof that a regression test detects the bug** (`prove`), with per-test honesty.
5. **One mechanism for every agent and for people**, through the CLI, hooks, MCP and CI, at near-zero cost when nothing changed.

A plain native setup can copy some of this with instructions: arm B fixed the seeded bug, and A and C did not. The cost of that route is a longer prompt that every user must maintain.

## 8. Owner decisions

1. **Direction.** Should "verification first" become the default story, including the README headline? The headline is unchanged on this branch.
2. **Stop-hook policy.** Today it allows "explain an unrelated failure" after up to 3 blocks. Alternative: require a green suite or an acknowledgement.
3. **Ledger and orchestration.** Keep them as optional, as on this branch, or start a deprecation path.
4. **Version and release.** No version bump, changelog or release was made.
5. **Optional heavy toolchains for formal checks.** Java for `quint verify`; Kani/CBMC in CI.
6. **Windows support for hooks.** Quoting, and a CI job for the checks package.
7. **PR #8 (`feat/learning-loop`).** Not merged, as decided earlier.

## 9. Known limitations

- Hooks are cooperative. A user or agent can disable them.
- Guard rules are heuristics.
- Schemathesis runs stateless.
- Fast-mode test selection follows static Python imports.
- Codex hooks need trust. Windows is unverified.
- Four of the eight Python defects need new tests: Hipson can only run, block and prove, not invent them.

## 10. Rollback

Every change sits on the branch.
- `hipson disable` removes project hooks, skills, the MCP entry and the AGENTS.md section. Backups are kept under `.git/hipson/backups/`.
- Deleting `.git/hipson/` removes all of Hipson's local state.
- The installed 1.8.1 release and its ledger are untouched.
