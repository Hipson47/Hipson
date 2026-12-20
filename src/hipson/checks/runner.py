"""Execute a plan: bounded processes, parsed diagnostics, tree binding and a fingerprint cache.

Tiers run in order (0 integrity, 1 static, 2 tests/contracts, 3 formal). Static checks of one tier run in
parallel. When a tier fails, later tiers are skipped unless `keep_going` is set, because a type error
usually explains the test failures that would follow and costs the agent less to read.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from hipson.checks import gitutil, parsers
from hipson.checks.model import (
    REPORT_SCHEMA,
    CheckResult,
    CheckSpec,
    Diagnostic,
    Status,
    counts,
    overall_status,
    render_feedback,
)
from hipson.checks.planner import Plan

TAIL_LINES = 40
CACHE_FILE = "last-check.json"


def _tail(text: str) -> str:
    from hipson.redaction import redact_text

    lines = text.strip().splitlines()[-TAIL_LINES:]
    return redact_text("\n".join(line[:400] for line in lines))


def _env(spec: CheckSpec) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env["NO_COLOR"] = "1"
    for key, value in spec.env.items():
        if key == "PATH":
            env["PATH"] = value + os.pathsep + env.get("PATH", "")
        else:
            env[key] = value
    return env


def run_process(argv: list[str], *, cwd: str, timeout: int, env: dict[str, str]) -> tuple[int | None, str, str]:
    """Run without a shell in its own process group; on timeout the whole group is killed.

    Returns (exit code or None on timeout, combined output, error kind: '' | 'missing' | 'timeout').
    """
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, **kwargs)
    except FileNotFoundError:
        return None, f"executable not found: {argv[0]}", "missing"
    except PermissionError as exc:
        return None, str(exc), "missing"
    try:
        output, _ = child.communicate(timeout=timeout)
        return child.returncode, output.decode("utf-8", "replace"), ""
    except subprocess.TimeoutExpired:
        _kill_group(child)
        output, _ = child.communicate()
        return None, output.decode("utf-8", "replace") if output else "", "timeout"


def _kill_group(child: subprocess.Popen[bytes]) -> None:
    try:
        if sys.platform == "win32":
            child.kill()
        else:
            import signal

            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


def execute(spec: CheckSpec, project: Path, plan: Plan) -> CheckResult:
    started = time.monotonic()
    result = _execute(spec, project, plan)
    result.duration_ms = int((time.monotonic() - started) * 1000)
    result.component = spec.component
    if spec.internal and spec.internal != "skip" and result.status is Status.FAILED:
        result.argv = ["hipson", "check", "--mode", "deep", "--only", spec.id]
    if spec.note and not result.note:
        result.note = spec.note
    return result


def _execute(spec: CheckSpec, project: Path, plan: Plan) -> CheckResult:
    if spec.unavailable:
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.UNAVAILABLE, summary=spec.unavailable, fix=spec.fix)
    if spec.internal == "skip":
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.SKIPPED, summary="not run in this mode",
                           note=spec.note)
    if spec.internal == "integrity":
        from hipson.checks import integrity

        return integrity.as_result(integrity.analyze(project, plan.base))
    if spec.internal == "openapi-diff":
        from hipson.checks import contracts

        return contracts.openapi_diff_result(spec, project, plan.base)
    if spec.internal == "openapi-drift":
        from hipson.checks import contracts

        return contracts.openapi_drift_result(spec, project)
    if spec.internal == "schemathesis":
        return _schemathesis(spec)
    return _run_spec(spec)


def _run_spec(spec: CheckSpec, extra_argv: list[str] | None = None, cwd: str | None = None) -> CheckResult:
    argv = [*spec.argv, *(extra_argv or [])]
    code, output, error = run_process(argv, cwd=cwd or spec.cwd, timeout=spec.timeout, env=_env(spec))
    if error == "missing":
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.UNAVAILABLE, summary=output, argv=spec.argv,
                           fix=spec.fix or f"install {Path(argv[0]).name}")
    if error == "timeout":
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE,
                           summary=f"timed out after {spec.timeout}s", argv=spec.argv, tail=_tail(output))
    if code is None:  # run_process returns None only together with an error kind handled above
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE, summary="no exit status",
                           argv=spec.argv, tail=_tail(output))
    status, summary, diagnostics = parsers.parse(spec.parser, code, output, spec.tool or spec.parser)
    return CheckResult(id=spec.id, kind=spec.kind, status=status, summary=summary, exit_code=code, argv=spec.argv,
                       diagnostics=diagnostics, tail="" if status is Status.PASSED else _tail(output),
                       fix=spec.fix if status is Status.UNAVAILABLE else "")


SCHEMATHESIS_TEST = '''\
import importlib
import schemathesis
from hypothesis import HealthCheck, settings

_module, _, _attr = {app!r}.partition(":")
app = getattr(importlib.import_module(_module), _attr.removesuffix("()"))
app = app() if _attr.endswith("()") else app
CONTRACT = {contract!r}
if CONTRACT:  # contract-first: the committed document is the oracle, the app is called in-process
    schema = schemathesis.openapi.from_path(CONTRACT)
    schema.app = app
else:
    schema = schemathesis.openapi.from_asgi("/openapi.json", app)
CHECKS = None
if {selection!r} == "default":
    from schemathesis.checks import not_a_server_error
    from schemathesis.specs.openapi.checks import content_type_conformance, response_schema_conformance
    CHECKS = [not_a_server_error, response_schema_conformance, content_type_conformance]


@schema.parametrize()
@settings(max_examples={examples}, deadline=None, suppress_health_check=list(HealthCheck), derandomize=True)
def test_api_contract(case):
    case.call_and_validate(checks=CHECKS) if CHECKS else case.call_and_validate()
'''


def _schemathesis(spec: CheckSpec) -> CheckResult:
    """Fuzz the OpenAPI contract of an ASGI app in-process: no server, no network, no external host."""
    app = spec.scope[0]
    contract = spec.scope[1] if len(spec.scope) > 1 else ""
    selection = spec.scope[2] if len(spec.scope) > 2 else "default"
    examples = int(os.environ.get("HIPSON_SCHEMATHESIS_EXAMPLES", "50"))
    with tempfile.TemporaryDirectory(prefix="hipson-st-") as directory:
        test_file = Path(directory) / "test_hipson_api_contract.py"
        test_file.write_text(SCHEMATHESIS_TEST.format(app=app, contract=contract, selection=selection,
                                                     examples=examples), encoding="utf-8")
        cwd = Path(spec.cwd)
        paths = [str(cwd)] + ([str(cwd / "src")] if (cwd / "src").is_dir() else [])
        spec.env = {**spec.env, "PYTHONPATH": os.pathsep.join(paths + [os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep)}
        # cwd is the temporary directory so an app that creates local files (e.g. SQLite) writes there
        result = _run_spec(spec, ["-q", "--tb=short", "-rfE", "--color=no", "-p", "no:cacheprovider",
                                  "--rootdir", directory, str(test_file)], cwd=directory)
        checks = "5xx, response schema, content type" if selection == "default" else "all schemathesis checks"
        oracle = "committed contract" if contract else "served schema"
        result.note = (f"in-process ASGI fuzzing of {app} against the {oracle} ({examples} examples per operation, "
                       f"derandomized; checks: {checks}); stateless, so responses behind state (existing records) "
                       "are rarely reached")
        return result


# ---------------------------------------------------------------------------- orchestration

def _signature(plan: Plan) -> str:
    payload = json.dumps([check.public() for check in plan.checks], sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def _load_cache(project: Path) -> dict[str, Any]:
    try:
        return json.loads((gitutil.state_dir(project) / CACHE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def run_plan(plan: Plan, project: Path, *, keep_going: bool = False, reuse: bool = False) -> dict[str, Any]:
    project = project.resolve()
    started = time.monotonic()
    fingerprint = gitutil.fingerprint(project) if gitutil.git_root(project) else ""
    signature = _signature(plan)
    if reuse and fingerprint:
        cached = _load_cache(project)
        if cached.get("fingerprint") == fingerprint and cached.get("signature") == signature:
            reused = [CheckResult.from_dict(item) for item in cached.get("results", [])]
            for result in reused:
                result.cached = True
            return _report(plan, project, reused, fingerprint, signature, started, cached=True)
    results: list[CheckResult] = []
    failed_tier: int | None = None
    for tier in sorted({check.tier for check in plan.checks}):
        specs = [check for check in plan.checks if check.tier == tier]
        if failed_tier is not None and not keep_going:
            for spec in specs:
                results.append(CheckResult(id=spec.id, kind=spec.kind, status=Status.SKIPPED, component=spec.component,
                                           summary=f"not run: a tier {failed_tier} check failed first"))
            continue
        if tier <= 1 and len(specs) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(specs))) as pool:
                tier_results = list(pool.map(lambda spec: execute(spec, project, plan), specs))
        else:
            tier_results = [execute(spec, project, plan) for spec in specs]
        results.extend(tier_results)
        if any(result.status is Status.FAILED for result in tier_results) and failed_tier is None:
            failed_tier = tier
    if fingerprint and gitutil.fingerprint(project) != fingerprint:
        results.append(CheckResult(id="integrity.tree", kind="integrity", status=Status.INCONCLUSIVE,
                                   summary="the working tree changed while checks ran; results may not match "
                                           "the current source, run again"))
    report = _report(plan, project, results, fingerprint, signature, started)
    if fingerprint:
        try:
            (gitutil.state_dir(project) / CACHE_FILE).write_text(json.dumps(report, ensure_ascii=False),
                                                                 encoding="utf-8")
        except OSError:
            pass
    return report


def _report(plan: Plan, project: Path, results: list[CheckResult], fingerprint: str, signature: str,
            started: float, *, cached: bool = False) -> dict[str, Any]:
    status = overall_status(results)
    return {
        "schema": REPORT_SCHEMA,
        "project": str(project),
        "mode": plan.mode,
        "base": plan.base,
        "fingerprint": fingerprint,
        "signature": signature,
        "changed": len(plan.changed),
        "status": status.value,
        "counts": counts(results),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "cached": cached,
        "results": [result.to_dict() for result in results],
        "notes": plan.notes,
        "feedback": render_feedback(results),
    }


def diagnostics_from(report: dict[str, Any]) -> list[Diagnostic]:
    found = []
    for result in report.get("results", []):
        for item in result.get("diagnostics", []):
            found.append(Diagnostic(**item))
    return found
