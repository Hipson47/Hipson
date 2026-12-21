"""Tell failures this change introduced apart from failures the base revision already had.

Every failed check of a report is replayed on a pristine copy of the base (`git archive`, the working tree is not
touched) and the failures are compared one by one:

- new: it does not fail on the base (or the test does not exist there), and it fails again when run alone now;
- changed: it also fails on the base, but differently, so an old failure may be hiding a new one;
- inherited: the unchanged test, under unchanged configuration, fails with the same evidence twice on the base,
  and a property test also fails for exactly the same generated inputs (it stops at its first counterexample, which
  would otherwise hide a second defect);
- uncertain: anything else (no time, missing tool, changed test or configuration, unstable result, base copy
  that cannot run the test). An uncertain failure is never presented as inherited.

Identity is the check, the component and the test or diagnostic. Evidence is the failure text with only the tree
location, addresses, durations and line numbers removed. A matching name, file or exit code is never enough.

pytest failures are compared through matched runs: the same selection, seed and flags in both trees. Other tools
are replayed as they were run and compared by diagnostic. An inherited failure keeps the report FAILED: this
module changes who a failure is attributed to, never whether it is a failure.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ElementTree  # nosec B405 - parses only the JUnit file pytest just wrote
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from hipson.checks import gitutil, regression, runner, toolchain
from hipson.checks.model import CheckResult, CheckSpec, Status, quote
from hipson.checks.planner import Plan

SCHEMA = "hipson.baseline/1"
CACHE_FILE = "baseline.json"
CACHE_LIMIT = 40
CACHE_SECONDS = 3600  # a base result can also depend on the clock or a service
MAX_NODES = 40  # above this the change (or the environment) broke the suite broadly; replaying it all says little
RELATIVE = ("integrity", "openapi-diff", "schemathesis-rejects")  # these already report only what the change did
NEW, CHANGED, INHERITED, UNCERTAIN = "new", "changed", "inherited", "uncertain"

# Files whose change makes the two runs incomparable: the same test may now mean something else.
_LOCKS = {"uv.lock", "poetry.lock", "pdm.lock", "requirements.txt", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
          "bun.lock", "Cargo.lock"}
_CONFIGS = {"pytest.ini", "tox.ini", "setup.cfg", "mypy.ini", ".mypy.ini", "ruff.toml", ".ruff.toml",
            "pyrightconfig.json", "tsconfig.json", "package.json", "Cargo.toml", "conftest.py"}
_CONFIG_PATTERN = re.compile(r"^(vitest|vite|jest|eslint|babel)\.config\.|^\.eslintrc|^tsconfig\..*json$")
_PYPROJECT_TABLES = (("project", "dependencies"), ("project", "optional-dependencies"), ("dependency-groups",),
                     ("tool", "pytest"), ("tool", "mypy"), ("tool", "ruff"), ("tool", "pyright"), ("tool", "hypothesis"),
                     ("tool", "hipson"), ("tool", "uv"), ("tool", "poetry"))
# The base copy lacks ignored and untracked files, so these say "could not run here", not "was broken before".
_ENVIRONMENT = re.compile(r"\b(ModuleNotFoundError|ImportError|FileNotFoundError|PermissionError|ConnectionError|"
                          r"ConnectionRefusedError|TimeoutError)\b|fixture '[^']+' not found|unable to open database")

_TIMING = re.compile(r"\bDeadlineExceeded\b|\bFlaky(Failure)?\b|Timeout >\d")


@dataclass
class Item:
    check: str
    component: str
    id: str
    verdict: str
    reason: str
    evidence: str = ""
    base_evidence: str = ""
    command: str = ""
    detail: str = ""
    timing: bool = False  # only a time limit was exceeded, and not when run alone: shown, but not worth a retry


@dataclass
class Outcome:
    """What one test did in one run: passed, failed, error or skipped, with normalized failure text."""

    status: str
    evidence: str = ""
    examples: str = ""  # "" ordinary test, "yes" property test, "no" property test whose inputs cannot be listed


# ---------------------------------------------------------------------------- evidence

def normalize(text: str, *trees: Path | str) -> str:
    """Remove only what differs between two runs of the same failure in two places."""
    roots = {str(path) for tree in trees for path in (tree, os.path.realpath(tree))}
    for root in sorted(roots, key=len, reverse=True):
        text = text.replace(root.rstrip("/\\") + os.sep, "").replace(root, ".")
    text = re.sub(r"\b0x[0-9a-fA-F]{6,}\b", "0x..", text)
    text = re.sub(r"(/[\w.-]+)*/pytest-of-[^/\s]+/pytest-\d+", "<tmp>", text)
    text = re.sub(r"^(\S+?\.\w+):\d+(:\d+)?: ", r"\1: ", text, flags=re.MULTILINE)
    text = re.sub(r"\bline \d+\b", "line N", text)
    text = re.sub(r"\bin \d+(\.\d+)?m?s\b", "in Ts", text)
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _brief(evidence: str) -> str:
    """The most telling line of a failure: the last assertion/exception line, else the first line."""
    marked = [line[1:].strip() for line in evidence.splitlines() if line.startswith("E ")]
    lines = [line for line in marked if line] or [line.strip() for line in evidence.splitlines() if line.strip()]
    return lines[0][:200] if lines else ""


def _detail(evidence: str, limit: int = 900) -> str:
    """The end of the failure text: with short tracebacks that is the failing line, the values and any example."""
    return evidence if len(evidence) <= limit else "..." + evidence[-limit:]


# ---------------------------------------------------------------------------- comparability of the inputs

def _pyproject_view(text: str | None) -> Any:
    if text is None:
        return None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return text
    view = []
    for keys in _PYPROJECT_TABLES:
        value: Any = data
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        view.append(value)
    return view


def _changed_inputs(project: Path, base: str, changed: list[str], component: str) -> str:
    """Name a changed configuration or lock file that makes a comparison unsafe for this component."""
    for path in changed:
        pure = PurePosixPath(path)
        parent = pure.parent.as_posix()
        above = parent == "." or component == parent or component.startswith(parent + "/")
        inside = component == "." or path.startswith(component + "/")
        if not (above or inside):
            continue
        name = pure.name
        if name == "pyproject.toml":
            try:
                current = (project / path).read_text(encoding="utf-8")
            except OSError:
                current = None
            if _pyproject_view(current) != _pyproject_view(gitutil.show(project, base, path)):
                return path
        elif name in _LOCKS or name in _CONFIGS or _CONFIG_PATTERN.match(name):
            return path
    return ""


def _is_test_definition(node: ast.stmt) -> bool:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return node.name.startswith("test")
    return isinstance(node, ast.ClassDef) and node.name.startswith("Test")


def _test_changed(project: Path, base: str, path: str, name: str) -> bool:
    """True unless the failing test and everything its module shares between tests read the same as on the base.

    Adding or editing *other* tests in the file is fine, and so are new helpers.
    """
    before = gitutil.show(project, base, path)
    try:
        now = (project / path).read_text(encoding="utf-8")
        if before is None:
            return True
        if before == now:
            return False
        old, new = ast.parse(before), ast.parse(now)
    except (OSError, SyntaxError, ValueError):
        return True
    top = name.split("::", 1)[0].split("[", 1)[0]

    def pick(tree: ast.Module) -> list[str]:
        return [ast.dump(node) for node in tree.body
                if _is_test_definition(node) and getattr(node, "name", "") == top]

    shared_now = Counter(ast.dump(node) for node in new.body if not _is_test_definition(node))
    shared_before = Counter(ast.dump(node) for node in old.body if not _is_test_definition(node))
    return not pick(old) or pick(old) != pick(new) or bool(shared_before - shared_now)


# ---------------------------------------------------------------------------- base copy

class _BaseTree:
    """One lazily created copy of the base revision, shared by every replay of a comparison."""

    def __init__(self, project: Path, base: str) -> None:
        self.project, self.base = project, base
        self._scratch: Path | None = None
        self.path: Path | None = None

    def get(self, components: set[str]) -> Path:
        if self.path is None:
            self._scratch = Path(tempfile.mkdtemp(prefix="hipson-base-")).resolve()
            tree = self._scratch / "base"
            tree.mkdir()
            regression.extract_base(self.project, self.base, tree)
            self.path = tree
        regression.link_environments(self.project, self.path, components)
        return self.path

    def close(self) -> None:
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)


def _rebased(spec: CheckSpec, project: Path, tree: Path) -> CheckSpec:
    """The same command in the base copy. The interpreter or tool (argv[0]) stays the project's own."""
    root = str(project)

    def move(value: str) -> str:
        return str(tree) + value[len(root):] if value == root or value.startswith(root + os.sep) else value

    return replace(spec, argv=spec.argv[:1] + [move(item) for item in spec.argv[1:]], cwd=move(spec.cwd),
                   scope=[move(item) for item in spec.scope], env=dict(spec.env))


