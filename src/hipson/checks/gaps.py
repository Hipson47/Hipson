"""Which parts of this change would no test notice? (`hipson prove --gaps`, `hipson prove --gap ID TESTS`)

A green suite only says that the tests agree with the code. For every separable piece of the change this module
undoes that piece in a scratch copy and runs the tests that import the file. If they still pass, nothing verifies
the piece: it may be an unfinished test or an unintended change of behaviour. That is a fact about the tests. It
is not evidence of a bug, and the report never says so.

Two kinds of pieces, Python source only:
- undo: one block of the diff goes back to its base version;
- drop: one added statement with an effect that is easy to forget in tests is removed: an input check, a write or
  commit, an ordering, a cache invalidation.

Pieces that cannot be undone alone (the rest of the change needs them) are counted but not judged. Comments,
docstrings, annotations, imports, log calls and the names of local variables are ignored. The working tree is never modified.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path, PurePosixPath
from queue import SimpleQueue
from types import CodeType
from typing import Any

from hipson.checks import codeintel, gitutil, parsers, regression, runner
from hipson.checks.model import Status
from hipson.checks.profile import Component, Profile, detect, is_test_path, list_files
from hipson.redaction import redact_text

SCHEMA = "hipson.gaps/1"
STATE_FILE = "gaps.json"
MAX_PIECES = 16
MAX_MEMORY = 4 * 2 ** 30  # bytes for one trial, less beside many others; the control run has the same limit
HANG_SECONDS = 10.0  # tests that take this long and five times as long as with the piece are stopped: they noticed
MAX_COPY_FILES = 20_000
VALIDATION, PERSISTENCE, ORDERING, CACHE, LOGIC = "validation", "persistence", "ordering", "cache", "logic"

_SQL_WRITE = re.compile(r"\b(INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM|REPLACE\s+INTO|MERGE\s+INTO)\b", re.I)
_ORDER_BY = re.compile(r"\s+ORDER\s+BY\s+[\w.\"`]+(\s+(ASC|DESC))?(\s*,\s*[\w.\"`]+(\s+(ASC|DESC))?)*", re.I)
_CATEGORY = (
    (CACHE, re.compile(r"cache|invalidat|memoi|\bexpire", re.I)),
    (ORDERING, re.compile(r"\bORDER\s+BY\b|\bsorted\(|\.sort\(|\.order_by\(|\breverse=|\breversed\(", re.I)),
    (PERSISTENCE, re.compile(_SQL_WRITE.pattern + r"|\.(commit|rollback|save|flush|delete|bulk_create|add|add_all|"
                             r"insert|write|write_text|write_bytes|unlink|rename|replace_one|update_one)\(", re.I)),
    (VALIDATION, re.compile(r"\braise\b|HTTPException|\babort\(|validator|\bField\(|\bassert\b")),
)
_EFFECTS = {"commit", "rollback", "save", "flush", "delete", "add", "add_all", "bulk_create", "insert", "unlink", "write",
            "write_text", "write_bytes", "clear", "pop", "invalidate", "expire", "cache_clear", "sort", "discard", "remove",
            "execute", "executemany", "update"}
_LOG_CALL = re.compile(r"^(log|logger|logging|_log|_logger|self\.log|self\.logger|self\._logger|print|warnings)\b")


@dataclass
class Piece:
    path: str
    line: int  # in the current file
    kind: str  # undo | drop
    category: str
    added: list[str]
    removed: list[str]
    mutated: str  # the whole file without this piece
    id: str = ""
    content: str = ""  # the same for equal edits of one file, wherever they are
    twins: int = 1
    verdict: str = "not-run"  # unnoticed | noticed | dependent | no-tests | not-run
    detail: str = ""
    tests: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "path": self.path, "line": self.line, "kind": self.kind, "category": self.category,
                "size": max(1, len(self.added)), "added": redact_text("\n".join(self.added)).splitlines()[:8],
                "removed": redact_text("\n".join(self.removed)).splitlines()[:8], "verdict": self.verdict,
                "detail": self.detail, "tests": self.tests[:10]}


# ---------------------------------------------------------------------------- finding the pieces

class _Meaning(ast.NodeTransformer):
    """Reduce a module to what can change behaviour: no docstrings, annotations, imports or log calls."""

    def _body(self, node: Any) -> Any:
        self.generic_visit(node)
        kept = [item for item in node.body if not isinstance(item, ast.Import | ast.ImportFrom)
                and not (isinstance(item, ast.Expr) and (isinstance(item.value, ast.Constant) or _is_log(item.value)))]
        node.body = kept or [ast.Pass()]
        return node

    visit_Module = visit_ClassDef = visit_If = visit_For = visit_While = visit_With = visit_Try = _body

    def visit_FunctionDef(self, node: Any) -> Any:
        node.returns = None
        for argument in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]:
            argument.annotation = None
        return self._body(node)

    visit_AsyncFunctionDef = visit_FunctionDef


def _is_log(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and bool(_LOG_CALL.match(ast.unparse(node.func)))


def _compiled(text: str) -> CodeType | None:
    """The reduced module as bytecode. It is compiled, never run. None if it is not valid Python."""
    try:
        tree = ast.fix_missing_locations(_Meaning().visit(ast.parse(text)))
        code = compile(tree, "<change>", "exec", dont_inherit=True, optimize=0)
        return code if isinstance(code, CodeType) else None
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _behaviour(code: CodeType) -> tuple[Any, ...]:
    """Bytecode without line numbers and without the names of local variables, which nothing outside can see."""
    parameters = code.co_argcount + code.co_kwonlyargcount + bool(code.co_flags & 4) + bool(code.co_flags & 8)
    return (code.co_code, code.co_exceptiontable, code.co_names, code.co_flags, code.co_varnames[:parameters],
            len(code.co_freevars), len(code.co_cellvars),
            tuple(_behaviour(item) if isinstance(item, CodeType) else (type(item).__name__, repr(item))
                  for item in code.co_consts))


def _meaning(text: str) -> tuple[Any, ...] | None:
    code = _compiled(text)
    return _behaviour(code) if code is not None else None


def _functions(text: str) -> dict[str, tuple[int, int, tuple[Any, ...]]]:
    """Qualified name -> (first line, last line, behaviour) of every function with a unique name."""
    found: dict[str, tuple[int, int, tuple[Any, ...]]] = {}
    repeated: set[str] = set()

    def walk(code: CodeType) -> None:
        for item in code.co_consts:
            if isinstance(item, CodeType):
                if item.co_flags & 2 and not item.co_name.startswith("<"):  # a function, not a class body
                    if item.co_qualname in found:
                        repeated.add(item.co_qualname)
                    last = max((line for *_, line in item.co_lines() if line), default=item.co_firstlineno)
                    found[item.co_qualname] = (item.co_firstlineno, last, _behaviour(item))
                walk(item)

    code = _compiled(text)
    if code is not None:
        walk(code)
    return {name: value for name, value in found.items() if name not in repeated}


def _definitions(text: str) -> Iterator[tuple[str, Any]]:
    """(qualified name, node) of every function and class."""
    def walk(node: ast.AST, prefix: str) -> Iterator[tuple[str, Any]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                yield prefix + child.name, child
                yield from walk(child, f"{prefix}{child.name}." + ("" if isinstance(child, ast.ClassDef) else "<locals>."))
            elif isinstance(child, ast.stmt | ast.ExceptHandler | ast.match_case):
                yield from walk(child, prefix)

    return walk(ast.parse(text), "")


def _surface(text: str) -> dict[str, tuple[str, ...]]:
    """What a definition evaluates outside its body: decorators and default values."""
    return {name: tuple(ast.unparse(item) if item else "" for item in [*node.decorator_list, *node.args.defaults,
                                                                       *node.args.kw_defaults])
            for name, node in _definitions(text) if not isinstance(node, ast.ClassDef)}


def _only_renames(old: str, new: str) -> Callable[[Any], bool]:
    """Tells whether a diff block lies inside a function that behaves as before (for example a renamed variable)."""
    before, after = _functions(old), _functions(new)
    outside = (_surface(old), _surface(new)) if before and after else ({}, {})
    same = [(before[name][:2], after[name][:2]) for name in before.keys() & after.keys()
            if before[name][2] == after[name][2] and outside[0].get(name) == outside[1].get(name)]

    def inside(code: Any) -> bool:
        _tag, i1, i2, j1, j2 = code
        return any((i1 == i2 or (first <= i1 + 1 and i2 <= last)) and (j1 == j2 or (start <= j1 + 1 and j2 <= end))
                   for (first, last), (start, end) in same)

    return inside


def _categorize(added: list[str], removed: list[str] | None = None) -> str:
    """By what differs: a cache that both versions of a line mention is not what the change is about."""
    now, before = "\n".join(added), "\n".join(removed or [])
    return next((name for name, pattern in _CATEGORY
                 if len(pattern.findall(now)) != len(pattern.findall(before))), LOGIC)


def _imports(tree: ast.Module) -> dict[str, str]:
    """Top-level imported names and the statement that provides each."""
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                found[alias.asname or alias.name.split(".")[0]] = ast.unparse(ast.Import([alias]))
        elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
            for alias in node.names:
                found[alias.asname or alias.name] = ast.unparse(ast.ImportFrom(node.module, [alias], node.level))
    return found


def _with_imports(mutated: str, old: str) -> str:
    """Bring back imports that only the undone lines need, so removing one is not mistaken for a dependency."""
    try:
        tree, before = ast.parse(mutated), ast.parse(old)
    except (SyntaxError, ValueError):
        return mutated
    present = _imports(tree)
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    missing = [text for name, text in _imports(before).items() if name in used and name not in present]
    if not missing:
        return mutated
    after = max((node.end_lineno or 0 for node in tree.body if isinstance(node, ast.Import | ast.ImportFrom)), default=0)
    lines = mutated.splitlines(keepends=True)
    return "".join([*lines[:after], *(text + "\n" for text in dict.fromkeys(missing)), *lines[after:]])


def _only_new_definitions(block: range, source: list[str], tree: ast.Module, old_names: set[str]) -> bool:
    """True for an insertion made only of new functions, classes or imports: undoing it just breaks their callers."""
    covered: set[int] = set()
    bodies = [tree.body, *(node.body for node in ast.walk(tree) if isinstance(node, ast.ClassDef))]
    for node in (node for body in bodies for node in body):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Import | ast.ImportFrom):
            continue
        start = min([node.lineno, *[item.lineno for item in getattr(node, "decorator_list", [])]])
        end = node.end_lineno or node.lineno
        if start in block and end in block and getattr(node, "name", None) not in old_names:
            covered.update(range(start, end + 1))
    return all(number in covered for number in block
               if source[number - 1].strip() and not source[number - 1].lstrip().startswith("#"))


def _undo_pieces(path: str, old: str, new: str) -> list[Piece]:
    before, after = old.splitlines(keepends=True), new.splitlines(keepends=True)
    codes = [code for code in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
             if code[0] != "equal"]
    current = _meaning(new)
    try:
        tree = ast.parse(new)
        old_names = {node.name for node in ast.walk(ast.parse(old))
                     if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)}
    except (SyntaxError, ValueError):
        return []
    # new definitions are judged through the statements inside them (see _drop_pieces)
    unchanged = _only_renames(old, new)
    codes = [code for code in codes if not unchanged(code) and (code[0] != "insert"
             or not _only_new_definitions(range(code[3] + 1, code[4] + 1), after, tree, old_names))]
    found: list[Piece] = []

    def piece(group: list[Any]) -> Piece | None:
        result, position = [], 0
        for _tag, i1, i2, j1, j2 in group:
            result += after[position:j1] + before[i1:i2]
            position = j2
        mutated = _with_imports("".join(result + after[position:]), old)
        meaning = _meaning(mutated)
        if meaning is None:
            return None
        added = [line.rstrip() for code in group for line in after[code[3]:code[4]] if line.strip()]
        removed = [line.rstrip() for code in group for line in before[code[1]:code[2]] if line.strip()]
        return Piece(path, group[0][3] + 1, "undo", "" if meaning == current else _categorize(added, removed),
                     added, removed, mutated)

    pending: list[Any] = []  # neighbours that only parse when undone together
    for code in codes:
        single = piece([code])
        if single is not None:
            found.append(single)
            continue
        pending.append(code)
        combined = piece(pending)
        if combined is not None:
            found.append(combined)
            pending = []
    return [item for item in found if item.category]


def _drop_pieces(path: str, new: str, added_lines: dict[int, str]) -> list[Piece]:
    """`added_lines`: changed line -> the base text it replaces. An effect that text already had is not an addition."""
    lines = new.splitlines(keepends=True)
    try:
        tree = ast.parse(new)
    except (SyntaxError, ValueError):
        return []
    found: list[Piece] = []

    def is_new(node: ast.stmt | ast.expr, sign: str) -> bool:
        return not re.search(sign, added_lines[node.lineno], re.IGNORECASE)

    def drop(node: ast.stmt, category: str) -> None:
        start = min([node.lineno, *[item.lineno for item in getattr(node, "decorator_list", [])]])
        end = node.end_lineno or node.lineno
        indent = re.match(r"\s*", lines[start - 1])
        mutated = "".join([*lines[:start - 1], *lines[end:]])  # the same text as undoing it, if that is the whole block
        if _compiled(mutated) is None:  # the only statement of its block
            mutated = "".join([*lines[:start - 1], (indent.group(0) if indent else "") + "pass\n", *lines[end:]])
        if _meaning(mutated) not in (None, _meaning(new)):
            found.append(Piece(path, start, "drop", category, [line.rstrip() for line in lines[start - 1:end]], [], mutated))

    def rewrite(node: ast.expr, text: str) -> None:
        if node.end_lineno != node.lineno or node.end_col_offset is None:
            return
        raw = lines[node.lineno - 1].encode()
        changed = (raw[:node.col_offset] + text.encode() + raw[node.end_col_offset:]).decode()
        mutated = "".join([*lines[:node.lineno - 1], changed, *lines[node.lineno:]])
        if _meaning(mutated) not in (None, _meaning(new)):
            found.append(Piece(path, node.lineno, "drop", ORDERING, [lines[node.lineno - 1].rstrip()], [], mutated))

    for node in ast.walk(tree):
        if getattr(node, "lineno", 0) not in added_lines:
            continue
        if isinstance(node, ast.If) and not node.orelse and isinstance(node.body[-1], ast.Raise) and is_new(node, r"\braise\b"):
            drop(node, VALIDATION)
        elif isinstance(node, ast.FunctionDef) and any("validator" in ast.unparse(item) for item in node.decorator_list):
            drop(node, VALIDATION)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            called = node.value.func
            if isinstance(called, ast.Attribute) and called.attr in _EFFECTS and not _is_log(node.value):
                text = ast.unparse(node)
                category = _categorize([text])
                if called.attr in ("execute", "executemany") and not _SQL_WRITE.search(text):
                    continue
                if not is_new(node, rf"\.{called.attr}\("):
                    continue
                drop(node, PERSISTENCE if category in (LOGIC, VALIDATION) else category)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _ORDER_BY.search(node.value) and is_new(
                node, r"\bORDER\s+BY\b"):
            source = ast.get_source_segment(new, node)
            if source and "\n" not in source:
                rewrite(node, _ORDER_BY.sub("", source))
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sorted" and node.args
              and is_new(node, r"\bsorted\(") and (argument := ast.get_source_segment(new, node.args[0]))):
            rewrite(node, f"list({argument})")
    return found


def _identify(source: str, found: list[Piece]) -> None:
    """Ids that stay the same while other code moves, and differ for the same edit made in two places."""
    try:
        spans = [(min([node.lineno, *(item.lineno for item in node.decorator_list)]), node.end_lineno or node.lineno, name)
                 for name, node in _definitions(source)]
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        spans = []
    lines = source.splitlines()

    def digest(*parts: str) -> str:
        return hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest()

    seen: Counter[str] = Counter()
    for item in sorted(found, key=lambda piece: piece.line):
        item.content = digest(item.path, item.kind, *item.added, "\1", *item.removed)[:16]
        inside = max((span for span in spans if span[0] <= item.line <= span[1]), default=(0, 0, ""))[2]
        above = [line for line in lines[:item.line - 1] if line.strip()][-2:]
        below = [line for line in lines[item.line - 1 + len(item.added):] if line.strip()][:2]
        place = digest(item.content, inside, *above, "\1", *below)
        seen[place] += 1
        item.id = "g" + digest(place, str(seen[place]))[:6]
    copies = Counter(item.content for item in found)
    for item in found:
        item.twins = copies[item.content]


def pieces(project: Path, base: str, changed: list[str]) -> list[Piece]:
    """Every separable piece of the change in Python source files, most telling first."""
    found: list[Piece] = []
    for path in changed:
        source = project / path
        if not path.endswith(".py") or is_test_path(path) or source.is_symlink() or not source.is_file():
            continue
        if not source.resolve().is_relative_to(project.resolve()):  # reached through a linked directory
            continue
        try:
            new = source.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        old = gitutil.show(project, base, path)
        old = old.removeprefix("\ufeff") if old is not None else None
        before = (old or "").splitlines()
        added: dict[int, str] = {}
        unchanged = _only_renames(old or "", new)
        for code in difflib.SequenceMatcher(None, before, new.splitlines(), autojunk=False).get_opcodes():
            tag, i1, i2, j1, j2 = code
            if tag != "equal" and not unchanged(code):
                added.update(dict.fromkeys(range(j1 + 1, j2 + 1), "\n".join(before[i1:i2])))
        fresh = _undo_pieces(path, old, new) if old is not None else []
        fresh += _drop_pieces(path, new, added)
        _identify(new, fresh)
        found += fresh
    unique: dict[str, Piece] = {}
    for item in found:
        unique.setdefault(item.path + "\0" + item.mutated, item)
    # behaviour that existed on the base and was removed or altered first, then named effects, then the rest
    return sorted(unique.values(), key=lambda item: (not item.removed, item.category == LOGIC, item.kind == "drop"))


# ---------------------------------------------------------------------------- running tests without a piece

class _Copies:
    """A few scratch copies of the current tree, reused between runs. Ignored files are not copied.

    Every run starts from the same files: what a test creates, changes or deletes in its copy is put back.
    """

    def __init__(self, project: Path, components: set[str], count: int) -> None:
        self.project = project
        self.scratch = Path(tempfile.mkdtemp(prefix="hipson-gaps-")).resolve()
        self.free: SimpleQueue[Path] = SimpleQueue()
        self.files: dict[Path, dict[str, tuple[int, int]]] = {}
        self.memory = 0
        try:
            names = [name for name in list_files(project)[0]
                     if (project / name).is_file() and not (project / name).is_symlink()]
            if len(names) > MAX_COPY_FILES:
                raise RuntimeError(f"{len(names)} files are too many to copy")
            for index in range(count):
                tree = self.scratch / str(index) / "tree"
                tree.mkdir(parents=True)
                self.files[tree] = {name: self._copy(tree, name) for name in names}
                regression.link_environments(project, tree, components)
                self.free.put(tree)
        except BaseException:
            self.close()
            raise

    def _copy(self, tree: Path, name: str) -> tuple[int, int]:
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.project / name, target)
        found = target.stat()
        return found.st_mtime_ns, found.st_size

    def _restore(self, tree: Path) -> None:
        known, seen = self.files[tree], set()
        for folder, folders, names in os.walk(tree):  # links are listed, not followed
            folders[:] = [name for name in folders if not os.path.islink(os.path.join(folder, name))]
            for name in names:
                path = Path(folder) / name
                relative = path.relative_to(tree).as_posix()
                found = path.lstat()
                if relative not in known:
                    path.unlink()
                elif known[relative] == (found.st_mtime_ns, found.st_size):
                    seen.add(relative)
        for name in known.keys() - seen:
            known[name] = self._copy(tree, name)

    def run(self, component: Component, tests: list[str], change: tuple[str, str] | None,
            timeout: float, *, first_failure: bool = True) -> regression.Run:
        tree = self.free.get()
        try:
            if change is not None:
                (tree / change[0]).write_bytes(change[1].encode())
            argv, env = regression.command(component, self.project, tree, tests)
            argv.insert(argv.index("pytest") + 1, "-x" if first_failure else "--maxfail=0")
            env["HYPOTHESIS_STORAGE_DIRECTORY"] = str(tree.parent / "hypothesis")
            if self.memory:
                env["HIPSON_PROBE_MEMORY"] = str(self.memory)
            return regression.run(argv, tree / component.root, env, timeout=timeout)
        finally:
            shutil.rmtree(tree.parent / "hypothesis", ignore_errors=True)
            self._restore(tree)
            self.free.put(tree)

    def close(self) -> None:
        shutil.rmtree(self.scratch, ignore_errors=True)


def _only_timing(run: regression.Run) -> bool:
    failed = re.findall(r"^FAILED \S+.*$", run.output, re.MULTILINE)
    return bool(failed) and all(re.search(r"DeadlineExceeded|\bFlaky", line) for line in failed)


def _affected(project: Path, profile: Profile, path: str, changed: list[str]) -> list[str]:
    tests = codeintel.python_impact(project, profile, [path])["affected_tests"]
    return sorted(tests, key=lambda test: (test not in changed, test))  # tests of this change notice first


def _owner(profile: Profile, path: str) -> Component | None:
    component = regression.component_for(path, profile.components)
    return component if component is not None and component.ecosystem == "python" else None


def find(project: Path, base: str = "HEAD", *, budget: float = 90, limit: int = MAX_PIECES,
         skip: set[str] | None = None) -> dict[str, Any]:
    """Undo each piece of the change in a copy and report the ones the affected tests do not notice."""
    project = project.resolve()
    started = time.monotonic()
    resolved = gitutil.resolve_ref(project, base)
    if resolved is None:
        return _report(Status.NOT_APPLICABLE if base == "HEAD" else Status.INCONCLUSIVE, gitutil.unknown_base(base),
                       base, [], started)
    if refused := regression.foreign_base(project, resolved):
        return _report(Status.INCONCLUSIVE, refused, base, [], started)
    changed = gitutil.changed_files(project, resolved)
    found = [item for item in pieces(project, resolved, changed) if item.id not in (skip or set())]
    if not found:
        return _report(Status.NOT_APPLICABLE, "the change alters no Python behaviour that can be undone piece by piece",
                       resolved, [], started)
    profile = detect(project)
    jobs: list[tuple[Piece, Component, list[str]]] = []
    for item in found[:limit]:
        component = _owner(profile, item.path)
        if component is None or not component.tools.get("pytest"):
            item.detail = "no pytest component owns this file"
            continue
        item.tests = _affected(project, profile, item.path, changed)
        if not item.tests:
            item.verdict, item.detail = "no-tests", "no test file imports this module"
            continue
        prefix = "" if component.root == "." else component.root + "/"
        jobs.append((item, component, [f"{prefix}{test.removeprefix(prefix)}" for test in item.tests]))
    problem = ""
    if jobs:
        problem = _run_jobs(project, jobs, started + budget)
    report = _report(*_summarize(found, limit, problem), resolved, found[:limit], started)
    _remember(project, resolved, found)
    return report


def _run_jobs(project: Path, jobs: list[tuple[Piece, Component, list[str]]], deadline: float) -> str:
    components = {component.root: component for _, component, _ in jobs}
    workers = max(1, min(6, (os.cpu_count() or 2) // 2, len(jobs)))
    try:
        copies = _Copies(project, set(components), workers)
    except (OSError, RuntimeError) as exc:
        return f"the tree could not be copied: {exc}"
    try:
        copies.memory = min(MAX_MEMORY, 3 * MAX_MEMORY // workers)
        foreign: list[str] = []
        failing: dict[str, list[tuple[Piece, str]]] = {root: [] for root in components}

        usual: dict[tuple[str, ...], float] = {}  # seconds in an unchanged copy; inf if the tests do not pass there

        def attempt(item: Piece, component: Component, tests: list[str]) -> tuple[regression.Run, bool]:
            """The run without the piece, and whether it hangs: undoing the line that ends a loop never finishes."""
            key, change = (component.root, *tests), (item.path, item.mutated)
            for _ in range(2):
                known = usual.get(key, 0.0)
                left, limit = max(1.0, deadline - time.monotonic()), max(HANG_SECONDS, 5 * known if isfinite(known) else 0)
                run = copies.run(component, tests, change, min(left, limit))
                if run.timed_out and left > limit:
                    if key not in usual:
                        begun = time.monotonic()
                        control = copies.run(component, tests, None, max(1.0, deadline - begun))
                        usual[key] = time.monotonic() - begun if control.code == 0 else float("inf")
                    if 5 * usual[key] <= limit or not isfinite(usual[key]):
                        return run, isfinite(usual[key])
                elif not run.code or not _only_timing(run):  # a slow moment is not a test that notices the change
                    break
            return run, False

        def judge(job: tuple[Piece, Component, list[str]]) -> None:
            item, component, tests = job
            if deadline - time.monotonic() <= 1:
                item.detail = "no time left"
                return
            used = tests[:1]  # the likeliest file first: most pieces are noticed there
            run, hangs = attempt(item, component, used)
            if run.code in (0, 5) and tests[1:]:
                passed, used = run.passed, tests[1:]
                run, hangs = attempt(item, component, used)
                run.passed = passed + run.passed
            if hangs:
                item.verdict, item.detail = "noticed", "its tests do not finish without it"
            elif run.foreign:
                item.detail = "its tests ran the current code, not the copy"
                foreign.append(run.foreign)
            elif run.code == 0:
                item.verdict = "unnoticed"
                item.detail = f"without it {len(run.passed)} test(s) in {len(tests)} file(s) still pass"
            elif run.code is None:
                item.detail = "the tests did not finish" if run.timed_out else "no test runner"
            elif _only_timing(run):
                item.detail = "only a time limit or an unstable test failed without it"
            elif regression.interface_only(run):
                item.verdict, item.detail = "dependent", "the rest of the change needs it, so it cannot be judged alone"
            elif not run.failed and copies.run(component, used, None, max(1.0, deadline - time.monotonic())).code != 0:
                item.detail = "its tests do not pass in an unchanged copy either"  # a crash names no test
            else:
                root = copies.scratch / "0" / "tree" / component.root
                node = next((name for name in run.failed if regression.is_node(name, root)), used[0])
                item.verdict, item.detail = "noticed", f"{node} fails without it"
                failing[component.root].append((item, node))

        runner.parallel(judge, jobs, workers)
        broken = ""
        for root, noticed in failing.items():  # a test that also fails in an unchanged copy noticed nothing
            if not noticed:
                continue
            nodes = sorted({node for _, node in noticed})
            for chosen in (sorted({node.split("::", 1)[0] for node in nodes}), nodes):  # whole files like the trials did
                control = copies.run(components[root], chosen, None, max(5.0, deadline - time.monotonic()), first_failure=False)
                if not control.timed_out:
                    break
            if control.code == 0:
                continue
            for item, node in noticed:
                if not control.failed or node in control.failed:
                    item.verdict, item.detail = "not-run", f"{node} does not pass in an unchanged copy of the tree"
                    broken = node
        if foreign:
            return f"the tests import {foreign[0]} (outside the copy)"
        if broken:
            return f"{broken} does not pass in an unchanged copy of the tree"
        return ""
    finally:
        copies.close()


def _summarize(found: list[Piece], limit: int, problem: str) -> tuple[Status, str]:
    missed = unnoticed({"pieces": [item.public() for item in found]})
    noticed = sum(item.verdict == "noticed" for item in found)
    unjudged = sum(item.verdict in ("dependent", "not-run") for item in found)
    beyond = max(len(found) - limit, 0)
    tail = f"{noticed} noticed" + (f", {unjudged - beyond} not judged" if unjudged > beyond else "") + (
        f", {beyond} not run: only {limit} pieces are tried at a time" if beyond else "") + (f"; {problem}" if problem else "")
    if missed:
        return Status.INCONCLUSIVE, f"no test notices {len(missed)} of {len(found)} pieces of this change ({tail})"
    if noticed and not problem and all(item.verdict != "not-run" for item in found):
        return Status.PASSED, f"the tests notice every piece that can be judged alone ({tail})"
    return Status.INCONCLUSIVE, f"the change could not be judged ({tail})"


def _report(status: Status, summary: str, base: str, found: list[Piece], started: float) -> dict[str, Any]:
    return {"schema": SCHEMA, "status": status.value, "summary": summary, "base": base,
            "pieces": [item.public() for item in found], "duration_ms": int((time.monotonic() - started) * 1000)}


def _line_marks(lines: list[str]) -> list[str]:
    return [hashlib.sha256(line.strip().encode("utf-8", "replace")).hexdigest()[:12] for line in lines if line.strip()]


def _is_gone(source: str | None, stored: dict[str, Any]) -> bool:
    """Whether a listed piece has left the file: its lines are not there any more, or those it replaced are back."""
    if source is None:
        return True
    now = set(_line_marks(source.splitlines()))
    added, removed = set(stored.get("added", [])), set(stored.get("removed", []))
    return bool(added - now) or bool(removed and removed <= now)


def _remember(project: Path, base: str, found: list[Piece]) -> None:
    """Keep which file each id stood for, so `--gap ID` can still answer once that piece is gone. No source text."""
    path = gitutil.state_dir(project) / STATE_FILE
    data = {"schema": SCHEMA, "base": base, "pieces": {
        item.id: {"path": item.path, "line": item.line, "category": item.category, "kind": item.kind,
                  "content": item.content, "twins": item.twins, "added": _line_marks(item.added),
                  "removed": _line_marks(item.removed)} for item in found}}
    try:
        gitutil.write_atomic(path, json.dumps(data))
    except OSError:
        pass


def unnoticed(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Pieces no test notices, without statements that lie inside a larger unnoticed block."""
    chosen = [item for item in report["pieces"] if item["verdict"] in ("unnoticed", "no-tests")]
    blocks = [item for item in chosen if item["kind"] == "undo"]
    return [item for item in chosen if item["kind"] == "undo" or not any(
        block["path"] == item["path"] and block["line"] <= item["line"] < block["line"] + block["size"] for block in blocks)]


