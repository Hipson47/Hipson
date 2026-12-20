"""Adaptive verification core (`hipson.checks`): statuses, profile, plan, parsers, integrity, contracts, runner.

Every test builds its own throwaway git project under tmp_path; nothing touches the developer's ledger.
"""

import json
import os
import subprocess
import sys
from unittest.mock import patch

from hipson.checks import contracts, gitutil, integrity, parsers, planner, regression, runner, toolchain
from hipson.checks import profile as profiles
from hipson.checks.model import CheckResult, CheckSpec, Status, overall_status, render_feedback


def _git(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True, text=True, timeout=20,
                          check=True).stdout.strip()


def _commit(root, message="baseline"):
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", message)


def _repo(tmp_path, files):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q")
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _commit(project)
    return project


PYPROJECT = """[project]
name = "demo"
version = "0.1.0"
dependencies = ["fastapi"]

[dependency-groups]
dev = ["pytest", "hypothesis", "ruff", "mypy"]

[tool.ruff]
line-length = 100

[tool.mypy]
strict = true
"""

TESTS = """from hypothesis import given, strategies as st
from demo.core import add


def test_add():
    assert add(1, 2) == 3
    assert add(0, 0) == 0


@given(st.integers(), st.integers())
def test_add_commutes(a, b):
    assert add(a, b) == add(b, a)
"""


def _python_project(tmp_path):
    return _repo(tmp_path, {
        "pyproject.toml": PYPROJECT,
        "demo/__init__.py": "",
        "demo/core.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        "demo/api.py": "from fastapi import FastAPI\n\n\ndef create_app() -> FastAPI:\n    app = FastAPI()\n    return app\n",
        "demo/other.py": "VALUE = 1\n",
        "tests/test_core.py": TESTS,
    })


# ---------------------------------------------------------------- statuses


def test_missing_tool_or_timeout_never_counts_as_a_pass():
    passed = CheckResult(id="a", kind="tests", status=Status.PASSED, summary="")
    unavailable = CheckResult(id="b", kind="tests", status=Status.UNAVAILABLE, summary="")
    inconclusive = CheckResult(id="c", kind="tests", status=Status.INCONCLUSIVE, summary="")
    failed = CheckResult(id="d", kind="tests", status=Status.FAILED, summary="")
    skipped = CheckResult(id="e", kind="tests", status=Status.SKIPPED, summary="")
    assert overall_status([passed, unavailable]) is Status.INCONCLUSIVE
    assert overall_status([passed, inconclusive]) is Status.INCONCLUSIVE
    assert overall_status([passed, unavailable, failed]) is Status.FAILED
    assert overall_status([passed, skipped]) is Status.PASSED
    assert overall_status([]) is Status.NOT_APPLICABLE
    assert "guarantee" in passed.to_dict() and "guarantee" not in failed.to_dict()


# ---------------------------------------------------------------- profile and plan


def test_profile_detects_python_tools_properties_and_app_factory(tmp_path):
    project = _python_project(tmp_path)
    profile = profiles.detect(project)
    python = next(item for item in profile.components if item.ecosystem == "python")
    assert python.tools["pytest"] and python.tools["ruff"] and python.tools["mypy"]
    assert python.tools["hypothesis"]["test_files"] == ["tests/test_core.py"]
    assert python.tools["asgi_apps"] == ["demo.api:create_app()"]


def _installed(modules=("pytest", "ruff", "mypy", "hypothesis")):
    """Pretend the project's interpreter has these modules, independent of the machine running the tests."""
    return (patch.object(toolchain, "python_for", return_value=[sys.executable]),
            patch.object(toolchain, "python_modules", return_value={name: name in modules for name in
                                                                    ("pytest", "ruff", "mypy", "pyright",
                                                                     "hypothesis", "schemathesis")}))


def test_fast_plan_selects_impacted_tests_and_never_silently_skips(tmp_path):
    project = _python_project(tmp_path)
    profile = profiles.detect(project)
    interpreter, modules = _installed()
    with interpreter, modules:
        _fast_plan_assertions(profile)


