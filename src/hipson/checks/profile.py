"""Project detection: languages, components and the verification tools a project already uses.

Detection reads manifests and configuration only (plus bounded greps of test files), never imports or
executes project code, and starts no subprocess except `git ls-files`. It is meant to run on every check.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from hipson.checks import gitutil

MAX_FILES = 60_000
MAX_GREP_FILES = 400
MAX_GREP_BYTES = 256 * 1024
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build", ".mypy_cache",
             ".ruff_cache", ".pytest_cache", ".hypothesis", ".tox", ".next", "coverage", ".cache"}

LANGUAGE_BY_SUFFIX = {
    ".py": "python", ".pyi": "python",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".rs": "rust", ".go": "go", ".java": "java", ".kt": "kotlin", ".cs": "csharp", ".rb": "ruby",
    ".php": "php", ".swift": "swift", ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".lua": "lua",
    ".sql": "sql", ".qnt": "quint", ".tla": "tla",
}
MANIFESTS = {"pyproject.toml": "python", "setup.py": "python", "setup.cfg": "python", "package.json": "node",
             "Cargo.toml": "rust", "go.mod": "go"}
OPENAPI_NAME = re.compile(r"(^|/)(openapi|swagger)[^/]*\.(json|ya?ml)$|\.openapi\.(json|ya?ml)$", re.IGNORECASE)
QUINT_VAL = re.compile(r"^\s*(?:pure\s+)?val\s+(\w+)\s*(?::[^=]*)?=", re.MULTILINE)
QUINT_RUN = re.compile(r"^\s*run\s+(\w+)\s*=", re.MULTILINE)
KANI_PROOF = re.compile(r"#\[kani::proof\]")
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$|\.(test|spec)\.[cm]?[jt]sx?$",
    re.IGNORECASE,
)


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH.search(path.replace("\\", "/")))


@dataclass
class Component:
    root: str
    ecosystem: str
    languages: dict[str, int] = field(default_factory=dict)
    tools: dict[str, Any] = field(default_factory=dict)


@dataclass
class Profile:
    project: str
    git: bool
    file_count: int
    truncated: bool
    languages: dict[str, int]
    components: list[Component]
    api: dict[str, Any]
    formal: dict[str, Any]
    database: dict[str, Any]
    agents: dict[str, bool]
    ci: list[str]
    config: dict[str, Any]
    warnings: list[str]
    files: dict[str, list[str]] = field(default_factory=dict, repr=False)  # by language; not serialized

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("files", None)
        return data

    def component(self, root: str) -> Component | None:
        return next((item for item in self.components if item.root == root), None)


def list_files(project: Path) -> tuple[list[str], bool, bool]:
    """Tracked plus untracked-not-ignored files (POSIX relative paths), whether git was used, and truncation."""
    said = ""
    try:
        completed = subprocess.run(
            ["git", "-C", str(project), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True, timeout=30,
        )
        if completed.returncode == 0:
            names = [name for name in completed.stdout.decode("utf-8", "surrogateescape").split("\0") if name]
            names = [name for name in names if not set(PurePosixPath(name).parts) & SKIP_DIRS]
            existing = [name for name in names if (project / name).is_file()]
            return existing[:MAX_FILES], True, len(existing) > MAX_FILES
        said = completed.stderr.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        said = f"{type(exc).__name__}: {exc}"
    if gitutil.git_root(project) is not None:
        raise gitutil.GitError(f"git could not list the files of the repository: {said[:300]}")
    found: list[str] = []
    for root, dirs, files in os.walk(project):
        dirs[:] = sorted(name for name in dirs if name not in SKIP_DIRS and not name.startswith("."))
        for name in sorted(files):
            found.append(Path(root, name).relative_to(project).as_posix())
            if len(found) > MAX_FILES:
                return found[:MAX_FILES], False, True
    return found, False, False


def _read_text(path: Path, limit: int = MAX_GREP_BYTES) -> str:
    try:
        with path.open("rb") as handle:
            return handle.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _dep_names(values: Any) -> set[str]:
    names: set[str] = set()
    if isinstance(values, dict):
        values = list(values.keys())
    if not isinstance(values, list):
        return names
    for value in values:
        if isinstance(value, str):
            match = _REQ_NAME.match(value)
            if match:
                names.add(match.group(1).lower().replace("_", "-"))
    return names


def _python_deps(root: Path, pyproject: dict[str, Any]) -> set[str]:
    deps: set[str] = set()
    project = pyproject.get("project", {})
    deps |= _dep_names(project.get("dependencies", []))
    for group in (project.get("optional-dependencies") or {}).values():
        deps |= _dep_names(group)
    for group in (pyproject.get("dependency-groups") or {}).values():
        deps |= _dep_names(group)
    poetry = pyproject.get("tool", {}).get("poetry", {})
    deps |= _dep_names(poetry.get("dependencies", {}))
    for group in (poetry.get("group") or {}).values():
        if isinstance(group, dict):
            deps |= _dep_names(group.get("dependencies", {}))
    for requirements in sorted(root.glob("requirements*.txt"))[:6]:
        deps |= _dep_names(_read_text(requirements).splitlines())
    return deps


def _grep_any(project: Path, paths: list[str], needles: tuple[str, ...]) -> dict[str, list[str]]:
    hits: dict[str, list[str]] = {needle: [] for needle in needles}
    for relative in paths[:MAX_GREP_FILES]:
        text = _read_text(project / relative)
        for needle in needles:
            # statement-level imports only, so an import inside a string or comment does not count
            if needle in text and len(hits[needle]) < 50 and (
                    not needle.startswith(("import ", "from ")) or re.search(rf"^[ \t]*{re.escape(needle)}\b", text,
                                                                           re.MULTILINE)):
                hits[needle].append(relative)
    return hits


def _is_fastapi_call(node: ast.AST | None) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "FastAPI") or (
        isinstance(func, ast.Attribute) and func.attr == "FastAPI")


def _asgi_targets(text: str) -> list[str]:
    """`var` for module-level `var = FastAPI(...)`; `factory()` for an argument-free app factory."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    targets: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and _is_fastapi_call(node.value):
            names = node.targets if isinstance(node, ast.Assign) else [node.target]
            targets.extend(name.id for name in names if isinstance(name, ast.Name))
        elif isinstance(node, ast.FunctionDef):
            arguments = node.args
            required = len(arguments.posonlyargs) + len(arguments.args) - len(arguments.defaults)
            required += sum(1 for default in arguments.kw_defaults if default is None)
            returns = ast.unparse(node.returns) if node.returns else ""
            builds = any(_is_fastapi_call(getattr(child, "value", None)) for child in ast.walk(node))
            if required == 0 and ("FastAPI" in returns or (builds and not returns)):
                targets.append(node.name + "()")
    return targets


