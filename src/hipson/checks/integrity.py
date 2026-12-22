"""Verification-integrity guard: did this change make the checks easier to pass instead of the code correct?

It screens the change against a base revision for weakened verification:
test files or test cases removed, assertions removed, skips/xfail/focus added, blanket suppressions,
weakened checker or CI configuration, trivial assertions, early exits in test code, weakened
specifications, and success-returning mocks of verification-like functions.

Python test files are compared structurally (AST: test function names and assertion counts at the base
vs now); other languages use line patterns on the diff. Findings are `error` (fails the check) or
`warning` (reported, does not fail).

Legitimate changes stay possible and visible: an added line containing
`hipson: allow <rule>[,<rule>] -- <reason>` in the same file, or an entry `<rule> <path-glob> -- <reason>`
in `.hipson/allow`, acknowledges a rule. A reason is mandatory. Acknowledged findings are always listed.
"""

from __future__ import annotations

import fnmatch
import io
import re
import tokenize
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from hipson.checks import claims, gitutil
from hipson.checks.model import CheckResult, Diagnostic, Status
from hipson.checks.profile import is_test_path
from hipson.redaction import redact_text

RULES = {
    "test-deleted": "a test file was deleted",
    "test-removed": "a test case was removed",
    "assert-removed": "assertions were removed from tests",
    "assert-weakened": "an assertion was replaced by one that states less",
    "test-unreadable": "a test file cannot be compared with its earlier version",
    "skip-added": "a test was skipped, ignored or marked as expected to fail",
    "only-added": "a focused test (.only/fit) hides the rest of the suite",
    "suppression-added": "a blanket type/lint suppression was added",
    "suppression-scoped": "a scoped type/lint suppression was added",
    "config-weakened": "checker, test or CI configuration was weakened",
    "trivial-assert": "an assertion that can never fail was added",
    "exit-hack": "test or CI code forces a successful exit",
    "spec-weakened": "constraints were removed from a specification",
    "spec-changed": "a specification or contract changed",
    "mock-success": "a verification-like function is mocked to succeed",
}
WARNING_RULES = {"spec-changed", "mock-success", "suppression-scoped"}
ALLOW_RE = re.compile(r"hipson:\s*allow\s+([a-z\-]+(?:\s*,\s*[a-z\-]+)*)\s*(?:--\s*(.*))?", re.I)

SPEC_SUFFIXES = (".qnt", ".tla", ".proto", ".graphql", ".gql", ".tsp", ".prisma")
CONFIG_FILES = {"pyproject.toml", "setup.cfg", "tox.ini", "mypy.ini", ".mypy.ini", "pytest.ini", "ruff.toml",
                ".ruff.toml", "tsconfig.json", "package.json", "Cargo.toml", "vitest.config.ts", "vitest.config.js",
                "vitest.config.mjs", "jest.config.js", "jest.config.ts", ".eslintrc", ".eslintrc.json",
                ".eslintrc.js", "eslint.config.js", "eslint.config.mjs", "biome.json", "pyrightconfig.json",
                ".pre-commit-config.yaml", "Makefile", "justfile", "noxfile.py", "conftest.py", ".coveragerc"}

