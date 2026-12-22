"""Adaptive check selection from the project profile, the change and the requested depth.

Modes:
- fast: only components touched by the change; lint/types on the change, tests selected by impact
  (native related-test selection for vitest/jest, Hipson's import graph for pytest). Used by hooks.
- standard: touched components, full configured test suites, contract checks when API code changed.
- deep: everything applicable, including property-heavy API fuzzing, Quint models and Kani proofs.

Project conventions win: package scripts and `[tool.hipson.checks]` / `.hipson/checks.toml` overrides
replace built-in commands, and nothing is selected that the project does not already use.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from hipson.checks import gitutil, toolchain
from hipson.checks.model import CheckSpec
from hipson.checks.profile import Component, Profile, is_test_path

MODES = ("fast", "standard", "deep")
PY_SUFFIXES = (".py", ".pyi")
JS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
CONFIG_NAMES = {"pyproject.toml", "setup.cfg", "tox.ini", "mypy.ini", "ruff.toml", ".ruff.toml", "pytest.ini",
                "conftest.py", "package.json", "tsconfig.json", "Cargo.toml", "Cargo.lock", "go.mod"}


@dataclass
class Plan:
    mode: str
    base: str
    changed: list[str]
    checks: list[CheckSpec] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "base": self.base, "changed": self.changed[:200],
                "checks": [check.public() for check in self.checks], "notes": self.notes}


def _relative(path: str, root: str) -> str | None:
    if root == ".":
        return path
    prefix = root + "/"
    return path[len(prefix):] if path.startswith(prefix) else None


def _owned(changed: list[str], component: Component, components: list[Component]) -> list[str]:
    """Changed paths owned by this component (the deepest component root wins)."""
    roots = sorted({item.root for item in components}, key=len, reverse=True)
    owned: list[str] = []
    for path in changed:
        owner = next((root for root in roots if root != "." and (path == root or path.startswith(root + "/"))), ".")
        if owner == component.root:
            owned.append(path)
    return owned


_API_DOCUMENT = re.compile(  # or a part of one that is split over files
    r"""["'](?:openapi|swagger)["']\s*:\s*["']?\d|["']paths["']\s*:\s*\{\s*["']/|["']components["']\s*:\s*\{"""
    r"""|^\ufeff?(?:(?:openapi|swagger)\s*:\s*["']?\d|(?:paths|components)\s*:)""", re.MULTILINE)


def _is_contract(project: Path, base: str, path: str) -> bool:
    """An API document, now or at the base. Names and directories alone also fit generator settings and client packages."""
    if not path.lower().endswith((".json", ".yaml", ".yml")) or not re.search("openapi|swagger", path, re.IGNORECASE):
        return False
    return any(text and _API_DOCUMENT.search(text) for text in (gitutil.read_text(project, path), gitutil.show(project, base, path)))


def _contract_users(project: Path, contracts: list[str]) -> list[str]:
    """Files that name a changed API contract. A contract is often shared by components that do not contain it."""
    if not contracts:
        return []
    names = [part for path in contracts for part in ("-e", PurePosixPath(path).name)]
    found = gitutil.run_git(project, "grep", "-l", "-I", "-z", "-F", "--untracked", *names, "--", ".", ":(exclude)*.md")
    return [path for path in found.stdout.decode("utf-8", "surrogateescape").split("\0") if path and path not in contracts]


def _argv(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(part) for part in value]
    if isinstance(value, str):
        return shlex.split(value)
    return []


def _override(config: dict[str, Any], check_id: str) -> dict[str, Any]:
    overrides = config.get("override", {})
    value = overrides.get(check_id) if isinstance(overrides, dict) else None
    return value if isinstance(value, dict) else {}


def _apply_override(spec: CheckSpec, config: dict[str, Any], mode: str) -> CheckSpec | None:
    override = _override(config, spec.id)
    if not override:
        return spec
    if override.get("disabled"):
        return None
    modes = override.get("modes")
    if isinstance(modes, list) and mode not in modes:
        return spec  # the override does not apply in this mode; keep the built-in command
    argv = _argv(override.get("argv"))
    if argv:
        python = toolchain.python_for(Path(spec.cwd), Path(spec.cwd)) if "{python}" in argv else None
        spec.argv = [part for item in argv for part in (python or ["python3"] if item == "{python}" else [item])]
        spec.scope = []
        spec.reason += " (project override)"
        spec.unavailable = ""
    if isinstance(override.get("parser"), str):
        spec.parser = str(override["parser"])
    if isinstance(override.get("timeout"), int):
        spec.timeout = int(override["timeout"])
    return spec


