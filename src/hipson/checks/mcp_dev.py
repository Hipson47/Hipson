"""Lean MCP `dev` profile: six verification tools, compact text results, no ledger and no approvals.

Served by `hipson mcp serve --stdio --profile dev`. It is optional: the same capabilities are CLI commands,
and agents that can run shell commands do not need it. Results are the same compact feedback the CLI
prints, so a failing check costs the agent a few hundred tokens, not a JSON dump.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hipson import __version__

INSTRUCTIONS = (
    "Hipson verification tools. Call check.run after changing code and before saying the work is done; fix what "
    "it reports instead of weakening checks. check.prove shows a new regression test fails on the base revision. "
    "Use your language-server tools for definitions/references; code.search is structural (ast-grep) search."
)

_STR_LIST = {"type": "array", "items": {"type": "string"}}
TOOLS: dict[str, dict[str, Any]] = {
    "project.profile": {
        "description": "Languages, components and the verification tools this project uses.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "check.run": {
        "description": "Run the checks that fit the current change (lint, types, impacted tests, property tests, "
                       "API contract fuzzing, models). Returns failures first with file:line and rerun commands.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
            "mode": {"type": "string", "enum": ["fast", "standard", "deep"], "default": "standard"},
            "base": {"type": "string", "default": "HEAD"},
            "only": _STR_LIST,
            "keep_going": {"type": "boolean", "default": False},
            "baseline": {"type": "boolean", "default": False,
                         "description": "Replay failures on the base and split them into new, changed, inherited, "
                                        "uncertain. The status stays failed."},
        }},
    },
    "check.guard": {
        "description": "Screen the change for weakened tests, assertions, type checks, configuration or specs.",
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": {"base": {"type": "string", "default": "HEAD"}}},
    },
    "check.prove": {
        "description": "Show that new or given test files fail on the base revision and pass on the current tree.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
            "base": {"type": "string", "default": "HEAD"}, "tests": _STR_LIST}},
    },
    "code.search": {
        "description": "Structural code search with ast-grep patterns such as `print($A)` or "
                       "`def $F($$$P): $$$B`. Returns file:line matches and captured metavariables.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["pattern"], "properties": {
            "pattern": {"type": "string"}, "lang": {"type": "string"}, "paths": _STR_LIST}},
    },
    "code.impact": {
        "description": "Changed symbols, dependent modules and the test files that import the changed code.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
            "base": {"type": "string", "default": "HEAD"}, "files": _STR_LIST}},
    },
}


def catalog(project: Path) -> dict[str, Any]:
    return {"artifact_kind": "hipson.mcp_server_catalog", "project": str(project), "profile": "dev",
            "status": "stdio_available", "tools": [{"name": name, **spec} for name, spec in TOOLS.items()]}


def _strings(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be a list of strings")
    return value


def _text(value: Any) -> dict[str, Any]:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def call(name: str, arguments: dict[str, Any], project: Path) -> dict[str, Any]:
    from hipson.checks import baseline, codeintel, integrity, regression, runner
    from hipson.checks import profile as profiles
    from hipson.checks.cli import build_check_plan
    from hipson.checks.model import render_feedback

    if name not in TOOLS:
        raise ValueError(f"unknown tool {name!r}; available: {', '.join(TOOLS)}")
    base = str(arguments.get("base") or "HEAD")
    if name == "project.profile":
        data = profiles.detect(project).to_dict()
        for component in data["components"]:
            component["tools"].pop("scripts", None)
        return _text(data)
    if name == "check.run":
        mode = str(arguments.get("mode") or "standard")
        plan, _ = build_check_plan(project, mode, base, _strings(arguments.get("only"), "only") or None)
        compare = bool(arguments.get("baseline"))
        plan = baseline.prepare(plan) if compare else plan
        report = runner.run_plan(plan, project, keep_going=bool(arguments.get("keep_going")) or compare, reuse=True)
        header = f"status: {report['status']} ({mode}; {json.dumps(report['counts'])}; {report['duration_ms']} ms)"
        if compare and report["status"] == "failed":
            compared = baseline.compare(report, plan, project)
            header += f"\ncompared with {compared['base'][:12]}: {compared['verdict']} {json.dumps(compared['counts'])}"
            header += "\n" + baseline.render(compared)
        return _text("\n".join([header, report["feedback"]] + [f"note: {note}" for note in report["notes"]]))
    if name == "check.guard":
        return _text(render_feedback([integrity.as_result(integrity.analyze(project, base))], verbose=True))
    if name == "check.prove":
        report = regression.prove(project, base, _strings(arguments.get("tests"), "tests") or None)
        report.pop("result", None)
        return _text(report)
    if name == "code.search":
        try:
            return _text(codeintel.search(project, str(arguments["pattern"]), lang=arguments.get("lang"),
                                          paths=_strings(arguments.get("paths"), "paths") or None))
        except codeintel.Unavailable as exc:
            return {"content": [{"type": "text", "text": f"unavailable: {exc}; fix: {exc.fix}"}], "isError": True}
    impact = codeintel.impact(project, profiles.detect(project), base, _strings(arguments.get("files"), "files") or None)
    return _text(impact)


def handle(method: str, params: Any, project: Path) -> dict[str, Any] | None:
    if method == "initialize":
        return {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "hipson-dev", "version": __version__}, "instructions": INSTRUCTIONS}
    if method == "tools/list":
        return {"tools": [{"name": name, **spec} for name, spec in TOOLS.items()]}
    if method == "tools/call":
        if not isinstance(params, dict) or not isinstance(params.get("arguments", {}), dict):
            raise ValueError("tools/call params must be an object with object arguments")
        from hipson.checks import gitutil

        try:
            return call(str(params.get("name", "")), params.get("arguments") or {}, project)
        except gitutil.GitError as exc:
            return {"content": [{"type": "text", "text": f"unavailable: {exc}"}], "isError": True}
    if method in ("resources/list",):
        return {"resources": []}
    return None