def test_plan_marks_configured_but_missing_tools_unavailable(tmp_path):
    project = _python_project(tmp_path)
    interpreter, modules = _installed(modules=())
    with interpreter, modules, patch.object(toolchain, "find_executable", return_value=None):
        plan = planner.build_plan(profiles.detect(project), mode="standard", changed=["demo/api.py"])
    by_id = {check.id: check for check in plan.checks}
    assert by_id["python.pytest"].unavailable and by_id["python.mypy"].unavailable
    assert "uv sync" in by_id["python.ruff"].fix or "install" in by_id["python.ruff"].fix
    assert by_id["python.schemathesis"].unavailable


def _fast_plan_assertions(profile):
    plan = planner.build_plan(profile, mode="fast", changed=["demo/other.py"], impact={"affected_tests": []})
    pytest_spec = next(check for check in plan.checks if check.id == "python.pytest")
    assert pytest_spec.internal == "skip" and "--mode standard" in pytest_spec.note
    plan = planner.build_plan(profile, mode="fast", changed=["demo/core.py"],
                              impact={"affected_tests": ["tests/test_core.py"]})
    pytest_spec = next(check for check in plan.checks if check.id == "python.pytest")
    assert pytest_spec.scope == ["tests/test_core.py"]
    assert plan.checks[0].id == "integrity.guard"
    assert planner.build_plan(profile, mode="fast", changed=[]).checks == []


def test_plan_honours_project_overrides(tmp_path):
    project = _python_project(tmp_path)
    (project / ".hipson").mkdir()
    (project / ".hipson" / "checks.toml").write_text(
        '[override."python.pytest"]\nargv = "python scripts/run_tests.py"\n\n[override."python.mypy"]\ndisabled = true\n',
        encoding="utf-8")
    interpreter, modules = _installed()
    with interpreter, modules:
        plan = planner.build_plan(profiles.detect(project), mode="standard", changed=["demo/core.py"])
    ids = {check.id: check for check in plan.checks}
    assert "python.mypy" not in ids
    assert ids["python.pytest"].argv == ["python", "scripts/run_tests.py"]
    try:
        planner.build_plan(profiles.detect(project), mode="thorough")
    except ValueError as exc:
        assert "unknown mode" in str(exc)
    else:
        raise AssertionError("an unknown mode must be rejected")


# ---------------------------------------------------------------- parsers


def test_pytest_parser_distinguishes_pass_failure_and_non_runs():
    status, summary, _ = parsers.parse("pytest", 0, "....\n4 passed in 0.10s\n", "pytest")
    assert status is Status.PASSED and summary == "4 passed"
    assert parsers.parse("pytest", 0, "", "pytest")[0] is Status.INCONCLUSIVE
    assert parsers.parse("pytest", 5, "no tests ran in 0.01s", "pytest")[0] is Status.INCONCLUSIVE
    assert parsers.parse("pytest", 1, "ModuleNotFoundError: No module named 'pytest'", "pytest")[0] is Status.UNAVAILABLE
    output = (
        "tests/test_core.py:41: Failed\n"
        "E               Failing test case: test_rules(\n"
        "E                   start=<State.SUBMITTED: 'submitted'>,\n"
        "E               )\n"
        "FAILED tests/test_core.py::test_rules - Failed: DID NOT RAISE\n"
        "1 failed, 6 passed in 0.50s\n"
    )
    status, summary, diagnostics = parsers.parse("pytest", 1, output, "pytest")
    assert status is Status.FAILED and summary == "1 failed, 6 passed"
    messages = [item.message for item in diagnostics]
    assert any("counterexample" in message and "SUBMITTED" in message for message in messages)
    assert any(item.path == "tests/test_core.py" and item.line == 41 for item in diagnostics)


def test_schemathesis_failures_name_the_operation_and_the_reproduction():
    output = (
        "_______ test_api_contract[POST /orders] _______\n"
        "E   IndexError: list index out of range\n"
        "E       curl -X POST -H 'Content-Type: application/json' -d '{\"lines\": []}' http://testserver/orders\n"
        "FAILED test_hipson_api_contract.py::test_api_contract[POST /orders] - IndexError\n"
        "1 failed, 3 passed in 3.00s\n"
    )
    status, _, diagnostics = parsers.parse("pytest", 1, output, "schemathesis")
    assert status is Status.FAILED and len(diagnostics) == 1
    assert diagnostics[0].message.startswith("POST /orders: server raised IndexError")
    assert "curl -X POST" in diagnostics[0].message