def build_plan(profile: Profile, *, mode: str = "fast", base: str = "HEAD", changed: list[str] | None = None,
               impact: dict[str, Any] | None = None, only: set[str] | None = None,
               all_components: bool = False) -> Plan:
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}; use one of {', '.join(MODES)}")
    project = Path(profile.project)
    changed = list(changed or [])
    plan = Plan(mode=mode, base=base, changed=changed)
    config = profile.config
    whole = all_components or mode == "deep"
    if changed or mode != "fast":
        plan.checks.append(CheckSpec(
            id="integrity.guard", kind="integrity", tier=0, component=".", internal="integrity",
            reason="every change is screened for weakened tests, assertions, type checks and specifications",
        ))
    contracts = [path for path in changed if _is_contract(project, base, path)]
    users = _contract_users(project, contracts)
    plan.checks.extend(CheckSpec(
        id=f"api.openapi-diff:{path}", kind="contract", tier=1, component=".", cwd=str(project), internal="openapi-diff",
        scope=[path], reason="a committed OpenAPI document changed; breaking changes against the base are reported",
    ) for path in contracts)
    for component in profile.components:
        owned = _owned(changed, component, profile.components)
        if _owned(users, component, profile.components):
            owned += [path for path in contracts if path not in owned]
        if not whole and not owned:
            continue
        builder = {"python": _python_checks, "node": _node_checks, "rust": _rust_checks}.get(component.ecosystem)
        if builder is None:
            continue
        for built in builder(project, component, owned, mode, impact or {}, plan):
            spec = _apply_override(built, config, mode)
            if spec is not None:
                plan.checks.append(spec)
    plan.checks.extend(_quint_checks(project, profile, changed, mode, plan))
    plan.checks.extend(_custom_checks(config, mode, project))
    if only:
        plan.checks = [check for check in plan.checks if check.id in only or check.id.split(":")[0] in only]
    plan.checks.sort(key=lambda check: (check.tier, check.id))
    if not plan.checks:
        plan.notes.append("no applicable checks: the change touches no component with configured verification")
    elif not changed and not whole:
        plan.notes.append(f"no changed files against {base}: only the integrity guard applies; use --all or "
                          "--mode deep to run every component's checks")
    return plan


# ---------------------------------------------------------------------------- Python

