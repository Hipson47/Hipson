"""Regression proof: show that new or changed tests detect the change they claim to cover.

The selected tests from the current tree are run twice:
1. against a pristine copy of the base revision (`git archive`, no repository mutation), with the current
   versions of the test files overlaid, where they are expected to FAIL; and
2. against the current tree, where they are expected to PASS.

A test that also passes on the base does not detect the change. A failure on the base that is only a
collection/import error proves less (the test targets an interface the base lacks) and is reported as
inconclusive rather than as detection. Python imports are checked to resolve inside the base copy, so an
editable install of the current tree cannot silently make the "base" run test the new code.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from hipson.checks import gitutil, parsers, toolchain
from hipson.checks.model import CheckResult, Diagnostic, Status
from hipson.checks.profile import Component, detect, is_test_path

TIMEOUT = 900
PROBE = "hipson_pytest_probe"
PROBE_DIR = Path(__file__).with_name("pytest_probe")
_FAILED_NODE = re.compile(rf"^(?:FAILED|ERROR) ({parsers.NODE})", re.MULTILINE)
_PASSED_NODE = re.compile(rf"^PASSED ({parsers.NODE})", re.MULTILINE)
_FAILED_LINE = re.compile(r"^(?:FAILED|ERROR) \S+.*$", re.MULTILINE)
# A failure that only says "this name/module does not exist yet" shows the test needs new code, not that it
# detects a defect in existing behaviour.
_MISSING_INTERFACE = re.compile(r"(ImportError|ModuleNotFoundError|cannot import name|has no attribute|"
                                r"is not defined|Cannot find module|Failed to load url|is not a function|"
                                r"is not a constructor|does not provide an export named|is not exported|"
                                r"unresolved import|cannot find (value|function|struct|type|macro)|"
                                r"no (method|field|function|associated item) named|error\[E0(061|425|433|599|609)\])", re.I)
# Evidence that a test ran and an expectation about behaviour failed (as opposed to setup, collection or build errors).
_ASSERTION = re.compile(r"AssertionError|\bassert(ion)? failed|assertion `left == right` failed|panicked at .*\n.*assert|"
                        r"\bexpected .{0,200}\bto (be|equal|have|contain|throw|match|deep|strictly)|^\s*(Expected|Received):|"
                        r"Property failed|Falsifying example|Failing test case|VERIFICATION:- FAILED", re.MULTILINE)


@dataclass
class Run:
    code: int | None
    output: str
    failed: list[str] = field(default_factory=list)
    passed: list[str] = field(default_factory=list)
    foreign: str = ""  # a module that came from the current tree although a copy was to be tested
    timed_out: bool = False


def extract_base(project: Path, base: str, destination: Path) -> None:
    completed = gitutil.run_git(project, "archive", "--format=tar", base, timeout=300)
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.decode("utf-8", "replace").strip() or "git archive failed")
    if not hasattr(tarfile, "data_filter"):
        # Without extraction filters a crafted repository (absolute paths, links out of the tree) could write
        # outside the scratch directory, so the proof is refused rather than run unsafely.
        raise RuntimeError("regression proofs need Python >= 3.11.4 (safe tar extraction filters)")
    try:
        with tarfile.open(fileobj=io.BytesIO(completed.stdout), mode="r:") as archive:
            archive.extractall(destination, filter="data")
    except tarfile.TarError as exc:  # for example a committed link that points out of the tree
        raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc


def component_for(path: str, components: list[Component]) -> Component | None:
    best: Component | None = None
    for component in components:
        root = component.root
        if root == "." or path == root or path.startswith(root + "/"):
            if best is None or len(root) > len(best.root):
                best = component
    return best


def command(component: Component, project: Path, tree: Path, tests: list[str]) -> tuple[list[str], dict[str, str]]:
    base = tree / component.root
    relative = [str(PurePosixPath(path).relative_to(component.root)) if component.root != "." else path
                for path in tests]
    env: dict[str, str] = {"PYTHONDONTWRITEBYTECODE": "1", "CI": "1", "NO_COLOR": "1"}
    if component.ecosystem == "python":
        python = toolchain.python_for(project / component.root, project) or ["python3"]
        paths = import_paths(python, project, tree, component.root)
        env["PYTHONPATH"] = os.pathsep.join([*paths, str(PROBE_DIR)])
        if tree != project:
            env |= {"PYTEST_PLUGINS": PROBE, "HIPSON_PROBE_FOREIGN": str(project), "HIPSON_PROBE_TREE": str(tree)}
        alone = ["-n0"] if toolchain.python_modules(tuple(python), ("xdist",), str(project))["xdist"] else []
        return [*python, "-m", "pytest", "-q", "--tb=line", "-rfEp", "--color=no", "-p", "no:cacheprovider", *alone,
                *relative], env
    if component.ecosystem == "node":
        deps = set(component.tools.get("deps", []))
        if "vitest" in deps:
            return [toolchain.find_executable("vitest", base, project / component.root) or "vitest", "run",
                    *relative], env
        if "jest" in deps:
            return [toolchain.find_executable("jest", base, project / component.root) or "jest", "--ci",
                    *relative], env
        return [toolchain.find_executable(str(component.tools.get("package_manager", "npm"))) or "npm", "test", "--",
                *relative], env
    if component.ecosystem == "rust":
        env["CARGO_TARGET_DIR"] = str(project / component.root / "target" / "hipson-prove")
        return [toolchain.find_executable("cargo") or "cargo", "test"], env
    raise ValueError(f"no test runner for {component.ecosystem}")


def run(argv: list[str], cwd: Path, env: dict[str, str], timeout: float = TIMEOUT) -> Run:
    from hipson.checks.runner import run_process

    full_env = {"PYTHONIOENCODING": "utf-8", **os.environ, **env}
    with tempfile.TemporaryDirectory(prefix="hipson-run-") as directory:
        report = Path(directory) / "probe.json"
        if env.get("PYTEST_PLUGINS") == PROBE:
            full_env["HIPSON_PROBE_OUT"] = str(report)
        code, output, error = run_process(argv, cwd=str(cwd), timeout=timeout, env=full_env)
        foreign = str(probe_report(report).get("foreign", ""))
    if error == "missing":
        return Run(code=None, output=output)
    return Run(code=code, output=output, failed=sorted(set(_FAILED_NODE.findall(output))),
               passed=sorted(set(_PASSED_NODE.findall(output))), foreign=foreign, timed_out=error == "timeout")


def probe_report(path: Path) -> dict[str, Any]:
    """What the pytest plugin wrote, or {} when it did not get that far."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def import_paths(python: list[str], project: Path, tree: Path, component: str) -> list[str]:
    """Import roots inside `tree`: the component, its `src`, and whatever an editable install of the project adds."""
    root = tree / component
    found = [path for path in (root / "src", root) if path.is_dir()]
    here = project.resolve()
    for entry in toolchain.python_paths(tuple(python), str(here)):
        path = Path(entry).resolve()
        if path.is_relative_to(here) and not {"site-packages", ".venv", "venv"} & set(path.relative_to(here).parts):
            moved = tree / path.relative_to(here)
            if moved.is_dir() and moved not in found:
                found.append(moved)
    return [str(path) for path in found]


