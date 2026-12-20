import io
import json
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from hipson.checks import activate, contracts, gitutil, hooks, planner, runner
from hipson.checks.model import CheckSpec, Status


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path / ".config"),
               HIPSON_HOME=str(tmp_path / "hipson-home"), GIT_CONFIG_NOSYSTEM="1")
    with patch.dict(os.environ, env, clear=True), patch.object(tempfile, "tempdir", str(tmp_path)):
        yield


def _git(project, *args):
    return subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True, text=True,
                          timeout=20).stdout.strip()


def _commit(project):
    _git(project, "add", "-A")
    _git(project, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "snapshot")
    return _git(project, "rev-parse", "HEAD")


def _project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q")
    return project


def _check(check_id, *, tier=1, **kwargs):
    return CheckSpec(id=check_id, kind="contract", tier=tier, component=".", reason="regression test", **kwargs)


def _plan(*checks, base="HEAD"):
    return planner.Plan(mode="fast", base=base, changed=[], checks=list(checks))


def _stop(project, budget):
    out = io.StringIO()
    assert hooks.run("stop", client="claude", budget=budget, mode="fast",
                     stdin=io.StringIO(json.dumps({"cwd": str(project)})), stdout=out) == 0
    return json.loads(out.getvalue())


def test_cache_binds_results_to_resolved_base_and_keep_going(tmp_path):
    project = _project(tmp_path)
    document = project / "openapi.json"
    document.write_text('{"paths": {"/gone": {"get": {}}}}', encoding="utf-8")
    older = _commit(project)
    document.write_text('{"paths": {}}', encoding="utf-8")
    head = _commit(project)
    diff = _check("diff", internal="openapi-diff", scope=[document.name])
    plan = _plan(diff)

    assert runner.run_plan(plan, project)["status"] == "passed"
    assert runner.run_plan(replace(plan, base=head), project, reuse=True)["cached"]
    older_result = runner.run_plan(replace(plan, base=older), project, reuse=True)
    assert (older_result["status"], older_result["cached"]) == ("failed", False)

    later = _check("later", tier=2, argv=[sys.executable, "-c", "pass"], cwd=str(project))
    plan = _plan(diff, later, base=older)
    assert runner.run_plan(plan, project)["results"][1]["status"] == "skipped"
    kept_going = runner.run_plan(plan, project, keep_going=True, reuse=True)
    assert (kept_going["results"][1]["status"], kept_going["cached"]) == ("passed", False)
    assert runner.run_plan(plan, project, keep_going=True, reuse=True)["cached"]


def test_stop_shares_one_budget_and_cleans_up_interrupted_processes(tmp_path):
    project = _project(tmp_path)
    source = project / "notes.txt"
    source.write_text("before", encoding="utf-8")
    _commit(project)
    source.write_text("after", encoding="utf-8")
    plan = _plan(
        _check("static", argv=["static"], timeout=3),
        _check("tests", tier=2, argv=["tests"], timeout=9),
        _check("late", tier=2, argv=["late"], timeout=9),
    )
    clock = 100.0
    timeouts = {}

    def run_process(argv, *, cwd, timeout, env):
        nonlocal clock
        name = argv[0]
        timeouts[name] = timeout
        duration = {"static": 2.5, "tests": 9, "late": 1}[name]
        clock += min(duration, timeout)
        return (None, "", "timeout") if duration > timeout else (0, "", "")

    previous_handler = signal.getsignal(signal.SIGTERM)
    with (patch.object(hooks, "build_check_plan", return_value=(plan, None)),
          patch.object(runner.time, "monotonic", side_effect=lambda: clock),
          patch.object(runner, "run_process", side_effect=run_process)):
        message = _stop(project, budget=6)["systemMessage"]
        assert "late (inconclusive: time budget exhausted before this check ran)" in message
        assert timeouts == {"static": 3, "tests": 3.5}
        assert not (gitutil.state_dir(project) / runner.CACHE_FILE).exists()
        expired = runner.run_plan(plan, project, deadline=clock)
        assert {item["status"] for item in expired["results"]} == {"inconclusive"}

    with (patch.object(runner, "subprocess", wraps=subprocess, Popen=Mock(), TimeoutExpired=subprocess.TimeoutExpired)
          as process,
          patch.object(runner, "_kill_group") as kill_group):
        child = process.Popen.return_value
        for error in (RuntimeError("interrupted"), KeyboardInterrupt(), SystemExit(1)):
            child.communicate.side_effect = [error, (b"", None)]
            with pytest.raises(type(error)):
                runner.run_process(["check"], cwd=str(project), timeout=1, env={})
            kill_group.assert_called_once()
            assert kill_group.call_args.args[0] is child
            kill_group.reset_mock()

        def terminate(**kwargs):
            assert signal.getsignal(signal.SIGTERM) != previous_handler
            signal.raise_signal(signal.SIGTERM)

        child.communicate.side_effect = terminate
        with patch.object(hooks, "_stop", side_effect=lambda *args: runner.run_process(
            ["check"], cwd=str(project), timeout=1, env={}
        )), pytest.raises(SystemExit):
            _stop(project, budget=6)
        kill_group.assert_called_once()
    assert signal.getsignal(signal.SIGTERM) == previous_handler