def _python_checks(project: Path, component: Component, owned: list[str], mode: str, impact: dict[str, Any],
                   plan: Plan) -> list[CheckSpec]:
    tools = component.tools
    base = project / component.root
    cwd = str(base)
    py = toolchain.python_for(base, project)
    owned_py = [path for path in owned if path.endswith(PY_SUFFIXES) and (project / path).is_file()]
    contracts = {check.scope[0] for check in plan.checks if check.id.startswith("api.openapi-diff:")}
    config_changed = any(PurePosixPath(path).name in CONFIG_NAMES or path in contracts for path in owned)
    specs: list[CheckSpec] = []
    modules = ("pytest", "ruff", "mypy", "pyright", "hypothesis", "schemathesis")
    available = toolchain.python_modules(tuple(py), modules, cwd) if py else {}

    def tool_argv(name: str) -> list[str] | None:
        if py and available.get(name):
            return [*py, "-m", name]
        exe = toolchain.find_executable(name, base, project)
        return [exe] if exe else None

    def unavailable(spec: CheckSpec, name: str) -> CheckSpec:
        spec.unavailable = f"{name} is configured for this project but is not installed in its environment"
        spec.fix = (f"install the project's dev dependencies (e.g. `uv sync --all-extras` in {component.root})"
                    if tools.get("runner") == "uv" else f"install {name} into the project's virtualenv")
        return spec

    scope = [_relative(path, component.root) or path for path in owned_py]
    if tools.get("ruff") and (owned_py or config_changed or mode != "fast"):
        spec = CheckSpec(id="python.ruff", kind="lint", tier=1, component=component.root, cwd=cwd, tool="ruff",
                         parser="ruff", timeout=120, reason="ruff is configured in this project")
        argv = tool_argv("ruff")
        if argv:
            target = scope if mode == "fast" and scope and not config_changed else ["."]
            spec.argv = [*argv, "check", "--no-fix", "--output-format", "concise", *target]
            spec.scope = target
        specs.append(spec if argv else unavailable(spec, "ruff"))
    if tools.get("mypy") and (owned_py or config_changed or mode != "fast"):
        spec = CheckSpec(id="python.mypy", kind="types", tier=1, component=component.root, cwd=cwd, tool="mypy",
                         parser="mypy", timeout=300, reason="mypy is configured in this project")
        argv = tool_argv("mypy")
        if argv:
            spec.argv = [*argv, "--no-color-output", "--show-column-numbers"]
        specs.append(spec if argv else unavailable(spec, "mypy"))
    for checker in ("pyright", "basedpyright"):
        if tools.get(checker) and (owned_py or config_changed or mode != "fast"):
            spec = CheckSpec(id=f"python.{checker}", kind="types", tier=1, component=component.root, cwd=cwd,
                             tool=checker, parser="pyright", timeout=300, reason=f"{checker} is configured")
            argv = tool_argv(checker)
            if argv:
                spec.argv = [*argv, "--outputjson"]
            specs.append(spec if argv else unavailable(spec, checker))
    if tools.get("pytest"):
        specs.extend(_pytest_spec(project, component, owned_py, mode, impact, plan, tool_argv("pytest"), config_changed))
    apps = tools.get("asgi_apps") or []
    api_touched = any("api" in path.lower() or "route" in path.lower() or "openapi" in path.lower()
                      or any(app.split(":")[0].replace(".", "/") in path for app in apps) for path in owned)
    if apps and (mode == "deep" or api_touched):
        app = apps[0]
        committed_docs = _component_openapi(project, component)
        contract = str(project / committed_docs[0]) if len(committed_docs) == 1 else ""
        source = f"the committed {committed_docs[0]}" if contract else "the schema the app serves"
        spec = CheckSpec(id="python.schemathesis", kind="contract", tier=2, component=component.root, cwd=cwd,
                         tool="schemathesis", parser="pytest", internal="schemathesis", timeout=600,
                         scope=[app, contract, str(component.tools.get("hipson_checks", {}).get(
                             "schemathesis_checks", "default"))],
                         reason=f"ASGI app {app} is fuzzed in-process against {source} (no network, no server)")
        if not py or not available.get("schemathesis"):
            spec.unavailable = "schemathesis is not installed in the project environment"
            spec.fix = "add it as a dev dependency (e.g. `uv add --dev schemathesis`) to fuzz the API contract"
        else:
            spec.argv = [*py, "-m", "pytest"]
        specs.append(spec)
        if contract and mode != "fast" and not spec.unavailable:
            specs.append(replace(spec, id="python.schemathesis-rejects", internal="schemathesis-rejects",
                                 argv=list(spec.argv), env={}, scope=list(spec.scope),
                                 reason=f"input that {committed_docs[0]} forbids must not become accepted (compared with "
                                        "the base)"))
    if apps and py and (api_touched or mode == "deep"):
        committed = [path for path in _component_openapi(project, component) if path]
        if len(committed) == 1:
            specs.append(CheckSpec(
                id="api.openapi-drift", kind="contract", tier=1, component=component.root, cwd=cwd,
                internal="openapi-drift", argv=list(py), scope=[apps[0], committed[0]], timeout=120,
                reason=f"the schema generated by {apps[0]} must match the committed {committed[0]}",
            ))
    if mode == "deep" and tools.get("alembic") and py:
        specs.append(CheckSpec(id="db.alembic-check", kind="db", tier=2, component=component.root, cwd=cwd,
                               argv=[*py, "-m", "alembic", "check"], parser="alembic", timeout=180,
                               reason="alembic is configured; models must not drift from migrations"))
    if mode == "deep" and tools.get("django_manage") and py:
        specs.append(CheckSpec(id="db.django-migrations", kind="db", tier=2, component=component.root, cwd=cwd,
                               argv=[*py, "manage.py", "makemigrations", "--check", "--dry-run"], timeout=180,
                               reason="Django project; models must not drift from migrations"))
    if mode == "deep" and tools.get("pytest") and not tools.get("hypothesis"):
        plan.notes.append(f"{component.root}: no property-based tests (Hypothesis); consider them for pure logic, "
                          "parsers and state machines")
    return specs