def render(report: dict[str, Any], command: str = "hipson", *, limit: int = 5) -> str:
    lines = []
    chosen = unnoticed(report)
    for item in chosen[:limit]:
        what = "added check or effect" if item["kind"] == "drop" else "changed behaviour"
        lines.append(f"  {item['id']} [{item['category']}] {item['path']}:{item['line']} {what}: {item['detail']}")
        lines += [f"      - {line.strip()[:140]}" for line in item["removed"][:4]]
        lines += [f"      + {line.strip()[:140]}" for line in item["added"][:4]]
    if len(chosen) > limit:
        lines.append(f"  ... {len(chosen) - limit} more")
    if chosen:
        lines.append("  This says something about the tests, not that the code is wrong. If the behaviour is intended, add a "
                     "focused test; if not, undo it.")
        lines.append(f"  Check a test with: {command} prove --gap {chosen[0]['id']} TEST_FILE[::TEST]")
    return "\n".join(lines)


# ---------------------------------------------------------------------------- does this test close the gap?

def prove_gap(project: Path, gap: str, tests: list[str], base: str = "HEAD", *, timeout: float = 600) -> dict[str, Any]:
    """Run `tests` with and without one piece of the change.

    Unless another base is named, the change is the one that listed the piece: committing it does not remove it.
    """
    project = project.resolve()

    def result(status: Status, verdict: str, summary: str, **extra: Any) -> dict[str, Any]:
        return {"schema": SCHEMA, "gap": gap, "status": status.value, "verdict": verdict, "summary": summary,
                "tests": tests, **extra}

    try:
        listed = json.loads((gitutil.state_dir(project) / STATE_FILE).read_text(encoding="utf-8"))
        stored = listed["pieces"].get(gap)
        if stored and base == "HEAD" and gitutil.resolve_ref(project, str(listed["base"])):
            base = str(listed["base"])
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        stored = None
    resolved = gitutil.resolve_ref(project, base)
    if resolved is None and base != "HEAD":
        return result(Status.INCONCLUSIVE, "not-run", gitutil.unknown_base(base))
    if resolved and (refused := regression.foreign_base(project, resolved)):
        return result(Status.INCONCLUSIVE, "not-run", refused)
    changed = gitutil.changed_files(project, resolved) if resolved else []
    current = pieces(project, resolved, changed) if resolved else []
    live = next((item for item in current if item.id == gap), None)
    if live is None and stored:  # the code around it changed, or it is really gone
        alike = [item for item in current if item.content == stored.get("content")]
        if len(alike) >= stored.get("twins", 1) == 1:
            live = alike[0]
        elif alike:
            return result(Status.INCONCLUSIVE, "unknown", f"{len(alike)} like {gap} remain in {alike[0].path}, but it cannot be "
                                                          "told whether this one does; list them again with --gaps")
        elif not _is_gone(gitutil.read_text(project, stored["path"]), stored):
            return result(Status.INCONCLUSIVE, "unknown", f"the code around {gap} in {stored['path']} changed; list the pieces "
                                                          "again with --gaps")
    path = live.path if live else (stored or {}).get("path", "")
    if not path:
        return result(Status.NOT_APPLICABLE, "unknown", f"no piece {gap}; list them with `hipson prove --gaps`")
    if not tests:
        tests = [item for item in changed if is_test_path(item) and (project / item).is_file()
                 and PurePosixPath(item).name not in ("conftest.py", "__init__.py")]
    missing = [item for item in tests if not (project / item.split("::", 1)[0]).is_file()]
    if missing or not tests:
        return result(Status.INCONCLUSIVE, "no-test", f"{missing[0]}: no such test file" if missing else "name a test file")
    profile = detect(project)
    component = _owner(profile, tests[0])
    if component is None:
        return result(Status.INCONCLUSIVE, "no-test", f"{tests[0]} belongs to no Python component")
    try:
        copies = _Copies(project, {component.root}, 1)
    except (OSError, RuntimeError) as exc:
        return result(Status.INCONCLUSIVE, "not-run", f"the tree could not be copied: {exc}")
    try:
        copies.memory = MAX_MEMORY
        begun = time.monotonic()
        now = copies.run(component, tests, None, timeout, first_failure=False)
        limit = min(timeout, max(HANG_SECONDS, 5 * (time.monotonic() - begun)))
        without = copies.run(component, tests, (live.path, live.mutated), limit, first_failure=False) if live else None
    finally:
        copies.close()
    evidence = {"failed_now": now.failed[:10], "failed_without": without.failed[:10] if without else [],
                "example": _example(now if now.code else without)}
    if now.foreign or (without is not None and without.foreign):
        return result(Status.INCONCLUSIVE, "not-run", f"the test imports {now.foreign} (outside the copy)", **evidence)
    if now.code == 0 and without is not None and without.timed_out and limit < timeout:
        return result(Status.PASSED, "covered", "the test passes now and does not finish without this piece", **evidence)
    if now.code is None or (without is not None and without.code is None):
        return result(Status.INCONCLUSIVE, "not-run", "the tests did not finish", **evidence)
    if now.code and ("MemoryError" in now.output or not 0 < now.code < 6):
        return result(Status.INCONCLUSIVE, "not-run", "the tests did not run to the end with the memory a trial gets "
                      f"({MAX_MEMORY // 2 ** 30} GB)", **evidence)
    if without is None:
        if now.code == 0:
            return result(Status.PASSED, "resolved", f"{path} no longer contains this piece and the test passes", **evidence)
        return result(Status.FAILED, "current-fails", f"{path} no longer contains this piece, but the test fails", **evidence)
    if now.code == 0 and without.code == 0:
        return result(Status.FAILED, "not-detected", "the test passes with and without this piece, so it does not check it",
                      **evidence)
    if now.code == 0:
        if regression.interface_only(without):
            return result(Status.INCONCLUSIVE, "interface", "without this piece the test cannot run at all", **evidence)
        return result(Status.PASSED, "covered", "the test passes now and fails without this piece: it is verified", **evidence)
    if regression.interface_only(now):
        return result(Status.INCONCLUSIVE, "interface", "the test does not reach an assertion on the current tree", **evidence)
    if without.code == 0:
        return result(Status.FAILED, "regression", "the test fails now and passes without this piece: if the test states what "
                                                   "you want, this piece breaks it", **evidence)
    return result(Status.FAILED, "current-fails", "the test fails with and without this piece", **evidence)


def _example(run: regression.Run | None) -> str:
    found = parsers.hypothesis_examples(run.output) if run is not None else []
    return redact_text(found[0])[:400] if found else ""