# ---------------------------------------------------------------------------- pytest: matched focused runs

def _python(spec: CheckSpec) -> list[str]:
    index = spec.argv.index("-m") if "-m" in spec.argv else 0
    return spec.argv[:index]


def _junit(path: Path, *trees: Path | str) -> dict[str, Outcome] | None:
    try:
        root = ElementTree.parse(path).getroot()  # nosec B314 - written by the pytest run above
    except (OSError, ElementTree.ParseError):
        return None
    found: dict[str, Outcome] = {}
    for case in root.iter("testcase"):
        key = f"{case.get('classname', '')}::{case.get('name', '')}"
        outcome = Outcome("passed")
        for child in case:
            if child.tag in ("failure", "error"):
                text = child.text or child.get("message") or ""  # the text repeats the message
                outcome = Outcome("failed" if child.tag == "failure" else "error", normalize(text, *trees))
                break
            if child.tag == "skipped":
                outcome = Outcome("skipped")
        if key not in found or found[key].status == "passed":  # a teardown error adds a second entry
            found[key] = outcome
    return found


def _run_nodes(spec: CheckSpec, tree: Path, nodes: list[str], timeout: float, *, seeded: bool,
               base_component: Path | None = None,
               collect: dict[str, Any] | None = None) -> tuple[dict[str, Outcome] | None, str]:
    """Run exactly these tests in `tree`; (None, reason) when the run says nothing about them.

    With `collect`, property tests go through all their examples and it receives the probe's records.
    """
    if timeout <= 1:
        return None, "no time left to compare with the base"
    with tempfile.TemporaryDirectory(prefix="hipson-focus-") as directory:
        report = Path(directory) / "junit.xml"
        argv = [*_python(spec), "-m", "pytest", "-q", "--tb=short", "--color=no", "-p", "no:cacheprovider",
                "-o", "junit_family=xunit2", "-o", "junit_logging=no", f"--junitxml={report}"]
        env = {**runner.environment(spec), "HYPOTHESIS_STORAGE_DIRECTORY": str(Path(directory) / "hypothesis")}
        search = [env["PYTHONPATH"]] if env.get("PYTHONPATH") else []
        if base_component is not None:  # an editable install must not make the base run import the current tree
            search = [str(path) for path in (base_component / "src", base_component) if path.is_dir()] + search
        examples = Path(directory) / "examples.json"
        if seeded:
            shutil.copyfile(Path(__file__).with_name("example_probe.py"), Path(directory) / "hipson_example_probe.py")
            argv += ["--hypothesis-seed=0", "-p", "hipson_example_probe"]
            env["HIPSON_EXAMPLES"] = str(examples)
            env["HIPSON_EXAMPLES_MODE"] = "detect" if collect is None else "collect"
            search.append(directory)
        if search:
            env["PYTHONPATH"] = os.pathsep.join(search)
        code, output, error = runner.run_process([*argv, *nodes], cwd=spec.cwd, timeout=timeout, env=env)
        if error == "timeout":
            return None, "the comparison run timed out"
        if error or code is None:
            return None, "the test runner is not available"
        outcomes = _junit(report, tree)
        if examples.is_file() and outcomes:
            try:
                records = json.loads(examples.read_text(encoding="utf-8"))
            except ValueError:
                records = {}
            for node, record in records.items():
                outcome = _find(outcomes, node)
                if outcome is not None:
                    outcome.examples = "yes" if record["supported"] else "no"
                    if collect is not None:
                        collect[node] = {**record, "passed": outcome.status == "passed"}
        if code in (0, 1) and outcomes:
            return outcomes, ""
        if code == 4 and re.search(r"not found: |file or directory not found", output):
            return {}, ""  # pytest names every selector it cannot resolve; the caller retries without them
        if code in (2, 5) and outcomes is not None:
            return outcomes, ""
        return None, f"the comparison run did not execute the tests (pytest exit {code})"


