"""Turn tool output into a status, a one-line summary and located diagnostics.

Each parser receives the exit code and the combined output and must be conservative: when the output
cannot be understood, a non-zero exit is `failed` only if the tool's convention says so, otherwise
`inconclusive`. A zero exit with an explicit "nothing ran" message is never a pass.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from hipson.checks.model import Diagnostic, Status

ParseResult = tuple[Status, str, list[Diagnostic]]
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _missing_module(output: str) -> str | None:
    match = re.search(r"No module named ['\"]?([\w.]+)", output)
    return match.group(1) if match else None


def generic(code: int, output: str, tool: str) -> ParseResult:
    if code == 0:
        return Status.PASSED, "exit 0", []
    return Status.FAILED, f"exit {code}", []


# ---------------------------------------------------------------- pytest (+ Hypothesis / Schemathesis)

_PYTEST_SUMMARY = re.compile(r"^=*\s*(?P<body>\d+ \w+(?: \w+)?(?:, \d+ \w+(?: \w+)?)*)\s+in [\d.]+s", re.MULTILINE)
NODE = r"(?:[^\s\[]+(?:\[[^\n]*?\])?|\S+)(?= - |$)"  # parameters can contain spaces and brackets: test_x[a[0] + 1]
_PYTEST_SHORT = re.compile(rf"^(FAILED|ERROR) (?P<node>{NODE})(?: - (?P<msg>.*))?$", re.MULTILINE)
_PYTEST_SUBTEST = re.compile(  # pytest 9 and the pytest-subtests plugin, which prints the label first
    r"^(?P<before>[\[(][^\n]{0,300}[\])] )?SUBFAIL(?:ED)?(?P<after>[\[(][^\n]{0,300}?[\])])? "
    rf"(?P<node>[^\s:]+\.py::{NODE})(?: - (?P<msg>.*))?$", re.MULTILINE)
_SOME_PASSED = re.compile(r"\b[1-9]\d* (?:\w+ )?passed\b")
_PY_LOCATION = re.compile(r"^(?P<path>[\w./\\-]+\.py):(?P<line>\d+): (?P<msg>.+)$", re.MULTILINE)


# One line, or a call spread over lines that closes at the indentation it started with.
_HYPOTHESIS_EXAMPLE = re.compile(
    r"^(?P<margin>E?[ \t|]*)(?:Falsifying (?:explicit )?example|Failing test case): "
    r"(?P<example>[^\n]*\(\n(?:.{0,4000}?\n)?(?P=margin)\)|[^\n(]*\([^\n]*\))", re.DOTALL | re.MULTILINE)


def normalize(text: str, *trees: Path | str) -> str:
    """Remove only what differs between two runs of the same failure in two places.

    Values must survive: a duration, a hexadecimal number or "line 7" in a message may be the difference that matters.
    """
    roots = {str(path) for tree in trees for path in (tree, os.path.realpath(tree))}
    for root in sorted(roots, key=len, reverse=True):
        text = text.replace(root.rstrip("/\\") + os.sep, "").replace(root, ".")
    text = re.sub(r"\bat 0x[0-9a-fA-F]+\b", "at 0x..", text)
    if "pytest-of-" in text:  # tried once per word: from every character, a long word would take minutes
        text = re.sub(r"(?<![^\s'\"])[^\s'\"]*[/\\]pytest-of-[^/\\\s]+[/\\]+pytest-\d+", "<tmp>", text)
    text = re.sub(r"^(?!E )([^\n:]+\.\w+):\d+(:\d+)?: ", r"\1: ", text, flags=re.MULTILINE)
    text = re.sub(r"(\b[Ff]ile [^\n]{1,500}?, line )\d+", r"\1N", text)
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


_PYTEST_SECTION = re.compile(r"^_+ (?P<title>(?!_ )\S[^\n]*?) _+$", re.MULTILINE)
_PYTEST_SECTION_END = re.compile(r"^(?:=+ [^\n]* =+$|-+ (?:Captured |generated ))", re.MULTILINE)
_NOT_COMPARABLE = re.compile(r"Falsifying |Failing test case|hypothesis\.errors")  # other generated inputs in every run


def pytest_sections(output: str) -> list[tuple[str, str]]:
    """(title, text) of every failure pytest prints, without captured output."""
    found = list(_PYTEST_SECTION.finditer(output))
    sections = []
    for index, match in enumerate(found):
        text = output[match.end():found[index + 1].start() if index + 1 < len(found) else len(output)]
        end = _PYTEST_SECTION_END.search(text)
        title = re.sub(r"^ERROR (?:at setup of|at teardown of|collecting) ", "", match.group("title"))
        sections.append((title, text[:end.start()] if end else text))
    return sections


def failure_digest(sections: list[tuple[str, str]], node: str, *trees: Path | str) -> str:
    """Identity of everything pytest printed about one failing test; "" if it printed nothing that can be compared.

    The one-line summary is not enough: it keeps only the first line of a message, and none beside a long test name.
    """
    path, _, rest = node.partition("::")
    bare, bracket, parameters = rest.partition("[")
    want = bare.replace("::", ".") + bracket + parameters if rest else path
    texts = [text for title, text in sections if title == want or title.startswith((f"{want} [", f"{want} ("))
             or (not rest and title.endswith(f"/{path}"))]
    named = [text for text in texts if f"{PurePosixPath(path).name}:" in text]  # another file can have a test of that name
    chosen = sorted("\n".join(line for line in normalize(text, *trees).splitlines()
                              if line.strip("_-= ") and not re.match(r"\[gw\d+\] ", line)) for text in named or texts)
    if not any(chosen) or any(_NOT_COMPARABLE.search(text) for text in chosen):
        return ""
    return hashlib.sha256("\0".join(chosen).encode("utf-8", "replace")).hexdigest()[:16]


def failed_subtests(output: str) -> list[tuple[str, str, str]]:
    """(node, label, message) of every failed subtest in pytest's summary."""
    return [(match.group("node"), " ".join(filter(None, (match.group("before"), match.group("after")))).strip(),
             (match.group("msg") or "").strip()) for match in _PYTEST_SUBTEST.finditer(output)]