def _python_component(project: Path, root: str, files: list[str]) -> dict[str, Any]:
    base = project / root
    pyproject = _toml(base / "pyproject.toml")
    tool = pyproject.get("tool", {})
    deps = _python_deps(base, pyproject)
    setup_cfg = _read_text(base / "setup.cfg")
    tox = _read_text(base / "tox.ini")
    py_files = [path for path in files if path.endswith(".py")]
    tests = [path for path in py_files if is_test_path(path)]
    raw = _grep_any(project, tests, ("import hypothesis", "from hypothesis", "import schemathesis",
                                     "from schemathesis", "crosshair"))
    grep = {
        "hypothesis": sorted(set(raw["import hypothesis"]) | set(raw["from hypothesis"])),
        "schemathesis": sorted(set(raw["import schemathesis"]) | set(raw["from schemathesis"])),
        "crosshair": raw["crosshair"],
    }
    tools: dict[str, Any] = {
        "runner": "uv" if (base / "uv.lock").exists() or (project / "uv.lock").exists() or "uv" in tool
        else "poetry" if (base / "poetry.lock").exists() else "venv" if (base / ".venv").exists() else "system",
        "venv": (base / ".venv").exists() or (project / ".venv").exists(),
        "test_files": len(tests),
    }
    if "pytest" in deps or "pytest" in tool or (base / "pytest.ini").exists() or (base / "conftest.py").exists() \
            or "[pytest]" in tox or "[tool:pytest]" in setup_cfg or tests:
        tools["pytest"] = True
    if "hypothesis" in deps or grep["hypothesis"]:
        tools["hypothesis"] = {"dependency": "hypothesis" in deps, "test_files": grep["hypothesis"][:20]}
    if "mypy" in tool or (base / "mypy.ini").exists() or (base / ".mypy.ini").exists() or "[mypy]" in setup_cfg:
        tools["mypy"] = True
    if "pyright" in tool or (base / "pyrightconfig.json").exists():
        tools["pyright"] = True
    if "basedpyright" in tool:
        tools["basedpyright"] = True
    if "ruff" in tool or (base / "ruff.toml").exists() or (base / ".ruff.toml").exists():
        tools["ruff"] = True
    for framework in ("fastapi", "django", "flask", "sqlalchemy", "alembic", "pydantic", "schemathesis", "crosshair-tool"):
        if framework in deps:
            tools.setdefault("frameworks", []).append(framework)
    if grep["schemathesis"]:
        tools["schemathesis_tests"] = grep["schemathesis"][:10]
    apps: list[str] = []
    for relative in [path for path in py_files if not is_test_path(path)][:MAX_GREP_FILES]:
        text = _read_text(project / relative)
        if "FastAPI(" not in text:
            continue
        module = PurePosixPath(relative).relative_to(root) if root != "." else PurePosixPath(relative)
        parts = list(module.with_suffix("").parts)
        if parts and parts[0] == "src":
            parts = parts[1:]
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        apps.extend(".".join(parts) + ":" + target for target in _asgi_targets(text))
    configured = (tool.get("hipson", {}).get("checks") or {}).get("asgi_app")
    if isinstance(configured, str) and configured:
        apps.insert(0, configured)
    if apps:
        tools["asgi_apps"] = apps[:5]
    custom = tool.get("hipson", {}).get("checks")
    if isinstance(custom, dict):
        tools["hipson_checks"] = custom
    if (base / "alembic.ini").exists():
        tools["alembic"] = True
    if (base / "manage.py").exists() and "django" in deps:
        tools["django_manage"] = True
    return tools


