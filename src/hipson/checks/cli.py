"""CLI for the verification environment: profile, check, guard, prove, code, hook, enable/disable.

Exit codes: 0 passed (or nothing applicable), 1 failed, 3 inconclusive (a check could not run or finish),
2 usage error (argparse). A missing tool is never exit 0 for the check that needed it.
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from collections.abc import Callable
from io import TextIOWrapper
from pathlib import Path
from typing import Any

from hipson.checks import baseline, codeintel, gaps, gitutil, integrity, planner, regression, runner
from hipson.checks import profile as profiles
from hipson.checks.model import Status

EXIT = {"passed": 0, "not_applicable": 0, "skipped": 0, "failed": 1, "inconclusive": 3, "unavailable": 3}


def project_root(value: str, *, damaged: bool = False) -> Path:
    """With `damaged`, a repository that git cannot open is accepted as well."""
    path = Path(value).resolve()
    try:
        root = gitutil.git_root(path)
    except gitutil.GitError:
        if not damaged:
            raise
        root = gitutil.marked_root(path)
    return root.resolve() if root else path


def _emit(data: Any, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    else:
        print(text)


def _needs_git(command: Callable[[argparse.Namespace], int]) -> Callable[[argparse.Namespace], int]:
    """A repository that git cannot read is "unavailable": neither "nothing changed" nor a failed check."""
    @functools.wraps(command)
    def run(args: argparse.Namespace) -> int:
        try:
            return command(args)
        except gitutil.GitError as exc:
            _emit({"status": "unavailable", "error": str(exc)}, args.json, f"UNAVAILABLE: {exc}")
            return EXIT["unavailable"]

    return run


def build_check_plan(project: Path, mode: str, base: str, only: list[str] | None = None,
                     all_components: bool = False) -> tuple[planner.Plan, profiles.Profile]:
    profile = profiles.detect(project)
    changed = gitutil.changed_files(project, base) if profile.git else []
    impact: dict[str, Any] = {}
    if mode == "fast" and changed:
        impact = codeintel.python_impact(project, profile, changed)
    plan = planner.build_plan(profile, mode=mode, base=base, changed=changed, impact=impact,
                              only=set(only) if only else None, all_components=all_components)
    for warning in profile.warnings:
        plan.notes.append(warning)
    return plan, profile


@_needs_git
def command_profile(args: argparse.Namespace) -> int:
    profile = profiles.detect(project_root(args.project))
    data = profile.to_dict()
    lines = [f"project: {profile.project} ({profile.file_count} files)",
             "languages: " + ", ".join(f"{name} {count}" for name, count in list(profile.languages.items())[:6])]
    for component in profile.components:
        tools = sorted(key for key, value in component.tools.items() if value and key not in ("scripts", "deps"))
        lines.append(f"component {component.root} [{component.ecosystem}]: {', '.join(tools)}")
    for key in ("api", "formal", "database"):
        if data[key]:
            lines.append(f"{key}: {json.dumps(data[key])[:300]}")
    lines += [f"warning: {item}" for item in profile.warnings]
    _emit(data, args.json, "\n".join(lines))
    return 0


@_needs_git
def command_check(args: argparse.Namespace) -> int:
    project = project_root(args.project)
    plan, _ = build_check_plan(project, args.mode, args.base, args.only, args.all)
    if args.plan:
        text = "\n".join([f"mode {plan.mode}, base {plan.base}, {len(plan.changed)} changed file(s)"] + [
            f"  [{check.tier}] {check.id}: {check.unavailable or check.reason}" for check in plan.checks]
            + [f"note: {note}" for note in plan.notes])
        _emit(plan.to_dict(), args.json, text)
        return 0
    if args.baseline:
        plan = baseline.prepare(plan)
    report = runner.run_plan(plan, project, keep_going=args.keep_going or args.baseline, reuse=args.reuse)
    failed = report["status"] == Status.FAILED.value
    if args.baseline and failed:
        report["baseline"] = baseline.compare(report, plan, project)
    header = (f"hipson check ({report['mode']}): {report['status'].upper()} — "
              + ", ".join(f"{count} {name}" for name, count in report["counts"].items())
              + f" in {report['duration_ms'] / 1000:.1f}s" + (" (cached)" if report["cached"] else ""))
    if "baseline" in report:
        compared = report["baseline"]
        header += f"\ncompared with {compared['base'][:12]}: {compared['verdict'].upper()} — " + ", ".join(
            f"{count} {name}" for name, count in compared["counts"].items())
        header += "\n" + baseline.render(compared) + "\n"
    elif plan.changed and any(item["status"] == Status.FAILED.value for item in report["results"]
                              if not item["id"].startswith(("integrity.", "api.openapi-diff", "python.schemathesis-rejects"))):
        report["notes"].append("failures may be older than your change: add --baseline to compare with the base revision")
    text = "\n".join([header, report["feedback"]] + [f"note: {note}" for note in report["notes"]])
    _emit(report, args.json, text)
    return EXIT.get(report["status"], 3)


@_needs_git
def command_guard(args: argparse.Namespace) -> int:
    project = project_root(args.project)
    report = integrity.analyze(project, args.base)
    result = integrity.as_result(report)
    from hipson.checks.model import render_feedback

    _emit(report.to_dict(), args.json, render_feedback([result], verbose=True))
    return EXIT.get(result.status.value, 3)


@_needs_git
def command_prove(args: argparse.Namespace) -> int:
    project = project_root(args.project)
    if args.gaps:
        found = gaps.find(project, args.base, budget=args.budget)
        text = f"hipson prove --gaps (base {found['base'][:12]}): {found['status'].upper()} — {found['summary']}"
        _emit(found, args.json, "\n".join(filter(None, [text, gaps.render(found)])))
        return EXIT.get(found["status"], 3)
    if args.gap:
        one = gaps.prove_gap(project, args.gap, args.tests, args.base)
        text = f"hipson prove --gap {args.gap}: {one['status'].upper()} — {one['verdict']}: {one['summary']}"
        if one.get("example"):
            text += f"\n  smallest failing input: {one['example']}"
        _emit(one, args.json, text)
        return EXIT.get(one["status"], 3)
    report = regression.prove(project, args.base, args.tests or None, keep=args.keep)
    lines = [f"hipson prove (base {report['base']}): {report['status'].upper()} — {report['summary']}"]
    for item in report["results"]:
        lines.append(f"  {item['verdict']}: {', '.join(item['tests'])} — {item['detail']}")
    _emit(report, args.json, "\n".join(lines))
    return EXIT.get(report["status"], 3)


@_needs_git
def command_code(args: argparse.Namespace) -> int:
    project = project_root(args.project)
    try:
        if args.code_command == "search":
            data = codeintel.search(project, args.pattern, lang=args.lang, paths=args.paths or None)
            text = "\n".join([f"{data['count']} match(es) for `{args.pattern}`"] + [
                f"{item['path']}:{item['line']}: {item['text'].splitlines()[0] if item['text'] else ''}"
                for item in data["matches"]])
        elif args.code_command == "rewrite":
            data = codeintel.rewrite(project, args.pattern, args.to, lang=args.lang, paths=args.paths or None,
                                     apply=args.apply)
            verb = "applied" if data["applied"] else "would change (dry run; pass --apply to write)"
            text = "\n".join([f"{data['count']} change(s) in {len(data['files'])} file(s) {verb}"] + [
                f"{item['path']}:{item['line']}: {item['text'].splitlines()[0] if item['text'] else ''}"
                f"  ->  {item.get('replacement', '').splitlines()[0] if item.get('replacement') else ''}"
                for item in data["changes"][:50]])
        elif args.code_command == "impact":
            profile = profiles.detect(project)
            data = codeintel.impact(project, profile, args.base, args.files or None)
            text = "\n".join(
                [f"changed: {len(data['changed'])} file(s)"]
                + [f"  symbol {item['path']}:{item['line']} {item['kind']} {item['name']}"
                   for item in data["changed_symbols"][:30]]
                + [f"affected tests ({data['method']}):"] + [f"  {path}" for path in data["affected_tests"][:50]]
                + [f"dependent modules: {len(data['dependents'])}"])
        elif args.code_command == "refs":
            data = codeintel.references(project, args.name)
            text = "\n".join([f"{data['count']} textual occurrence(s) of `{args.name}` — {data['method']}"] + [
                f"{item['path']}:{item['line']}: {item['text']}" for item in data["matches"]])
        else:  # symbols
            data = {"path": args.path, "symbols": [item.to_dict() for item in codeintel.symbols(project, args.path)]}
            text = "\n".join(f"{item['line']}-{item['end_line']} {item['kind']} {item['name']}"
                             for item in data["symbols"])
    except codeintel.Unavailable as exc:
        _emit({"status": "unavailable", "error": str(exc), "fix": exc.fix}, args.json, f"UNAVAILABLE: {exc}\nfix: {exc.fix}")
        return 3
    _emit(data, args.json, text)
    return 0


def command_hook(args: argparse.Namespace) -> int:
    from hipson.checks import hooks

    return hooks.run(args.hook_event, client=args.client, budget=args.budget, mode=args.mode,
                     stdin=sys.stdin, stdout=sys.stdout, policy=args.policy, surface_gaps=args.gaps)


@_needs_git
def command_enable(args: argparse.Namespace) -> int:
    from hipson.checks import activate

    project = project_root(args.project)
    result = activate.enable(project, clients=args.client or ["claude"], shared=args.shared, mcp=args.mcp,
                             agents_md=args.agents_md, dry_run=args.dry_run,
                             stop_policy=args.stop_policy, surface_gaps=args.surface_gaps)
    _emit(result, args.json, activate.render(result))
    return 0 if not result.get("errors") else 1


def command_disable(args: argparse.Namespace) -> int:
    from hipson.checks import activate

    project = project_root(args.project, damaged=True)  # the way out must work when nothing else does
    result = activate.disable(project, dry_run=args.dry_run)
    _emit(result, args.json, activate.render(result))
    return 0 if not result.get("errors") else 1


def hook_main() -> int:
    """`python -m hipson hook ...` with only the verification commands loaded (same options as the full CLI)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):  # hook payloads are UTF-8 on every OS, as in hipson.cli.main
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(encoding="utf-8", newline=None if stream is sys.stdin else "\n")
    parser = argparse.ArgumentParser(prog="hipson")
    register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args()
    return int(args.func(args))