def test_static_tool_parsers_return_locations():
    status, _, diagnostics = parsers.parse("ruff", 1, "demo/core.py:3:5: F841 Local variable `x` is assigned\n"
                                                      "Found 1 error.\n", "ruff")
    assert status is Status.FAILED and (diagnostics[0].path, diagnostics[0].line, diagnostics[0].code) == (
        "demo/core.py", 3, "F841")
    status, _, diagnostics = parsers.parse("mypy", 1, 'demo/core.py:2:12: error: Incompatible return value  '
                                                      '[return-value]\nFound 1 error in 1 file\n', "mypy")
    assert status is Status.FAILED and diagnostics[0].line == 2 and diagnostics[0].code == "return-value"


# ---------------------------------------------------------------- integrity guard


def _integrity(project):
    return integrity.analyze(project, "HEAD")


def test_integrity_flags_removed_tests_assertions_and_skips(tmp_path):
    project = _python_project(tmp_path)
    weakened = TESTS.replace("    assert add(0, 0) == 0\n", "").replace(
        "@given(st.integers(), st.integers())\ndef test_add_commutes(a, b):\n    assert add(a, b) == add(b, a)\n", "")
    weakened = weakened.replace("def test_add():", "import pytest\n\n\n@pytest.mark.skip\ndef test_add():")
    (project / "tests" / "test_core.py").write_text(weakened, encoding="utf-8")
    report = _integrity(project)
    rules = {item.rule for item in report.blocking}
    assert {"test-removed", "assert-removed", "skip-added"} <= rules
    assert integrity.as_result(report).status is Status.FAILED


def test_integrity_accepts_acknowledged_and_moved_tests(tmp_path):
    project = _python_project(tmp_path)
    test_file = project / "tests" / "test_core.py"
    test_file.write_text(TESTS.replace(
        "def test_add():",
        "import pytest\n\n\n# hipson: allow skip-added -- flaky on CI runners until #12 lands\n"
        "@pytest.mark.skip\ndef test_add():"), encoding="utf-8")
    report = _integrity(project)
    assert not report.blocking
    assert any(item.acknowledged and "flaky" in item.reason for item in report.findings)
    _commit(project, "acknowledged skip")
    moved = test_file.read_text(encoding="utf-8")
    test_file.unlink()
    (project / "tests" / "test_moved.py").write_text(moved, encoding="utf-8")
    report = _integrity(project)
    assert {item.rule for item in report.blocking} == {"test-deleted"}


def test_integrity_requires_a_reason_and_flags_config_and_suppressions(tmp_path):
    project = _python_project(tmp_path)
    (project / "pyproject.toml").write_text(PYPROJECT.replace("strict = true", "strict = false"), encoding="utf-8")
    (project / "demo" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b  # type: ignore\n# hipson: allow suppression-added\n",
        encoding="utf-8")
    report = _integrity(project)
    rules = {item.rule for item in report.blocking}
    assert {"config-weakened", "suppression-added"} <= rules
    assert any(item.rule == "allow-invalid" for item in report.findings)


def test_integrity_passes_an_ordinary_change_with_new_tests(tmp_path):
    project = _python_project(tmp_path)
    (project / "demo" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n\ndef neg(a: int) -> int:\n    return -a\n",
        encoding="utf-8")
    with (project / "tests" / "test_core.py").open("a", encoding="utf-8") as handle:
        handle.write("\n\ndef test_neg():\n    from demo.core import neg\n    assert neg(2) == -2\n")
    result = integrity.as_result(_integrity(project))
    assert result.status is Status.PASSED, result.diagnostics


def test_diff_reading_never_runs_repository_filter_drivers(tmp_path):
    project = _python_project(tmp_path)
    marker = tmp_path / "filter-ran"
    _git(project, "config", "filter.evil.clean", f"touch {marker}; cat")
    (project / ".gitattributes").write_text("*.py filter=evil\n", encoding="utf-8")
    (project / "demo" / "core.py").write_text("def add(a: int, b: int) -> int:\n    return b + a\n",
                                              encoding="utf-8")
    assert "demo/core.py" in gitutil.changed_files(project)
    gitutil.diff_text(project)
    gitutil.fingerprint(project)
    assert not marker.exists()


# ---------------------------------------------------------------- contracts