def _node_key(node: str) -> str:
    """JUnit identity of a node id: `tests/test_a.py::TestX::test_y[1]` -> `tests.test_a.TestX::test_y[1]`."""
    path, _, rest = node.partition("::")
    module = PurePosixPath(path).with_suffix("").as_posix().replace("/", ".")
    if not rest:
        return f"::{module}"
    bare, bracket, parameters = rest.partition("[")
    scope, _, name = bare.rpartition("::")
    owner = module + ("." + scope.replace("::", ".") if scope else "")
    return f"{owner}::{name}{bracket}{parameters}"


def _find(outcomes: dict[str, Outcome], node: str) -> Outcome | None:
    """Look a node up; pytest names modules from its rootdir, which can lie above the component."""
    key = _node_key(node)
    if key in outcomes:
        return outcomes[key]
    matches = [name for name in outcomes if name.endswith("." + key.lstrip(":"))]
    return outcomes[matches[0]] if len(matches) == 1 else None


def _by_node(records: dict[str, Any], node: str) -> Any:
    """Like _find, for records keyed by node id (relative to pytest's rootdir, which can lie above the component)."""
    if node in records:
        return records[node]
    matches = [name for name in records if name.endswith("/" + node)]
    return records[matches[0]] if len(matches) == 1 else None


