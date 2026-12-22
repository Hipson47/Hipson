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

Identity is the check, the component and the test or diagnostic. Evidence is the complete failure text (pytest's
shortening switched off) with only the tree location, object addresses and traceback line numbers removed. A matching
name, file or exit code is never enough, and all of a run's failure must be explained by its failing tests.

pytest failures are compared through matched runs: the same selection, seed and flags in both trees. Linters and type
checkers are replayed as they were run and compared by diagnostic. Other tools only name what failed, not how, so
their old failures are uncertain. An inherited failure keeps the report FAILED: this module changes who a failure is
attributed to, never whether it is a failure.

What this cannot see: a test that fails for an old reason is blind to anything new that produces the very same
failure. The report says so next to every inherited failure.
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

from hipson.checks import codeintel, gitutil, parsers, regression, runner, toolchain
from hipson.checks.model import CheckResult, CheckSpec, Diagnostic, Status, quote
from hipson.checks.parsers import normalize
from hipson.checks.planner import Plan
from hipson.checks.profile import detect
from hipson.redaction import redact_text

SCHEMA = "hipson.baseline/1"
CACHE_FILE = "baseline.json"
CACHE_LIMIT = 40
CACHE_SECONDS = 3600  # a base result can also depend on the clock or a service
MAX_NODES = 40  # above this the change (or the environment) broke the suite broadly; replaying it all says little
STATIC = ("ruff", "mypy", "pyright", "tsc", "eslint")  # their diagnostics state the whole finding
OUTSIDE = "hipson: this run also failed outside its tests: "
COUNT = "hipson: failing tests: "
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

_PROPERTY = re.compile(r"Falsifying example|Failing test case")
_TIMING = re.compile(r"\bDeadlineExceeded\b|Unreliable test timings|Timeout >\d")
_FLAKY = re.compile(r"\bFlaky(Failure)?\b")  # Hypothesis: failed once, then not. Only sometimes because of a time limit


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
    digest: str = ""  # of the whole evidence: tells two sets of failures apart
    unlisted: bool = False  # the run failed without saying completely what failed: the next run can hide something new
    timing: bool = False  # only a time limit was exceeded, and not when run alone: shown, but not worth a retry


@dataclass
class Outcome:
    """What one test did in one run: passed, failed, error or skipped, with normalized failure text."""

    status: str
    evidence: str = ""  # redacted: it is shown to the agent and cached
    digest: str = ""  # of the unredacted text, so two different secrets never look like the same failure
    examples: str = ""  # "" ordinary test, "yes" property test, "no" property test whose inputs cannot be listed
    failures: int = 1  # a test can fail itself and again in the teardown of a fixture
    said: str = ""  # parsers.failure_digest of the printed report, to compare with the run of the whole selection
    shortened: bool = False  # one of its reports says that it left something out


# ---------------------------------------------------------------------------- evidence

def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def _brief(evidence: str, known: str = "") -> str:
    """The most telling line of a failure: the first assertion or exception line that `known` does not have."""
    marked = [line[1:].strip() for line in evidence.splitlines() if line.startswith("E ")]
    lines = [line for line in marked if line] or [line.strip() for line in evidence.splitlines() if line.strip()]
    return next((line for line in lines if line not in known), lines[0])[:200] if lines else ""


def _detail(evidence: str, limit: int = 900) -> str:
    """The failing lines and the values: the start of long evidence, plus its end, where a property test has its example."""
    return evidence if len(evidence) <= limit else f"{evidence[:limit - 300]}\n...\n{evidence[-300:]}"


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

def _pytest(spec: CheckSpec) -> list[str]:
    """How this check starts pytest: `python -m pytest`, or a pytest executable."""
    return spec.argv[:spec.argv.index("-m") + 2] if "-m" in spec.argv else spec.argv[:1]


def _python(spec: CheckSpec) -> list[str]:
    return spec.argv[:spec.argv.index("-m")] if "-m" in spec.argv else []