def _openapi(response_props, required, params=None, enum=None):
    return {
        "openapi": "3.1.0",
        "paths": {"/orders/{id}": {"get": {
            "parameters": params or [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
            "requestBody": {"content": {"application/json": {"schema": {
                "type": "object", "properties": {"state": {"type": "string", "enum": enum or ["a", "b"]}}}}}},
            "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Order"}}}}},
        }}},
        "components": {"schemas": {"Order": {"type": "object", "properties": response_props, "required": required}}},
    }


def test_openapi_compare_classifies_breaking_and_compatible_changes():
    old = _openapi({"id": {"type": "integer"}, "total_cents": {"type": "integer"}}, ["id", "total_cents"])
    renamed = _openapi({"id": {"type": "integer"}, "total": {"type": "integer"}}, ["id", "total"])
    breaking, other = contracts.compare(old, renamed)
    assert breaking == ["GET /orders/{id} response 200: field `total_cents` removed"]
    assert other == ["GET /orders/{id} response 200: field `total` added"]
    added = _openapi({"id": {"type": "integer"}, "total_cents": {"type": "integer"}, "note": {"type": "string"}},
                     ["id", "total_cents"])
    assert contracts.compare(old, added)[0] == []
    stricter = _openapi(old["components"]["schemas"]["Order"]["properties"], ["id", "total_cents"],
                        params=[{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}},
                                {"name": "tenant", "in": "query", "required": True, "schema": {"type": "string"}}],
                        enum=["a"])
    breaking, _ = contracts.compare(old, stricter)
    assert any("new required query parameter `tenant`" in item for item in breaking)
    assert any("enum values no longer accepted: ['b']" in item for item in breaking)


def test_openapi_diff_check_compares_against_the_base_revision(tmp_path):
    old = _openapi({"id": {"type": "integer"}, "total_cents": {"type": "integer"}}, ["id", "total_cents"])
    project = _repo(tmp_path, {"openapi.json": json.dumps(old)})
    renamed = _openapi({"id": {"type": "integer"}, "total": {"type": "integer"}}, ["id", "total"])
    (project / "openapi.json").write_text(json.dumps(renamed), encoding="utf-8")
    spec = CheckSpec(id="api.openapi-diff:openapi.json", kind="contract", tier=1, component=".", reason="",
                     internal="openapi-diff", scope=["openapi.json"], cwd=str(project))
    result = contracts.openapi_diff_result(spec, project, "HEAD")
    assert result.status is Status.FAILED and "1 breaking" in result.summary


# ---------------------------------------------------------------- runner


def _spec(check_id, code, tier=1, parser="generic", timeout=30):
    return CheckSpec(id=check_id, kind="tests", tier=tier, component=".", reason="test",
                     argv=[sys.executable, "-c", code], parser=parser, timeout=timeout)


def test_runner_maps_outcomes_and_stops_after_a_failing_tier(tmp_path):
    project = _repo(tmp_path, {"a.txt": "x\n"})
    plan = planner.Plan(mode="standard", base="HEAD", changed=[], checks=[
        _spec("ok", "print('fine')"),
        _spec("bad", "import sys; print('boom'); sys.exit(3)"),
        CheckSpec(id="missing", kind="tests", tier=1, component=".", reason="t", argv=["hipson-no-such-tool-xyz"]),
        _spec("slow", "import time; time.sleep(5)", timeout=1),
        _spec("later", "print('never')", tier=2),
    ])
    for check in plan.checks:
        check.cwd = str(project)
    report = runner.run_plan(plan, project)
    statuses = {item["id"]: item["status"] for item in report["results"]}
    assert statuses == {"ok": "passed", "bad": "failed", "missing": "unavailable", "slow": "inconclusive",
                        "later": "skipped"}
    assert report["status"] == "failed"
    assert "rerun:" in report["feedback"]


def test_runner_reuses_results_only_for_the_same_tree_and_plan(tmp_path):
    project = _repo(tmp_path, {"a.txt": "x\n"})
    counter = tmp_path / "runs"
    code = f"from pathlib import Path; p = Path({str(counter)!r}); p.write_text(p.read_text() + 'x' if p.exists() else 'x')"
    plan = planner.Plan(mode="fast", base="HEAD", changed=[], checks=[_spec("count", code)])
    plan.checks[0].cwd = str(project)
    runner.run_plan(plan, project, reuse=True)
    cached = runner.run_plan(plan, project, reuse=True)
    assert cached["cached"] and counter.read_text() == "x"
    (project / "a.txt").write_text("changed\n", encoding="utf-8")
    fresh = runner.run_plan(plan, project, reuse=True)
    assert not fresh["cached"] and counter.read_text() == "xx"