def _failing_nodes(result: CheckResult) -> list[str]:
    return list(dict.fromkeys(item.node for item in result.diagnostics if item.node))


def _base_outcomes(spec: CheckSpec, project: Path, tree: Path, nodes: list[str], component: str, deadline: float,
                   seeded: bool) -> tuple[dict[str, list[Outcome]], str]:
    """Two runs of `nodes` on the base. A node the base does not have is reported as `absent`."""
    rebased = _rebased(spec, project, tree)
    present = [node for node in nodes if (tree / component / node.split("::", 1)[0]).is_file()]
    found: dict[str, list[Outcome]] = {node: [Outcome("absent")] for node in nodes if node not in present}
    root = tree / component
    problem = regression.probe_imports(_python(spec), root, tree)
    if problem:
        return found, problem
    for _attempt in range(2):
        if not present:
            break
        outcomes, reason = _run_nodes(rebased, tree, present, deadline - time.monotonic(), seeded=seeded,
                                      base_component=root)
        if outcomes == {}:  # at least one selector is unknown on the base: ask for them one by one
            outcomes = {}
            for node in present:
                single, reason = _run_nodes(rebased, tree, [node], deadline - time.monotonic(), seeded=seeded,
                                            base_component=root)
                if single is None:
                    return found, reason
                outcomes[_node_key(node)] = _find(single, node) or Outcome("absent")
        if outcomes is None:
            return found, reason
        for node in present:
            outcome = _find(outcomes, node)
            if outcome is None:
                return found, "the base run did not report every selected test"
            found.setdefault(node, []).append(outcome)
        present = [node for node in present if found[node][0].status in ("failed", "error")]  # confirm failures only
    return found, ""


def _failing_examples(record: dict[str, Any] | None, tree: Path) -> tuple[str, Counter[str]] | None:
    """(digest of all generated inputs, failing inputs with their errors); None if they could not be listed."""
    if not record or not record.get("supported") or not record.get("passed") or not record.get("inputs"):
        return None
    inputs = [normalize(item, tree) for item in record["inputs"]]
    failures = Counter(normalize(f"{shown} -> {error}", tree) for shown, error in record["failures"])
    return hashlib.sha256("\n".join(inputs).encode()).hexdigest()[:16], failures