def _node_component(project: Path, root: str) -> dict[str, Any]:
    base = project / root
    package = _json(base / "package.json")
    raw_scripts = package.get("scripts")
    scripts: dict[str, Any] = raw_scripts if isinstance(raw_scripts, dict) else {}
    deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
    manager = ("pnpm" if (base / "pnpm-lock.yaml").exists() or (project / "pnpm-lock.yaml").exists()
               else "yarn" if (base / "yarn.lock").exists() or (project / "yarn.lock").exists()
               else "bun" if (base / "bun.lockb").exists() or (base / "bun.lock").exists()
               else "npm")
    tools: dict[str, Any] = {
        "package_manager": manager,
        "scripts": {name: str(value)[:200] for name, value in list(scripts.items())[:40]},
        "node_modules": (base / "node_modules").is_dir() or (project / "node_modules").is_dir(),
    }
    for name in ("typescript", "vitest", "jest", "mocha", "eslint", "@biomejs/biome", "fast-check", "zod",
                 "@playwright/test", "@fast-check/vitest", "@fast-check/jest", "openapi-typescript"):
        if name in deps:
            tools.setdefault("deps", []).append(name)
    tsconfig = sorted(path.name for path in base.glob("tsconfig*.json"))
    if tsconfig:
        tools["tsconfig"] = tsconfig
    return tools


def _rust_component(project: Path, root: str, files: list[str]) -> dict[str, Any]:
    base = project / root
    cargo = _toml(base / "Cargo.toml")
    deps = set((cargo.get("dependencies") or {}).keys()) | set((cargo.get("dev-dependencies") or {}).keys())
    rust_files = [path for path in files if path.endswith(".rs")]
    kani = _grep_any(project, rust_files, ("kani::proof",))["kani::proof"]
    tools: dict[str, Any] = {"workspace": "workspace" in cargo, "package": (cargo.get("package") or {}).get("name", "")}
    if kani:
        tools["kani_harness_files"] = kani[:20]
    for name in ("proptest", "quickcheck", "bolero"):
        if name in deps:
            tools.setdefault("deps", []).append(name)
    return tools


def _owner(path: str, roots: list[str]) -> str:
    best = "."
    for root in roots:
        if root == ".":
            continue
        if path == root or path.startswith(root + "/"):
            if len(root) > len(best) or best == ".":
                best = root
    return best