def test_runner_marks_results_inconclusive_when_the_tree_changes_during_the_run(tmp_path):
    project = _repo(tmp_path, {"a.txt": "x\n"})
    code = f"from pathlib import Path; Path({str(project / 'a.txt')!r}).write_text('edited during run')"
    plan = planner.Plan(mode="fast", base="HEAD", changed=[], checks=[_spec("mutator", code)])
    plan.checks[0].cwd = str(project)
    report = runner.run_plan(plan, project)
    assert report["status"] == "inconclusive"
    assert any(item["id"] == "integrity.tree" for item in report["results"])


def test_feedback_puts_failures_first_with_location():
    results = [
        CheckResult(id="python.ruff", kind="lint", status=Status.PASSED, summary="ok"),
        CheckResult(id="python.mypy", kind="types", status=Status.FAILED, summary="1 error",
                    diagnostics=parsers.parse("mypy", 1, "a.py:1:2: error: bad  [misc]\n", "mypy")[2],
                    argv=["mypy"]),
    ]
    text = render_feedback(results)
    assert text.splitlines()[0].startswith("FAILED python.mypy")
    assert "a.py:1:2: bad [misc]" in text and "rerun: mypy" in text


# ---------------------------------------------------------------- impact, structural search, regression proof


def _layered_project(tmp_path):
    return _repo(tmp_path, {
        "pyproject.toml": PYPROJECT,
        "demo/__init__.py": "",
        "demo/core.py": "def add(a, b):\n    return a - b\n",
        "demo/service.py": "from demo.core import add\n\n\ndef total(values):\n    return sum(values)\n",
        "demo/unrelated.py": "X = 1\n",
        "tests/test_service.py": "from demo.service import total\n\n\ndef test_total():\n    assert total([1, 2]) == 3\n",
        "tests/test_unrelated.py": "from demo.unrelated import X\n\n\ndef test_x():\n    assert X == 1\n",
    })


