"""Execute a plan: bounded processes, parsed diagnostics, tree binding and a fingerprint cache.

Tiers run in order (0 integrity, 1 static, 2 tests/contracts, 3 formal). Static checks of one tier run in
parallel. When a tier fails, later tiers are skipped unless `keep_going` is set, because a type error
usually explains the test failures that would follow and costs the agent less to read.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar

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
UNSTABLE = "failed once beside the contract check and passed when repeated alone"
MAX_REDACTED = 100_000
MAX_DIGESTS = 500  # failing tests whose whole report is hashed
CACHE_FILE = "last-check.json"


class _RunningProcesses:
    """Track parallel checks so an interruption on the calling thread can stop their subprocesses."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.children: set[subprocess.Popen[bytes]] = set()
        self.cancelled = False

    def start(self, argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        with self.lock:
            if self.cancelled:
                raise CancelledError()
            child = subprocess.Popen(argv, **kwargs)
            self.children.add(child)
            return child

    def discard(self, child: subprocess.Popen[bytes]) -> None:
        with self.lock:
            self.children.discard(child)

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
            for child in self.children:
                if child.returncode is None:  # a reaped child's pid may already belong to another process
                    _kill_group(child)


_Item = TypeVar("_Item")
_Result = TypeVar("_Result")
_parallel_processes: ContextVar[_RunningProcesses | None] = ContextVar("_parallel_processes", default=None)


def _text(output: bytes) -> str:
    return output.decode("utf-8", "replace").replace("\r\n", "\n")


def _tail(text: str) -> str:
    from hipson.redaction import redact_text

    # redacted before it is cut: half a key or an opening quote alone is not recognised any more
    lines = redact_text(text.strip()[-MAX_REDACTED:]).splitlines()[-TAIL_LINES:]
    for mark in ("hipson: this run also failed", "hipson: failing tests: "):  # said before other output at exit
        last = text.rfind(f"\n{mark}") + 1
        if last and not any(line.startswith(mark) for line in lines):
            lines.insert(0, redact_text(text[last:last + 2000].splitlines()[0]))
    return "\n".join(line[:400] for line in lines)


def environment(spec: CheckSpec) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")  # the output is read as UTF-8; Windows pipes default to the ANSI page
    env["NO_COLOR"] = "1"
    for key, value in spec.env.items():
        if key == "PATH":
            env["PATH"] = value + os.pathsep + env.get("PATH", "")
        else:
            env[key] = value
    return env


def run_process(argv: list[str], *, cwd: str, timeout: float, env: dict[str, str]) -> tuple[int | None, str, str]:
    """Run without a shell in its own process group and kill the group on timeout or interruption.

    Returns (exit code or None on timeout, combined output, error kind: '' | 'missing' | 'timeout').
    """
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    processes = _parallel_processes.get()
    start = processes.start if processes is not None else subprocess.Popen
    try:
        child = start(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      stdin=subprocess.DEVNULL, **kwargs)
    except FileNotFoundError:
        return None, f"executable not found: {argv[0]}", "missing"
    except PermissionError as exc:
        return None, str(exc), "missing"
    try:
        try:
            output, _ = child.communicate(timeout=timeout)
            return child.returncode, _text(output), ""
        except subprocess.TimeoutExpired as expired:
            exited = child.poll()  # the tool itself may have finished while something it started holds the pipe
            _kill_group(child)
            text = _drain(child, expired)
            if exited is not None:
                return exited, text + "\n[hipson: a background process kept the output open; output may be cut]", ""
            return None, text, "timeout"
    except BaseException:
        _kill_group(child)
        child.wait()
        if child.stdout is not None:
            child.stdout.close()
        raise
    finally:
        if processes is not None:
            processes.discard(child)


def _drain(child: subprocess.Popen[bytes], expired: subprocess.TimeoutExpired) -> str:
    """Collect what is left after a kill, without waiting forever for a grandchild that escaped the group."""
    try:
        output, _ = child.communicate(timeout=5)
    except subprocess.TimeoutExpired as again:
        output = again.output or expired.output or b""
        if child.stdout is not None:
            child.stdout.close()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    return _text(output) if isinstance(output, bytes) else (output or "")


def _kill_group(child: subprocess.Popen[bytes]) -> None:
    try:
        if sys.platform == "win32":  # the whole tree (an npx/cmd shim's node children too), then the leader
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            child.kill()
        else:
            os.killpg(child.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):  # already gone; macOS reports EPERM for a group of zombies
        pass


def _budget_exhausted(spec: CheckSpec) -> CheckResult:
    return CheckResult(id=spec.id, kind=spec.kind, component=spec.component, status=Status.INCONCLUSIVE,
                       summary="time budget exhausted before this check ran")


def execute(spec: CheckSpec, project: Path, plan: Plan, *, deadline: float | None = None) -> CheckResult:
    started = time.monotonic()
    if deadline is not None and started >= deadline and not spec.unavailable and spec.internal != "skip":
        return _budget_exhausted(spec)
    timeout = spec.timeout if deadline is None else min(spec.timeout, deadline - started)
    try:
        result = execute_spec(spec, project, plan, timeout)
    except Exception as exc:  # one check that breaks must not take the others with it
        # The change itself can be what the guard cannot read, so a guard that breaks fails.
        broken = Status.FAILED if spec.internal == "integrity" else Status.INCONCLUSIVE
        result = CheckResult(id=spec.id, kind=spec.kind, status=broken,
                             summary=f"the check itself broke: {type(exc).__name__}: {exc}"[:300])
    elapsed = time.monotonic() - started
    if (deadline is not None and spec.internal in ("integrity", "openapi-diff") and elapsed >= timeout
            and result.status is not Status.FAILED):  # a completed failure stays a failure
        result = CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE,
                             summary=f"timed out after {timeout:g}s")
    result.duration_ms = int(elapsed * 1000)
    result.component = spec.component
    if spec.internal and spec.internal != "skip" and result.status is Status.FAILED:
        result.argv = ["hipson", "check", "--mode", "deep", "--only", spec.id]
    if spec.note and not result.note:
        result.note = spec.note
    return result