def _component_openapi(project: Path, component: Component) -> list[str]:
    base = project / component.root
    found = []
    for pattern in ("openapi.json", "openapi.yaml", "openapi.yml", "docs/openapi.json", "api/openapi.json"):
        if (base / pattern).is_file():
            found.append((PurePosixPath(component.root) / pattern).as_posix() if component.root != "." else pattern)
    return found


def _pytest_spec(project: Path, component: Component, owned_py: list[str], mode: str, impact: dict[str, Any],
                 plan: Plan, argv: list[str] | None, config_changed: bool) -> list[CheckSpec]:
    tools = component.tools
    cwd = str(project / component.root)
    hypothesis = tools.get("hypothesis")
    note = ""
    if hypothesis:
        files = hypothesis.get("test_files", []) if isinstance(hypothesis, dict) else []
        note = f"includes property-based tests (Hypothesis) from {len(files)} file(s)" if files else ""
    spec = CheckSpec(id="python.pytest", kind="tests", tier=2, component=component.root, cwd=cwd, tool="pytest",
                     parser="pytest", timeout=1800, note=note,
                     reason="pytest test suite" + (" with Hypothesis property tests" if hypothesis else ""))
    if argv is None:
        spec.unavailable = "pytest is configured but not installed in the project environment"
        spec.fix = "install the project's dev dependencies"
        return [spec]
    base_args = [*argv, "-q", "--tb=short", "-rfE", "--color=no", "-p", "no:cacheprovider"]
    if mode != "fast" or config_changed:
        spec.argv = base_args
        return [spec]
    selected: list[str] = []
    for path in owned_py:
        relative = _relative(path, component.root)
        name = PurePosixPath(path).name
        if relative and (name.startswith("test_") or name.endswith("_test.py")):
            selected.append(relative)
    for path in impact.get("affected_tests", []):
        relative = _relative(path, component.root)
        if relative and relative not in selected and (project / path).is_file():
            selected.append(relative)
    if not selected:
        sources = [path for path in owned_py if not is_test_path(path)]
        if sources:
            spec.internal = "skip"
            spec.note = ("no test imports the changed modules (import-graph analysis); the full suite was not run "
                         "in fast mode — run `hipson check --mode standard` before declaring the work done")
            return [spec]
        return []
    spec.argv = [*base_args, *selected]
    spec.scope = selected
    spec.reason += f"; {len(selected)} test file(s) selected by change and import-graph impact"
    return [spec]


# ---------------------------------------------------------------------------- Node / TypeScript

