# ADR 0001: verification first, orchestration optional

- Status: proposed (draft PR, awaiting owner review)
- Date: 2026-12-20

## Context

Hipson started as a task ledger and lead/worker orchestration layer for coding agents. An internal comparison of
the same tasks run three ways (native agent, native agent with instructions, agent driven through the Hipson ledger)
found that the ledger route took about twice as long and gave no quality gain. A ~90-line Stop-hook gate that ran the project's tests matched most of the benefit. All guarantees were cooperative: an agent could skip the ledger.

Current agents (Claude Code, Codex) already plan, edit, use language servers and run subagents well. Their weak
point is verification. They stop before the checks run, run the wrong subset, misread the output, or make a
check pass by weakening it.

## Decision

Hipson's default path becomes a deterministic verification layer (`hipson.checks`) that existing agents use
directly:

1. Detect what the project already uses and select only the checks the change touches (`fast`, `standard`, `deep`).
2. Report six honest statuses. A missing tool, a crash, a timeout or zero tests run is never `passed`, and every
   pass states its guarantee (example tests, property-based testing, contract fuzzing, simulation, bounded model
   checking).
3. Screen every diff for weakened verification and require a written reason to accept it.
4. Prove that a new regression test detects the change by running it on a pristine copy of the base revision.
5. Integrate natively with project-local, reversible Stop/SessionStart hooks and a skill for Claude Code and
   Codex, plus a six-tool MCP profile. The CLI works on its own. Hipson makes no model calls and runs no
   background services.
6. Do not duplicate language servers. Use ast-grep for structural search and a Python import graph for test
   impact. Type-resolved navigation is left to native LSP or Serena.

The task ledger, multi-agent commands and the `full`/`lead` MCP profiles stay available and unchanged. They are
no longer the recommended default.

## Consequences

- Positive: little added latency (0.17 s with no change, seconds for a typical fast check). Failures come with
  actionable output (file:line, shrunk counterexamples, curl reproductions). The layer also works for a person
  at the terminal.
- Negative: enforcement stays cooperative, because hooks can be ignored or removed. The guard's rules are heuristics
  that need acknowledgements for intended changes. Formal tools (Quint verify, Kani) need optional heavy
  toolchains and are reported as unavailable without them.
- Migration: nothing is removed. `hipson enable` and `hipson disable` are reversible, and backups go to
  `.git/hipson/backups/`. Existing ledgers, configs and MCP registrations are untouched.

## Alternatives considered

- Keep the ledger as the default and add verification inside it. Rejected: the overhead is measured, the
  benefit is not.
- Hooks only, without a CLI. Rejected: the same checks must be available to people, CI and agents without
  hooks (Codex needs explicit hook trust).
- A vector-store memory of past failures. Deferred: no evidence yet that it helps. The JSON results under
  `.git/hipson/` keep the door open.
