"""Verification-first engineering environment for single coding agents.

The package detects what a project already uses (tests, type checkers, linters, property-based tests,
API contracts, formal models), runs only the checks that apply to the current change, and returns
compact, actionable feedback with an honest status. It adds no model calls and no background services.

Modules:
- model: result statuses, check specs and the report shape.
- toolchain: executable resolution (project-local first) with Windows/WSL awareness.
- profile: project detection.
- planner: adaptive check selection.
- parsers: tool output to statuses and file:line diagnostics (pytest/Hypothesis/Schemathesis, ruff, mypy,
  pyright, tsc, eslint, vitest/jest/fast-check, cargo, Kani, Quint).
- runner: bounded execution, tree fingerprint binding and caching.
- gitutil: side-effect-free git reads (no filter drivers, textconv or external diff).
- contracts: OpenAPI breaking-change diff and implementation-vs-contract drift.
- integrity: detection of verification weakening in a diff.
- regression: proof that a regression test fails on the base tree and passes on the current one.
- codeintel: structural search (ast-grep), changed symbols, import graph and impact analysis.
- hooks / activate: native agent integration (Claude Code, Codex) with backup and rollback.
- cli / mcp_dev: the `hipson profile|check|guard|prove|code|hook|enable|disable` commands and the lean
  `--profile dev` MCP server.
"""