def link_environments(project: Path, tree: Path, components: set[str]) -> None:
    """Let the base copy use the project's installed dependencies instead of installing its own."""
    for name in (".venv", "node_modules"):
        for root in {"."} | components:
            source = project / root / name
            if source.is_dir() and not (tree / root / name).exists() and (tree / root).is_dir():
                try:
                    (tree / root / name).symlink_to(source, target_is_directory=True)
                except OSError:  # no symlink privilege (Windows): tools are still found via python_for/PATH
                    pass


def probe_imports(python: list[str], base: Path, tree: Path) -> str:
    """Return a problem description if the base run would import the current tree's packages instead."""
    root = base / "src" if (base / "src").is_dir() else base
    env = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": os.pathsep.join([str(root), str(base)])}
    packages = sorted(path.name for path in root.iterdir() if (path / "__init__.py").is_file())[:3]
    if not packages:
        return ""
    code = "import importlib, sys\nfor name in sys.argv[1:]:\n    print(importlib.import_module(name).__file__)"
    probe = run([*python, "-c", code, *packages], base, env)
    if probe.code != 0:
        return ""
    inside = tree.resolve()  # compare real paths: on macOS the temp dir /var/... is /private/var/...

    def is_outside(line: str) -> bool:
        try:
            Path(line).resolve().relative_to(inside)
        except ValueError:
            return True
        return False

    imported = [line.strip() for line in probe.output.splitlines() if line.strip() and os.path.isabs(line.strip())]
    outside = [line for line in imported if is_outside(line)]
    return f"base run would import {outside[0]} (outside the base copy)" if outside else ""


