"""Code intelligence that native agent tools do not already provide.

Deliberately NOT here: go-to-definition, find-references, hover, rename, diagnostics. Claude Code's LSP
plugins (pyright, typescript, rust-analyzer) and Serena's MCP tools do those type-resolved and better;
Hipson only points to them. What Hipson adds:

- structural search and dry-run-first rewrite through ast-grep (syntax-aware, language-agnostic);
- change impact for Python: changed symbols from the diff, a module import graph, the modules and the test
  files that (transitively) import what changed — pytest has no `--findRelatedTests`, so fast checks need it;
- a textual reference lookup (`git grep -w`), labelled as such, for when no language server is running.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from hipson.checks import gitutil, toolchain
from hipson.checks.profile import Profile, is_test_path

AST_GREP_NAMES = ("ast-grep", "sg")
AST_GREP_FIX = "install ast-grep: `uv tool install ast-grep-cli`, `pip install ast-grep-cli` or `npm i -g @ast-grep/cli`"
MAX_MATCHES = 200


class Unavailable(RuntimeError):
    def __init__(self, message: str, fix: str) -> None:
        super().__init__(message)
        self.fix = fix


def ast_grep(project: Path) -> str:
    for name in AST_GREP_NAMES:
        found = toolchain.find_executable(name, project)
        if found and (name != "sg" or "ast-grep" in toolchain.tool_version(found).lower()):
            return found
    # hooks and MCP start `<python> -m hipson`: the copy installed with Hipson is then beside that interpreter, not on PATH
    beside = shutil.which("ast-grep", path=str(Path(sys.executable).parent))
    if beside:
        return beside
    raise Unavailable("ast-grep is not installed", AST_GREP_FIX)


def _stream(project: Path, argv: list[str], timeout: int = 120) -> list[dict[str, Any]]:
    completed = subprocess.run(argv, cwd=project, capture_output=True, timeout=timeout)
    if completed.returncode not in (0, 1):
        raise RuntimeError(completed.stderr.decode("utf-8", "replace").strip()[:500] or "ast-grep failed")
    items = []
    for line in completed.stdout.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line:
            items.append(json.loads(line))
    return items


def _match(item: dict[str, Any]) -> dict[str, Any]:
    start = item.get("range", {}).get("start", {})
    found = {"path": item.get("file", ""), "line": int(start.get("line", 0)) + 1,
             "column": int(start.get("column", 0)) + 1, "text": str(item.get("lines") or item.get("text", "")).strip()[:300]}
    if "replacement" in item:
        found["replacement"] = str(item["replacement"])[:300]
    if item.get("metaVariables", {}).get("single"):
        found["captures"] = {name: value.get("text", "") for name, value in item["metaVariables"]["single"].items()}
    return found


def search(project: Path, pattern: str, *, lang: str | None = None, paths: list[str] | None = None,
           limit: int = MAX_MATCHES) -> dict[str, Any]:
    argv = [ast_grep(project), "run", "--pattern", pattern, "--json=stream"]
    if lang:
        argv += ["--lang", lang]
    argv += paths or ["."]
    matches = [_match(item) for item in _stream(project, argv)]
    return {"tool": "ast-grep", "pattern": pattern, "lang": lang, "count": len(matches), "matches": matches[:limit],
            "truncated": len(matches) > limit}


def rewrite(project: Path, pattern: str, replacement: str, *, lang: str | None = None,
            paths: list[str] | None = None, apply: bool = False) -> dict[str, Any]:
    """Preview (default) or apply a structural rewrite. Applying needs `apply=True`; files are rewritten by
    ast-grep in place, so the caller should check the result (`hipson check`)."""
    argv = [ast_grep(project), "run", "--pattern", pattern, "--rewrite", replacement, "--json=stream"]
    if lang:
        argv += ["--lang", lang]
    argv += paths or ["."]
    preview = [_match(item) for item in _stream(project, argv)]
    files = sorted({item["path"] for item in preview})
    result: dict[str, Any] = {"tool": "ast-grep", "pattern": pattern, "rewrite": replacement, "lang": lang,
                              "count": len(preview), "files": files, "changes": preview[:MAX_MATCHES],
                              "applied": False}
    if apply and preview:
        apply_argv = [argv[0], "run", "--pattern", pattern, "--rewrite", replacement, "--update-all"]
        if lang:
            apply_argv += ["--lang", lang]
        apply_argv += paths or ["."]
        completed = subprocess.run(apply_argv, cwd=project, capture_output=True, timeout=300)
        if completed.returncode != 0:
            raise RuntimeError(completed.stderr.decode("utf-8", "replace").strip()[:500])
        result["applied"] = True
        result["next"] = "run `hipson check` to verify the rewritten code"
    return result


# ---------------------------------------------------------------- Python structure


@dataclass
class Symbol:
    name: str
    kind: str
    path: str
    line: int
    end_line: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def symbols(project: Path, path: str) -> list[Symbol]:
    try:
        tree = ast.parse((project / path).read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return []
    found: list[Symbol] = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(child, ast.ClassDef) else "method" if prefix else "function"
                found.append(Symbol(prefix + child.name, kind, path, child.lineno, child.end_lineno or child.lineno))
                if isinstance(child, ast.ClassDef):
                    visit(child, f"{prefix}{child.name}.")
    visit(tree, "")
    return found


def changed_lines(project: Path, base: str) -> dict[str, set[int]]:
    """New-side line numbers touched by the change (pure deletions mark the line where they happened)."""
    lines: dict[str, set[int]] = {}
    current = ""
    for raw in gitutil.diff_text(project, base, context=0).splitlines():
        if raw.startswith("+++ "):
            name = raw[4:].strip()
            current = name[2:] if name.startswith("b/") else ""
        elif raw.startswith("@@") and current:
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", raw)
            if match:
                start, count = int(match.group(1)), int(match.group(2) or "1")
                lines.setdefault(current, set()).update(range(start, start + max(count, 1)))
    return lines


def changed_symbols(project: Path, base: str) -> list[dict[str, Any]]:
    found = []
    for path, numbers in sorted(changed_lines(project, base).items()):
        if not path.endswith(".py") or not (project / path).is_file():
            continue
        innermost: dict[int, Symbol] = {}
        for symbol in symbols(project, path):
            for number in numbers:
                if symbol.line <= number <= symbol.end_line:
                    current = innermost.get(number)
                    if current is None or symbol.line >= current.line:
                        innermost[number] = symbol
        for symbol in {item.name: item for item in innermost.values()}.values():
            found.append(symbol.to_dict())
        if numbers and not innermost:
            found.append({"name": "<module>", "kind": "module", "path": path, "line": min(numbers),
                          "end_line": max(numbers)})
    return found


# ---------------------------------------------------------------- Python import graph


def _module_name(path: str, root: str) -> str:
    relative = PurePosixPath(path) if root == "." else PurePosixPath(path).relative_to(root)
    parts = list(relative.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


@lru_cache(maxsize=4)
def _graph_cached(project: str, files: tuple[str, ...], root: str, stamp: str) -> dict[str, Any]:
    base = Path(project)
    modules = {_module_name(path, root): path for path in files}
    imports: dict[str, set[str]] = {}
    for module, path in modules.items():
        try:
            tree = ast.parse((base / path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        package = module if path.endswith("__init__.py") else module.rpartition(".")[0]
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    anchor = package.split(".") if package else []
                    anchor = anchor[: len(anchor) - (node.level - 1)] if node.level > 1 else anchor
                    stem = ".".join([*anchor, node.module] if node.module else anchor)
                else:
                    stem = node.module or ""
                targets.add(stem)
                targets.update(f"{stem}.{alias.name}" if stem else alias.name for alias in node.names)
        resolved = set()
        for target in targets:
            while target and target not in modules:
                target = target.rpartition(".")[0]
            if target and target != module:
                resolved.add(target)
        imports[module] = resolved
    return {"modules": modules, "imports": {key: sorted(value) for key, value in imports.items()}}


def import_graph(project: Path, profile: Profile, root: str = ".") -> dict[str, Any]:
    files = tuple(sorted(path for path in profile.files.get("python", [])
                         if root == "." or path.startswith(root + "/")))
    stamp = gitutil.fingerprint(project) if gitutil.git_root(project) else str(len(files))
    return _graph_cached(str(project), files, root, stamp)


def dependents(graph: dict[str, Any], changed_modules: set[str]) -> set[str]:
    reverse: dict[str, set[str]] = {}
    for module, targets in graph["imports"].items():
        for target in targets:
            reverse.setdefault(target, set()).add(module)
    seen = set(changed_modules)
    queue = deque(changed_modules)
    while queue:
        for parent in reverse.get(queue.popleft(), ()):
            if parent not in seen:
                seen.add(parent)
                queue.append(parent)
    return seen - changed_modules


def python_impact(project: Path, profile: Profile, changed: list[str]) -> dict[str, Any]:
    """Modules and test files that import the changed Python files, transitively."""
    affected_tests: list[str] = []
    dependent_files: list[str] = []
    for component in profile.components:
        if component.ecosystem != "python":
            continue
        root = component.root
        owned = [path for path in changed if path.endswith(".py") and (root == "." or path.startswith(root + "/"))]
        if not owned:
            continue
        graph = import_graph(project, profile, root)
        modules = graph["modules"]
        changed_modules = {_module_name(path, root) for path in owned if _module_name(path, root) in modules}
        for module in sorted(dependents(graph, changed_modules) | changed_modules):
            path = modules[module]
            if is_test_path(path) and PurePosixPath(path).name.startswith("test_") or path.endswith("_test.py"):
                if path not in affected_tests:
                    affected_tests.append(path)
            elif module not in changed_modules:
                dependent_files.append(path)
    return {"affected_tests": affected_tests, "dependents": dependent_files[:200],
            "method": "static Python import graph (dynamic imports and plugins are not seen)"}


def references(project: Path, name: str, *, limit: int = 100) -> dict[str, Any]:
    """Textual whole-word occurrences tracked by git. Not type-resolved: same-named symbols are conflated."""
    completed = gitutil.run_git(project, "grep", "-n", "-I", "-w", "--untracked", "-e", name)
    found = []
    for line in completed.stdout.decode("utf-8", "replace").splitlines()[: limit * 2]:
        path, _, rest = line.partition(":")
        number, _, text = rest.partition(":")
        if number.isdigit():
            found.append({"path": path, "line": int(number), "text": text.strip()[:200]})
    return {"name": name, "method": "git grep -w (textual; use the LSP find-references tool for exact results)",
            "count": len(found), "matches": found[:limit]}


def impact(project: Path, profile: Profile, base: str = "HEAD", files: list[str] | None = None) -> dict[str, Any]:
    changed = files if files else gitutil.changed_files(project, base)
    symbols_changed = changed_symbols(project, base) if not files else []
    result = python_impact(project, profile, changed)
    result["changed"] = changed[:200]
    result["changed_symbols"] = symbols_changed[:100]
    names = sorted({item["name"].rsplit(".", 1)[-1] for item in symbols_changed if item["kind"] != "module"})[:10]
    result["textual_references"] = {name: references(project, name, limit=20)["matches"] for name in names}
    return result
