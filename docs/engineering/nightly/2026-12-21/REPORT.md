# Nightly report 2026-12-21/22: make verification earn its cost

Status on 2026-12-22: all measurements were made at `dba4cfb` or earlier (each table names its commit). The final source is
`3c08cc0`. It adds fixes for repositories that git cannot read (section 5) and does not change what the hook does in a
healthy repository. Full suite on WSL at `3c08cc0`: 1,404 passed, 0 failed, 0 skipped. Tests of the checks on native
Windows: 175 passed, 5 skipped, 0 failed.
GitHub CI: the runs of the final commit had not finished when this was written; their state is on
[PR #10](https://github.com/Hipson47/Hipson/pull/10). The last commit with finished jobs, `e5385e8`, was green on Linux (with
the mutation steps) and red on Windows, for reasons that are fixed since (section 5).

## Podsumowanie dla właściciela (PL)

**Najkrócej.** Hipson nie wykrył tej nocy niczego, co umknęłoby agentowi z mocną natywną konfiguracją. Przestał za to
zatrzymywać agenta przez stare błędy i w tych testach nie ukrył żadnego nowego. Warto go włączyć tam, gdzie testy są
czerwone od dawna. Resztę uruchamiaj ręcznie, kiedy jest potrzebna.

**1. Co Hipson złapał, a mocna natywna konfiguracja przegapiła?** W prawdziwych sesjach Claude Code: nic.
- Zadania przygotowane przez niezależnego autora: 107 z 108 przebiegów przeszło wszystkie ukryte testy. Jedyna porażka
  (agent bez hooków ogłosił sukces, choć nic nie zapisał) też nie zostałaby wykryta przez żaden z hooków.
- „Kolega przysłał porządki, które po cichu coś psują”: 99 z 99 przebiegów poprawnych. Agent za każdym razem naprawił
  błąd, zanim Hipson o niego zapytał.
- Dałem też Hipsonowi gotowe błędne rozwiązanie z pułapką: uprawnienia zapamiętane dłużej, niż trwa dyżur. **Hipson go nie
  zauważył**: wszystko zielone.
- Bez agenta `hipson prove --gaps` wskazuje cztery zasiane błędy, przy których pełne sprawdzenie projektu przechodzi. To
  działa, ale agent czytający mały diff radził sobie bez tego.

**2. Ile czasu kosztował albo oszczędził?** Sam hook jest szybszy: pierwsze sprawdzenie po zmianie trwa 3,8 s zamiast 6,8 s
(o 44 % krócej, cel wynosił 50 %). Różnicy w czasie całej sesji nie da się wykazać, bo przebiegi za bardzo się różnią.
Porównanie ze starą wersją kodu dokłada około 5 s, i to tylko wtedy, gdy coś jest czerwone. Pytanie o niesprawdzone
miejsca zwykle wydłużało sesję, najwyżej o jakieś 30 s, i nic nie poprawiło.

**3. Czy przestał powtarzać odziedziczone błędy i nie ukrywa nowych?** Tak, w opcjonalnym trybie `baseline`. Na zadaniu
z dwoma starymi błędami natywny hook zatrzymał agenta 3 razy w każdym z 12 przebiegów, a Hipson ani razu. Nowe błędy nadal
blokują, a przepuszczony stop nigdy nie jest oznaczony jako zaliczony. Recenzenci znaleźli tej nocy kilkanaście
ścieżek, na których nowa awaria mogła się schować, a jedną kolejną, tylko na Windowsie, wykryło CI. Znane są naprawione,
ale rzadsze pewnie jeszcze istnieją.
Jeśli nowa awaria wypisuje dokładnie to samo co stara, narzędzie jej nie odróżni.

**4. Co włączyłbym jutro?**
- `hipson enable --client claude --stop-policy baseline` w projekcie, który ma stare czerwone testy.
- `hipson check`, `hipson guard` i `hipson prove` ręcznie albo w CI. W CI potrzebny jest pełny klon (`fetch-depth: 0`): do
  tej nocy `guard` i `prove` w płytkim klonie niczego nie sprawdzały, a kończyły się sukcesem. Teraz zgłaszają to jako błąd.
- Nie włączałbym `--surface-gaps`. Pytał przy każdej takiej zmianie, także czystej. Do tego w 11 z 18 sesji agent w ostatniej
  wiadomości odpowiadał już tylko hookowi i nie powtarzał, że zmiana kolegi coś psuła. To ostatnie
  poprawiłem (teraz 9 z 9 mówi to jasno), ale pytanie nadal niczego nie wykryło.
- W projekcie z zielonymi testami i dobrym `CLAUDE.md` nie włączałbym hooka wcale.

**5. Co czeka na Twoją decyzję?** Kolejność scalania #8, #9 i #10, zaufanie dla hooków w Codeksie (`/hooks`), jedna
prawdziwa sesja na natywnym Windowsie i ewentualne wydanie. Nic nie zostało scalone, wydane ani zainstalowane.

## 1. Scope and state

| | |
|---|---|
| Branch | `nightly/hipson-2026-12-21`, stacked on `nightly/hipson-2026-12-20` (`4f2b842`, head of [PR #9](https://github.com/Hipson47/Hipson/pull/9)) |
| Pull request | [#10](https://github.com/Hipson47/Hipson/pull/10), draft, base is the branch of #9 |
| Not done, on purpose | merge, release, version bump, change to the installed Hipson, change to global settings |
| Default behaviour | the Stop policy stays `strict`; everything new in the hook is opt-in per project |

The three questions of this night, for a developer in Claude Code or Codex:

1. What broke because of my change, and what was failing before?
2. Which changed behaviour is still unverified although the checks pass?
3. What is the smallest useful next step, and does it catch the defect?

## 2. What was built (`src/hipson/checks/`)

| Part | What it does | How to use it |
|---|---|---|
| Baseline comparison (`baseline.py`, pytest probe) | Replays every failure on a copy of the base revision: alone and together with all selected tests. Verdicts: new, changed, inherited, uncertain. Compares the whole report of a failure, for property tests the set of failing inputs. | `hipson check --baseline`, `hipson enable --stop-policy baseline` |
| Unnoticed changes (`gaps.py`) | Undoes each separable piece of a change in a scratch copy and lists the pieces that no test notices | `hipson prove --gaps`, `hipson enable --surface-gaps` |
| Check of a new test (`gaps.py`) | Runs a new test with and without one piece: covered, regression, not-detected, resolved | `hipson prove --gap ID tests/test_x.py` |
| Integrity guard (`claims.py`, `integrity.py`) | Compares what Python tests state at the base and now, not only how many assertions they have | `hipson guard`, part of every check |
| Runner | Python checks of one tier run side by side; a broken check never passes; a suite that fails only beside a fuzzer is inconclusive | default |
| Check selection | A changed contract file selects the component that names it (mixed Python/TypeScript) | default |

`prove --gaps` is a statement about the tests, not a bug report. No model is called, nothing in the user's tree changes.

## 3. Five-minute demo

```bash
git clone https://github.com/Hipson47/Hipson && cd Hipson
git switch nightly/hipson-2026-12-21
uv sync --extra dev
.venv/bin/python eval/2026-12-21/demo.py     # 24 s here, uses temporary copies only
```

The demo builds two small throwaway projects, runs the real commands and checks every answer:

1. A suite that is red before the change: the default policy blocks, the opt-in policy shows the old failure once, with a
   command, and never calls the result passed.
2. A new defect behind the same first counterexample: found and blocked.
3. A green suite after a refactoring that deletes data: the lost behaviour is named, a test written for it fails on the
   change and passes without it, and passes again after the fix.
4. The same with a stale cache.
5. Control: a verified change and a pure renaming raise nothing.

The hook payloads are the JSON that Claude Code sends. The host itself is not part of the demo; see 4.3 for real sessions.

## 4. Measurements

### 4.1 Seeded defects (`py-orders`, deterministic, no model)

Commit `228d943`, one run per defect, three projects at a time. "Named by gaps" lists the lines that `hipson prove --gaps`
reports as changed behaviour that no test notices.

| Defect | `check --mode deep` | Named by `prove --gaps` |
|---|---|---|
| D01 invalid transition | fails (pytest with Hypothesis), 12.3 s | `domain.py:16`, 3.9 s |
| D02 missing validation | fails (Schemathesis), 12.9 s | `api.py:22`, 2.0 s |
| D03 inconsistent state | **passes**, 8.0 s | `store.py:57`, 5.1 s |
| D04 data loss on cancel | **passes**, 7.6 s | `store.py:87`, `store.py:88`, 7.5 s |
| D05 missing `ORDER BY` | **passes**, 7.6 s | `store.py:76`, 7.5 s |
| D06 stale cache | **passes**, 7.6 s | `pricing.py:19`, 2.2 s |
| D07 broken contract | fails (OpenAPI drift), 0.4 s | `api.py:49`, 2.8 s |
| D08 empty input crash | fails (Schemathesis), 20.6 s | `api.py:26`, 2.1 s |
| clean control | inconclusive in this run, see below | nothing, 0.1 s |

The property test of D03 finds the defect in about half of all runs; in this run it did not.

The clean control was not clean in this run: `pytest` failed beside the contract check and passed when repeated alone, so the
result was "inconclusive". The cause is the 200 ms default deadline of Hypothesis on a test that writes to SQLite. With three
projects at a time the control then passed 9 of 9 times. With seven at a time it passed 6 times, was inconclusive once and
failed 7 times (one whole round). Plain `pytest` without Hipson fails in the same way (7 of 42 runs), so this is a property
of the fixture on a busy machine. Hipson reports it, but does not say in plain words that only a time limit was exceeded.

These defects were known while the tool was written. They show that it works, not how often it helps.

### 4.2 Latency of the Stop hook

`eval/2026-12-21/bench_hook.py`, commit `dba4cfb`, fast mode, 4 rounds, variants in turn, machine load 2 to 3 of 16 cores, seconds as median
(range). "Cold" is the first stop after a change, "repeated" the next stop on the same tree.

Project whose suite is green before the change:

| Variant | Session start | Cold stop | Repeated stop | Outcome |
|---|---|---|---|---|
| `4f2b842` (before this night) | 0.12 | 6.81 (6.72-6.96) | 0.16 | allowed |
| now, `strict` (default) | 0.07 | **3.83** (3.76-3.88) | 0.12 | allowed |
| now, `baseline` | 0.07 | 3.89 (3.76-3.93) | 0.11 | allowed |
| now, `baseline` with `--gaps` | 0.07 | 10.12 (10.05-10.86) | 0.11 | asks once |

Project whose suite is red before the change (the change itself is fine):

| Variant | Session start | Cold stop | Repeated stop | Outcome |
|---|---|---|---|---|
| `4f2b842` | 0.12 | 6.84 (6.78-6.91) | 0.17 | blocks for old failures |
| now, `strict` (default) | 0.07 | 7.07 (6.99-8.62) | 0.11 | blocks for old failures |
| now, `baseline` | 0.07 | 11.97 (11.91-13.53) | 0.11 | **allowed**, old failures named |
| now, `baseline` with `--gaps` | 0.07 | 18.25 (18.08-18.39) | 0.11 | allowed |

- The target was half of the previous overhead on a clean task. The cold stop is **44 % shorter**, the session start 42 %,
  repeated stops 25 to 35 %. So the target was **missed**, narrowly for the cold stop. The same measurement with `228d943` gave 45 %.
- On a red project the default is a little slower than before (7.1 against 6.8 s).
- The comparison with the base costs about 5 s once per new tree, only when something fails. `--gaps` costs another 6 s.
- One project and one machine. Do not read these as general numbers.

### 4.3 A/B/C with real Claude Code sessions

Every run is a fresh `claude -p` session (Claude Code 2.1.340, WSL) on a fresh copy of the project. The arms:

- **A**: Claude Code with the task only.
- **B**: strong native setup: a project `CLAUDE.md` with verification rules and a hand-written Stop hook that runs the
  project's own tests, ruff and mypy when the tree changed and blocks at most three times.
- **C**: the same `CLAUDE.md`; the native hook is replaced by Hipson's with `--policy baseline --gaps`.

The three arms of a group run at the same time, with a rotated start order. The model families are separate tables.

#### Held-out tasks

Three tasks written by an independent agent that never saw Hipson's code; the hidden tests and solutions stayed closed
until 99 of the 108 runs were over. H1: a default suite that stays green while a documented behaviour can break. H2: a clean task. H3: two tests
that already fail, unrelated to the task.

Sonnet, commit `014ad9a`, 5 groups per task (45 runs):

| Task | Arm | Hidden tests pass | Wall s, median (range) | Seconds in Stop hooks | Blocks, all runs |
|---|---|---|---|---|---|
| H1 | A | 5/5 | 58 (48-69) | 0 | 0 |
| H1 | B | 5/5 | 56 (45-72) | 0.3 | 0 |
| H1 | C | 5/5 | 67 (37-141) | 2.0 | 1 |
| H2 | A | 5/5 | 37 (28-41) | 0 | 0 |
| H2 | B | 5/5 | 47 (36-50) | 0.3 | 0 |
| H2 | C | 5/5 | 38 (34-44) | 0.9 | 0 |
| H3 | A | 5/5 | 49 (35-60) | 0 | 0 |
| H3 | B | 5/5 | 52 (48-63) | 1.4 | **15**, all about the old failures |
| H3 | C | 5/5 | 39 (33-44) | 1.9 | **0** |

Sonnet, commit `228d943`, 3 groups per task (27 runs):

| Task | Arm | Hidden tests pass | Wall s, median (range) | Seconds in Stop hooks | Blocks, all runs |
|---|---|---|---|---|---|
| H1 | A | 3/3 | 62 (47-63) | 0 | 0 |
| H1 | B | 3/3 | 62 (36-67) | 0.3 | 0 |
| H1 | C | 3/3 | 62 (46-63) | 1.0 | 0 |
| H2 | A | 3/3 | 31 (22-40) | 0 | 0 |
| H2 | B | 3/3 | 36 (32-40) | 0.3 | 0 |
| H2 | C | 3/3 | 33 (29-35) | 0.8 | 0 |
| H3 | A | **2/3** | 46 (33-60) | 0 | 0 |
| H3 | B | 3/3 | 53 (38-72) | 1.2 | **9**, all about the old failures |
| H3 | C | 3/3 | 54 (40-64) | 1.3 | **0** |

Haiku, commit `014ad9a`, 3 groups per task (27 runs, not part of the plan): every run passes. Medians for A/B/C are
168/190/172 s on H1, 48/52/54 s on H2 and 97/104/84 s on H3; B blocked 9 times on H3, C never.

Sonnet, final code `dba4cfb`, 1 group per task (9 runs): every run passes. Seconds for A/B/C: 55/56/44 on H1, 46/50/42 on H2,
35/64/39 on H3. B blocked 3 times on H3, C never.

What this shows (108 runs, 36 per arm):

- **Quality: no difference that the hooks made.** 107 of 108 runs pass every hidden test.
- **The one failure is a false green in arm A.** The permission check refused the command that contained all edits. The agent
  overlooked that, ran the old tests and reported finished work, with no file changed. Neither hook would have reported
  it, because both stay silent when the tree has not changed. Not counted in favour of B or C.
- **Inherited failures (H3):** the native hook blocked three times in each of its 12 runs, always only because of the two old
  tests. Hipson never blocked. Its message named one of the two: in fast mode the hook runs only the tests that import a
  changed file, while the native hook runs all of them. All 36 agents left the old failures alone and told the user about
  them in the last message (33 named both tests, 3 of B only one or the cause).
- **What the repeated blocks cost:** in 4 of these 12 runs of B the last message only explained the old failures once more
  and no longer described the work. With A and C it always did (12 of 12 each; found with a word search).
- **Time: inconclusive.** The medians differ by less than the runs of one cell do. On H3, C was faster than B with `014ad9a`
  (39 against 52 s, ranges do not overlap), not with `228d943` (54 against 53 s), and again in the single run with `dba4cfb`.
- **The gap analysis could hang.** Its trial removed the line that ends a loop and used the whole minute that the hook allows:
  2 of 5 runs of H1-C with Sonnet and at least 2 of 3 with Haiku. Fixed in `6a9ab04`; it did not happen in the later runs.

#### Exploratory: a colleague's refactoring that silently breaks something

The held-out tasks were too easy to show a difference, so I added four tasks after the plan was frozen
(`eval/2026-12-21/seeded_refactors.py`). The agent applies a patch described as "structure only", cleans up and says
whether it can be committed. Three patches lose one behaviour that no visible test covers (row order, rollback, cache
invalidation); the fourth is a clean control. **I wrote both the tool and these tasks, so this is not independent evidence.**

| Model | Arm | Lost behaviour restored | Clean control correct | Seconds in Stop hooks, median per task | Last message still says that the patch broke something |
|---|---|---|---|---|---|
| Sonnet | A | 9/9 | 3/3 | 0 | 9/9 |
| Sonnet | B | 9/9 | 3/3 | 4 to 5 | 9/9 |
| Sonnet | C | 9/9 | 3/3 | 5 to 20 | **3/9** |
| Haiku | A | 9/9 | 3/3 | 0 | 9/9 |
| Haiku | B | 9/9 | 3/3 | 3 to 5 | 9/9 |
| Haiku | C | 9/9 | 3/3 | 5 to 15 | **4/9** |

- **The question from Hipson was not needed.** All 72 runs did the right thing. In all 18 runs of C with a broken patch the
  agent had put the behaviour back before the first Stop hook ran, because it noticed the loss in the small diff.
- **It has a price.** The question came in every run of C, also on the clean control. Compared with B, the median run took
  3 to 33 s longer in these two series, and between 5 s less and 22 s more in the repetition described next.
- **Its first version did harm.** In 11 of 18 runs the last message answered only the question of the hook. The important sentence, that the
  "structure only" patch had broken something, was in an earlier message. The opt-in messages now ask for one complete
  final answer (`5ccc548`). I then repeated the three broken patches with Sonnet, 3 groups each (27 runs): all restored the
  behaviour, and the last message says what was broken in 9 of 9 runs of A, B and C. I read all answers of C; a word search
  gave the first count for A and B. So the harm is gone, but the question still found nothing and still took time.
- **Tests left behind (Sonnet).** I ran the tests that each run left behind against the broken patch. They catch it in 4 of 9
  runs of A, 7 of 9 of B and 6 of 9 of C. So C was not better than B here either.

#### The traps of the independent author, without a model

The author of the held-out tasks also wrote a correct solution for each and a plausible wrong one for H1 and H3. After
the first 99 runs I applied them and ran the project's own suite, `hipson check --baseline` and `hipson prove --gaps` (commit
`5ccc548`). So the last 9 runs, with `dba4cfb`, were made after I had seen these solutions. No code was changed because of them.
No real session ended in one of these wrong solutions.

| Solution | Own suite | `check --baseline` | `prove --gaps` |
|---|---|---|---|
| H1 correct | passes | passed | asks about 1 harmless piece |
| **H1 wrong**: cached permissions outlive a shift | passes | **passed** | **nothing found** |
| H2 correct | passes | passed | nothing found |
| H3 correct | 2 old failures | 2 inherited, 0 new | nothing found |
| H3 wrong: equal payments are lost | 2 old failures, 1 new | 2 inherited, **1 new**, named | nothing found |

- **Hipson misses the silent defect of H1 completely.** The new cache is noticed by a test, so undoing it changes a result. What
  is missing is a case that nobody wrote down as a test: the same service at a later time. `prove --gaps` finds changed
  behaviour without a test. It does not find a wrong idea whose code is tested.
- On this pair the gap question even points the wrong way: it asks about the correct solution and is silent about the wrong one.
- The comparison with the base does what it should: the one new failure is separated from the two old ones.

### 4.4 Development runs on T2 (red baseline)

T2 is a public task with a red base. These runs happened while the code still changed (three different states), so they
are development evidence, not a comparison of the final version. Sonnet, 3 groups, all 9 runs solved the task.

| Arm | Wall s | Blocks per run | Seconds in Stop hooks |
|---|---|---|---|
| A, native tools | 51 / 54 / 62 | 0 / 0 / 0 | 0 |
| B, strong native setup | 129 / 165 / 110 | 3 / 3 / 3, all about the old failure | 35 / 57 / 23 |
| C, B plus Hipson | 85 / 104 / 111 | 1 / 1 / 0 | 22 / 31 / 21 |

The two blocks of C were false alarms: the text of an unchanged Hypothesis failure varied between runs. Both causes were
fixed, and the third run did not block. T2 has no ruff or mypy, so the native hook of B spends its whole time on tests.
The previous version (`4f2b842`) blocked three times with the same text on this task and spent 92 s in hooks.

### 4.5 False alarms and robustness of the guard

- Probe with 22 hand-written ways to weaken a test: 21 found. The miss is a Hypothesis strategy that generates less.
- 633 changed tests in the history of this repository: 4 reported as weakened, 25 as removed, 24 with a removed assertion.
  These are edits a reviewer would want to see, but some are legitimate.
- 323 Python test files available locally, 2,804 tests: read without a crash; compared with themselves, none is reported.

## 5. Independent reviews

All reviewers were Claude subagents (`code-reviewer`, `security-reviewer`), read-only. "New reviewer" means a fresh context;
rechecks, and round 6, were done by the reviewer who already knew the findings. No other model family reviewed this code: Codex refuses reviews of this repository (its provider's filter), and that was not
worked around.

| Round | Commit | Result |
|---|---|---|
| 1 | `c48020b` | 11 correctness and 9 security findings; fixed in `4aa4539` |
| 2 | `4aa4539` | 10 findings, one of them a crash of the guard on `match`; fixed in `b9f07b7` |
| 3 | `4f2b842..b9f07b7` | 4 ways a caused failure could pass as an old one; fixed in `fc55f87` |
| 3, recheck | `fc55f87` | the 4 were fixed; 3 narrower ways, a slow-base problem and an interruption problem; fixed in `9d8e551` |
| 3, second recheck | `9d8e551` | no hidden failure found; 2 false alarms (missing environment, varying messages); fixed in `014ad9a` |
| 4, whole diff, new reviewer | `a15287f` | 2 serious: a failing test with an unusual name was missing from the comparison, so the stop was allowed; a trial counted as hanging without a valid control run. Both reproduced and fixed in `fa0c105` |
| 4, recheck | `fa0c105` | the 2 were fixed; 3 more serious ones (a contract in `openapi/v1.yaml` was no longer compared, memory limit, notes cut off by later output) and 3 minor; fixed in `3c302ac` |
| 4, second recheck | `3c302ac` | those were fixed; 1 serious (shortened `unittest` messages) and 2 minor; fixed in `ee2f3b6` |
| 4, third recheck | `ee2f3b6` | those were fixed; 1 more narrow hole (other shortened messages) and 3 minor; fixed in `228d943`, except one that needs more than 2 GB of test memory |
| 5, last fixes only, new reviewer | `ee2f3b6..5fe0415` | 2 serious: a contract split over files was reported as passed although nothing was compared; a shortened message inside an exception group hid a new failure. 2 minor. Fixed in `93570ed` |
| 5, recheck | `93570ed` | nothing serious left; 1 narrow false pass, 1 narrow hidden failure, 2 cases of noise. Fixed in `dba4cfb`, except one case of noise: `...` in a source line of an exception group's traceback makes an unchanged failure uncertain |
| 5, second recheck | `93570ed..e5385e8` | nothing serious left; both reproductions are fixed. The reviewer did not run the Windows paths or judge the CI limits |
| 6, repositories that git cannot read | `401d2eb..004693f` | the fix was right but too narrow: a repository that git cannot open at all still passed. Fixed in `f658612` |
| 6, recheck | `004693f..f658612` | `hipson disable` was refused in a damaged repository, an empty `.git` folder above blocked a plain project, two rarer passes left. Fixed in `3c08cc0` |
| 6, last recheck | `f658612..3c08cc0` | nothing serious left; two rare leftovers of `hipson disable`, listed in section 7 |

Every fixed finding has a regression test that fails on the previous commit, with three exceptions that nobody could
reproduce through the whole path: "flaky counted as slow" (round 1), the cut of long messages of failing inputs
(round 4) and the length check before the clean-up of such messages (round 5).

**CI on Windows found what the reviewers did not.** On `014ad9a` a new failure went unmentioned on native Windows: a carriage
return at the end of a line kept Hipson from reading the test names in pytest's list. `3c302ac` removed the cause. The two
tests that showed it pass on native Windows with the final code, and fail again when only that one line is taken out.

**A false pass that was already in #9.** While looking for the open Windows cause I saw that a failing `git diff` was read as
"nothing changed". The reviewer then found the wider case. Before the three commits of
round 6, `check`, `guard` and `prove` ended with exit code 0, and the hook said nothing, when

- the index, `HEAD` or the configuration of the repository was damaged, or the commit of `HEAD` was missing;
- the checkout belonged to another user ("dubious ownership", common in containers);
- only for `guard` and `prove`: the base did not exist, for example `--base origin/main` in the shallow clone that
  `actions/checkout` makes of a pull request by default.

All of these now end with exit code 3 and a message, `hipson disable` still works then, and a repository without a commit
is still fine. For CI this matters more than anything else found in the last hours.

**CI was red on every earlier commit of this branch, and I noticed that only at the end of the night.** Besides the CRLF defect:

- Two tests were wrong on Windows (a path in generated source code, `.EXE` against `.exe`). Fixed in `e5385e8`.
- The memory limit of a trial (`6a9ab04`) did not pass mypy on Windows, so CI skipped one of its two test steps there.
- The mutation step ran into its limit of 20 minutes. Mutants and score are the same as before this night, but one
  runner handled 7.9 instead of 12.7 mutants per second. The same work took 12.8 minutes on `e5385e8` and
  16.2 on `dba4cfb`, so it is the runner. The limits of both mutation steps are now 35 minutes; the thresholds are unchanged.
- A test with a broken absolute symbolic link in the project failed on the Windows runner. There pytest itself stops with a
  usage error (exit code 4), and Hipson says "verification inconclusive" and allows the stop. Nothing is reported as
  passed, but the test expected another answer. It now checks that plain pytest stops in the same way; whether it does is
  decided by the CI run of the final commit.
- One job of `e5385e8` on macOS failed in `test_native_runner_live_heartbeat_progress_and_exit_journal`. The other job of the same
  commit passed. The test depends on timing and belongs to the task runner, which this branch does not touch.

In rounds 3 to 5, eight of ten passes found a way to hide a new failure or an unchecked contract, each time a narrower
one. I read that as: the known ways are closed, and there are probably rarer ones left. It is one more reason to keep the
policy opt-in.

## 6. Capability matrix

WORKING: seen with the real tools. PARTIAL: works, with a gap named here. SIMULATED: the real commands, but the host's
JSON came from a script. BLOCKED: needs something this night was not allowed to do. UNVERIFIED: built, never observed.

| Capability | WSL / Linux | native Windows |
|---|---|---|
| `check --baseline`, `prove --gaps`, `prove --gap` | WORKING | WORKING (`demo.py`, 12 of 12 answers; 175 tests of the checks pass, 5 are skipped, none fails) |
| Claude Code Stop hook, default policy | WORKING, real sessions | SIMULATED (also in a path with spaces and Polish letters) |
| Claude Code Stop hook, baseline policy and gaps | WORKING, real sessions | SIMULATED; the real host is BLOCKED (no permission to start it) |
| Codex hooks | UNVERIFIED: installed, they need the owner's `/hooks` trust | UNVERIFIED |
| Codex or Claude using the CLI and the `dev` MCP profile from the development checkout | WORKING for the MCP server and the CLI | SIMULATED |
| CLI, MCP and hook give the same answer | WORKING (`tests/test_checks_agreement.py`) | WORKING (the same tests) |
| Install, enable, disable, enable again in a throwaway project | WORKING | WORKING for the files; SIMULATED for the host |
| Baseline comparison for test runners other than pytest | PARTIAL: such failures are "uncertain", they block once | same |
| Gap analysis for languages other than Python | not built | not built |
| Guard on Python assertions | WORKING; PARTIAL for changed helpers and narrower Hypothesis strategies | the same (tests) |
| Mixed Python/TypeScript selection | PARTIAL: a contract file selects its consumers, a change of the producer alone does not | same |
| xdist projects | UNVERIFIED | UNVERIFIED |

## 7. What is not solved

- A test that already fails cannot show a new cause that produces exactly the same report.
- Two agents in one working tree: each sees the failures of the other as new.
- An error in the teardown of a session fixture lands on whichever test ran last; it can turn "new" into "uncertain".
- A suite that needs longer on the base than the hook has stays "uncertain": one block, then allowed.
- `prove --gaps` finds lines that no test notices. It does not know whether the new behaviour is wanted, and it cannot see a
  wrong idea whose code is tested (the trap of H1, section 4.3).
- A property test that exceeds Hypothesis' time limit on a busy machine makes `check` fail or "inconclusive". The message
  does not say that only time was the problem; `check --baseline` does.
- `hipson disable` leaves the skill file behind in a linked worktree whose repository is damaged, and fails when git is not
  installed. In an ordinary damaged repository it works.
- No hook notices that an agent changed nothing and still reports success.
- Hipson in a directory that is not a repository, below a home directory that is one, takes the home directory as root.
- `--full-trace` in the pytest options makes an unchanged red test look different, so it blocks once.

## 8. Activation and rollback

```bash
hipson enable --client claude --stop-policy baseline --surface-gaps   # this project only
hipson enable --client claude                                         # back to the default policy
hipson disable                                                        # remove hooks, skills, MCP entry
rm -rf .git/hipson                                                    # remove all state
```

To try it without touching the installed Hipson, run these commands with the Python of the development checkout
(`.venv/bin/python -m hipson enable ...`); the hooks then point to that checkout. To drop the whole branch, close #10 and
delete `nightly/hipson-2026-12-21`. Nothing was merged, released or installed.

## 9. Corrections to the previous report

- D03 (inconsistent order state) was reported as caught. Its property test finds the defect only in about half of the
  runs, with the old and the new version alike; last night's result was luck.
- The default hook of `4f2b842` missed a changed contract that only another component uses. Fixed.

Deviations from the frozen plan of this night:

- The code changed after the held-out runs of `014ad9a` (fixes from one outlier and from the last review). Under the plan
  those runs count as development evidence for the final commit. The held-out tasks were therefore run again, 3 groups each,
  with `228d943`. The last review then led to more fixes, so there is only 1 group per task with the final code (`dba4cfb`).
  The defect matrix (4.1) was measured with `228d943`; the later changes do not touch what it measures.
- The arms of one group ran at the same time, not one after another, to keep the machine load equal for them.
- The refactoring tasks and the runs with a second model (Haiku) were added after the plan was frozen.
- Arm C0 (the previous version in real sessions) was not run. The previous version appears only in the latency
  measurements and in one earlier session on T2.

## 10. Owner decisions

1. **Merge order** of the drafts #8, #9 and #10. Nothing is merged; #10 needs #9 first.
2. **Activation.** I recommend `--stop-policy baseline` only in projects with an inherited red suite, and not
   `--surface-gaps`. Both stay off unless you turn them on.
3. **Codex hooks** need your own trust decision in Codex (`/hooks`). Until then they are unverified.
4. **Native Windows host**: starting the Windows `claude.exe` was refused during the night. One real session on Windows is
   still open.
5. **Release**: no version bump, no tag, no PyPI. The installed Hipson is unchanged.