def _node_checks(project: Path, component: Component, owned: list[str], mode: str, impact: dict[str, Any],
                 plan: Plan) -> list[CheckSpec]:
    tools = component.tools
    base = project / component.root
    cwd = str(base)
    manager = str(tools.get("package_manager", "npm"))
    scripts: dict[str, str] = tools.get("scripts", {})
    deps = set(tools.get("deps", []))
    pm = toolchain.find_executable(manager)
    owned_js = [path for path in owned if path.endswith(JS_SUFFIXES) and (project / path).is_file()]
    contracts = {check.scope[0] for check in plan.checks if check.id.startswith("api.openapi-diff:")}
    config_changed = any(PurePosixPath(path).name in CONFIG_NAMES or path in contracts for path in owned)
    specs: list[CheckSpec] = []
    missing_modules = not tools.get("node_modules")

    def guard(spec: CheckSpec, needs_pm: bool = True) -> CheckSpec:
        if needs_pm and not pm:
            spec.unavailable = f"{manager} is not installed"
            spec.fix = f"install {manager}"
        elif missing_modules:
            spec.unavailable = "dependencies are not installed (no node_modules)"
            spec.fix = f"run `{manager} install` in {component.root}"
        return spec

    touched = bool(owned_js) or config_changed or mode != "fast"
    type_script = next((name for name in ("typecheck", "type-check", "types", "check-types", "tsc") if name in scripts), "")
    if touched and type_script:
        specs.append(guard(CheckSpec(id="ts.typecheck", kind="types", tier=1, component=component.root, cwd=cwd,
                                     argv=[pm or manager, "run", type_script], parser="tsc", timeout=300,
                                     reason=f"package script `{type_script}`")))
    elif touched and "typescript" in deps and tools.get("tsconfig"):
        tsc = toolchain.find_executable("tsc", base, project)
        tsconfig = "tsconfig.json" if "tsconfig.json" in tools["tsconfig"] else tools["tsconfig"][0]
        spec = CheckSpec(id="ts.tsc", kind="types", tier=1, component=component.root, cwd=cwd,
                         argv=[tsc or "tsc", "--noEmit", "-p", tsconfig], parser="tsc", timeout=300,
                         reason="TypeScript project (tsc --noEmit)")
        specs.append(guard(spec, needs_pm=False) if tsc or missing_modules else _missing(spec, "tsc", manager, component))
    if touched and "lint" in scripts and mode != "fast":
        specs.append(guard(CheckSpec(id="js.lint", kind="lint", tier=1, component=component.root, cwd=cwd,
                                     argv=[pm or manager, "run", "lint"], parser="eslint", timeout=300,
                                     reason="package script `lint`")))
    if "test" in scripts and (owned or mode != "fast"):
        note = "includes property-based tests (fast-check)" if deps & {"fast-check", "@fast-check/vitest",
                                                                         "@fast-check/jest"} else ""
        spec = CheckSpec(id="js.test", kind="tests", tier=2, component=component.root, cwd=cwd, parser="jsunit",
                         timeout=1800, env={"CI": "1"}, note=note, reason="package script `test`")
        related = [_relative(path, component.root) or path for path in owned_js]
        if mode == "fast" and related and not config_changed and "vitest" in deps:
            vitest = toolchain.find_executable("vitest", base, project)
            spec.argv = [vitest or "vitest", "related", "--run", *related]
            spec.reason = "vitest related: tests that import the changed files (native impact selection)"
            spec.scope = related
        elif mode == "fast" and related and not config_changed and "jest" in deps:
            jest = toolchain.find_executable("jest", base, project)
            spec.argv = [jest or "jest", "--ci", "--findRelatedTests", *related]
            spec.reason = "jest --findRelatedTests (native impact selection)"
            spec.scope = related
        else:
            spec.argv = [pm or manager, "test"]
        specs.append(guard(spec, needs_pm=spec.argv[0] == (pm or manager)))
    return specs


def _missing(spec: CheckSpec, tool: str, manager: str, component: Component) -> CheckSpec:
    spec.unavailable = f"{tool} is not installed for this component"
    spec.fix = f"run `{manager} install` in {component.root}"
    return spec


# ---------------------------------------------------------------------------- Rust

def _rust_checks(project: Path, component: Component, owned: list[str], mode: str, impact: dict[str, Any],
                 plan: Plan) -> list[CheckSpec]:
    base = project / component.root
    cwd = str(base)
    cargo = toolchain.find_executable("cargo", base)
    owned_rs = [path for path in owned if path.endswith(".rs")]
    touched = bool(owned_rs) or any(PurePosixPath(path).name.startswith("Cargo.") for path in owned) or mode != "fast"
    specs: list[CheckSpec] = []
    if not touched:
        return specs

    def need_cargo(spec: CheckSpec) -> CheckSpec:
        if not cargo:
            spec.unavailable = "cargo is not installed"
            spec.fix = "install the Rust toolchain (rustup)"
        return spec

    specs.append(need_cargo(CheckSpec(id="rust.check", kind="build", tier=1, component=component.root, cwd=cwd,
                                      argv=[cargo or "cargo", "check", "--all-targets", "--message-format", "short"],
                                      parser="cargo", timeout=900, reason="Rust crate (cargo check)")))
    specs.append(need_cargo(CheckSpec(id="rust.test", kind="tests", tier=2, component=component.root, cwd=cwd,
                                      argv=[cargo or "cargo", "test"], parser="cargo-test", timeout=1800,
                                      reason="Rust tests (cargo test)")))
    harness_files = component.tools.get("kani_harness_files") or []
    touched_harness = any(path in harness_files for path in owned_rs)
    # proofs take minutes: never in fast mode (the Stop hook), in standard when a harness file changed, always in deep
    if harness_files and (mode == "deep" or (mode == "standard" and touched_harness)):
        kani = toolchain.find_executable("cargo-kani", base)
        spec = CheckSpec(id="rust.kani", kind="bounded-proof", tier=3, component=component.root, cwd=cwd,
                         argv=[cargo or "cargo", "kani"], parser="kani", timeout=3600,
                         reason=f"{len(harness_files)} file(s) with #[kani::proof] harnesses")
        if not kani or not cargo:
            spec.unavailable = "Kani (cargo-kani) is not installed"
            spec.fix = "cargo install --locked kani-verifier && cargo kani setup (Linux/WSL only)"
        else:
            spec.env = {"PATH": str(Path(kani).parent)}
        specs.append(spec)
    return specs