def _starts_pytest(spec: CheckSpec) -> bool:
    """False for a project's own wrapper script around pytest: it is compared like any other tool."""
    return bool(spec.argv) and spec.id == "python.pytest" and not spec.internal and Path(_pytest(spec)[-1]).stem == "pytest"


ALL_TESTS = "--maxfail=0 --continue-on-collection-errors -o verbosity_assertions=2"  # the probe removes this text again for nested runs


def prepare(plan: Plan) -> Plan:
    """The same plan with test runs that can be attributed afterwards.

    A project's own `-x` would hide every failure behind the first one, one file that cannot be imported keeps pytest
    from running any test, and a coverage threshold or session hook fails
    a run without naming a test, so pytest must run everything it selected and say when something else failed.
    """
    checks = []
    for spec in plan.checks:
        if _starts_pytest(spec) and not spec.unavailable:
            env = {**{key: os.environ.get(key, "") for key in ("PYTHONPATH", "PYTEST_PLUGINS", "PYTEST_ADDOPTS")}, **spec.env}
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [env["PYTHONPATH"], str(regression.PROBE_DIR)]))
            env["PYTEST_PLUGINS"] = ",".join(filter(None, [env["PYTEST_PLUGINS"], regression.PROBE]))
            env["PYTEST_ADDOPTS"] = f"{env['PYTEST_ADDOPTS']} {ALL_TESTS}".strip()
            env["PYTHONHASHSEED"] = env.get("PYTHONHASHSEED") or os.environ.get("PYTHONHASHSEED") or "0"  # sets print alike
            spec = replace(spec, env=env)
        checks.append(spec)
    return replace(plan, checks=checks)


def _junit(path: Path, *trees: Path | str) -> dict[str, Outcome] | None:
    try:
        root = ElementTree.parse(path).getroot()  # nosec B314 - written by the pytest run above
    except (OSError, ElementTree.ParseError):
        return None
    found: dict[str, Outcome] = {}
    failures: dict[str, list[str]] = {}
    for case in root.iter("testcase"):  # a test that fails and has a teardown error is listed twice
        key = f"{case.get('classname', '')}::{case.get('name', '')}"
        found.setdefault(key, Outcome("passed"))
        for child in case:
            if child.tag in ("failure", "error"):
                failures.setdefault(key, []).append(normalize(child.text or child.get("message") or "", *trees))
                if found[key].status != "failed":
                    found[key].status = "failed" if child.tag == "failure" else "error"
            elif child.tag == "skipped" and key not in failures:
                found[key].status = "skipped"
    for key, texts in failures.items():
        raw = "\n\n".join(texts)
        found[key] = Outcome(found[key].status, redact_text(raw), _digest(raw), failures=len(texts),
                             shortened=any(_shortened(text) for text in texts))
    return found


TIMED_OUT = "the comparison run timed out"