def _compare_examples(spec: CheckSpec, project: Path, tree: Path, nodes: list[str],
                      deadline: float) -> dict[str, tuple[str, str]]:
    """Second look at inherited property-test failures: is any input failing now that did not fail on the base?"""
    verdicts: dict[str, tuple[str, str]] = {}
    now: dict[str, Any] = {}
    before: dict[str, Any] = {}
    rebased = _rebased(spec, project, tree)
    _run_nodes(spec, project, nodes, deadline - time.monotonic(), seeded=True, collect=now)
    _run_nodes(rebased, tree, nodes, deadline - time.monotonic(), seeded=True, collect=before,
               base_component=tree / spec.component)
    for node in nodes:
        mine, old = _failing_examples(_by_node(now, node), project), _failing_examples(_by_node(before, node), tree)
        if mine is None or old is None:
            verdicts[node] = (UNCERTAIN, "the same first counterexample on the base, but the test stops there and its "
                                         "other inputs could not be listed, so a second defect is not excluded")
        elif fresh := mine[1] - old[1]:
            shown = min(fresh, key=lambda text: (len(text), text))
            verdicts[node] = (CHANGED, f"fails on the base too, but now also for {sum(fresh.values())} generated input(s) "
                                       f"that passed or failed differently there, e.g. {shown[:300]}")
        elif mine[0] != old[0]:
            verdicts[node] = (UNCERTAIN, "the same first counterexample on the base, but the test generated different "
                                         "inputs there, so the runs are not comparable")
    return verdicts


def _judge(now: Outcome | None, before: list[Outcome]) -> tuple[str, str]:
    if now is None:
        return UNCERTAIN, "the test did not run when selected alone"
    if now.status not in ("failed", "error"):
        return UNCERTAIN, "fails in the full selection but passes alone (order-dependent or flaky)"
    if _TIMING.search(now.evidence):
        return UNCERTAIN, "a time limit was exceeded, which depends on the machine as much as on the code"
    if not before:
        return UNCERTAIN, "no result from the base"
    first = before[0]
    if first.status == "absent":
        return NEW, "this test does not exist on the base"
    if first.status == "skipped":
        return NEW, "skipped on the base, fails now"
    if first.status == "passed":
        return NEW, "passes on the base, fails now"
    if _ENVIRONMENT.search(first.evidence) and first.evidence != now.evidence:
        return UNCERTAIN, "the base copy cannot run this test the same way (missing file, module or service)"
    if len(before) < 2:
        return UNCERTAIN, "the base failure could not be confirmed by a second run"
    if before[1] != first:
        return UNCERTAIN, "unstable on the base: two runs gave different results"
    if (first.status, first.evidence) != (now.status, now.evidence):
        return CHANGED, "also fails on the base, but with a different failure"
    return INHERITED, "the same failure exists on the base (reproduced twice)"


def _compare_pytest(spec: CheckSpec, result: CheckResult, project: Path, plan: Plan, tree: _BaseTree,
                    deadline: float, cache: _Cache) -> list[Item]:
    component = spec.component
    nodes = _failing_nodes(result)

    def item(node: str, verdict: str, reason: str, now: str = "", before: str = "") -> Item:
        command = " ".join(quote(part) for part in [*spec.argv[:spec.argv.index("pytest") + 1], "-q", node]) \
            if "pytest" in spec.argv else ""
        return Item(check=spec.id, component=component, id=node, verdict=verdict, reason=reason, evidence=_brief(now),
                    base_evidence=_brief(before) if before != now else "", command=command,
                    detail=_detail(now) if verdict in (NEW, CHANGED, UNCERTAIN) else "")

    if not nodes:
        return [item(spec.id, UNCERTAIN, "the failure names no test")]
    if len(nodes) > MAX_NODES:
        return [item(spec.id, UNCERTAIN, f"{len(nodes)} failing tests are too many to compare one by one")]
    python = _python(spec)
    seeded = bool(python) and toolchain.python_modules(tuple(python), ("hypothesis",), spec.cwd).get("hypothesis", False)
    current, reason = _run_nodes(spec, project, nodes, deadline - time.monotonic(), seeded=seeded)
    if current is None:
        return [item(node, UNCERTAIN, reason) for node in nodes]
    key = cache.key(plan.base, spec, seeded, project / component, python[0] if python else "")
    known = cache.nodes(key)
    missing = [node for node in nodes if node not in known]
    if missing:
        fresh, reason = _base_outcomes(spec, project, tree.get({component}), missing, component, deadline, seeded)
        if not reason:
            cache.remember(key, fresh)
        known.update(fresh)
    second = [node for node in nodes if (found := _find(current, node)) and found.examples
              and _judge(found, known.get(node, []))[0] == INHERITED]
    examples = _compare_examples(spec, project, tree.get({component}), second, deadline) if second else {}
    items = []
    for node in nodes:
        now = _find(current, node)
        before = known.get(node, [])
        verdict, why = _judge(now, before) if before or not reason else (UNCERTAIN, reason)
        if verdict == INHERITED:
            verdict, why = examples.get(node, (verdict, why))
        timed = {found.node for found in result.diagnostics if _TIMING.search(found.message)}
        slow = node in timed and now is not None and now.status == "passed"
        if slow:
            why = "exceeded a time limit in the full run and passes alone (a slow machine looks the same)"
        path, _, name = node.partition("::")
        relative = (PurePosixPath(component) / path).as_posix() if component != "." else path
        if verdict in (INHERITED, CHANGED) and relative in plan.changed and _test_changed(project, plan.base, relative, name):
            verdict, why = UNCERTAIN, "the test itself changed, so its old failure is not comparable"
        items.append(replace(item(node, verdict, why, now.evidence if now else "", before[0].evidence if before else ""),
                             timing=slow))
    return items