def detect(project: Path | str) -> Profile:
    project = Path(project).resolve()
    config = _hipson_config(project)
    files, git, truncated = list_files(project)
    excluded = [str(pattern) for pattern in config.get("exclude", []) if isinstance(pattern, str)]
    if excluded:
        files = [path for path in files if not any(PurePosixPath(path).match(pattern) or path.startswith(
            pattern.rstrip("*").rstrip("/") + "/") for pattern in excluded)]
    roots: set[str] = {str(PurePosixPath(path).parent) for path in files if PurePosixPath(path).name in MANIFESTS}
    languages: dict[str, int] = {}
    by_language: dict[str, list[str]] = {}
    per_component: dict[str, list[str]] = {root: [] for root in roots}
    per_component.setdefault(".", [])
    root_list = sorted(roots)
    for path in files:
        language = LANGUAGE_BY_SUFFIX.get(PurePosixPath(path).suffix.lower())
        if language:
            languages[language] = languages.get(language, 0) + 1
            by_language.setdefault(language, []).append(path)
        per_component.setdefault(_owner(path, root_list), []).append(path)
    components: list[Component] = []
    for root in sorted(roots):
        # A root with several manifests (pyproject.toml + package.json) yields one component per ecosystem.
        base = project / root
        ecosystems = [eco for name, eco in MANIFESTS.items() if (base / name).exists()]
        owned = per_component.get(root, [])
        langs: dict[str, int] = {}
        for path in owned:
            language = LANGUAGE_BY_SUFFIX.get(PurePosixPath(path).suffix.lower())
            if language:
                langs[language] = langs.get(language, 0) + 1
        for ecosystem in dict.fromkeys(ecosystems):
            if ecosystem == "python":
                tools = _python_component(project, root, owned)
            elif ecosystem == "node":
                tools = _node_component(project, root)
            elif ecosystem == "rust":
                tools = _rust_component(project, root, owned)
            else:
                tools = {}
            components.append(Component(root=root, ecosystem=ecosystem, languages=langs, tools=tools))
    api: dict[str, Any] = {"openapi": [path for path in files if OPENAPI_NAME.search(path)][:20]}
    schemas = [path for path in files if path.endswith(".schema.json")]
    if schemas:
        api["json_schemas"] = len(schemas)
    for suffix, key in ((".tsp", "typespec"), (".graphql", "graphql"), (".proto", "protobuf")):
        found = [path for path in files if path.endswith(suffix)]
        if found:
            api[key] = found[:10]
    formal: dict[str, Any] = {}
    quint_files = [path for path in files if path.endswith(".qnt")]
    if quint_files:
        specs = []
        for relative in quint_files[:30]:
            text = _read_text(project / relative)
            names = QUINT_VAL.findall(text)
            specs.append({
                "path": relative,
                "invariants": [name for name in names if "inv" in name.lower()][:20],
                "tests": [name for name in QUINT_RUN.findall(text) if name.endswith("Test")][:20],
            })
        formal["quint"] = specs
    tla = [path for path in files if path.endswith(".tla")]
    if tla:
        formal["tla"] = tla[:10]
    rust_kani = [comp.tools.get("kani_harness_files") for comp in components if comp.ecosystem == "rust"]
    if any(rust_kani):
        formal["kani"] = [path for group in rust_kani if group for path in group]
    database: dict[str, Any] = {}
    migrations = [path for path in files if re.search(r"(^|/)(migrations|alembic/versions)/[^/]+\.(sql|py)$", path)]
    if migrations:
        database["migrations"] = len(migrations)
    prisma = [path for path in files if path.endswith("schema.prisma")]
    if prisma:
        database["prisma"] = prisma[:3]
    sql = [path for path in files if path.endswith(".sql")]
    if sql:
        constraint_files = [path for path in sql[:MAX_GREP_FILES]
                            if re.search(r"\b(CHECK|UNIQUE|FOREIGN KEY|REFERENCES)\b", _read_text(project / path),
                                         re.IGNORECASE)]
        database["sql_files"] = len(sql)
        database["constraint_files"] = constraint_files[:10]
    agents = {
        "AGENTS.md": (project / "AGENTS.md").exists(),
        "CLAUDE.md": (project / "CLAUDE.md").exists(),
        ".mcp.json": (project / ".mcp.json").exists(),
        ".claude/settings.json": (project / ".claude" / "settings.json").exists(),
        ".claude/settings.local.json": (project / ".claude" / "settings.local.json").exists(),
        ".codex/config.toml": (project / ".codex" / "config.toml").exists(),
        ".agents/skills": (project / ".agents" / "skills").is_dir(),
        ".claude/skills": (project / ".claude" / "skills").is_dir(),
    }
    ci = [path for path in files if path.startswith(".github/workflows/")][:20]
    from hipson.checks.toolchain import path_warnings

    return Profile(
        project=str(project), git=git, file_count=len(files), truncated=truncated,
        languages=dict(sorted(languages.items(), key=lambda item: -item[1])),
        components=components, api=api, formal=formal, database=database, agents=agents, ci=ci,
        config=config, warnings=path_warnings(project), files=by_language,
    )


def _hipson_config(project: Path) -> dict[str, Any]:
    """`.hipson/checks.toml` (any ecosystem) merged over `[tool.hipson.checks]` in the root pyproject."""
    merged: dict[str, Any] = {}
    pyproject = _toml(project / "pyproject.toml").get("tool", {}).get("hipson", {}).get("checks")
    if isinstance(pyproject, dict):
        merged.update(pyproject)
    local = _toml(project / ".hipson" / "checks.toml")
    if local:
        merged.update(local)
    return merged