def hypothesis_examples(output: str) -> list[str]:
    """The shrunk counterexamples, each on one line."""
    output = re.sub(r"[ \t]+# or any other generated value$", "", output, flags=re.MULTILINE)
    return [" ".join(re.sub(r"^E?[ \t|]*", "", match.group("example"), flags=re.MULTILINE).split())
            for match in _HYPOTHESIS_EXAMPLE.finditer(output)]
_ST_SECTION = re.compile(r"^_{3,} test_api_contract\[(?P<op>[^\]]+)\] _{3,}$", re.MULTILINE)
_ST_ISSUE = re.compile(r"^[\s|]*-\s+(?P<code>ST\d+)\s+(?P<title>.+)$", re.MULTILINE)
_ST_EXCEPTION = re.compile(r"^E\s+(?P<exc>[A-Z]\w*(?:Error|Exception)): (?P<msg>.+)$", re.MULTILINE)
_ST_CURL = re.compile(r"(curl -X \S+ .+)$", re.MULTILINE)


def _schemathesis_failures(output: str) -> list[Diagnostic]:
    """One diagnostic per failing API operation: what failed and the curl command that reproduces it."""
    found: list[Diagnostic] = []
    sections = list(_ST_SECTION.finditer(output))
    for index, section in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(output)
        body = output[section.end():end]
        issues = [f"{m.group('code')} {m.group('title').strip()}" for m in _ST_ISSUE.finditer(body)]
        if not issues:
            issues = [f"server raised {m.group('exc')}: {m.group('msg').strip()}" for m in _ST_EXCEPTION.finditer(body)][:1]
        curl = _ST_CURL.search(body)
        message = f"{section.group('op')}: {'; '.join(dict.fromkeys(issues)) or 'contract violation'}"
        if curl:
            message += f" | reproduce: {curl.group(1).strip()[:300]}"
        found.append(Diagnostic(tool="schemathesis", message=message[:600]))
    return found


def _is_code_error(cause: str, conftest: Path) -> bool:
    """Whether the project's own code keeps a conftest.py from loading, and not a missing package, service or variable."""
    if re.match(r"(SyntaxError|IndentationError|TabError|NameError|UnboundLocalError|AttributeError)\b", cause):
        return True
    if match := re.match(r"ImportError: cannot import name .* from .*\((?P<path>[^()]+\.py)\)", cause):
        return not {"site-packages", "dist-packages"} & set(Path(match.group("path")).parts) and "/lib/python" not in cause
    if match := re.match(r"ModuleNotFoundError: No module named '(?P<top>\w+)\.", cause):
        return any((parent / prefix / match.group("top")).is_dir() for parent in list(conftest.parents)[:4] for prefix in ("", "src"))
    return False


