"""The CLI, the dev MCP tools and the stop hook describe the same tree in the same way."""

import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import redirect_stdout
from unittest import SkipTest
from unittest.mock import patch

from hipson.checks import cli, gitutil, mcp_dev
from tests.support import each
from tests.test_checks import _git
from tests.test_checks_baseline import (
    FILES,
    STOCK,
    _edit,
    _hook,
    _project_python,
    _repo,
    _shop,
)

FIXED = STOCK.replace("- qty - 1", "- qty")
RUFF_MISSING = FILES["pyproject.toml"].replace('"pytest",', '"pytest", "mypy",') + "[tool.mypy]\nstrict = true\n"
CASES = {
    "passed": ({"shop/stock.py": FIXED}, "code.upper()", "code.strip().upper()"),
    "old failure": ({}, "code.upper()", "code.strip().upper()"),
    "new failure": ({"shop/stock.py": FIXED}, "code.upper()", "code.lower()"),
    "mixed": ({}, "code.upper()", "code.lower()"),
    "nothing collected": ({"shop/stock.py": FIXED, "tests/test_stock.py": "from shop import stock\n",
                           "tests/test_pricing.py": "from shop import stock\n"}, "code.upper()", "code.strip().upper()"),
}


def _cli(project, *flags, command=("check", "--mode", "fast")):
    parser = cli.argparse.ArgumentParser()
    cli.register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args([*command, "--project", str(project), *flags])
    with redirect_stdout(io.StringIO()) as out:
        code = args.func(args)
    return code, out.getvalue()


COMMANDS = ("check",), ("check", "--plan"), ("check", "--baseline"), ("guard",), ("prove",), ("prove", "--gaps"), (
    "code", "impact")


@each("index", "HEAD", "commit", "owner")
def test_a_repository_that_git_cannot_read_is_not_an_unchanged_tree(tmp_path, damaged):
    project = _repo(tmp_path, FILES)
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.lower()")
    other = {}
    if damaged == "owner":  # e.g. a container whose user does not own the mounted checkout
        (tmp_path / "gitconfig").touch()
        other = {"GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
    elif damaged == "commit":
        (project / ".git/HEAD").write_text("1" * 40 + "\n", encoding="utf-8")
    else:
        (project / ".git" / damaged).write_bytes(b"damaged")
    with patch.dict(os.environ, other):
        _refuses(project)


def _refuses(project):
    said = "git could not "
    for command in COMMANDS:
        code, text = _cli(project, command=command)
        assert code == 3 and text.startswith(f"UNAVAILABLE: {said}"), (command, code, text)
        code, text = _cli(project, "--json", command=command)
        assert code == 3 and json.loads(text)["status"] == "unavailable", (command, code, text)
    for tool in ("check.run", "check.guard", "check.prove", "code.impact"):
        answer = mcp_dev.handle("tools/call", {"name": tool, "arguments": {}}, project)
        assert answer["isError"] and said in answer["content"][0]["text"], (tool, answer)
    for policy in ("strict", "baseline"):
        answer = _hook(project, "stop", policy=policy)
        assert "decision" not in answer and "hook error" in answer["systemMessage"] and said in answer["systemMessage"], answer


def test_without_a_repository_or_a_commit_there_is_nothing_to_compare_with(tmp_path):
    assert gitutil.git_root(tmp_path) is None and gitutil.changed_files(tmp_path) == []
    for command in (("check",), ("guard",), ("prove",), ("prove", "--gaps")):
        assert _cli(tmp_path, command=command)[0] == 0, command
    _git(tmp_path, "init", "-q")
    for command in (("guard",), ("prove",), ("prove", "--gaps")):
        assert _cli(tmp_path, command=command)[0] == 0, command
    inner = tmp_path / "outer/inner"
    (inner.parent / ".git").mkdir(parents=True)  # an empty folder is no damaged repository
    inner.mkdir()
    with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(tmp_path / "outer")}):
        assert gitutil.marked_root(inner) == tmp_path.resolve()


def test_disable_works_in_a_repository_that_git_cannot_open(tmp_path):
    project = _repo(tmp_path, FILES)
    assert _cli(project, command=("enable", "--client", "claude"))[0] == 0
    (project / ".git/config").write_text("[damaged", encoding="utf-8")
    assert _cli(project / "shop", command=("check",))[0] == 3
    code, text = _cli(project / "shop", command=("disable",))
    assert code == 0 and not (project / ".claude/settings.local.json").exists(), text
    assert not (project / ".claude/skills/hipson-verify/SKILL.md").exists() and not (project / ".hipson").exists(), text