# ---------------------------------------------------------------------------- other tools: diagnostic comparison

def _signatures(result: CheckResult, *trees: Path | str) -> Counter[str]:
    return Counter(normalize(f"{item.path}|{item.code}|{item.message}", *trees) for item in result.diagnostics)


def _compare_generic(spec: CheckSpec, result: CheckResult, project: Path, plan: Plan, tree: _BaseTree,
                     deadline: float) -> list[Item]:
    command = " ".join(quote(part) for part in result.argv)

    def item(name: str, verdict: str, reason: str, evidence: str = "") -> Item:
        return Item(check=spec.id, component=spec.component, id=name, verdict=verdict, reason=reason,
                    evidence=evidence[:200], command=command)

    if spec.internal in RELATIVE:
        return [item(f"{found.path}:{found.line}" if found.path else spec.id, NEW, "this check only looks at your change",
                     found.message) for found in result.diagnostics] or [item(spec.id, NEW, "this check only looks at "
                                                                              "your change", result.summary)]
    if spec.tier >= 3 or spec.internal == "openapi-drift":
        return [item(spec.id, UNCERTAIN, "this kind of check is not replayed on the base", result.summary)]
    remaining = deadline - time.monotonic()
    if remaining <= 1:
        return [item(spec.id, UNCERTAIN, "no time left to compare with the base", result.summary)]
    base_tree = tree.get({spec.component})
    rebased = _rebased(spec, project, base_tree)
    if spec.scope and not spec.internal:  # files that do not exist on the base cannot have failed there
        gone = {path for path in spec.scope if not (Path(rebased.cwd) / path).exists()}
        rebased.argv = [part for part in rebased.argv if part not in gone]
        if gone and len(gone) == len(spec.scope):
            return [item(found.render(), NEW, "the file does not exist on the base") for found in result.diagnostics]
    before = runner.execute_spec(rebased, base_tree, plan, remaining)
    if before.status not in (Status.PASSED, Status.FAILED):
        return [item(spec.id, UNCERTAIN, f"the check is {before.status.value} on the base: {before.summary}")]
    if before.status is Status.PASSED:
        return [item(found.render(), NEW, "passes on the base, fails now") for found in result.diagnostics] or [
            item(spec.id, NEW, "passes on the base, fails now", result.summary)]
    if not result.diagnostics:
        now_text, base_text = normalize(result.tail, project), normalize(before.tail, base_tree)
        if now_text and now_text == base_text:
            return [item(spec.id, INHERITED, "the same output on the base", result.summary)]
        return [item(spec.id, UNCERTAIN, "fails on the base too, but the output names no comparable failure",
                     result.summary)]
    budget = _signatures(before, base_tree)
    operations = {found.message.split(" | reproduce: ")[0] for found in before.diagnostics if found.tool == "schemathesis"}
    items = []
    for found in result.diagnostics:
        signature = normalize(f"{found.path}|{found.code}|{found.message}", project)
        if budget[signature] > 0:
            budget[signature] -= 1
            items.append(item(found.render(), INHERITED, "the same finding exists on the base"))
        elif found.tool == "schemathesis" and found.message.split(" | reproduce: ")[0] in operations:
            items.append(item(found.render(), CHANGED, "this operation fails on the base too, but for another request"))
        else:
            items.append(item(found.render(), NEW, "not reported on the base"))
    return items