def _test_file(test: str) -> str:
    """The file of a test selector: pytest node ids (`tests/test_x.py::test_y[case]`) name a test in a file."""
    return test.split("::", 1)[0]


def is_node(node: str, root: Path) -> bool:
    """Whether text found in test output really selects a test below `root`.

    Anything a test prints can look like pytest's summary. Such text must never become a pytest option or a path
    outside the project.
    """
    path = _test_file(node)
    if not path or node.startswith("-") or "\0" in node or not path.endswith(".py"):
        return False
    try:
        target = (root / path).resolve()
        return target.is_file() and target.is_relative_to(root.resolve())
    except OSError:
        return False


def foreign_base(project: Path, base: str) -> str:
    """Why code of this revision is not run: a branch that was never merged here may contain anything. "" if it is."""
    if gitutil.is_ancestor(project, base):
        return ""
    common = gitutil.run_git(project, "merge-base", base, "HEAD").stdout.decode().strip()[:12]
    return f"{base} is not part of the history of HEAD, so its code is not run" + (
        f"; use the common ancestor: --base {common}" if common else "")


def prove(project: Path, base: str = "HEAD", tests: list[str] | None = None, *, keep: bool = False) -> dict[str, Any]:
    project = project.resolve()
    if not gitutil.resolve_ref(project, base):
        return _report(Status.NOT_APPLICABLE if base == "HEAD" else Status.INCONCLUSIVE, gitutil.unknown_base(base),
                       base, [], [])
    if refused := foreign_base(project, base):
        return _report(Status.INCONCLUSIVE, refused, base, [], [])
    changed = gitutil.changed_files(project, base)
    selected = list(tests) if tests else [path for path in changed if is_test_path(path) and (project / path).is_file()
                                          and PurePosixPath(path).name not in ("conftest.py", "__init__.py")]
    if not selected:
        return _report(Status.NOT_APPLICABLE, "no new or changed test files to prove (pass test paths explicitly)",
                       base, [], [])
    profile = detect(project)
    groups: dict[str, list[str]] = {}
    for test in selected:
        path = _test_file(test)
        if not (project / path).is_file():
            return _report(Status.INCONCLUSIVE, f"{path}: no such test file", base, selected, [])
        component = component_for(path, profile.components)
        if component is None:
            return _report(Status.INCONCLUSIVE, f"{path} belongs to no detected component", base, selected, [])
        groups.setdefault(component.root, []).append(test)
    components = {component.root: component for component in profile.components}
    overlay = [path for path in changed if (is_test_path(path) or PurePosixPath(path).name == "conftest.py")
               and (project / path).is_file()]
    for test in selected:
        if _test_file(test) not in overlay:
            overlay.append(_test_file(test))
    scratch = Path(tempfile.mkdtemp(prefix="hipson-prove-")).resolve()
    results: list[dict[str, Any]] = []
    diagnostics: list[Diagnostic] = []
    try:
        tree = scratch / "base"
        tree.mkdir()
        try:
            extract_base(project, base, tree)
        except RuntimeError as exc:
            return _report(Status.INCONCLUSIVE, f"cannot materialize the base revision: {exc}", base, selected, [])
        for path in overlay:  # the current tests (and test support files) against the base code
            target = tree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project / path, target)
        link_environments(project, tree, set(groups))
        for root, paths in groups.items():
            component = components[root]
            argv, env = command(component, project, tree, paths)
            if component.ecosystem == "python":
                problem = probe_imports(argv[:argv.index("-m")], tree / root, tree)
                if problem:
                    results.append({"component": root, "tests": paths, "verdict": "inconclusive", "detail": problem})
                    continue
            base_run = run(argv, tree / root, env)
            current_argv, current_env = command(component, project, project, paths)
            current_run = run(current_argv, project / root, current_env)
            results.append(_verdict(root, paths, base_run, current_run, argv, component.ecosystem))
    finally:
        if not keep:
            shutil.rmtree(scratch, ignore_errors=True)
    for item in results:
        severity = "info" if item["verdict"] == "detects" else "error"
        diagnostics.append(Diagnostic(tool="prove", severity=severity, path=",".join(item["tests"]),
                                      message=f"{item['verdict']}: {item['detail']}"))
    verdicts = {item["verdict"] for item in results}
    if verdicts & {"current-fails", "not-detected", "regression"}:
        status = Status.FAILED
    elif "inconclusive" in verdicts:
        status = Status.INCONCLUSIVE
    else:
        status = Status.PASSED
    summary = {Status.PASSED: "the tests fail on the base revision and pass now: they detect the change",
               Status.FAILED: "at least one test does not demonstrate detection",
               Status.INCONCLUSIVE: "detection could not be established"}[status]
    report = _report(status, summary, base, selected, results)
    report["result"] = CheckResult(id="regression.prove", kind="regression", status=status, summary=summary,
                                   diagnostics=diagnostics).to_dict()
    if keep:
        report["scratch"] = str(scratch)
    return report