def test_a_named_base_that_does_not_exist_is_not_a_pass(tmp_path):
    project = _repo(tmp_path, FILES)
    for command in (("check", "--only", "integrity.guard"), ("guard",), ("prove",), ("prove", "--gaps"), ("prove", "--gap", "g123456")):
        code, text = _cli(project, "--base", "origin/main", command=command)
        assert code == 3 and "unknown base revision origin/main; in a shallow clone, fetch it first" in text, (command, code, text)


@each(*CASES)
@_project_python
def test_the_three_interfaces_agree(tmp_path, case):
    files, old, new = CASES[case]
    project = _shop(tmp_path, **files)
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", old, new)
    code, text = _cli(project, "--baseline", "--json")
    report = json.loads(text)
    counts = report.get("baseline", {}).get("counts", {})
    status = report["status"]
    assert status == {"passed": "passed", "nothing collected": "inconclusive"}.get(case, "failed")
    assert code == {"passed": 0, "failed": 1}.get(status, 3)

    answer = mcp_dev.call("check.run", {"mode": "fast", "baseline": True}, project)["content"][0]["text"]
    assert answer.startswith(f"status: {status} ")
    if counts:
        assert json.loads(re.search(r"^compared with \w+: \w+ (\{.*\})$", answer, re.MULTILINE).group(1)) == counts

    spoken = _hook(project, "stop")
    said = spoken.get("reason") or spoken["systemMessage"]
    assert (spoken.get("decision") == "block") == bool(counts.get("new") or counts.get("changed") or counts.get("uncertain"))
    assert {"passed": "passed", "inconclusive": "inconclusive"}.get(status, "FAIL" if "decision" not in spoken else "failure") in said
    if status == "failed":
        assert "--baseline --base " in said  # the next command reproduces exactly this comparison
        assert report["baseline"]["base"][:12] in said


@_project_python
def test_a_missing_tool_is_never_reported_as_passed_by_any_interface(tmp_path):
    from hipson.checks import toolchain

    real = toolchain.python_modules

    def without_mypy(python, modules, cwd):
        return {name: found and name != "mypy" for name, found in real(python, modules, cwd).items()}

    project = _shop(tmp_path, **{"pyproject.toml": RUFF_MISSING, "shop/stock.py": FIXED})
    _hook(project, "session-start")
    _edit(project, "shop/stock.py", "code.upper()", "code.strip().upper()")
    with patch.object(toolchain, "python_modules", without_mypy), patch.object(
            toolchain, "find_executable", lambda *args, **kwargs: None):
        code, text = _cli(project)
        answer = mcp_dev.call("check.run", {"mode": "fast"}, project)["content"][0]["text"]
        spoken = _hook(project, "stop")
    assert code == 3 and "mypy" in text
    assert answer.startswith("status: inconclusive") and "inconclusive" in spoken["systemMessage"]


SLOW = "import time\nfrom shop.stock import label\n\n\ndef test_slow():\n    time.sleep(60)\n    assert label('a')\n"


@each(("prove", "--gaps"), ("check", "--baseline"))
@_project_python
def test_an_interrupted_run_stops_its_tests_and_cleans_up(tmp_path, *command):
    if sys.platform != "linux":
        raise SkipTest("requires Linux prctl subreaper and /proc zombie inspection")
    project = _shop(tmp_path, **{"tests/test_slow.py": SLOW, "shop/stock.py": FIXED})
    _edit(project, "shop/stock.py", "code.upper()", "code.strip().upper()")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    path = os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]
    marker = f"hipson-test-{os.getpid()}-{command[0]}"
    child = subprocess.Popen([sys.executable, "-m", "hipson", *command], cwd=project, stdout=subprocess.DEVNULL,
                             env={**os.environ, "TMPDIR": str(scratch), "PATH": path, "HIPSON_TEST_MARKER": marker},
                             # a shell starts a background job with SIGINT ignored, and the test may run in one
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))

    def running():
        found = []
        for entry in os.listdir("/proc"):
            try:
                with open(f"/proc/{entry}/environ", "rb") as handle:
                    if entry.isdigit() and marker.encode() in handle.read() and int(entry) != child.pid:
                        found.append(entry)
            except (OSError, ValueError):
                continue
        return found

    deadline = time.monotonic() + 30
    while not running() and time.monotonic() < deadline:
        time.sleep(0.1)
    time.sleep(1.5)
    child.send_signal(signal.SIGINT)
    child.wait(timeout=20)
    deadline = time.monotonic() + 5
    while running() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert running() == [] and [item.name for item in scratch.iterdir() if item.name.startswith("hipson-")] == []