def pytest(code: int, output: str, tool: str = "pytest") -> ParseResult:
    module = _missing_module(output)
    if module in ("pytest", "hypothesis", "schemathesis") and code != 0:
        return Status.UNAVAILABLE, f"{module} is not installed in the project environment", []
    matches = list(_PYTEST_SUMMARY.finditer(output))
    summary = matches[-1].group("body").strip() if matches else ""
    diagnostics: list[Diagnostic] = []
    locations = {m.group("path") for m in _PY_LOCATION.finditer(output)}
    api_failures = _schemathesis_failures(output)
    diagnostics.extend(api_failures)
    for match in _PYTEST_SHORT.finditer(output):
        node = match.group("node")
        if api_failures and "test_api_contract[" in node:
            continue
        path, _, name = node.partition("::")
        message = (match.group("msg") or "").strip()
        line = 0
        for location in _PY_LOCATION.finditer(output):
            if location.group("path").endswith(path) or path.endswith(location.group("path")):
                line = int(location.group("line"))
        diagnostics.append(Diagnostic(tool=tool, path=path, line=line, node=node,
                                      message=f"{match.group(1).lower()} {name or node}" + (f": {message}" if message else "")))
    for node, label, message in failed_subtests(output):
        path, _, name = node.partition("::")
        diagnostics.append(Diagnostic(tool=tool, path=path, node=node, message=(
            f"failed {name} [subtest {label}]" + (f": {message}" if message else ""))))
    for example in hypothesis_examples(output):
        diagnostics.append(Diagnostic(tool="hypothesis", severity="error",
                                      message=f"counterexample (shrunk): {example[:400]}"))
    if code == 0:
        if "no tests ran" in output or not summary:
            return Status.INCONCLUSIVE, "pytest exited 0 but reported no test run", diagnostics
        if not _SOME_PASSED.search(summary):
            return Status.INCONCLUSIVE, f"no test passed ({summary})", diagnostics
        return Status.PASSED, summary, []
    if code == 5:
        return Status.INCONCLUSIVE, "no tests were collected for the selection", diagnostics
    broken = re.search(r"^ImportError while loading conftest '(?P<path>[^'\n]+)'", output, re.MULTILINE)
    if code == 4 and broken:
        cause = (re.findall(r"^E\s+(\S.*)$", output[broken.end():], re.MULTILINE) or [""])[-1]
        if _is_code_error(cause, Path(broken.group("path"))):
            return Status.FAILED, "a conftest.py cannot be imported, so no test ran", [Diagnostic(
                tool=tool, path=broken.group("path"), message=f"cannot be imported: {cause}")]
    if code in (1, 2):
        if not diagnostics and locations:
            diagnostics = [Diagnostic(tool=tool, path=m.group("path"), line=int(m.group("line")), message=m.group("msg"))
                           for m in list(_PY_LOCATION.finditer(output))[:8]]
        label = summary or ("interrupted: collection errors" if code == 2 else "tests failed")
        return Status.FAILED, label, diagnostics
    return Status.INCONCLUSIVE, f"pytest internal or usage error (exit {code})", diagnostics


# ---------------------------------------------------------------- Python static tools

_RUFF = re.compile(r"^(?P<path>(?:[A-Za-z]:)?[^:\n]+):(?P<line>\d+):(?P<col>\d+): (?P<code>[A-Z]+\d+|[A-Za-z][\w-]*:) "
                   r"(?P<msg>.+)$", re.MULTILINE)


def ruff(code: int, output: str, tool: str = "ruff") -> ParseResult:
    diagnostics = [Diagnostic(tool="ruff", path=m.group("path"), line=int(m.group("line")), column=int(m.group("col")),
                              code=m.group("code").rstrip(":"), message=m.group("msg")) for m in _RUFF.finditer(output)]
    if code == 0:
        return Status.PASSED, "no lint findings", []
    if _missing_module(output) == "ruff":
        return Status.UNAVAILABLE, "ruff is not installed", []
    if code == 1:
        return Status.FAILED, f"{len(diagnostics) or 'some'} lint finding(s)", diagnostics
    return Status.INCONCLUSIVE, f"ruff error (exit {code})", diagnostics