def test_disable_keeps_skills_without_creation_proof_or_with_edits(tmp_path):
    project = _project(tmp_path)
    claude_path = ".claude/skills/hipson-verify/SKILL.md"
    codex_path = ".agents/skills/hipson-verify/SKILL.md"
    for relative in (claude_path, codex_path):
        path = project / relative
        path.parent.mkdir(parents=True)
        path.write_text("user-owned skill\n", encoding="utf-8")

    activate.enable(project, clients=["claude"])
    result = activate.disable(project)
    for relative in (claude_path, codex_path):
        assert (project / relative).exists(), relative
        assert any(relative in note and "kept" in note for note in result["notes"])

    (project / claude_path).unlink()
    (project / codex_path).unlink()
    activate.enable(project, clients=["claude", "codex"])
    created = (project / claude_path).read_bytes()
    codex = project / codex_path
    codex.write_bytes(codex.read_bytes() + b"\nUser edit\n")
    result = activate.disable(project)
    assert not (project / claude_path).exists()
    assert any(codex_path in note and "kept" in note for note in result["notes"])
    assert codex.read_bytes().endswith(b"User edit\n")
    (project / claude_path).parent.mkdir(parents=True, exist_ok=True)
    (project / claude_path).write_bytes(created)
    assert any(claude_path in note and "kept" in note for note in activate.disable(project)["notes"])


def test_activation_preserves_user_hooks_and_reserves_unique_backups(tmp_path):
    project = _project(tmp_path)
    settings = project / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    own = {"type": "command", "command": "hipson hook stop --client claude"}
    user = {"type": "command", "command": "echo 'user saw hipson hook stop'"}
    group = {"matcher": "user matcher", "hooks": [user]}
    user_hooks = {"Stop": [group, {"hooks": []}], "UserEmpty": [], "UserOther": {"custom": "value"}}
    mixed = {**user_hooks, "Stop": [{**group, "hooks": [own, user]}, {"hooks": []}]}
    settings.write_text(json.dumps({"hooks": mixed}), encoding="utf-8")

    codex_settings = project / ".codex" / "hooks.json"
    codex_settings.parent.mkdir()
    mcp = project / ".mcp.json"
    mcp.write_text('{"mcpServers": null}', encoding="utf-8")
    codex_settings.write_text('{"hooks": null}', encoding="utf-8")
    with patch.object(activate.time, "strftime", return_value="20000101-000000"):
        first = activate.enable(project, clients=["claude"])
        enabled = json.loads(settings.read_text(encoding="utf-8"))
        assert enabled["hooks"]["Stop"][:2] == user_hooks["Stop"]

        second = activate.enable(project, clients=["codex"], mcp=True)
        assert first["backup_dir"] != second["backup_dir"]
        assert not second["errors"]
        saved = gitutil.state_dir(project) / "backups"
        manifests = [json.loads(path.read_text(encoding="utf-8")) for path in saved.glob("*/manifest.json")]
        assert len(manifests) == 2
        original = next(change["backup"] for change in first["changes"] if change["path"].endswith("settings.local.json"))
        assert json.loads(Path(original).read_text(encoding="utf-8")) == {"hooks": mixed}

        settings.write_text(json.dumps({"hooks": mixed}), encoding="utf-8")
        codex_settings.write_text('{"hooks": null}', encoding="utf-8")
        mcp.write_text('{"mcpServers": null}', encoding="utf-8")
        result = activate.disable(project)
        assert not result["errors"]
        assert json.loads(settings.read_text(encoding="utf-8")) == {"hooks": user_hooks}
        assert json.loads(codex_settings.read_text(encoding="utf-8")) == {"hooks": None}
        assert json.loads(mcp.read_text(encoding="utf-8")) == {"mcpServers": None}


def test_openapi_handles_yaml_json_types_and_parser_errors(tmp_path):
    project = _project(tmp_path)
    path = project / "openapi.yaml"
    yaml = """\
paths:
  /example:
    get:
      responses:
        200: {description: OK}
        default: {description: Error}
x-dates: [2026-01-02, 2026-01-02T03:04:05Z]
"""
    data = {"paths": {"/example": {"get": {"responses": {
        "200": {"description": "OK"}, "default": {"description": "Error"},
    }}}}, "x-dates": ["2026-01-02", "2026-01-02T03:04:05+00:00"]}
    path.write_text(yaml, encoding="utf-8")
    base = _commit(project)
    diff = _check("diff", scope=[path.name])
    drift = _check("drift", cwd=str(project), scope=["main:app", path.name])

    assert contracts.compare(contracts.load_document(yaml, path.name), data) == ([], [])
    with patch.object(runner, "run_process", return_value=(0, json.dumps(data), "")):
        assert contracts.openapi_drift_result(drift, project).status is Status.PASSED
        path.write_text("paths: [\n", encoding="utf-8")
        for result in (contracts.openapi_diff_result(diff, project, base),
                       contracts.openapi_drift_result(drift, project)):
            assert result.status is Status.INCONCLUSIVE
            assert "expected the node content" in result.summary