MIXED = {
    "api/pyproject.toml": '[project]\nname = "api"\nversion = "1"\n[dependency-groups]\ndev = ["pytest"]\n',
    "api/tests/test_contract.py": "CONTRACT = '../../openapi.json'\n\n\ndef test_contract():\n    assert CONTRACT\n",
    "web/package.json": '{"name": "web", "scripts": {"test": "vitest run", "typecheck": "tsc --noEmit"}, '
                        '"devDependencies": {"vitest": "^3", "typescript": "^5"}}',
    "web/tsconfig.json": "{}",
    "web/src/client.ts": 'import contract from "../../openapi.json";\nexport default contract;\n',
    "docs-site/package.json": '{"name": "docs", "scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^3"}}',
    "docs-site/index.ts": "export const title = 'docs';\n",
    "docs-site/README.md": "See openapi.json.\n",
    "openapi.json": '{"openapi": "3.1.0", "info": {"title": "x", "version": "1"}, "paths": {}}',
}


@each("fast", "standard")
@_project_python
def test_a_shared_contract_selects_the_checks_of_every_component_that_uses_it(tmp_path, mode):
    project = _repo(tmp_path, MIXED)
    _edit(project, "openapi.json", '"version": "1"', '"version": "2"')
    plan, _profile = cli.build_check_plan(project, mode, "HEAD")
    selected = {(check.component, check.id) for check in plan.checks}
    assert {(".", "api.openapi-diff:openapi.json"), ("api", "python.pytest"), ("web", "js.test"),
            ("web", "ts.typecheck")} <= selected
    assert "docs-site" not in {component for component, _id in selected}  # only its README names the contract
    assert len(selected) == len(plan.checks)


@_project_python
def test_a_contract_is_recognised_by_its_directory_too(tmp_path):
    paths = ["openapi/v1.yaml", "specs/public-openapi.yaml", "api/Swagger/v2.json", "api/thing.openapi.yml", "openapi/paths.yaml"]
    project = _repo(tmp_path, {**MIXED, **{path: MIXED["openapi.json"] for path in paths},
                               "openapi/paths.yaml": 'paths:\n  /a: {get: {}}\n# "version": "1"\n'})
    others = {"openapi-client/package.json": '{"name": "client", "version": "1"}', "openapitools.json": '{"version": "1"}',
              "openapi-client/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./*"]}}}'}
    for path, text in others.items():  # no API documents
        (project / path).parent.mkdir(exist_ok=True)
        (project / path).write_text(text, encoding="utf-8")
    for path in paths:
        _edit(project, path, '"version": "1"', '"version": "2"')
    plan, _profile = cli.build_check_plan(project, "fast", "HEAD")
    assert {check.id for check in plan.checks if check.kind == "contract"} == {f"api.openapi-diff:{path}" for path in paths}


@_project_python
def test_an_ordinary_change_stays_in_its_component(tmp_path):
    project = _repo(tmp_path, MIXED)
    _edit(project, "web/src/client.ts", "export default", "export const copy = 1;\nexport default")
    plan, _profile = cli.build_check_plan(project, "standard", "HEAD")
    assert {check.component for check in plan.checks} == {".", "web"}


def test_disable_after_enable_leaves_the_project_as_it_was(tmp_path):
    from hipson.checks import activate

    def tree(project):
        return {path.relative_to(project).as_posix(): path.read_bytes() for path in sorted(project.rglob("*"))
                if path.is_file() and ".git" not in path.relative_to(project).parts}

    project = _repo(tmp_path, {"a.py": "x = 1\n"})
    before = tree(project)
    for _ in range(2):  # a second round must not depend on records of the first one
        activate.enable(project, clients=["claude", "codex"], mcp=True, agents_md=True)
        activate.enable(project, clients=["claude", "codex"], mcp=True, agents_md=True, stop_policy="baseline")
        assert len(tree(project)) > 5
        activate.disable(project)
        assert tree(project) == before
    activate.enable(project, clients=["codex"], mcp=True)
    _edit(project, ".mcp.json", '"mcpServers": {', '"mcpServers": {\n    "mine": {"command": "x"},')
    activate.disable(project)
    assert json.loads((project / ".mcp.json").read_text(encoding="utf-8")) == {"mcpServers": {"mine": {"command": "x"}}}


def test_structural_search_finds_the_tool_installed_beside_hipson(tmp_path):
    from hipson.checks import codeintel, toolchain

    names = ("ast-grep.exe",) if sys.platform == "win32" else ("ast-grep",)
    for name in ("python", *names):
        (tmp_path / name).write_text("", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    with patch.object(toolchain, "find_executable", lambda *args: None), patch.object(sys, "executable", str(tmp_path / "python")):
        assert os.path.normcase(codeintel.ast_grep(tmp_path)) == os.path.normcase(tmp_path / names[0])  # Windows: .EXE
        (tmp_path / names[0]).unlink()
        try:
            codeintel.ast_grep(tmp_path)
        except codeintel.Unavailable:
            return
    raise AssertionError("a missing tool must stay unavailable")