_MYPY = re.compile(r"^(?P<path>(?:[A-Za-z]:)?[^:\n]+\.pyi?):(?P<line>\d+):(?:(?P<col>\d+):)? (?P<sev>error|note|warning): "
                   r"(?P<msg>.+?)(?:  \[(?P<code>[\w-]+)\])?$", re.MULTILINE)


def mypy(code: int, output: str, tool: str = "mypy") -> ParseResult:
    diagnostics = [Diagnostic(tool="mypy", path=m.group("path"), line=int(m.group("line")),
                              column=int(m.group("col") or 0), code=m.group("code") or "", message=m.group("msg"),
                              severity=m.group("sev")) for m in _MYPY.finditer(output) if m.group("sev") == "error"]
    if code == 0:
        return Status.PASSED, "no type errors", []
    if _missing_module(output) == "mypy":
        return Status.UNAVAILABLE, "mypy is not installed", []
    if code == 1:
        found = re.search(r"Found (\d+) errors? in (\d+) files?", output)
        return Status.FAILED, found.group(0) if found else f"{len(diagnostics) or 'some'} type error(s)", diagnostics
    return Status.INCONCLUSIVE, f"mypy crashed or was misconfigured (exit {code})", diagnostics


def pyright(code: int, output: str, tool: str = "pyright") -> ParseResult:
    start = output.find("{")
    try:
        data = json.JSONDecoder().raw_decode(output[start:])[0] if start >= 0 else {}
    except ValueError:  # trailing stderr notices are ignored by raw_decode; anything else is no result
        data = {}
    diagnostics = []
    for item in data.get("generalDiagnostics", []) if isinstance(data, dict) else []:
        if item.get("severity") != "error":
            continue
        position = (item.get("range") or {}).get("start") or {}
        diagnostics.append(Diagnostic(tool=tool, path=str(item.get("file", "")), line=int(position.get("line", -1)) + 1,
                                      column=int(position.get("character", -1)) + 1, code=str(item.get("rule", "")),
                                      message=(str(item.get("message", "")).splitlines() or [""])[0]))
    if code == 0 and data:
        return Status.PASSED, "no type errors", []
    if _missing_module(output) == "pyright" or re.search(r"command not found|could not determine executable", output):
        return Status.UNAVAILABLE, f"{tool} is not installed", []
    if code == 1 and data:
        return Status.FAILED, f"{len(diagnostics)} type error(s)", diagnostics
    return Status.INCONCLUSIVE, f"{tool} did not produce a result (exit {code})", diagnostics


# ---------------------------------------------------------------- TypeScript / JavaScript

_TSC = re.compile(r"^(?P<path>[^\s(][^(\n]*)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>TS\d+): (?P<msg>.+)$",
                  re.MULTILINE)


def tsc(code: int, output: str, tool: str = "tsc") -> ParseResult:
    output = strip_ansi(output)
    diagnostics = [Diagnostic(tool="tsc", path=m.group("path").strip(), line=int(m.group("line")),
                              column=int(m.group("col")), code=m.group("code"), message=m.group("msg"))
                   for m in _TSC.finditer(output)]
    if code == 0:
        return Status.PASSED, "no type errors", []
    if diagnostics:
        return Status.FAILED, f"{len(diagnostics)} type error(s)", diagnostics
    if re.search(r"command not found|not found: tsc|Cannot find module 'typescript'|ENOENT", output):
        return Status.UNAVAILABLE, "TypeScript is not installed for this component", []
    return Status.FAILED, f"type check failed (exit {code})", []


_ESLINT_FILE = re.compile(r"^(?:[A-Za-z]:\\|/|\.{1,2}/)?\S.*\.(?:[cm]?[jt]sx?|vue|svelte|astro)$")
_ESLINT_ROW = re.compile(r"^\s+(?P<line>\d+):(?P<col>\d+)\s+(?P<sev>error|warning)\s+(?P<msg>.+?)(?:\s{2,}(?P<rule>\S+))?$")