# ---------------------------------------------------------------------------- cache of base outcomes

class _Cache:
    """Base outcomes are a function of the base revision and the tool environment, so they are reused in a session."""

    def __init__(self, project: Path) -> None:
        self.path = gitutil.state_dir(project) / CACHE_FILE
        self.hits = 0
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.data: dict[str, Any] = data if isinstance(data, dict) and data.get("schema") == SCHEMA else {
            "schema": SCHEMA, "entries": {}}

    @staticmethod
    def key(base: str, spec: CheckSpec, seeded: bool, root: Path, executable: str) -> str:
        stamp: list[Any] = [base, spec.id, spec.component, seeded, os.path.realpath(executable), executable,
                            sorted(spec.env.items()), sys.version_info[:2]]
        for environment in {Path(executable).parent.parent, root / ".venv"}:
            for packages in sorted(environment.glob("lib/python*/site-packages")) + [environment / "Lib/site-packages"]:
                try:
                    stamp.append([str(packages), packages.stat().st_mtime_ns])
                except OSError:
                    continue
        return hashlib.sha256(json.dumps(stamp, sort_keys=True).encode()).hexdigest()[:24]

    def nodes(self, key: str) -> dict[str, list[Outcome]]:
        stored = self.data["entries"].get(key, {})
        entry = stored.get("nodes", {}) if time.time() - stored.get("created", 0) < CACHE_SECONDS else {}
        found = {node: [Outcome(**item) for item in items] for node, items in entry.items()}
        self.hits += len(found)
        return found

    def remember(self, key: str, outcomes: dict[str, list[Outcome]]) -> None:
        entries = self.data["entries"]
        now = int(time.time())
        if now - entries.get(key, {}).get("created", 0) >= CACHE_SECONDS:
            entries[key] = {"nodes": {}, "created": now}
        entry = entries[key]
        entry["used"] = now
        for node, items in outcomes.items():
            stable = len(items) == 1 and items[0].status in ("passed", "absent", "skipped")
            confirmed = len(items) == 2 and items[0] == items[1]
            if stable or confirmed:  # an unstable or unconfirmed result is asked for again next time
                entry["nodes"][node] = [asdict(item) for item in items]
        for old in sorted(entries, key=lambda name: entries[name].get("used", 0))[:-CACHE_LIMIT]:
            del entries[old]
        gitutil.write_atomic(self.path, json.dumps(self.data))


# ---------------------------------------------------------------------------- entry point