def _run_nodes(spec: CheckSpec, tree: Path, nodes: list[str], timeout: float, *, current: Path | None = None,
               collect: dict[str, Any] | None = None) -> tuple[dict[str, Outcome] | None, str]:
    """Run exactly these tests in `tree`; (None, reason) when the run says nothing about them.

    `current` is the current tree when `tree` is the base copy: nothing may be imported from it. With `collect`,
    property tests go through all their examples and it receives the probe's records.
    """
    if timeout <= 1:
        return None, "no time left to compare with the base"
    python = _python(spec)
    has = toolchain.python_modules(tuple(python), ("hypothesis", "xdist"), str(current or tree)) if python else {}
    with tempfile.TemporaryDirectory(prefix="hipson-focus-") as directory:
        report, probe = Path(directory) / "junit.xml", Path(directory) / "probe.json"
        argv = [*_pytest(spec), "-vvv", "--tb=short", "--color=no", "-p", "no:cacheprovider", "-rfE", *ALL_TESTS.split(),
                "-o", "junit_family=xunit2", "-o", "junit_logging=no", f"--junitxml={report}",
                *(["--hypothesis-seed=0"] if has.get("hypothesis") else []), *(["-n0"] if has.get("xdist") else [])]
        env = {**runner.environment(spec), "HYPOTHESIS_STORAGE_DIRECTORY": str(Path(directory) / "hypothesis"),
               "HIPSON_PROBE_OUT": str(probe), "HIPSON_PROBE_COLLECT": "" if collect is None else "1",
               "HIPSON_PROBE_TREE": str(tree)}
        if current is not None:  # an editable install must not make the base run import the current tree
            paths = regression.import_paths(python, current, tree, spec.component) if python else [str(tree / spec.component)]
            env["PYTHONPATH"] = os.pathsep.join([*paths, env["PYTHONPATH"]])
            env["HIPSON_PROBE_FOREIGN"] = str(current)
        code, output, error = runner.run_process([*argv, *nodes], cwd=spec.cwd, timeout=timeout, env=env)
        if error == "timeout":
            return None, TIMED_OUT
        if error or code is None:
            return None, "the test runner is not available"
        if code == 4 and re.search(r"not found: |file or directory not found", output):
            return {}, ""  # pytest names every selector it cannot resolve; the caller retries without them
        outcomes, records = _junit(report, tree), regression.probe_report(probe)
        if not records or outcomes is None or code not in (0, 1, 2, 5):
            return None, f"the comparison run did not execute the tests (pytest exit {code})"
        if records["foreign"]:
            return None, f"the base run imported {records['foreign']}, which is the current code"
        for node, record in records["tests"].items():
            outcome = _find(outcomes, node)
            if outcome is not None:
                outcome.examples = "yes" if record["supported"] else "no"
                if collect is not None:
                    collect[node] = {**record, "passed": outcome.status == "passed"}
        parts: dict[str, list[str]] = {}
        for node, label, _message in parsers.failed_subtests(output):
            parts.setdefault(node, []).append(normalize(label, tree))
        sections = parsers.pytest_sections(output)
        for node in nodes:
            if (outcome := _find(outcomes, node)) is not None and outcome.status in ("failed", "error"):
                outcome.said = parsers.failure_digest(sections, node, tree)
        for node, labels in parts.items():  # the report file does not say which subtests failed
            if (outcome := _find(outcomes, node)) is not None:
                text = "\nfailed subtests: " + "; ".join(sorted(labels))
                outcome.evidence, outcome.digest = outcome.evidence + redact_text(text), _digest(outcome.digest + text)
        return outcomes, ""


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


def _failing_nodes(result: CheckResult, root: Path) -> list[str]:
    return list(dict.fromkeys(item.node for item in result.diagnostics
                              if item.node and regression.is_node(item.node, root)))


def _on_base(outcomes: dict[str, Outcome], node: str) -> Outcome | None:
    """Like _find. pytest reports a file only if it cannot be imported; one whose tests it lists was imported."""
    found = _find(outcomes, node)
    if found is None and "::" not in node:
        module = _node_key(node).lstrip(":")
        owners = {name.rpartition("::")[0] for name in outcomes}
        if any(f".{owner}.".find(f".{module}.") >= 0 for owner in owners):
            return Outcome("passed")
    return found