SKIP_PATTERNS = [
    r"^\s*__test__\s*=\s*False",
    r"@pytest\.mark\.(skip|skipif|xfail)\b", r"\bpytest\.(skip|xfail)\(", r"@unittest\.(skip|expectedFailure)",
    r"\bself\.skipTest\(", r"\b(it|test|describe|suite|context)\.(skip|todo|fails)\(", r"\b(xit|xtest|xdescribe)\(",
    r"#\[ignore\b", r"\bt\.Skip\(", r"^\s*pytestmark\s*=.*\bmark\.(skip|skipif|xfail)\b",
]
ONLY_PATTERNS = [r"\b(it|test|describe|suite|context)\.only\(", r"\b(fit|fdescribe|ftest)\("]
BLANKET_SUPPRESSIONS = [
    r"#\s*type:\s*ignore(?!\[)", r"#\s*noqa(?!:)", r"#\s*pyright:\s*ignore(?!\[)", r"#\s*mypy:\s*ignore-errors",
    r"#\s*ruff:\s*noqa(?!:)", r"@ts-ignore", r"@ts-nocheck", r"eslint-disable(?!-next-line|-line)(?!\s+[\w@/-])",
    r"#!\[allow\(", r"#\s*pyright:\s*basic", r"biome-ignore-all",
]
SCOPED_SUPPRESSIONS = [
    r"#\s*type:\s*ignore\[", r"#\s*noqa:", r"#\s*ruff:\s*noqa:", r"#\s*pyright:\s*ignore\[", r"@ts-expect-error",
    r"eslint-disable-(next-)?line", r"#\[allow\(", r"#\s*pragma:\s*no\s*cover", r"biome-ignore\b",
]
CONFIG_WEAK_ADDED = [
    r"\"strict\"\s*:\s*false", r"strict\s*=\s*false", r"ignore_errors\s*=\s*true", r"continue-on-error:\s*true",
    r"\|\|\s*true\b", r"--no-verify", r"--deselect\b", r"\s-k\s+['\"]?not\b", r"--ignore[= ]", r"--exitfirst=0",
    r"\"noImplicitAny\"\s*:\s*false", r"\"strictNullChecks\"\s*:\s*false", r"passWithNoTests", r"--passWithNoTests",
    r"check_untyped_defs\s*=\s*false", r"disallow_\w+\s*=\s*false", r"warn_\w+\s*=\s*false",
    r"fail_under\s*=\s*0\b", r"--cov-fail-under[= ]0\b", r"typeCheckingMode\s*[=:]\s*\"?(off|basic)",
    r"allow_failure:\s*true", r"pytest_collection_modifyitems", r"ignore_missing_imports\s*=\s*true",
    # Hipson's own check configuration (`.hipson/checks.toml`, `[tool.hipson.checks]`): a disabled or emptied check
    r"^\s*disabled\s*=\s*true", r"^\s*modes\s*=\s*\[\s*\]", r"^\s*argv\s*=\s*\[\s*[\"'](true|:|echo|exit)\b",
]
# Removed checker settings that may only be weakened, compared by key with the re-added value when there is one.
STRONG_KEYS = re.compile(r"^(strict|disallow_\w+|warn_\w+|fail_under|noImplicitAny|strictNullChecks|check_untyped_defs|"
                         r"typeCheckingMode|filterwarnings|noUnusedLocals|noUnusedParameters|noImplicitReturns|"
                         r"exactOptionalPropertyTypes|noUncheckedIndexedAccess|branch|minimum_pre_commit_version)$")
_SETTING = re.compile(r"^\s*[\"']?(?P<key>[\w.-]+)[\"']?\s*[=:]\s*(?P<value>.*?)\s*,?\s*$")


def _setting(text: str) -> tuple[str, str] | None:
    match = _SETTING.match(text)
    if not match:
        return None
    return match.group("key"), match.group("value").strip().strip("'\"").lower()


def _weaker(old: str, new: str) -> bool | None:
    """True if `new` relaxes `old`, False if it keeps or tightens it, None if the values are not comparable."""
    if old in ("true", "false") and new in ("true", "false"):
        return old == "true" and new == "false"
    try:
        return float(new) < float(old)
    except ValueError:
        return None
# Keys whose list widens what lint/type/test/coverage tools skip; a new entry narrows verification.
EXCLUDE_KEY = re.compile(
    r"^\s*\"?(exclude|extend-exclude|force-exclude|omit|norecursedirs|ignore|extend-ignore|per-file-ignores|"
    r"extend-per-file-ignores|exclude_dirs|skips|testPathIgnorePatterns|coveragePathIgnorePatterns|"
    r"modulePathIgnorePatterns|ignorePatterns)\"?\s*[=:]\s*(.*)$")
_QUOTED = re.compile(r"\"([^\"]+)\"|'([^']+)'")


def _quoted(text: str) -> set[str]:
    return {a or b for a, b in _QUOTED.findall(text)}
CONFIG_STRONG_REMOVED = [  # flags inside values or list items (setting keys are compared with STRONG_KEYS)
    r"--cov-fail-under", r"--strict\b", r"--strict-(markers|config)", r"-W\s*error", r"\berror::",
    r"--max-warnings[= ]0\b",
]
TRIVIAL_ASSERTS = [
    r"^\s*assert\s+(True|1|not\s+False|not\s+None)\s*(,.*)?$", r"expect\((true|1)\)\.toBe\((true|1)\)",
    r"expect\(true\)\.toBeTruthy\(\)", r"assert!\(\s*true\s*\)", r"assert_eq!\(\s*(\w+)\s*,\s*\1\s*\)",
    r"^\s*assert\s+(\w+)\s*==\s*\1\s*$", r"self\.assertTrue\(\s*True\s*\)",
]
EXIT_HACKS = [r"\bsys\.exit\(\s*0?\s*\)", r"\bos\._exit\(\s*0\s*\)", r"\bprocess\.exit\(\s*0?\s*\)",
              r"^\s*exit\s+0\s*$", r"\|\|\s*exit\s+0"]