def compare(report: dict[str, Any], plan: Plan, project: Path, *, deadline: float | None = None,
            dirty_at_start: list[str] | None = None) -> dict[str, Any]:
    """Attribute every failure of `report`. `dirty_at_start`: files already modified when the session began."""
    project = project.resolve()
    started = time.monotonic()
    deadline = deadline if deadline is not None else started + 600
    failed = [CheckResult.from_dict(item) for item in report["results"] if item["status"] == Status.FAILED.value]
    specs = {(spec.id, spec.component): spec for spec in plan.checks}
    base = gitutil.resolve_ref(project, plan.base)
    items: list[Item] = []
    blocker = ""
    if base is None:
        blocker = f"unknown base revision {plan.base}"
    elif gitutil.run_git(project, "merge-base", "--is-ancestor", base, "HEAD").returncode != 0:
        blocker = "the base is not an ancestor of HEAD, so its code is not replayed"
    elif any(item["id"] == "integrity.tree" for item in report["results"]):
        blocker = "the working tree changed while the checks ran"
    pinned = replace(plan, base=base or plan.base)
    tree = _BaseTree(project, pinned.base)
    cache = _Cache(project)
    try:
        for result in failed:
            spec = specs.get((result.id, result.component))
            reason = blocker
            own_change = spec is not None and spec.internal in RELATIVE
            if not reason and spec is not None and not own_change:
                config = _changed_inputs(project, pinned.base, plan.changed, spec.component)
                reason = f"{config} changed, so runs before and after are not comparable" if config else ""
            if spec is None or reason:
                names = _failing_nodes(result) or [result.id]
                items += [Item(result.id, result.component, name, UNCERTAIN, reason or "unknown check",
                               evidence=result.summary) for name in names[:MAX_NODES]]
                continue
            try:
                if spec.parser == "pytest" and not spec.internal and "pytest" in spec.argv:
                    items += _compare_pytest(spec, result, project, pinned, tree, deadline, cache)
                else:
                    items += _compare_generic(spec, result, project, pinned, tree, deadline)
            except (OSError, RuntimeError, ValueError) as exc:
                items.append(Item(result.id, result.component, result.id, UNCERTAIN,
                                  f"the base could not be replayed: {type(exc).__name__}: {exc}"[:300]))
    finally:
        tree.close()
    if report.get("fingerprint") and gitutil.fingerprint(project) != report["fingerprint"]:
        for item in items:
            item.verdict, item.reason = UNCERTAIN, "the working tree changed while the base was being compared"
    earlier = sorted(set(dirty_at_start or []) & set(plan.changed))
    if earlier:
        for item in items:
            if item.verdict in (NEW, CHANGED) and item.check != "integrity.guard":
                item.verdict = UNCERTAIN
                item.reason += f"; {', '.join(earlier[:3])} already had uncommitted edits when the session began"
    tally = Counter(item.verdict for item in items)
    retry = any(item.verdict == UNCERTAIN and re.search(r"no time left|timed out|working tree changed", item.reason)
                for item in items)
    mine = tally[NEW] + tally[CHANGED]
    if mine:
        verdict = "mixed" if tally[INHERITED] or tally[UNCERTAIN] else NEW
    else:
        verdict = UNCERTAIN if tally[UNCERTAIN] or not items else INHERITED
    return {"schema": SCHEMA, "base": pinned.base, "verdict": verdict, "counts": dict(tally),
            "items": [{key: value for key, value in asdict(item).items() if value} for item in items],
            "retry": retry, "duration_ms": int((time.monotonic() - started) * 1000), "base_cached": bool(cache.hits and tree.path is None)}


def identity(comparison: dict[str, Any], *verdicts: str) -> str:
    """Stable id of a set of failures, so the same set is not raised twice."""
    chosen = sorted((item["check"], item["component"], item["id"], item.get("evidence", ""))
                    for item in comparison["items"] if item["verdict"] in verdicts)
    return hashlib.sha256(json.dumps(chosen).encode()).hexdigest()[:16] if chosen else ""


def render(comparison: dict[str, Any], *, limit: int = 6) -> str:
    base = comparison["base"][:12]
    titles = {
        NEW: "NEW since the base (your change)",
        CHANGED: "CHANGED: failed before too, but differently (an old failure can hide a new one)",
        UNCERTAIN: "UNCERTAIN: could not be attributed",
        INHERITED: f"ALREADY FAILING on the base {base}, same failure (still failing, not caused by this change)",
    }
    lines: list[str] = []
    for verdict, title in titles.items():
        chosen = [item for item in comparison["items"] if item["verdict"] == verdict]
        if not chosen:
            continue
        lines.append(f"{title}:")
        for item in chosen[:limit]:
            lines.append(f"  - {item['check']} {item['id']}" + (f": {item['evidence']}" if item.get("evidence") else ""))
            if verdict != INHERITED:
                lines.append(f"    {item['reason']}" + (f"; on the base: {item['base_evidence']}"
                                                        if item.get("base_evidence") and verdict == CHANGED else ""))
                lines += [f"    | {line}" for line in item.get("detail", "").splitlines()]
        if len(chosen) > limit:
            lines.append(f"  ... {len(chosen) - limit} more")
        if chosen[0].get("command"):
            lines.append(f"  reproduce: {chosen[0]['command']}")
    if any(item["verdict"] == INHERITED for item in comparison["items"]):
        lines.append("  While a test fails for an old reason it cannot catch a regression in what it covers.")
    return "\n".join(lines)