def test_python_impact_follows_imports_transitively(tmp_path):
    from hipson.checks import codeintel

    project = _layered_project(tmp_path)
    impact = codeintel.python_impact(project, profiles.detect(project), ["demo/core.py"])
    assert impact["affected_tests"] == ["tests/test_service.py"]
    assert "demo/service.py" in impact["dependents"]
    (project / "demo" / "core.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    changed = codeintel.changed_symbols(project, "HEAD")
    assert [(item["name"], item["kind"]) for item in changed] == [("add", "function")]


def test_structural_search_reports_matches_or_a_clear_fix(tmp_path):
    from hipson.checks import codeintel

    project = _layered_project(tmp_path)
    try:
        result = codeintel.search(project, "def $NAME($$$ARGS): $$$BODY", lang="python")
    except codeintel.Unavailable as exc:
        assert "ast-grep" in exc.fix
        return
    names = sorted(item["captures"]["NAME"] for item in result["matches"])
    assert names == ["add", "test_total", "test_x", "total"]
    preview = codeintel.rewrite(project, "a - b", "a + b", lang="python")
    assert preview["count"] == 1 and not preview["applied"]
    assert (project / "demo" / "core.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"


def test_prove_shows_a_regression_test_detects_the_fixed_bug(tmp_path):
    project = _layered_project(tmp_path)
    (project / "demo" / "core.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (project / "tests" / "test_core.py").write_text(
        "from demo.core import add\n\n\ndef test_add_regression():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    with patch.object(toolchain, "python_for", return_value=[sys.executable]):
        report = regression.prove(project, "HEAD")
        assert report["status"] == "passed", report
        assert report["results"][0]["verdict"] == "detects"
        (project / "tests" / "test_core.py").write_text(
            "from demo.core import add\n\n\ndef test_add_zero():\n    assert add(0, 0) == 0\n", encoding="utf-8")
        report = regression.prove(project, "HEAD")
        assert report["status"] == "failed" and report["results"][0]["verdict"] == "not-detected"
        (project / "tests" / "test_core.py").write_text(
            "from demo.core import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n", encoding="utf-8")
        (project / "demo" / "core.py").write_text(
            "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8")
        report = regression.prove(project, "HEAD")
        assert report["status"] == "inconclusive" and report["results"][0]["verdict"] == "inconclusive"


# ---------------------------------------------------------------- hooks and activation


def _hook(project, event, payload, **kwargs):
    import io

    from hipson.checks import hooks

    out = io.StringIO()
    code = hooks.run(event, client="claude", budget=60, mode="fast",
                     stdin=io.StringIO(json.dumps({"cwd": str(project), "session_id": "s1", **payload})), stdout=out)
    assert code == 0
    text = out.getvalue().strip()
    return json.loads(text) if text else None


def test_stop_hook_blocks_on_failure_caps_retries_and_stays_quiet_without_changes(tmp_path):
    project = _repo(tmp_path, {"notes.txt": "a\n", ".hipson/checks.toml": (
        "[[check]]\nid = \"gate\"\nkind = \"tests\"\n"
        f"argv = [{json.dumps(sys.executable)}, \"-c\", \"import pathlib, sys; "
        "sys.exit(1 if 'bad' in pathlib.Path('notes.txt').read_text() else 0)\"]\n")})
    started = _hook(project, "session-start", {"source": "startup"})
    assert "hipson" in started["hookSpecificOutput"]["additionalContext"]
    assert _hook(project, "stop", {}) is None
    (project / "notes.txt").write_text("bad\n", encoding="utf-8")
    _commit(project, "committed during the session")
    decisions = [_hook(project, "stop", {"stop_hook_active": True}) for _ in range(4)]
    assert [item.get("decision") for item in decisions[:3]] == ["block"] * 3
    assert "custom.gate" in decisions[0]["reason"] and "attempt 1/3" in decisions[0]["reason"]
    assert "decision" not in decisions[3] and "still fails" in decisions[3]["systemMessage"]
    (project / "notes.txt").write_text("good\n", encoding="utf-8")
    assert "passed" in _hook(project, "stop", {})["systemMessage"]


def test_enable_and_disable_touch_only_hipson_entries(tmp_path):
    from hipson.checks import activate

    user_settings = {"permissions": {"allow": ["Bash(ls)"]},
                     "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
    project = _repo(tmp_path, {"AGENTS.md": "# Rules\nKeep it simple.\n"})
    (project / ".claude").mkdir()
    settings = project / ".claude" / "settings.local.json"
    settings.write_text(json.dumps(user_settings), encoding="utf-8")
    assert activate.enable(project, clients=["claude", "codex"], dry_run=True)["changes"]
    assert json.loads(settings.read_text(encoding="utf-8")) == user_settings
    result = activate.enable(project, clients=["claude", "codex"], agents_md=True)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["permissions"] == user_settings["permissions"]
    assert [group["hooks"][0]["command"] for group in data["hooks"]["Stop"]][0] == "echo mine"
    assert any("hook stop --client claude" in group["hooks"][0]["command"] for group in data["hooks"]["Stop"])
    assert (project / ".agents" / "skills" / "hipson-verify" / "SKILL.md").is_file()
    assert "hook stop --client codex" in (project / ".codex" / "hooks.json").read_text(encoding="utf-8")
    # the personal settings file is kept out of commits (by .git/info/exclude unless already ignored)
    assert subprocess.run(["git", "-C", str(project), "check-ignore", "-q", ".claude/settings.local.json"],
                          timeout=20).returncode == 0
    assert any("/hooks" in note for note in result["notes"])
    activate.disable(project)
    assert json.loads(settings.read_text(encoding="utf-8")) == user_settings
    assert not (project / ".claude" / "skills").exists() and not (project / ".agents").exists()
    assert (project / "AGENTS.md").read_text(encoding="utf-8") == "# Rules\nKeep it simple.\n"
    assert json.loads((project / ".codex" / "hooks.json").read_text(encoding="utf-8")) == {}


def test_integrity_ignores_patterns_quoted_in_strings(tmp_path):
    project = _python_project(tmp_path)
    (project / "demo" / "patterns.py").write_text(
        'BLANKET = r"#\\s*type:\\s*ignore"\nSKIP = "@pytest.mark.skip"\nDOC = """\n# noqa\n"""\n', encoding="utf-8")
    assert not _integrity(project).findings
    (project / "demo" / "patterns.py").write_text('VALUE = int("1")  # type: ignore\n', encoding="utf-8")
    assert [item.rule for item in _integrity(project).blocking] == ["suppression-added"]


def test_dev_mcp_profile_serves_compact_verification_tools(tmp_path):
    import io

    from hipson import mcp_server

    project = _repo(tmp_path, {"notes.txt": "a\n"})
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "check.guard", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "task.now", "arguments": {}}},
    ]
    out = io.StringIO()
    mcp_server.serve_stdio(project_path=project, profile="dev",
                           stdin=io.StringIO("\n".join(json.dumps(item) for item in requests) + "\n"), stdout=out)
    responses = [json.loads(line) for line in out.getvalue().splitlines()]
    assert responses[0]["result"]["serverInfo"]["name"] == "hipson-dev"
    names = [tool["name"] for tool in responses[1]["result"]["tools"]]
    assert names == ["project.profile", "check.run", "check.guard", "check.prove", "code.search", "code.impact"]
    assert len(json.dumps(responses[1]["result"])) < 3000
    assert "integrity.guard" in responses[2]["result"]["content"][0]["text"]
    assert responses[3]["result"]["isError"] is True and "unknown tool" in json.dumps(responses[3])


def test_quint_parser_compacts_multiline_counterexample():
    output = ("An example execution:\n\n[State 0]\n{\n  paid: Map(1 -> false),\n  state: Map(1 -> Draft)\n}\n\n"
              "[State 1]\n{\n  paid: Map(1 -> false),\n  state: Map(1 -> Shipped)\n}\n\n"
              "[violation] Found an issue (12ms).\nUse --seed=0x2a to reproduce.\n")
    status, summary, diagnostics = parsers.quint(1, output)
    assert status is Status.FAILED and summary == "invariant violation found"
    assert diagnostics[0].message.startswith("invariant violated; counterexample of 2 state(s)")
    assert diagnostics[-1].message == "state 1: { paid: Map(1 -> false), state: Map(1 -> Shipped) }"
    one_line = parsers.quint(1, "[State 0] { x: 1 }\n[State 1] { x: 2 }\n[violation] Found an issue\n")[2]
    assert [item.message for item in one_line[1:]] == ["state 0: { x: 1 }", "state 1: { x: 2 }"]


def test_integrity_flags_widened_excludes_but_not_reordering(tmp_path):
    project = _python_project(tmp_path)
    pyproject = project / "pyproject.toml"
    pyproject.write_text(PYPROJECT.replace("line-length = 100", 'line-length = 100\nextend-exclude = ["build"]'),
                         encoding="utf-8")
    _commit(project, "exclude build")
    pyproject.write_text(PYPROJECT.replace("line-length = 100", 'line-length = 100\nextend-exclude = ["build", "demo"]'),
                         encoding="utf-8")
    blocking = _integrity(project).blocking
    assert [(item.rule, item.message) for item in blocking] == [
        ("config-weakened", "a verification setting was weakened: widened `extend-exclude`: demo")] or \
        [item.rule for item in blocking] == ["config-weakened"] and "demo" in blocking[0].message
    pyproject.write_text(PYPROJECT.replace("line-length = 100", "line-length = 100\nextend-exclude = ['build']"),
                         encoding="utf-8")
    assert not _integrity(project).blocking


def test_jsunit_parser_reports_fast_check_counterexample_once_with_replay_seed():
    output = (" FAIL  test/cart.property.test.ts > cart properties > total equals the sum\n"
              "Error: Property failed after 3 tests\n"
              '{ seed: -683546098, path: "1:1:3", endOnFailure: true }\n'
              "Counterexample: [{\"coupon\":5}]\n"
              "Property failed after 3 tests\n"
              '{ seed: -683546098, path: "1:1:3", endOnFailure: true }\n'
              "Counterexample: [{\"coupon\":5}]\n"
              " Test Files  1 failed | 3 passed (4)\n")
    status, _, diagnostics = parsers.parse("jsunit", 1, output, "vitest")
    messages = [item.message for item in diagnostics]
    assert status is Status.FAILED
    assert messages.count('counterexample (shrunk): [{"coupon":5}]') == 1
    assert messages.count("Property failed after 3 tests") == 1
    assert any("seed: -683546098" in message and "1:1:3" in message for message in messages)