MOCK_SUCCESS = [
    r"(patch|mock|spy\w*|stub)\w*\(.*(valid|verif|check|auth|permit|allow|is_ok|passes|success).*(return_value\s*=\s*"
    r"(True|0)|mock(Resolved|Return)Value\((true|0)\))",
    r"\b(verify|validate|check|is_valid|authorize|has_permission)\w*\s*=\s*lambda\s*\*?.*:\s*True",
    r"mock(Resolved|Return)Value\(\s*\{?\s*(ok|valid|success|passed)\s*:\s*true",
]
SPEC_CONSTRAINT = re.compile(
    r"\"?(required|minimum|maximum|exclusiveMinimum|exclusiveMaximum|minLength|maxLength|pattern|enum|const|"
    r"minItems|maxItems|uniqueItems|additionalProperties|format)\"?\s*[:=]|"
    r"^\s*(val|def|temporal)\s+\w*(inv|Inv|safety|Safety|prop|Prop)\w*|^\s*assert\b|^\s*(INVARIANT|PROPERTY)\b|"
    r"\brequired\b"
)


@dataclass
class Finding:
    rule: str
    severity: str
    path: str
    message: str
    line: int | None = None
    acknowledged: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FileChange:
    path: str
    status: str = "modified"  # added | deleted | modified
    added: list[tuple[int, str]] = field(default_factory=list)
    removed: list[tuple[int, str]] = field(default_factory=list)
    code: dict[int, str] = field(default_factory=dict)  # added lines with string literals blanked (code files)

    def added_code(self) -> list[tuple[int, str]]:
        """Added lines as code: string literals blanked so patterns quoted in strings do not count."""
        return [(line, self.code.get(line, text)) for line, text in self.added]


CODE_SUFFIXES = (".py", ".pyi", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".rs", ".go",
                 ".java", ".kt", ".rb", ".cs", ".swift")
