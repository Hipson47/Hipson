# Learning loops (design proposal)

Status: proposal, 2026-12-05. Nothing here is shipped except what the "Today" lines name.

Hipson's user is an agent. The owner cannot watch every run, so Hipson has to notice two things itself:

1. **Work mistakes.** Defects its workers keep making. Goal: the same kind of defect stops coming back.
2. **Tool friction.** Places where Hipson itself got in the agent's way. Goal: a ranked, evidence-backed backlog
   the owner can develop the tool from, instead of guessing what agents need.

Both loops follow the same rule as the roadmap: nothing is promoted automatically. Evidence proposes, a human
approves, and the result is measured after it ships. Ledger text (finding titles, worker reports, logs) never
becomes an instruction.

## Loop 1: learn from work mistakes

| Step | Today | Target |
|---|---|---|
| Signal | Review findings (blocking/major, fixed by a builder) that passing lead checks missed | Also: failed verifications, repair rounds, overrides, tasks reopened after `done` |
| Cause | Lead records `task event --type cause --summary <cause> --ref F-…` (rule since 2026-12-05) | Hipson suggests a cause from structured fields, the lead confirms |
| Pattern | Same cause in ≥3 distinct tasks and ≥50% of comparable tasks, grouped by exact builder scope | Group by project and cause; scope only narrows. Exact scope never accumulates on real work |
| Remedy | One fixed text (`edge-cases`) added to matching builder briefs | One fixed remedy per cause, for the role that can act on it (see below) |
| Evaluation | Scripted workers on held-out fixtures: proves the plumbing, not the effect | Recurrence after rollout (below); live A/B on agent e2e fixtures only with the owner's OK (quota) |
| Approval | A name in the flow spec's `lesson` field | Ledger events `lesson_approved` / `lesson_retired` per project, written by the owner's lead |
| Use | Only flows whose spec carries `lesson` | `task flow` loads the project's active lessons itself; `audit` records which ones ran |
| Retirement | None | Every lesson has an expiry (e.g. 20 tasks or 60 days). If its cause did not drop, Hipson proposes retiring it |

### Cause vocabulary and remedies

Each cause maps to at most one fixed, reviewed text. New causes and texts are added by a code change the owner
approves, never generated from ledger content.

| Cause | Meaning | Remedy target | Remedy text (draft) |
|---|---|---|---|
| `edge-cases` | Inputs or boundaries the objective implies but checks skip | Builder | Shipped in the pilot |
| `contract-parity` | New code skipped rules an existing function applies | Builder | Find the existing code that enforces the same rule and mirror every condition, or say why not |
| `test-gap` | Tests miss a state or shape the change introduces | Builder | Every new state or branch gets a test that asserts it |
| `unverified-assumption` | Relied on external behaviour nobody checked | Builder | Check external behaviour with a probe or the primary source before relying on it |
| `other` | None of the above | None | Counted, never taught |

The reviewer brief stays unchanged: an independent review must not be steered by what the builder was told.

### Measuring that it works

The pilot's fixtures cannot show that a real agent improves. The real measure is recurrence:

- Before rollout: rate of the cause per reviewed task in the project (already computable).
- After rollout: the same rate over tasks that carried the lesson (`audit` marks them).
- Keep the lesson only if the rate drops and repair rounds or tokens per task do not grow (usage is recorded
  since 1.8). Otherwise retire it. This matches the roadmap item "shipped only if recurrence drops without
  extra cost".

Data reality: across all projects, 5 reviewed tasks had a defect that passed checks (9 findings). No cause
yet reaches 3 tasks. Loop 1 will learn slowly; that is expected and is why abstaining is the default.

## Loop 2: tool friction to development backlog

The roadmap already says it is ordered by "the friction the lead hits", but nothing records that friction.

### Capture

- **Agent-reported (works today, no code change).** When Hipson gets in the way, the lead records
  `hipson task event --task T-… --actor <lead> --type tool-friction --summary "<kind>: <command>: <one line>"`.
  Kinds: `bug`, `confusing-refusal`, `missing-feature`, `workaround`, `docs-wrong`, `slow`. One line, no
  prompts, paths outside the project, secrets or logs.
- **Worker-reported (later).** An optional `tool_feedback` list in the worker result schema, same fields, so a
  worker can say "the brief lacked X" without the lead noticing.
- **Automatic (later, opt-in).** Counts only: coded refusals by `code`, gate overrides, timeouts, reaped
  assignments, repeated identical commands within a task. These need no agent effort and no text.

### Report

`hipson feedback report` (read-only, new): groups friction by kind and command, with counts, first and last
seen, Hipson versions and example task IDs. Output is a Markdown backlog the owner can read in a minute and
turn into roadmap items. Ranking: count × severity, recent first.

### Closing the loop

An item fixed in version X is marked resolved with that version. Friction of the same kind and command after X
reopens it, so the tool, like the workers, is checked for not repeating its mistakes.

## Guardrails

- Opt-in, project-scoped, reversible: removing an approved lesson restores the previous briefs byte for byte.
- Gates never weaken: verification and independent review run with or without lessons.
- Approval is a ledger event by the lead after the owner's yes; the spec field alone is not trusted (today a
  lead can write it by hand: known gap).
- Reports carry counts, IDs and fixed vocabulary only.

## Rollout

1. **Now:** cause labels (done) and `tool-friction` events through existing CLI (lead rule). No code.
2. **Small, offline:** `hipson feedback report`; group lesson evidence by project and cause; cause suggestions.
3. **Lesson lifecycle in the ledger:** approved/retired events, automatic loading in `task flow`, expiry and
   recurrence report.
4. **More remedies:** texts for `contract-parity`, `test-gap`, `unverified-assumption`, each approved by the owner.
5. **Live evaluation:** a lesson tried on real agents on e2e fixtures. Uses quota, so only with the owner's OK.

## Decisions for the owner

- Is the cause list above right for how you work, or are there causes you see often that are missing?
- Should workers report tool friction (step 2), or only the lead?
- Expiry for a lesson: 20 tasks or 60 days, whichever comes first?