def _base_outcomes(spec: CheckSpec, project: Path, tree: Path, nodes: list[str],
                   deadline: float) -> tuple[dict[str, list[Outcome]], str]:
    """What `nodes` do on the base: alone and, if they fail, together with everything this check runs now.

    A test that fails alone for an old reason can still pass among the others, for example because an earlier test
    prepares something for it. If the change broke that, only the second run shows it. A node the base does not have is
    reported as `absent`.
    """
    rebased = _rebased(spec, project, tree)
    present = [node for node in nodes if (tree / spec.component / node.split("::", 1)[0]).is_file()]
    found: dict[str, list[Outcome]] = {node: [Outcome("absent")] for node in nodes if node not in present}
    if not present:
        return found, ""
    outcomes, reason = _run_nodes(rebased, tree, present, deadline - time.monotonic(), current=project)
    if outcomes == {}:  # at least one selector is unknown on the base: ask for them one by one
        for node in present:
            single, reason = _run_nodes(rebased, tree, [node], deadline - time.monotonic(), current=project)
            if single is None:
                return found, reason
            outcomes[_node_key(node)] = _on_base(single, node) or Outcome("absent")
    if outcomes is None:
        return found, reason
    found.update({node: [outcome] for node in present if (outcome := _on_base(outcomes, node)) is not None})
    failed = [node for node in present if node in found and found[node][0].status in ("failed", "error")]
    if failed:
        selection = [path for path in spec.scope if (tree / spec.component / path).exists()]
        seconds = deadline - time.monotonic()
        together, reason = _run_nodes(rebased, tree, selection, seconds, current=project)
        if reason == TIMED_OUT:  # remembered with the time it had, so that not every stop spends it again
            found.update({node: [found[node][0], Outcome("timeout", evidence=str(int(seconds)))] for node in failed})
            return found, ""
        if not together:
            return found, reason or "the base run did not report the selected tests"
        for node in failed:
            if (outcome := _on_base(together, node)) is not None:
                found[node].append(outcome)
    return found, ""


def _failing_examples(record: dict[str, Any] | None, tree: Path) -> tuple[str, Counter[str], bool] | None:
    """(digest of all generated inputs, failing inputs with their errors); None if they could not be listed."""
    if not record or not record.get("supported") or not record.get("passed") or not record.get("inputs"):
        return None
    inputs = [normalize(item, tree) for item in record["inputs"]]
    failures = Counter(normalize(f"{shown} -> {error}", tree) for shown, error in record["failures"])
    shortened = any(_shortened(re.sub(r"\.\.\. [0-9a-f]{12}$", "", error)) for _, error in record["failures"])  # not by the probe
    return hashlib.sha256("\n".join(inputs).encode()).hexdigest()[:16], failures, shortened


def _compare_examples(spec: CheckSpec, project: Path, tree: Path, nodes: list[str],
                      deadline: float) -> dict[str, tuple[str, str]]:
    """Second look at inherited property-test failures: is any input failing now that did not fail on the base?"""
    verdicts: dict[str, tuple[str, str]] = {}
    now: dict[str, Any] = {}
    before: dict[str, Any] = {}
    rebased = _rebased(spec, project, tree)
    _run_nodes(spec, project, nodes, deadline - time.monotonic(), collect=now)
    _run_nodes(rebased, tree, nodes, deadline - time.monotonic(), collect=before, current=project)
    for node in nodes:
        mine, old = _failing_examples(_by_node(now, node), project), _failing_examples(_by_node(before, node), tree)
        if mine is None or old is None:
            verdicts[node] = (UNCERTAIN, "the same first counterexample on the base, but the test stops there and its "
                                         "other inputs could not be listed, so a second defect is not excluded")
        elif fresh := mine[1] - old[1]:
            shown = min(fresh, key=lambda text: (len(text), text))
            verdicts[node] = (CHANGED, f"fails on the base too, but now also for {sum(fresh.values())} generated input(s) "
                                       f"that passed or failed differently there, e.g. {redact_text(shown)[:300]}")
        elif mine[0] != old[0]:
            verdicts[node] = (UNCERTAIN, "the same first counterexample on the base, but the test generated different "
                                         "inputs there, so the runs are not comparable")
        elif mine[2]:
            verdicts[node] = (UNCERTAIN, "fails for the same inputs on the base, but a message is shortened, so a further "
                                         "difference would not show")
    return verdicts


UNSTABLE = "unstable on the base"
_SHORTENED = re.compile(  # unittest where a class sets maxDiff, exception groups, reprlib, numpy, older pytest versions
    r"\[\d+ chars\]|\bDiff is \d+ characters long|\band \d+ more exceptions?\b"
    r"|^(?:E\b|[ \t]*[|+])[^\n]*?(?:\.\.\.|\u2026|\bUse -v+ to get )", re.MULTILINE)


def _shortened(evidence: str) -> bool:
    """Whether a report says that it left something out. In source lines `...` is ordinary Python, so they do not count;
    a report without marked lines (`pytest.fail(..., pytrace=False)`) is read whole."""
    return bool(_SHORTENED.search(evidence)
                or (not re.search(r"^E\b", evidence, re.MULTILINE) and re.search(r"\.\.\.|\u2026", evidence)))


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
    if _ENVIRONMENT.search(first.evidence) and first.digest != now.digest:
        return UNCERTAIN, "the base copy cannot run this test the same way (missing file, module or service)"
    if len(before) < 2:
        return UNCERTAIN, "the base failure could not be confirmed by a second run"
    if before[1].status == "timeout":
        return UNCERTAIN, ("alone it fails on the base too, but running all selected tests there takes longer than the hook "
                           "has, so it is open whether they pass together; `hipson check --baseline` takes the time")
    if before[1].status == "passed":
        return UNCERTAIN, ("on the base it fails alone but passes together with the other tests; now it fails there too, so "
                           "this change may have broken what it relies on (or it is flaky)")
    if replace(before[1], said="") != replace(first, said=""):
        return UNCERTAIN, f"{UNSTABLE}: alone and together with the other tests it gave different results"
    if (first.status, first.digest) != (now.status, now.digest):
        return CHANGED, "also fails on the base, but with a different failure"
    if now.shortened:
        return UNCERTAIN, "fails on the base too, but the message is shortened, so a further difference would not show"
    return INHERITED, "the same failure exists on the base (reproduced alone and with the other tests)"


def _matches_full_run(result: CheckResult, node: str, now: Outcome) -> bool:
    """Whether everything the full run reported for a test is what the focused run reproduced: more could hide behind it.

    pytest shortens the message in its summary, so the parts it kept must appear, in order, in the full evidence.
    """
    def flat(text: str) -> str:
        return re.sub(r"\s+", "", re.sub(r"^E(\s|$)", "", text, flags=re.MULTILINE))

    evidence, name = flat(now.evidence), node.partition("::")[2] or node
    full = {item.digest for item in result.diagnostics if item.node == node}
    if now.said and full and "" not in full:
        return full == {now.said}
    messages = [re.sub(rf"^(failed|error) {re.escape(name)}( \[subtest .*?\](?=: |$))?(: )?", "", item.message)
                for item in result.diagnostics if item.node == node]
    if len(messages) > now.failures:
        return False
    for message in messages:
        if not message:  # the test name left no room for it in the summary
            if flat(_brief(now.evidence)) not in flat(result.tail):
                return False
            continue
        position = 0
        for part in re.split(r"\.\.\.|\[REDACTED\]", message):
            position = evidence.find(flat(part), position)
            if position < 0:
                return False
    function = name.rpartition("::")[2].partition("[")[0]
    examples = [item.message.partition(": ")[2] for item in result.diagnostics if item.tool == "hypothesis"]
    known = {redact_text(text)[:300] for text in parsers.hypothesis_examples(now.evidence)}
    return all(text[:300] in known for text in examples if text.startswith(f"{function}("))


def _only_timed(result: CheckResult, node: str) -> bool:
    """Whether a time limit is all that the full run reported for this test."""
    messages = [found.message for found in result.diagnostics if found.node == node]
    timings = "Unreliable test timings" in result.tail and "produces unreliable results" not in result.tail
    return bool(messages) and all(_TIMING.search(text) or (timings and _FLAKY.search(text)) for text in messages)