def register(subparsers: Any) -> None:
    def common(parser: argparse.ArgumentParser, *, base: bool = True) -> None:
        parser.add_argument("--project", default=".", help="Repository (defaults to the current directory's git root)")
        parser.add_argument("--json", action="store_true", help="Machine-readable output")
        if base:
            parser.add_argument("--base", default="HEAD", help="Compare against this revision (default: HEAD)")

    profile = subparsers.add_parser("profile", help="Detect languages, components and the verification tools in use")
    common(profile, base=False)
    profile.set_defaults(func=command_profile)

    check = subparsers.add_parser(
        "check", help="Run the checks that fit this change: lint, types, tests, properties, contracts, models")
    common(check)
    check.add_argument("--mode", choices=planner.MODES, default="standard",
                       help="fast: change-scoped (hooks); standard: touched components; deep: everything")
    check.add_argument("--only", action="append", help="Run only this check id (repeatable)")
    check.add_argument("--all", action="store_true", help="Include every component, not only touched ones")
    check.add_argument("--keep-going", action="store_true", help="Run later tiers even after a failure")
    check.add_argument("--baseline", action="store_true",
                       help="Replay failures on the base revision and split them into new, changed, inherited, uncertain")
    check.add_argument("--reuse", action="store_true", help="Reuse results for an identical tree and plan")
    check.add_argument("--plan", action="store_true", help="Show the selected checks without running them")
    check.set_defaults(func=command_check)

    guard = subparsers.add_parser("guard", help="Screen the change for weakened tests, assertions, types or specs")
    common(guard)
    guard.set_defaults(func=command_guard)

    prove = subparsers.add_parser("prove", help="Show that new tests fail on the base revision and pass now")
    common(prove)
    prove.add_argument("tests", nargs="*", help="Test files (default: new or changed test files)")
    prove.add_argument("--keep", action="store_true", help="Keep the scratch base copy for inspection")
    prove.add_argument("--gaps", action="store_true",
                       help="List the parts of this change that no test notices (undoes each one in a scratch copy)")
    prove.add_argument("--gap", metavar="ID", help="Run TESTS with and without one part listed by --gaps")
    prove.add_argument("--budget", type=int, default=90, help="Seconds --gaps may take (default: 90)")
    prove.set_defaults(func=command_prove)

    code = subparsers.add_parser("code", help="Structural search/rewrite (ast-grep) and change impact")
    code_sub = code.add_subparsers(dest="code_command", required=True)
    search = code_sub.add_parser("search", help="Structural search, e.g. 'print($A)'")
    common(search, base=False)
    search.add_argument("pattern")
    search.add_argument("paths", nargs="*")
    search.add_argument("--lang")
    rewrite = code_sub.add_parser("rewrite", help="Structural rewrite; dry run unless --apply")
    common(rewrite, base=False)
    rewrite.add_argument("pattern")
    rewrite.add_argument("--to", required=True, help="Replacement, may use $METAVARS from the pattern")
    rewrite.add_argument("paths", nargs="*")
    rewrite.add_argument("--lang")
    rewrite.add_argument("--apply", action="store_true", help="Write the changes")
    impact = code_sub.add_parser("impact", help="Changed symbols, dependent modules and affected tests")
    common(impact)
    impact.add_argument("files", nargs="*", help="Files to analyse (default: the change against --base)")
    refs = code_sub.add_parser("refs", help="Textual references (use the LSP for type-resolved ones)")
    common(refs, base=False)
    refs.add_argument("name")
    symbols = code_sub.add_parser("symbols", help="Functions and classes of a Python file with line ranges")
    common(symbols, base=False)
    symbols.add_argument("path")
    for parser in (search, rewrite, impact, refs, symbols):
        parser.set_defaults(func=command_code)

    hook = subparsers.add_parser("hook", help="Agent hook entry points (Claude Code, Codex); reads the event on stdin")
    hook.add_argument("hook_event", choices=("session-start", "stop"))
    hook.add_argument("--client", choices=("claude", "codex"), default="claude")
    hook.add_argument("--budget", type=int, default=240, help="Seconds the stop check may take")
    hook.add_argument("--mode", choices=planner.MODES, default="fast")
    hook.add_argument("--policy", choices=("strict", "baseline"), default="strict",
                      help="strict: every failure blocks; baseline: failures the session base already had do not")
    hook.add_argument("--gaps", action="store_true", help="Before a stop is allowed, name once per session the parts of "
                                                          "the change that no test notices")
    hook.set_defaults(func=command_hook)

    enable = subparsers.add_parser("enable", help="Activate verification hooks and the skill in this project "
                                                  "(project-local, backed up, reversible with `hipson disable`)")
    enable.add_argument("--project", default=".")
    enable.add_argument("--client", action="append", choices=("claude", "codex"),
                        help="Agent to integrate (repeatable; default: claude)")
    enable.add_argument("--shared", action="store_true",
                        help="Write the team file (.claude/settings.json) instead of the personal local one")
    enable.add_argument("--mcp", action="store_true", help="Also register the lean MCP server in .mcp.json")
    enable.add_argument("--agents-md", action="store_true", help="Add a short marked section to AGENTS.md")
    enable.add_argument("--stop-policy", choices=("strict", "baseline"), default="strict",
                        help="baseline: failures that already existed when the session began are shown once and do "
                             "not block the stop; new and changed failures still do (default: strict)")
    enable.add_argument("--surface-gaps", action="store_true",
                        help="Once per session, before a stop is allowed, name the parts of the change that no test "
                             "notices (runs the affected tests in scratch copies)")
    enable.add_argument("--dry-run", action="store_true", help="Show what would change")
    enable.add_argument("--json", action="store_true")
    enable.set_defaults(func=command_enable)

    disable = subparsers.add_parser("disable", help="Remove what `hipson enable` added (other settings are kept)")
    disable.add_argument("--project", default=".")
    disable.add_argument("--dry-run", action="store_true")
    disable.add_argument("--json", action="store_true")
    disable.set_defaults(func=command_disable)


__all__ = ["register", "build_check_plan", "project_root", "EXIT", "Status"]