def eslint(code: int, output: str, tool: str = "eslint") -> ParseResult:
    output = strip_ansi(output)
    diagnostics: list[Diagnostic] = []
    current = ""
    for line in output.splitlines():
        if _ESLINT_FILE.match(line.strip()) and not line.startswith(" "):
            current = line.strip()
            continue
        row = _ESLINT_ROW.match(line)
        if row and row.group("sev") == "error":
            diagnostics.append(Diagnostic(tool="eslint", path=current, line=int(row.group("line")),
                                          column=int(row.group("col")), code=row.group("rule") or "",
                                          message=row.group("msg")))
    if code == 0:
        return Status.PASSED, "no lint errors", []
    if code == 127 or re.search(r"command not found|Cannot find module 'eslint'|could not determine executable", output):
        return Status.UNAVAILABLE, "eslint is not installed for this component", []
    if code == 1 or diagnostics:
        return Status.FAILED, f"{len(diagnostics) or 'some'} lint error(s)", diagnostics
    return Status.INCONCLUSIVE, f"eslint crashed or is misconfigured (exit {code})", diagnostics


_VITEST_FAIL = re.compile(r"^\s*(?:FAIL|×|✗|✕)\s+(?P<what>.+?)\s*$", re.MULTILINE)
_JS_ASSERT = re.compile(r"^\s*(?P<msg>(?:AssertionError|Error|TypeError|RangeError|expect\().{0,300})$", re.MULTILINE)


def _js_summary(output: str) -> str:
    """The pass/fail line of vitest, jest, mocha, node:test/tap or ava, normalised to one line."""
    tests = re.search(r"^\s*Tests:?\s+(?P<body>[^\n]*?\d+ (?:passed|failed|skipped|todo)[^\n]*)$", output, re.MULTILINE)
    if tests:
        return " ".join(tests.group("body").split())
    tap = re.search(r"^# pass (\d+)\s*$", output, re.MULTILINE)
    if tap:
        failed = re.search(r"^# fail (\d+)\s*$", output, re.MULTILINE)
        return f"{tap.group(1)} passed" + (f", {failed.group(1)} failed" if failed else "")
    mocha = re.search(r"^\s*(\d+) passing\b.*$", output, re.MULTILINE)
    if mocha:
        failing = re.search(r"^\s*(\d+) failing\b", output, re.MULTILINE)
        return f"{mocha.group(1)} passing" + (f", {failing.group(1)} failing" if failing else "")
    ava = re.search(r"^\s*(\d+) tests? passed\b.*$", output, re.MULTILINE)
    return f"{ava.group(1)} tests passed" if ava else ""


def jsunit(code: int, output: str, tool: str = "tests") -> ParseResult:
    output = strip_ansi(output)
    diagnostics: list[Diagnostic] = []
    seen: set[str] = set()
    for match in _VITEST_FAIL.finditer(output):
        what = match.group("what")
        if what in seen or len(diagnostics) >= 12:
            continue
        seen.add(what)
        path, _, name = what.partition(" > ")
        diagnostics.append(Diagnostic(tool=tool, path=path.strip(), message=f"failed {name.strip() or what}"))
    for match in re.finditer(r"Counterexample: (?P<ce>.+)", output):
        diagnostics.append(Diagnostic(tool="fast-check", message=f"counterexample (shrunk): {match.group('ce')[:400]}"))
    for match in re.finditer(r"Property failed after (\d+) tests?", output):
        diagnostics.append(Diagnostic(tool="fast-check", message=match.group(0)))
    for match in re.finditer(r"\{ seed: (-?\d+), path: \"([\d:]+)\"", output):
        diagnostics.append(Diagnostic(tool="fast-check", message=(
            f"replay: pass {{ seed: {match.group(1)}, path: \"{match.group(2)}\", endOnFailure: true }} to fc.assert")))
    for match in list(_JS_ASSERT.finditer(output))[:4]:
        diagnostics.append(Diagnostic(tool=tool, message=match.group("msg").strip()))
    summary = _js_summary(output)
    if code == 0:
        if re.search(r"No test files? found|no tests? found", output, re.IGNORECASE):
            return Status.INCONCLUSIVE, "no tests matched the selection", []
        if not summary:
            return Status.INCONCLUSIVE, "the test command exited 0 but printed no recognised test summary", []
        if not re.search(r"\b[1-9]\d* (?:tests? )?pass(?:ed|ing)\b", summary):
            return Status.INCONCLUSIVE, f"no test passed ({summary})", []
        return Status.PASSED, summary, []
    if re.search(r"No test files? found|No tests found", output, re.IGNORECASE):
        return Status.INCONCLUSIVE, "no tests matched the selection", diagnostics
    if re.search(r"command not found|Cannot find module|ENOENT", output) and not diagnostics:
        return Status.UNAVAILABLE, "the test runner is not installed", []
    return Status.FAILED, summary or "tests failed", diagnostics