def _compare_pytest(spec: CheckSpec, result: CheckResult, project: Path, plan: Plan, tree: _BaseTree,
                    deadline: float, cache: _Cache) -> list[Item]:
    component = spec.component
    nodes = _failing_nodes(result, project / component)

    def item(node: str, verdict: str, reason: str, now: str = "", before: str = "") -> Item:
        command = " ".join(quote(part) for part in [*_pytest(spec), "-q", node])
        return Item(check=spec.id, component=component, id=node, verdict=verdict, reason=reason, evidence=_brief(now, before),
                    base_evidence=_brief(before, now) if before != now else "", command=command,
                    detail=_detail(now) if verdict in (NEW, CHANGED, UNCERTAIN) else "",
                    digest=_digest(now) if now else _failure_digest(result, node))

    if regression.PROBE not in spec.env.get("PYTEST_PLUGINS", ""):
        return [item(spec.id, UNCERTAIN, "the checks were not run with a comparison in mind (see baseline.prepare)")]
    outside = next((line.partition(OUTSIDE)[2] for line in result.tail.splitlines() if line.startswith(OUTSIDE)), "")
    beside = [replace(item(spec.id, UNCERTAIN, f"the run also failed outside its tests: {redact_text(outside)}"),
                      command="", digest=_digest(outside),
                      unlisted=bool(re.search(r"interrupted|stopped before", outside)))] if outside else []
    count = next((line.partition(COUNT)[2] for line in reversed(result.tail.splitlines()) if line.startswith(COUNT)), "")
    if nodes and count.isdigit() and int(count) > len(nodes):  # e.g. a file name with a space
        lost = f"{int(count) - len(nodes)} more failing test(s) could not be read from the output of pytest"
        beside.append(replace(item(spec.id, UNCERTAIN, lost), command="", digest=_digest(lost), unlisted=True))
    if not nodes:
        said = "; ".join(found.render() for found in result.diagnostics[:3]) or result.summary
        return beside or [replace(item(spec.id, UNCERTAIN, "the failure names no test"), evidence=redact_text(said)[:300],
                                  unlisted=True)]
    if len(nodes) > MAX_NODES:
        return [item(spec.id, UNCERTAIN, f"{len(nodes)} failing tests are too many to compare one by one")]
    python = _python(spec)
    current, reason = _run_nodes(spec, project, nodes, deadline - time.monotonic())
    if current is None:
        return beside + [item(node, UNCERTAIN, reason) for node in nodes]
    key = cache.key(plan.base, spec, project / component, python[0] if python else "")
    known = cache.nodes(key)
    left = deadline - time.monotonic()
    missing = [node for node in nodes if node not in known or any(
        outcome.status == "timeout" and left > 1.5 * int(outcome.evidence) for outcome in known[node])]
    if missing:
        fresh, reason = _base_outcomes(spec, project, tree.get({component}), missing, deadline)
        if not reason:
            cache.remember(key, fresh)
        known.update(fresh)
    second = [node for node in nodes if (found := _find(current, node)) and found.examples
              and _judge(found, known.get(node, []))[0] == INHERITED]
    examples = _compare_examples(spec, project, tree.get({component}), second, deadline) if second else {}
    items = beside
    for node in nodes:
        now = _find(current, node)
        before = known.get(node, [])
        verdict, why = _judge(now, before) if before or not reason else (UNCERTAIN, reason)
        if verdict == UNCERTAIN and reason and len(before) == 1:
            why += f": {reason}"
        if verdict == INHERITED:
            verdict, why = examples.get(node, (verdict, why))
            if now is not None and not now.examples and _PROPERTY.search(now.evidence):
                verdict, why = UNCERTAIN, ("the same first counterexample on the base, but the other inputs could not be "
                                           "listed, so a second defect is not excluded")
            elif now is not None and not _matches_full_run(result, node, now):
                verdict, why = UNCERTAIN, "the base has the failure this test gives alone, but the full run gave another one"
        # Hypothesis reruns the input that was too slow; "unreliable" means it then finished in time
        flickers = now is not None and now.failures == 1 and "Unreliable test timings!" in now.evidence and (
            "(1 sub-exception)" in now.evidence)
        slow = now is not None and (now.status == "passed" or flickers) and _only_timed(result, node)
        if slow:
            verdict = UNCERTAIN
            why = "exceeded a time limit once and " + ("not when repeated" if flickers else "passes alone") + \
                " (a slow machine looks the same)"
        path, _, name = node.partition("::")
        relative = (PurePosixPath(component) / path).as_posix() if component != "." else path
        if verdict in (INHERITED, CHANGED) and relative in plan.changed and _test_changed(project, plan.base, relative, name):
            verdict, why = UNCERTAIN, "the test itself changed, so its old failure is not comparable"
        found_item = item(node, verdict, why, now.evidence if now else "", before[0].evidence if before else "")
        if verdict == UNCERTAIN:  # what the full run said can be the part that is new
            found_item.digest = _digest(found_item.digest + _failure_digest(result, node))
            if why.startswith(UNSTABLE):  # a time or a random value in the message is not another failure
                found_item.digest = _digest(re.sub(r"[0-9a-fA-F]{8,}|\d+", "#", now.evidence if now else ""))
        items.append(replace(found_item, timing=slow))
    return items


# ---------------------------------------------------------------------------- other tools: diagnostic comparison

_DEFINITION = re.compile(r"^(?:[\w@()\s]*\s)?(?:def|class|function|interface|namespace)\s+(\w+)|^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=")
_HIDES_MORE = re.compile(r"prevented further checking|invalid-syntax|\bE999\b|Parsing error|\[syntax\]", re.IGNORECASE)


def _place(root: Path, path: str, line: int) -> str:
    """The flagged source line and the names of the definitions around it. Line numbers move; these identify the spot."""
    try:
        lines = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        source = lines[line - 1]
    except (OSError, IndexError):
        return ""
    names, indent = [], len(source) - len(source.lstrip())
    for text in reversed(lines[:max(line - 1, 0)]):
        depth = len(text) - len(text.lstrip())
        if text.strip() and depth < indent:
            indent = depth
            if match := _DEFINITION.match(text):
                names.append(match.group(1) or match.group(2))
        if not indent:
            break
    return "|".join([source.strip(), *names])


def _signature(item: Diagnostic, cwd: str, tree: Path) -> tuple[str, str]:
    """(what is reported, where): the same finding in other code is not the same finding."""
    what = re.sub(r"\bline \d+\b", "line N", normalize(f"{item.path}|{item.code}|{item.message}", tree))
    return what, _place(Path(cwd), item.path or "", item.line or 0)


def _unexplained(result: CheckResult) -> str:
    """Why the listed diagnostics may not be the tool's whole answer."""
    if _HIDES_MORE.search(result.tail) or any(_HIDES_MORE.search(f"{item.code} {item.message}") for item in result.diagnostics):
        return "an error stopped the tool early, so it may hide others"
    total = re.search(r"\bFound (\d+) errors?\b", f"{result.summary}\n{result.tail}")
    if total and int(total.group(1)) != len(result.diagnostics):
        return f"the tool counts {total.group(1)} findings, but {len(result.diagnostics)} could be read"
    return ""


def _compare_generic(spec: CheckSpec, result: CheckResult, project: Path, plan: Plan, tree: _BaseTree,
                     deadline: float) -> list[Item]:
    command = " ".join(quote(part) for part in result.argv)

    def item(name: str, verdict: str, reason: str, evidence: str = "", whole: CheckResult | None = None) -> Item:
        return Item(check=spec.id, component=spec.component, id=redact_text(name), verdict=verdict, reason=reason,
                    evidence=redact_text(evidence)[:200], command=command, digest=_failure_digest(whole) if whole else "")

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
    if spec.parser not in STATIC or not result.diagnostics:
        return [item(spec.id, UNCERTAIN, "fails on the base too, but the output does not say enough to tell whether it is the "
                                         "same failure", result.summary, result)]
    reason = _unexplained(result) or _unexplained(before)
    known = [_signature(found, rebased.cwd, base_tree) for found in before.diagnostics]
    budget, reported = Counter(known), Counter(what for what, _ in known)
    items = []
    for found in result.diagnostics:
        signature = _signature(found, spec.cwd, project)
        if budget[signature] > 0:
            budget[signature] -= 1
            items.append(item(found.render(), UNCERTAIN if reason else INHERITED,
                              reason or "the same finding exists on the base"))
        elif reported[signature[0]]:
            items.append(item(found.render(), CHANGED, "the base has this finding too, but for other code"))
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
    def key(base: str, spec: CheckSpec, root: Path, executable: str) -> str:
        stamp: list[Any] = [base, spec.id, spec.component, spec.scope, os.path.realpath(executable), executable,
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
            confirmed = len(items) == 2 and (items[1].status == "timeout" or items[0] == replace(items[1], said=items[0].said))
            if stable or confirmed:  # an unstable or unconfirmed result is asked for again next time
                entry["nodes"][node] = [asdict(item) for item in items]
        for old in sorted(entries, key=lambda name: entries[name].get("used", 0))[:-CACHE_LIMIT]:
            del entries[old]
        gitutil.write_atomic(self.path, json.dumps(self.data))


# ---------------------------------------------------------------------------- entry point

def _failure_digest(result: CheckResult, name: str = "") -> str:
    """Identity of a failure that was not compared: what it says, without the timing that differs in every run."""
    said = [f"{item.path or ''} {item.message} {item.digest}" for item in result.diagnostics if not name or name in (item.node, result.id)]
    if not name or name == result.id:  # a tool may list only the first failures; its summary counts them all
        said += [re.sub(r"\d+ pass(ed|ing)", "", result.summary)] if said else []
        said += [line for line in result.tail.splitlines() if line.startswith("E ")]
    return _digest(normalize("\n".join(said or result.tail.splitlines()[-15:])))


def _reached_tests(project: Path, edited: list[str]) -> set[str] | None:
    """Test files that these files can influence through imports; None if that cannot be told (configuration, data)."""
    if any(not path.endswith(".py") or PurePosixPath(path).name == "conftest.py" for path in edited):
        return None
    return {*edited, *codeintel.python_impact(project, detect(project), edited)["affected_tests"]}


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
    elif not gitutil.is_ancestor(project, base):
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
                names = _failing_nodes(result, project / result.component) or [result.id]
                items += [Item(result.id, result.component, name, UNCERTAIN, reason or "unknown check",
                               evidence=redact_text(result.summary), digest=_failure_digest(result, name))
                          for name in names[:MAX_NODES]]
                continue
            try:
                if _starts_pytest(spec):
                    items += _compare_pytest(spec, result, project, pinned, tree, deadline, cache)
                else:
                    items += _compare_generic(spec, result, project, pinned, tree, deadline)
            except Exception as exc:  # whatever went wrong here, the failure itself must stay visible
                items.append(Item(result.id, result.component, result.id, UNCERTAIN,
                                  redact_text(f"the base could not be replayed: {type(exc).__name__}: {exc}"[:300]),
                                  evidence=redact_text(result.summary), digest=_failure_digest(result)))
    finally:
        tree.close()
    if report.get("fingerprint") and gitutil.fingerprint(project) != report["fingerprint"]:
        for item in items:
            item.verdict, item.reason = UNCERTAIN, "the working tree changed while the base was being compared"
    earlier = sorted(set(dirty_at_start or []) & set(plan.changed))
    if earlier and any(item.verdict in (NEW, CHANGED) for item in items):
        reached = _reached_tests(project, earlier)
        for item in items:
            if item.verdict in (NEW, CHANGED) and item.check != "integrity.guard":
                path = (PurePosixPath(item.component) / item.id.partition("::")[0]).as_posix()
                if item.check == "python.pytest" and reached is not None and path not in reached:
                    continue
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
            "items": [_shown(item) for item in items],
            "retry": retry, "duration_ms": int((time.monotonic() - started) * 1000), "base_cached": bool(cache.hits and tree.path is None)}


def _shown(item: Item) -> dict[str, Any]:
    """An item as it is stored and shown: a parametrized test can carry a secret in its name."""
    return {key: redact_text(value) if key in ("id", "command") else value for key, value in asdict(item).items() if value}


def identity(comparison: dict[str, Any], *verdicts: str) -> str:
    """Stable id of a set of failures, so the same set is not raised twice."""
    chosen = sorted((item["check"], item["component"], item["id"], item.get("digest") or item.get("evidence", ""))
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