def execute_spec(spec: CheckSpec, project: Path, plan: Plan, timeout: float) -> CheckResult:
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

        return contracts.openapi_drift_result(spec, project, timeout=timeout)
    if spec.internal == "schemathesis":
        return _schemathesis(spec, timeout)
    if spec.internal == "schemathesis-rejects":
        return _schemathesis_rejects(spec, project, plan, timeout)
    return _run_spec(spec, timeout)


def _run_spec(spec: CheckSpec, timeout: float, extra_argv: list[str] | None = None, cwd: str | None = None) -> CheckResult:
    argv = [*spec.argv, *(extra_argv or [])]
    code, output, error = run_process(argv, cwd=cwd or spec.cwd, timeout=timeout, env=environment(spec))
    if error == "missing":
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.UNAVAILABLE, summary=output, argv=spec.argv,
                           fix=spec.fix or f"install {Path(argv[0]).name}")
    if error == "timeout":
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE,
                           summary=f"timed out after {timeout:g}s", argv=spec.argv, tail=_tail(output))
    if code is None:  # run_process returns None only together with an error kind handled above
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE, summary="no exit status",
                           argv=spec.argv, tail=_tail(output))
    from hipson.redaction import redact_text

    status, summary, diagnostics = parsers.parse(spec.parser, code, output, spec.tool or spec.parser)
    diagnostics = [replace(item, message=redact_text(item.message)) for item in diagnostics]
    if spec.parser == "pytest" and any(item.node for item in diagnostics):
        sections, known = parsers.pytest_sections(output), {item.node: "" for item in diagnostics if item.node}
        root = spec.cwd.removesuffix(os.sep + os.path.normpath(spec.component)) if spec.component != "." else spec.cwd
        for node in list(known)[:MAX_DIGESTS]:
            known[node] = parsers.failure_digest(sections, node, root)
        diagnostics = [replace(item, digest=known.get(item.node, "")) for item in diagnostics]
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
elif {selection!r} == "rejects":
    from schemathesis.specs.openapi.checks import negative_data_rejection
    CHECKS = [negative_data_rejection]


@schema.parametrize()
@settings(max_examples={examples}, deadline=None, suppress_health_check=list(HealthCheck), derandomize=True)
def test_api_contract(case):
    case.call_and_validate(checks=CHECKS) if CHECKS else case.call_and_validate()
'''


def _schemathesis(spec: CheckSpec, timeout: float) -> CheckResult:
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
        result = _run_spec(spec, timeout, ["-q", "--tb=short", "-rfE", "--color=no", "-p", "no:cacheprovider",
                                           "--rootdir", directory, str(test_file)], cwd=directory)
        checks = "5xx, response schema, content type" if selection == "default" else "all schemathesis checks"
        oracle = "committed contract" if contract else "served schema"
        result.note = (f"in-process ASGI fuzzing of {app} against the {oracle} ({examples} examples per operation, "
                       f"derandomized; checks: {checks}); stateless, so responses behind state (existing records) "
                       "are rarely reached")
        return result


def _schemathesis_rejects(spec: CheckSpec, project: Path, plan: Plan, timeout: float) -> CheckResult:
    """Input that the contract forbids, that the base rejected and that is accepted now.

    Many correct apps accept some input their schema forbids (coercion, for example), so an operation that already
    did so on the base is named in the note and not reported as a failure.
    """
    from hipson.checks import regression

    started = time.monotonic()
    result = _schemathesis(replace(spec, scope=[*spec.scope[:2], "rejects"], env=dict(spec.env)), timeout)
    result.note = "input that violates the contract must still be rejected wherever the base rejected it"
    if result.status is not Status.FAILED:
        return result

    def operation(item: Diagnostic) -> str:
        return item.message.split(": ", 1)[0]

    base = gitutil.resolve_ref(project, plan.base)
    scratch = Path(tempfile.mkdtemp(prefix="hipson-rejects-")).resolve()
    try:
        tree = scratch / "base"
        tree.mkdir()
        if base is None or not gitutil.is_ancestor(project, base):
            raise RuntimeError("the base is not an ancestor of HEAD, so its code is not run")
        regression.extract_base(project, base, tree)
        regression.link_environments(project, tree, {spec.component})

        def moved(value: str) -> str:
            return str(tree) + value[len(str(project)):] if value.startswith(str(project)) else value

        before = _schemathesis(replace(spec, cwd=moved(spec.cwd), env=dict(spec.env),
                                       scope=[spec.scope[0], moved(spec.scope[1]), "rejects"]),
                               max(1.0, timeout - (time.monotonic() - started)))
    except (OSError, RuntimeError) as exc:
        return replace(result, status=Status.INCONCLUSIVE, summary=f"could not compare with the base: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if before.status not in (Status.PASSED, Status.FAILED) or not result.diagnostics:
        return replace(result, status=Status.INCONCLUSIVE,
                       summary=f"invalid input is accepted now, but the base could not be compared: {before.summary}")
    known = {operation(item) for item in before.diagnostics}
    fresh = [item for item in result.diagnostics if operation(item) not in known]
    old = sorted({operation(item) for item in result.diagnostics} & known)
    if old:
        result.note += f"; already accepted on the base: {', '.join(old[:5])}"
    if not fresh:
        return replace(result, status=Status.PASSED, summary="no operation accepts more invalid input than on the base",
                       diagnostics=[], tail="", exit_code=0)
    return replace(result, diagnostics=fresh, tail="",
                   summary=f"{len(fresh)} operation(s) accept input that the contract forbids and the base rejected")


# ---------------------------------------------------------------------------- orchestration

def _signature(plan: Plan, keep_going: bool) -> str:
    payload = json.dumps(["v2", plan.base, keep_going, [check.public() for check in plan.checks]], sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def _load_cache(project: Path) -> dict[str, Any]:
    try:
        return json.loads((gitutil.state_dir(project) / CACHE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def parallel(function: Callable[[_Item], _Result], items: list[_Item], workers: int = 4) -> list[_Result]:
    """Call `function` for all items at the same time; an interruption kills every process they started."""
    processes = _RunningProcesses()

    def worker(item: _Item) -> _Result:
        token = _parallel_processes.set(processes)
        try:
            return function(item)
        finally:
            _parallel_processes.reset(token)

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as pool:
        try:
            return list(pool.map(worker, items))
        except BaseException:
            processes.cancel()
            pool.shutdown(wait=False, cancel_futures=True)  # queued in-process checks must not start
            raise


_FUZZERS = ("schemathesis", "schemathesis-rejects")  # in-process, no server, each in its own temporary directory


def _run_beside_fuzzers(specs: list[CheckSpec], run_check: Callable[[CheckSpec], CheckResult]) -> list[CheckResult]:
    """Contract fuzzing next to the test suites. Suites still run one after another.

    The app under test may share something with its own tests (a database, a file), so anything but a pass is
    run again alone. If it passes then, either the two disturbed each other or the suite is unstable: that is not
    a failure of this change for certain, but it is not a pass either.
    """
    suites = [spec for spec in specs if spec.internal not in _FUZZERS]
    groups = [group for group in [suites, *([spec] for spec in specs if spec.internal in _FUZZERS)] if group]
    ordered = [spec for group in groups for spec in group]
    results = {id(spec): result for spec, result in zip(ordered, _run_parallel(groups, run_check), strict=True)}

    def settle(spec: CheckSpec) -> CheckResult:
        first = results[id(spec)]
        if first.status not in (Status.FAILED, Status.INCONCLUSIVE):
            return first
        alone = run_check(spec)
        if first.status is Status.FAILED and alone.status is Status.PASSED:
            what = first.diagnostics[0].message[:160] if first.diagnostics else first.summary
            alone.status, alone.summary = Status.INCONCLUSIVE, f"{UNSTABLE} ({what})"
        elif first.status is Status.FAILED and alone.status is not Status.FAILED:
            return first
        return alone

    return [settle(spec) for spec in specs]


def _run_parallel(groups: list[list[CheckSpec]], run_check: Callable[[CheckSpec], CheckResult]) -> list[CheckResult]:
    """Run groups at the same time; the checks inside one group run one after another."""
    return [result for results in parallel(lambda group: [run_check(spec) for spec in group], groups)
            for result in results]


def run_plan(plan: Plan, project: Path, *, keep_going: bool = False, reuse: bool = False,
             deadline: float | None = None) -> dict[str, Any]:
    project = project.resolve()
    started = time.monotonic()
    is_git = gitutil.git_root(project) is not None
    fingerprint = gitutil.fingerprint(project) if is_git else ""
    base = gitutil.resolve_ref(project, plan.base) if is_git else None
    execution_plan = replace(plan, base=base) if base is not None else plan
    signature = _signature(execution_plan, keep_going)
    if reuse and fingerprint and (deadline is None or time.monotonic() < deadline):
        cached = _load_cache(project)
        if cached.get("fingerprint") == fingerprint and cached.get("signature") == signature:
            reused = [CheckResult.from_dict(item) for item in cached.get("results", [])]
            for result in reused:
                result.cached = True
            return _report(plan, project, reused, fingerprint, signature, started, cached=True)
    results: list[CheckResult] = []
    failed_tier: int | None = None

    def run_check(spec: CheckSpec) -> CheckResult:
        if failed_tier is not None and not keep_going:
            if deadline is not None and time.monotonic() >= deadline:
                return _budget_exhausted(spec)
            return CheckResult(id=spec.id, kind=spec.kind, status=Status.SKIPPED, component=spec.component,
                               summary=f"not run: a tier {failed_tier} check failed first")
        return execute(spec, project, execution_plan, deadline=deadline)

    for tier in sorted({check.tier for check in plan.checks}):
        specs = [check for check in plan.checks if check.tier == tier]
        if tier <= 1 and len(specs) > 1 and (failed_tier is None or keep_going):
            tier_results = _run_parallel([[spec] for spec in specs], run_check)
        elif tier == 2 and len(specs) > 1 and any(spec.internal in _FUZZERS for spec in specs):
            tier_results = _run_beside_fuzzers(specs, run_check)
        else:
            tier_results = [run_check(spec) for spec in specs]
        results.extend(tier_results)
        if any(result.status is Status.FAILED for result in tier_results) and failed_tier is None:
            failed_tier = tier
    if fingerprint and gitutil.fingerprint(project) != fingerprint:
        results.append(CheckResult(id="integrity.tree", kind="integrity", status=Status.INCONCLUSIVE,
                                   summary="the working tree changed while checks ran; results may not match "
                                           "the current source, run again"))
    report = _report(plan, project, results, fingerprint, signature, started)
    # only definite outcomes are reused: a timeout, a missing tool or a tree change must be retried next time
    definite = report["status"] in (Status.PASSED.value, Status.FAILED.value, Status.NOT_APPLICABLE.value)
    if fingerprint and definite and (deadline is None or time.monotonic() < deadline):
        try:
            gitutil.write_atomic(gitutil.state_dir(project) / CACHE_FILE, json.dumps(report))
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