# ---------------------------------------------------------------------------- Quint

QUINT_SAMPLES = "2000"
QUINT_STEPS = "20"


def _quint_checks(project: Path, profile: Profile, changed: list[str], mode: str, plan: Plan) -> list[CheckSpec]:
    specs: list[CheckSpec] = []
    quint_specs = profile.formal.get("quint", [])
    if not quint_specs:
        return specs
    quint = toolchain.find_executable("quint", project)
    java = toolchain.find_executable("java")
    for item in quint_specs:
        path = item["path"]
        if mode != "deep" and path not in changed:
            continue
        cwd = str(project)

        def need(spec: CheckSpec) -> CheckSpec:
            if not quint:
                spec.unavailable = "quint is not installed"
                spec.fix = "npm install --save-dev @informalsystems/quint (or npm i -g @informalsystems/quint)"
            return spec

        specs.append(need(CheckSpec(id=f"quint.typecheck:{path}", kind="types", tier=1, component=".", cwd=cwd,
                                    argv=[quint or "quint", "typecheck", path], parser="quint", tool="quint typecheck",
                                    timeout=120,
                                    reason="Quint specification")))
        if item.get("tests"):
            specs.append(need(CheckSpec(id=f"quint.test:{path}", kind="tests", tier=2, component=".", cwd=cwd,
                                        argv=[quint or "quint", "test", path], parser="quint", timeout=600,
                                        reason=f"{len(item['tests'])} Quint run test(s)")))
        for invariant in item.get("invariants", []):
            specs.append(need(CheckSpec(
                id=f"quint.run:{path}#{invariant}", kind="model-sim", tier=3, component=".", cwd=cwd,
                argv=[quint or "quint", "run", path, "--invariant", invariant, "--max-samples", QUINT_SAMPLES,
                      "--max-steps", QUINT_STEPS, "--seed", "0x2a"],
                parser="quint", timeout=900,
                reason=f"random simulation of {QUINT_SAMPLES} traces x {QUINT_STEPS} steps against `{invariant}`",
            )))
            if mode == "deep":
                spec = need(CheckSpec(
                    id=f"quint.verify:{path}#{invariant}", kind="model-check", tier=3, component=".", cwd=cwd,
                    argv=[quint or "quint", "verify", path, "--invariant", invariant, "--max-steps", "10"],
                    parser="quint", timeout=1800,
                    reason=f"bounded model checking (Apalache) of `{invariant}` up to 10 steps",
                ))
                if quint and not java:
                    spec.unavailable = "quint verify needs Apalache, which needs a Java 17+ runtime"
                    spec.fix = "install a JRE (e.g. Temurin 21) so `quint verify` can fetch and run Apalache"
                specs.append(spec)
    return specs


# ---------------------------------------------------------------------------- custom

def _custom_checks(config: dict[str, Any], mode: str, project: Path) -> list[CheckSpec]:
    specs: list[CheckSpec] = []
    for item in config.get("check", []) if isinstance(config.get("check"), list) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        modes = item.get("modes", list(MODES))
        if mode not in modes:
            continue
        cwd = project / str(item.get("cwd", "."))
        argv = _argv(item.get("argv"))
        if "{python}" in argv:  # the project's interpreter, as in overrides
            python = toolchain.python_for(cwd, project) or ["python3"]
            argv = [part for arg in argv for part in (python if arg == "{python}" else [arg])]
        spec = CheckSpec(id=f"custom.{item['id']}", kind=str(item.get("kind", "tests")), tier=int(item.get("tier", 2)),
                         component=str(item.get("cwd", ".")), cwd=str(cwd), argv=argv,
                         parser=str(item.get("parser", "generic")), timeout=int(item.get("timeout", 900)),
                         reason="custom check from the project's Hipson configuration")
        if argv and not toolchain.find_executable(argv[0], cwd, project) and not Path(argv[0]).exists():
            spec.unavailable = f"{argv[0]} is not installed"
        specs.append(spec)
    return specs