def _verdict(root: str, paths: list[str], base_run: Run, current_run: Run, argv: list[str],
             ecosystem: str = "python") -> dict[str, Any]:
    item: dict[str, Any] = {"component": root, "tests": paths, "base_exit": base_run.code,
                            "current_exit": current_run.code, "base_failed": base_run.failed[:20]}
    if base_run.code is None or current_run.code is None:
        item.update(verdict="inconclusive", detail=f"test runner not available ({argv[0]})")
    elif base_run.foreign:
        item.update(verdict="inconclusive", detail=f"base run imported {base_run.foreign} (outside the base copy)")
    elif current_run.code != 0 and base_run.code == 0:
        item.update(verdict="regression", current_failed=current_run.failed[:20],
                    detail="the tests pass on the base and fail now: if they state what you want, this change breaks it")
    elif current_run.code != 0:
        item.update(verdict="current-fails", detail="the tests do not pass on the current tree",
                    current_failed=current_run.failed[:20])
    elif base_run.code == 0:
        item.update(verdict="not-detected",
                    detail="the tests also pass on the base revision, so they do not detect the change")
    elif interface_only(base_run, ecosystem):
        item.update(verdict="inconclusive",
                    detail="on the base the tests did not run to an assertion (collection, setup, build or missing "
                           "interface error); this shows they need the new code, not that they detect a defect")
    else:
        failing = ", ".join(base_run.failed[:5]) or "the selected tests"
        detail = f"fails on the base ({failing}) and passes now"
        if base_run.passed:  # per test: these ran on the base and passed, so they do not detect the change
            item["base_passed"] = base_run.passed[:20]
            detail += (f"; {len(base_run.passed)} other test(s) also pass on the base and detect nothing: "
                       + ", ".join(base_run.passed[:5]))
        item.update(verdict="detects", detail=detail)
    return item


def interface_only(run: Run, ecosystem: str = "python") -> bool:
    """True when the base run failed before any behaviour was checked: such a failure is not detection."""
    output = run.output
    if ecosystem == "python":
        if run.code in (2, 3, 4, 5) or "ERROR collecting" in output:
            return True
        failed = re.findall(r"^FAILED \S+.*$", output, re.MULTILINE)
        if not failed:  # only setup/teardown ERRORs: no test body reached an assertion
            return True
        return all(_MISSING_INTERFACE.search(line) for line in failed)
    if ecosystem == "rust" and re.search(r"could not compile|error\[E\d+\]", output) and "test result:" not in output:
        return True
    return bool(_MISSING_INTERFACE.search(output)) and not _ASSERTION.search(output)


def _report(status: Status, summary: str, base: str, tests: list[str], results: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schema": "hipson.prove/1", "status": status.value, "summary": summary, "base": base, "tests": tests,
            "results": results}