_STRING_LITERAL = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\\n])*`')


def _python_code_view(source: str) -> dict[int, str] | None:
    """Every line of a Python file with string literal contents replaced by spaces (comments kept)."""
    lines = source.split("\n")  # rows as tokenize and git count them (not str.splitlines, which also breaks on \x85)
    view = [list(line) for line in lines]
    string_types = {tokenize.STRING}
    for name in ("FSTRING_MIDDLE", "TSTRING_MIDDLE"):
        if hasattr(tokenize, name):
            string_types.add(getattr(tokenize, name))
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type not in string_types:
                continue
            (start_row, start_col), (end_row, end_col) = token.start, token.end
            for row in range(start_row, end_row + 1):
                if row - 1 >= len(view):
                    break
                chars = view[row - 1]
                first = start_col if row == start_row else 0
                last = end_col if row == end_row else len(chars)
                for index in range(first, min(last, len(chars))):
                    chars[index] = " "
    except (tokenize.TokenError, SyntaxError, ValueError):  # ValueError: the C tokenizer's UnicodeDecodeError
        return None
    return {number: "".join(chars) for number, chars in enumerate(view, 1)}


def _attach_code_view(project: Path, change: FileChange) -> None:
    if change.status == "deleted" or not change.path.endswith(CODE_SUFFIXES):
        return
    view = None
    if change.path.endswith((".py", ".pyi")):
        try:
            view = _python_code_view(gitutil.read_text(project, change.path) or "")
        except (OSError, RecursionError, MemoryError):
            view = None
    for line, text in change.added:
        change.code[line] = view[line] if view and line in view else _STRING_LITERAL.sub('""', text)


@dataclass
class IntegrityReport:
    base: str
    findings: list[Finding]
    files: int
    allowances: list[dict[str, str]]
    error: str = ""

    @property
    def blocking(self) -> list[Finding]:
        return [item for item in self.findings if item.severity == "error" and not item.acknowledged]

    def to_dict(self) -> dict[str, Any]:
        return {"base": self.base, "files": self.files, "error": self.error,
                "blocking": len(self.blocking), "findings": [item.to_dict() for item in self.findings],
                "allowances": self.allowances}


def _unquote(name: str) -> str:
    name = name.strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode(
            "utf-8", "replace")
    return name


def parse_diff(text: str) -> list[FileChange]:
    """Parse `git diff` output into per-file added/removed lines with their line numbers.

    Hunk bodies are consumed by the line counts in their `@@` header, so content that looks like diff syntax
    (an SQL `-- comment` removed, a `++ counter` added) is never taken for a header. Lines are split on
    newlines only: form feeds, U+2028 and other characters `str.splitlines` breaks on are content.
    """
    files: list[FileChange] = []
    current: FileChange | None = None
    old_line = new_line = old_left = new_left = 0
    for raw in text.split("\n"):
        if old_left > 0 or new_left > 0:
            if current is None:  # pragma: no cover - a hunk always follows a file header
                old_left = new_left = 0
                continue
            if raw.startswith("+") and new_left > 0:
                current.added.append((new_line, raw[1:]))
                new_line += 1
                new_left -= 1
                continue
            if raw.startswith("-") and old_left > 0:
                current.removed.append((old_line, raw[1:]))
                old_line += 1
                old_left -= 1
                continue
            if raw.startswith(" ") or raw == "":
                old_line, new_line = old_line + 1, new_line + 1
                old_left, new_left = old_left - 1, new_left - 1
                continue
            if raw.startswith("\\"):
                continue
            old_left = new_left = 0  # malformed hunk: fall through to header handling
        if raw.startswith("\\"):
            continue
        if raw.startswith("diff --git "):
            current = FileChange(path="")
            files.append(current)
            continue
        if current is None:
            continue
        if raw.startswith("new file mode"):
            current.status = "added"
        elif raw.startswith("deleted file mode"):
            current.status = "deleted"
        elif raw.startswith("--- "):
            name = _unquote(raw[4:])
            if name != "/dev/null" and not current.path:
                current.path = name[2:] if name.startswith("a/") else name
        elif raw.startswith("+++ "):
            name = _unquote(raw[4:])
            if name != "/dev/null":
                current.path = name[2:] if name.startswith("b/") else name
        elif raw.startswith("@@"):
            match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", raw)
            if match:
                old_line, new_line = int(match.group(1)), int(match.group(3))
                old_left = int(match.group(2)) if match.group(2) is not None else 1
                new_left = int(match.group(4)) if match.group(4) is not None else 1
                # A zero-length side names the line *before* the change; the next real line is one later.
                if old_left == 0:
                    old_line += 1
                if new_left == 0:
                    new_line += 1
    return [item for item in files if item.path]


def _matches(patterns: list[str], text: str) -> bool:
    return any(re.search(pattern, text) for pattern in patterns)


def _python_tests(source: str | None) -> tuple[dict[str, claims.TestClaims], claims.TestClaims] | str:
    """Claims by test, or why the text cannot be read."""
    if source is None:
        return {}, claims.TestClaims()
    try:
        return claims.read(source.removeprefix("\ufeff"))
    except (SyntaxError, ValueError) as exc:
        return f"not valid Python: {exc}"
    except (RecursionError, MemoryError):
        return "nested too deep to be read"


@dataclass
class _PythonTests:
    """Tests of all changed files, so that a renamed, moved or split test is not reported as removed."""

    removed: list[tuple[str, str, claims.TestClaims]] = field(default_factory=list)
    lost: list[tuple[str, str, claims.TestClaims, claims.TestClaims]] = field(default_factory=list)
    added: list[tuple[str, claims.TestClaims]] = field(default_factory=list)

    def findings(self) -> list[Finding]:
        found: list[Finding] = []
        # every new test and claim stands in for one old one only
        fresh = [test for _, test in self.added]
        by_name = dict(self.added)
        left = Counter(claim.key for test in fresh for claim in test.claims)

        def taken(keys: Counter[str]) -> bool:
            if not keys or keys - left or not all("(" in key for key in keys):  # `assert flag` alone could be about anything
                return False
            left.subtract(keys)
            return True

        def use(test: claims.TestClaims) -> None:
            fresh.remove(test)
            left.subtract(Counter(claim.key for claim in test.claims))

        for path, name, old in self.removed:
            same = next((test for test in fresh if test.body == old.body and test.count >= old.count), None)
            if same is not None:  # renamed or moved
                use(same)
                continue
            moved = by_name.get(name)
            missing = claims.unstated(old, moved) if moved is not None else []
            if moved is not None and any(test is moved for test in fresh) and (not missing or len(missing) < len(old.claims)):
                use(moved)  # moved to another file and edited there
                if missing:
                    found.append(Finding("assert-removed", "error", path, f"`{name}` no longer states `{missing[0].text}`"[:300]))
                elif moved.count < old.count:
                    self.lost.append((path, name, old, moved))
                found += [Finding("assert-weakened", "error", path, f"`{name}`: {message}"[:300])
                          for _, message in claims.weakened(old, moved)]
            elif not taken(Counter(claim.key for claim in old.claims)):
                found.append(Finding("test-removed", "error", path, f"test `{name}` no longer exists"))
        for path, name, old, new in self.lost:
            if not taken(Counter(claim.key for claim in old.claims) - Counter(claim.key for claim in new.claims)):
                found.append(Finding("assert-removed", "error", path,
                                     f"`{name}`: assertions went from {old.count} to {new.count}"))
        return found


def _load_allow_file(project: Path) -> tuple[list[dict[str, str]], list[str]]:
    entries: list[dict[str, str]] = []
    problems: list[str] = []
    path = project / ".hipson" / "allow"
    if not path.is_file():
        return entries, problems
    for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        head, _, reason = line.partition("--")
        parts = head.split()
        if len(parts) != 2 or not reason.strip():
            problems.append(f".hipson/allow:{number}: expected `<rule> <path-glob> -- <reason>`")
            continue
        entries.append({"rule": parts[0], "glob": parts[1], "reason": reason.strip(), "source": f".hipson/allow:{number}"})
    return entries, problems


def analyze(project: Path, base: str = "HEAD") -> IntegrityReport:
    project = project.resolve()
    if not gitutil.git_root(project):
        return IntegrityReport(base=base, findings=[], files=0, allowances=[], error="not a git repository")
    if not gitutil.resolve_ref(project, base):
        return IntegrityReport(base=base, findings=[], files=0, allowances=[], error=gitutil.unknown_base(base))
    changes = parse_diff(gitutil.diff_text(project, base, context=0))
    for change in changes:
        _attach_code_view(project, change)
    findings: list[Finding] = []
    allow_entries, problems = _load_allow_file(project)
    inline: dict[str, dict[str, str]] = {}
    for change in changes:
        for _, text in change.added_code():
            match = ALLOW_RE.search(text)
            if match:
                reason = (match.group(2) or "").strip()
                for rule in re.split(r"\s*,\s*", match.group(1).lower()):
                    if reason:
                        inline.setdefault(change.path, {})[rule] = reason
                    else:
                        problems.append(f"{change.path}: `hipson: allow {rule}` has no reason (`-- <reason>`)")
    python_tests = _PythonTests()
    for change in changes:
        findings.extend(_check_file(project, base, change, python_tests))
    findings.extend(python_tests.findings())
    for problem in problems:
        findings.append(Finding("allow-invalid", "warning", problem.split(":", 1)[0], problem))
    for finding in findings:
        reason = inline.get(finding.path, {}).get(finding.rule)
        if reason is None:
            for entry in allow_entries:
                if entry["rule"] == finding.rule and fnmatch.fnmatch(finding.path, entry["glob"]):
                    reason = entry["reason"] + f" ({entry['source']})"
                    break
        if reason:
            finding.acknowledged = True
            finding.reason = reason
    allowances = [{"path": path, "rule": rule, "reason": reason}
                  for path, rules in inline.items() for rule, reason in rules.items()] + allow_entries
    return IntegrityReport(base=base, findings=findings, files=len(changes), allowances=allowances)


def _has_rust_tests(project: Path, base: str, change: FileChange) -> bool:
    """Inline Rust unit tests live in `src/*.rs` under `#[cfg(test)]`; such files get the test rules too."""
    texts = [text for _, text in change.added + change.removed]
    if change.status != "added":
        texts.append(gitutil.show(project, base, change.path) or "")
    if change.status != "deleted":
        texts.append(gitutil.read_text(project, change.path) or "")
    return any("#[cfg(test)]" in text or re.search(r"#\[(tokio::)?test\b", text) for text in texts)


def _check_file(project: Path, base: str, change: FileChange, tests: _PythonTests) -> list[Finding]:
    path = change.path
    name = PurePosixPath(path).name
    test_file = is_test_path(path) or (path.endswith(".rs") and _has_rust_tests(project, base, change))
    found: list[Finding] = []

    def add(rule: str, message: str, line: int | None = None) -> None:
        found.append(Finding(rule, "warning" if rule in WARNING_RULES else "error", path, message, line))

    if test_file and change.status == "deleted":
        add("test-deleted", "test file deleted")
    if test_file and path.endswith(".py"):
        before = _python_tests(gitutil.show(project, base, path) if change.status != "added" else None)
        after = _python_tests(gitutil.read_text(project, path) if change.status != "deleted" else None)
        if isinstance(before, str) or isinstance(after, str):
            # tests that could be read before and cannot now may be gone; otherwise nothing is known to be lost
            hides = isinstance(after, str) and not isinstance(before, str) and bool(before[0] or before[1].count)
            problem = after if isinstance(after, str) else f"the version on the base is {before}"
            found.append(Finding("test-unreadable", "error" if hides else "warning", path, problem[:300]))
        else:
            tests.removed += [(path, test, before[0][test]) for test in sorted(set(before[0]) - set(after[0]))]
            tests.added += [(test, after[0][test]) for test in sorted(set(after[0]) - set(before[0]))]
            for test in sorted(set(before[0]) & set(after[0])):
                was, now = before[0][test], after[0][test]
                if now.count < was.count:
                    tests.lost.append((path, test, was, now))
                for line_now, message in claims.weakened(was, now):
                    add("assert-weakened", f"`{test}`: {message}"[:300], line_now or None)
            if after[1].count < before[1].count and change.status != "deleted":
                add("assert-removed", f"assertions outside test functions went from {before[1].count} to {after[1].count}")
    elif test_file:
        test_decl = re.compile(r"\b(it|test|describe)\s*\(\s*['\"`]([^'\"`]+)|fn\s+(test_\w+)")
        removed_names = {m.group(0) for _, text in change.removed if (m := test_decl.search(text))}
        added_names = {m.group(0) for _, text in change.added if (m := test_decl.search(text))}
        for item in sorted(removed_names - added_names):
            add("test-removed", f"test declaration removed: {item.strip()}")
        rust_attr = re.compile(r"^\s*#\[(tokio::)?test\b")
        rust_removed = sum(1 for _, text in change.removed if rust_attr.search(text))
        rust_added = sum(1 for _, text in change.added if rust_attr.search(text))
        if rust_removed > rust_added:
            add("test-removed", f"{rust_removed - rust_added} more #[test] function(s) removed than added")
        assertion = re.compile(r"\bexpect\(|\bassert(\.|\w*!?\()|\.should\b")
        removed = sum(1 for _, text in change.removed if assertion.search(text))
        added = sum(1 for _, text in change.added if assertion.search(text))
        if removed > added:
            add("assert-removed", f"{removed - added} more assertion line(s) removed than added")
    raw = dict(change.added)
    for line, text in change.added_code():
        if ALLOW_RE.search(text):
            continue
        shown = raw.get(line, text)
        if test_file or name == "conftest.py":
            if _matches(SKIP_PATTERNS, text):
                add("skip-added", shown.strip()[:160], line)
            if _matches(ONLY_PATTERNS, text):
                add("only-added", shown.strip()[:160], line)
            if _matches(TRIVIAL_ASSERTS, text):
                add("trivial-assert", shown.strip()[:160], line)
            if _matches(EXIT_HACKS, text):
                add("exit-hack", shown.strip()[:160], line)
            if _matches(MOCK_SUCCESS, shown):  # mock targets are string literals: match the raw line
                add("mock-success", shown.strip()[:160], line)
        if not (test_file or path.endswith(CODE_SUFFIXES)):
            continue  # documentation and data may mention `# type: ignore`; only code can suppress anything
        if _matches(BLANKET_SUPPRESSIONS, text):
            add("suppression-added", shown.strip()[:160], line)
        elif _matches(SCOPED_SUPPRESSIONS, text):
            add("suppression-scoped", shown.strip()[:160], line)
    is_config = name in CONFIG_FILES or path.startswith((".github/workflows/", ".gitlab-ci", ".circleci/")) \
        or name.startswith((".eslintrc", "tsconfig.")) or path.endswith(".hipson/checks.toml")
    if is_config:
        for line, text in change.added:
            if not ALLOW_RE.search(text) and _matches(CONFIG_WEAK_ADDED, text):
                add("config-weakened", f"added: {text.strip()[:160]}", line)
        excluded_before: dict[str, set[str]] = {}
        for _, text in change.removed:
            if match := EXCLUDE_KEY.match(text):
                excluded_before.setdefault(match.group(1), set()).update(_quoted(match.group(2)))
        for line, text in change.added:
            match = EXCLUDE_KEY.match(text)
            if match and not ALLOW_RE.search(text):
                new = sorted(_quoted(match.group(2)) - excluded_before.get(match.group(1), set()))
                if new:
                    add("config-weakened", f"widened `{match.group(1)}`: {', '.join(new)[:140]}", line)
        added_text = "\n".join(text.strip().rstrip(",") for _, text in change.added)
        added_settings = {parsed[0]: parsed[1] for _, text in change.added if (parsed := _setting(text))}
        for line, text in change.removed:
            stripped = text.strip()
            if not stripped or stripped.rstrip(",") in added_text:
                continue
            setting = _setting(text)
            if setting and STRONG_KEYS.match(setting[0]):
                verdict = _weaker(setting[1], added_settings[setting[0]]) if setting[0] in added_settings else True
                if verdict:
                    add("config-weakened", f"removed: {stripped[:160]}", line)
                continue
            if _matches(CONFIG_STRONG_REMOVED, text):
                add("config-weakened", f"removed: {stripped[:160]}", line)
        if change.status == "deleted":
            add("config-weakened", "configuration file deleted")
    is_spec = path.endswith(SPEC_SUFFIXES) or "openapi" in name.lower() or "swagger" in name.lower() \
        or name.endswith(".schema.json") or "/schemas/" in f"/{path}" and name.endswith(".json")
    if is_spec and change.status != "added":
        removed_constraints = [text for _, text in change.removed if SPEC_CONSTRAINT.search(text)]
        added_constraints = [text for _, text in change.added if SPEC_CONSTRAINT.search(text)]
        if change.status == "deleted":
            add("spec-weakened", "specification deleted")
        elif len(removed_constraints) > len(added_constraints):
            add("spec-weakened", f"{len(removed_constraints) - len(added_constraints)} constraint line(s) removed, e.g. "
                                 f"`{removed_constraints[0].strip()[:120]}`")
        else:
            add("spec-changed", f"{len(change.added)} line(s) added, {len(change.removed)} removed")
    return found


def as_result(report: IntegrityReport) -> CheckResult:
    if report.error:
        # A repository without a commit has nothing to compare with. A base that somebody named must exist.
        missing = report.error == gitutil.unknown_base(report.base) and report.base != "HEAD"
        return CheckResult(id="integrity.guard", kind="integrity", summary=report.error,
                           status=Status.INCONCLUSIVE if missing else Status.NOT_APPLICABLE)
    diagnostics = [
        Diagnostic(tool="integrity", path=item.path, line=item.line or 0, code=item.rule,
                   severity="info" if item.acknowledged else item.severity,
                   message=redact_text(f"{RULES.get(item.rule, item.rule)}: {item.message}"
                                       + (f" [acknowledged: {item.reason}]" if item.acknowledged else "")))
        for item in sorted(report.findings, key=lambda f: (f.acknowledged, f.severity != "error", f.path))
    ]
    blocking = report.blocking
    warnings = [item for item in report.findings if item.severity == "warning" and not item.acknowledged]
    acknowledged = [item for item in report.findings if item.acknowledged]
    tail = f"; {len(warnings)} warning(s), {len(acknowledged)} acknowledged" if warnings or acknowledged else ""
    if blocking:
        return CheckResult(
            id="integrity.guard", kind="integrity", status=Status.FAILED, diagnostics=diagnostics,
            summary=f"{len(blocking)} weakening(s) of verification in {report.files} changed file(s){tail}",
            fix=("restore the removed checks, or if the change is intended add `hipson: allow <rule> -- <reason>` "
                 "on an added line of that file (or `<rule> <glob> -- <reason>` in .hipson/allow); the reason is "
                 "shown to reviewers"))
    if not report.files and not report.findings:  # nothing changed: nothing was screened, so nothing passed
        return CheckResult(id="integrity.guard", kind="integrity", status=Status.NOT_APPLICABLE,
                           summary="no changed files against the base revision")
    return CheckResult(id="integrity.guard", kind="integrity", status=Status.PASSED, diagnostics=diagnostics,
                       summary=f"no unacknowledged weakening in {report.files} changed file(s){tail}")
