# Lesson pilot

A small offline loop that learns one builder instruction from completed work. It is off by default: nothing changes
until a lead puts a `lesson` into a flow spec, and removing that field restores the baseline.

```bash
.venv/bin/python scripts/lesson_pilot.py                    # the whole loop on fixtures (Linux/WSL2, about 35 s)
.venv/bin/python scripts/lesson_pilot.py --propose PROJECT  # read-only: what your real ledger supports today
```

No step calls a model or the network. The fixture workers are scripts, so the results show that the mechanism works.
They say nothing about whether a real agent follows the instruction.

## The loop

1. **Evidence.** A task counts when an independent reviewer found a blocking or major defect that a builder then
   fixed, after the lead's latest check had passed. The ledger does not record why a finding happened, so the lead
   adds that once the work has ended, using a word from a fixed list:

   ```bash
   hipson task event --task T-0007 --actor claude --type cause --summary edge-cases --ref F-0003
   ```

2. **Proposal** (`brief_lessons.propose`). The candidate names the instruction, the scope it applies to, and the tasks
   and findings behind it. It needs three different tasks of one project and scope, from the last 90 days, that make
   up at least half of the comparable tasks. Otherwise the answer is `abstained`, with the reason and the counts.
   Repeated findings or repeated objectives count once. Tasks with an override or an earlier lesson do not count.
3. **Evaluation** (`brief_lessons.decide`). Separate cases run with and without the lesson, with the same checks,
   reviewer and worker configuration. Any case that becomes incorrect rejects the candidate. To qualify, at least two
   cases need fewer repair rounds and none may need more. An unfair or incomplete comparison gives `abstained`.
4. **Approval** (`brief_lessons.apply`). A qualified candidate and the approver's name produce a copy of the flow spec
   with the lesson. The builder brief gets one extra line when the builder's scope lies inside the lesson's scope. The
   reviewer brief, checks, review gate and repair limits do not change.

## What keeps it constrained

- Evidence can only select a text from `LESSONS` in `src/hipson/brief_lessons.py`. Finding text, worker reports and
  logs are never read, and the objective is only hashed.
- The flow's spec digest covers the lesson, so a resumed flow cannot change it. The flow's start event records it.

## Known limits

- Actor labels are not authenticated. `apply` checks the evaluation and the approval, but a lead who writes the
  `lesson` field by hand bypasses it, just as they can write any other part of the spec.
- A discovery case that was reworded is not recognised as the same case in the evaluation.
- Evidence belongs to one project path, so another worktree of the same repository starts without any.
- Three or four cases cannot separate a small effect from noise. A trial with real agents needs repeated runs.