# ---------------------------------------------------------------- Rust

_CARGO = re.compile(r"^(?P<path>[^:\n]+\.rs):(?P<line>\d+):(?P<col>\d+): (?P<sev>error|warning)(?:\[(?P<code>\w+)\])?: "
                    r"(?P<msg>.+)$", re.MULTILINE)


def cargo(code: int, output: str, tool: str = "cargo") -> ParseResult:
    diagnostics = [Diagnostic(tool="rustc", path=m.group("path"), line=int(m.group("line")), column=int(m.group("col")),
                              code=m.group("code") or "", message=m.group("msg"))
                   for m in _CARGO.finditer(output) if m.group("sev") == "error"]
    if code == 0:
        return Status.PASSED, "compiles", []
    if diagnostics or "error:" in output:
        return Status.FAILED, f"{len(diagnostics) or 'some'} compile error(s)", diagnostics
    return Status.INCONCLUSIVE, f"cargo failed without diagnostics (exit {code})", []


def cargo_test(code: int, output: str, tool: str = "cargo test") -> ParseResult:
    diagnostics = [Diagnostic(tool="cargo test", message=f"failed {m.group(1)}")
                   for m in re.finditer(r"^---- (\S+) stdout ----", output, re.MULTILINE)]
    for match in re.finditer(r"panicked at (?P<path>[^:\n]+):(?P<line>\d+):(?P<col>\d+):\n(?P<msg>.+)", output):
        diagnostics.append(Diagnostic(tool="cargo test", path=match.group("path"), line=int(match.group("line")),
                                      column=int(match.group("col")), message=match.group("msg").strip()[:300]))
    for match in re.finditer(r"minimal failing input: (.+)", output):
        diagnostics.append(Diagnostic(tool="proptest", message=f"counterexample (shrunk): {match.group(1)[:300]}"))
    results = re.findall(r"test result: (\w+)\. (\d+) passed; (\d+) failed", output)
    passed = sum(int(item[1]) for item in results)
    failed = sum(int(item[2]) for item in results)
    if code == 0 and results and passed > 0:
        return Status.PASSED, f"{passed} passed", []
    if code == 0 and results:
        ignored = sum(int(item) for item in re.findall(r"(\d+) ignored", output))
        return Status.INCONCLUSIVE, f"no test ran ({ignored} ignored)", []
    if code == 0:
        return Status.INCONCLUSIVE, "cargo test exited 0 without a test summary", []
    if failed or diagnostics:
        return Status.FAILED, f"{failed} failed, {passed} passed", diagnostics
    compile_status, summary, compile_diags = cargo(code, output)
    return compile_status, summary, compile_diags


def kani(code: int, output: str, tool: str = "kani") -> ParseResult:
    diagnostics: list[Diagnostic] = []
    for block in re.finditer(r"Check \d+: (?P<name>\S+)\s*\n\s*- Status: FAILURE\s*\n\s*- Description: \"(?P<desc>[^\"]*)\""
                             r"(?:\s*\n\s*- Location: (?P<path>[^:\s]+):(?P<line>\d+):(?P<col>\d+)(?: in function (?P<fn>\S+))?)?",
                             output):
        diagnostics.append(Diagnostic(tool="kani", path=block.group("path") or "", line=int(block.group("line") or 0),
                                      column=int(block.group("col") or 0), code=block.group("name"),
                                      message=block.group("desc") + (f" (in {block.group('fn')})" if block.group("fn") else "")))
    for match in re.finditer(r"Failed Checks: (.+)\n\s*File: \"([^\"]+)\", line (\d+)", output):
        if not any(item.message.startswith(match.group(1)) for item in diagnostics):
            diagnostics.append(Diagnostic(tool="kani", path=match.group(2), line=int(match.group(3)), message=match.group(1)))
    complete = re.search(r"Complete - (\d+) successfully verified harnesses?, (\d+) failures?, (\d+) total", output)
    if "VERIFICATION:- FAILED" in output or (complete and int(complete.group(2)) > 0):
        return Status.FAILED, complete.group(0) if complete else "verification failed", diagnostics
    if code == 0 and ("VERIFICATION:- SUCCESSFUL" in output or complete):
        return Status.PASSED, complete.group(0) if complete else "verification successful", []
    if "no harnesses" in output.lower() or "No proof harnesses" in output:
        return Status.NOT_APPLICABLE, "no proof harnesses found", []
    return Status.INCONCLUSIVE, f"kani did not report a verdict (exit {code})", diagnostics


# ---------------------------------------------------------------- Quint

_QUINT_ERROR = re.compile(r"^(?P<path>[^\s:]+\.qnt):(?P<line>\d+):(?P<col>\d+) - error: (?:\[(?P<code>QNT\d+)\] )?(?P<msg>.+)$",
                          re.MULTILINE)


def _quint_trace(output: str) -> list[tuple[str, str]]:
    """`[State N]` blocks (single- or multi-line) as (N, compact one-line body)."""
    parts = re.split(r"^\[State (\d+)\][ \t]*", output, flags=re.MULTILINE)
    trace = []
    for number, body in zip(parts[1::2], parts[2::2], strict=False):
        block = re.split(r"\n[ \t]*\n|\n(?=\[)", body, maxsplit=1)[0]
        trace.append((number, " ".join(block.split())[:300]))
    return trace


def quint(code: int, output: str, tool: str = "quint") -> ParseResult:
    output = strip_ansi(output)
    diagnostics = [Diagnostic(tool="quint", path=m.group("path"), line=int(m.group("line")), column=int(m.group("col")),
                              code=m.group("code") or "", message=m.group("msg")) for m in _QUINT_ERROR.finditer(output)]
    if "[violation]" in output or "Found an issue" in output:
        trace = _quint_trace(output)
        diagnostics.append(Diagnostic(tool="quint", message=f"invariant violated; counterexample of {len(trace)} state(s)"
                                                            + (", last states:" if trace else "")))
        diagnostics.extend(Diagnostic(tool="quint", message=f"state {number}: {body}") for number, body in trace[-3:])
        return Status.FAILED, "invariant violation found", diagnostics
    failed_tests = re.findall(r"^\s+\d+\) (\w+):", output, re.MULTILINE)
    if failed_tests:
        return Status.FAILED, f"{len(failed_tests)} Quint test(s) failed", [
            Diagnostic(tool="quint", message=f"failed run test {name}") for name in failed_tests]
    if code == 0:
        if tool == "quint typecheck":
            return Status.PASSED, "well formed", []
        ok = re.search(r"\[ok\][^\n]*|\b[1-9]\d* passing[^\n]*", output)
        if ok:
            return Status.PASSED, ok.group(0).strip(), []
        return Status.INCONCLUSIVE, "quint exited 0 without a recognised verdict", []
    if diagnostics:
        return Status.FAILED, f"{len(diagnostics)} error(s)", diagnostics
    if "Apalache" in output and ("java" in output.lower() or "JAVA" in output):
        return Status.UNAVAILABLE, "Apalache/Java is not available for quint verify", []
    return Status.INCONCLUSIVE, f"quint exited {code} without a recognised verdict", []


def alembic(code: int, output: str, tool: str = "alembic") -> ParseResult:
    if code == 0:
        return Status.PASSED, "no new upgrade operations detected", []
    if "New upgrade operations detected" in output:
        return Status.FAILED, "models changed without a migration", [Diagnostic(tool="alembic", message=line.strip())
                                                                    for line in output.splitlines() if "detected" in line][:5]
    if re.search(r"OperationalError|could not connect|Connection refused|No such file or directory", output):
        return Status.INCONCLUSIVE, "no reachable database for alembic check (isolated DB required)", []
    return Status.INCONCLUSIVE, f"alembic exited {code}", []


PARSERS: dict[str, Callable[..., ParseResult]] = {
    "generic": generic, "pytest": pytest, "ruff": ruff, "mypy": mypy, "pyright": pyright, "tsc": tsc,
    "eslint": eslint, "jsunit": jsunit, "cargo": cargo, "cargo-test": cargo_test, "kani": kani, "quint": quint,
    "alembic": alembic,
}


def parse(parser: str, code: int, output: str, tool: str = "") -> ParseResult:
    function = PARSERS.get(parser, generic)
    status, summary, diagnostics = function(code, output, tool or parser)
    return status, summary, _dedupe(diagnostics)


def _dedupe(diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    """Drop repeated diagnostics (runners often print the same failure in a summary and again in detail)."""
    seen: set[tuple[str, int, str]] = set()
    unique = []
    for item in diagnostics:
        key = (item.path or "", item.line or 0, re.sub(r"^(Error|AssertionError):\s*", "", item.message.strip()))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique
