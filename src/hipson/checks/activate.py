"""Project-local, reversible activation for Claude Code and Codex.

`enable` adds, and `disable` removes, only Hipson's own entries:
- Claude Code: SessionStart + Stop hooks in `.claude/settings.local.json` (personal; added to
  `.git/info/exclude`) or `.claude/settings.json` with `--shared`; the `hipson-verify` skill in `.claude/skills`.
- Codex: the same hooks in `.codex/hooks.json` and the skill in `.agents/skills`. Codex runs project hooks only
  after the user reviews and trusts them (`/hooks`); Hipson never edits trust or permission settings.
- Optional: the lean MCP server in `.mcp.json`; a short marked section in AGENTS.md.

Every file is backed up before its first change (`<git-dir>/hipson/backups/<stamp>/`) and recorded in a
manifest. `disable` removes Hipson's entries from JSON settings (keeping anything the user added later),
deletes created files only if they are unchanged, and strips the marked AGENTS.md section. Global settings
(~/.claude, ~/.codex) are never touched.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from hipson.checks import gitutil
from hipson.checks.hooks import hipson_command

MARKER = "hipson hook"
AGENTS_START = "<!-- hipson:verify:start -->"
AGENTS_END = "<!-- hipson:verify:end -->"
SKILL_NAME = "hipson-verify"

SKILL = """---
name: hipson-verify
description: Verify a code change with Hipson before calling it done - runs the checks that fit the change (lint, types, impacted tests, property tests, API contract fuzzing, Quint/Kani models), screens the diff for weakened tests, and proves that a new regression test catches the bug. Use after implementing or fixing code, when a Hipson stop-hook blocks, or when asked whether a change is verified.
---

# Verify with Hipson

Hipson picks checks from what the project already uses; it never invents a toolchain.

1. `{cmd} check` - standard verification of your change against HEAD (`--base <ref>` for a branch).
   Fast change-scoped run: `--mode fast` (what the stop hook runs). Everything: `--mode deep`.
   Statuses: passed, failed, skipped, unavailable, inconclusive, not_applicable. A missing tool is never a pass;
   each pass states what it guarantees (a sampled property test is not a proof).
2. Fix what failed. Each failure lists file:line, the counterexample or `curl` reproduction, and a rerun command.
3. Bug fix? Write the regression test first, then `{cmd} prove` - it must fail on the base revision and pass now.
4. `{cmd} guard` screens the diff for removed tests or assertions, skips, focus, blanket suppressions,
   weakened checker/CI config, trivial asserts and weakened specs. If a weakening is intended, add
   `hipson: allow <rule> -- <reason>` on an added line in that file; the reason is shown to reviewers.
   Never weaken a check to get a pass.

Navigation: use the language server tools (definitions, references, rename) first. Hipson adds
`{cmd} code search '<pattern>'` (ast-grep structural search), `{cmd} code rewrite '<pattern>' --to '<new>'`
(dry run unless `--apply`), and `{cmd} code impact` (changed symbols and the tests that import them).

Report honestly: say which checks ran, which were unavailable or inconclusive, and what remains unverified.
"""

AGENTS_SECTION = """{start}
## Verification (Hipson)
Before calling work done run `{cmd} check`; fix failures instead of weakening checks. For bug fixes run
`{cmd} prove` on the regression test. Details: skill `hipson-verify`.
{end}
"""


def _hook_entries(client: str, command: list[str]) -> dict[str, list[dict[str, Any]]]:
    base = shlex.join(command)
    return {
        "SessionStart": [{"hooks": [{"type": "command", "command": f"{base} hook session-start --client {client}",
                                     "timeout": 30}]}],
        "Stop": [{"hooks": [{"type": "command", "command": f"{base} hook stop --client {client}",
                             "timeout": 300}]}],
    }


def _is_ours(group: dict[str, Any]) -> bool:
    return any(MARKER in str(hook.get("command", "")) for hook in group.get("hooks", []) if isinstance(hook, dict))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Session:
    def __init__(self, project: Path, dry_run: bool) -> None:
        self.project = project
        self.dry_run = dry_run
        self.changes: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.notes: list[str] = []
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.backup_dir = gitutil.state_dir(project) / "backups" / stamp if not dry_run else Path()

    def write(self, relative: str, text: str, action: str) -> None:
        path = self.project / relative
        existed = path.exists()
        before = path.read_text(encoding="utf-8") if existed else None
        if before == text:
            return
        entry: dict[str, Any] = {"path": relative, "action": action, "existed": existed, "sha256": _digest(text)}
        if not self.dry_run:
            if existed:
                backup = self.backup_dir / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, backup)
                entry["backup"] = str(backup)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.changes.append(entry)

    def finish(self, kind: str) -> dict[str, Any]:
        manifest = {"kind": kind, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "project": str(self.project),
                    "changes": self.changes, "notes": self.notes, "errors": self.errors, "dry_run": self.dry_run}
        if not self.dry_run and self.changes:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            (self.backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            manifest["backup_dir"] = str(self.backup_dir)
        return manifest


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def _merge_hooks(data: dict[str, Any], entries: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    hooks = data.setdefault("hooks", {})
    for event, groups in entries.items():
        existing = [group for group in hooks.get(event, []) if isinstance(group, dict) and not _is_ours(group)]
        hooks[event] = existing + groups
    return data


def _strip_hooks(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    removed = 0
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return data, 0
    for event in list(hooks):
        groups = hooks[event] if isinstance(hooks[event], list) else []
        kept = [group for group in groups if not (isinstance(group, dict) and _is_ours(group))]
        removed += len(groups) - len(kept)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks:
        data.pop("hooks")
    return data, removed


def _exclude_locally(session: _Session, relative: str) -> None:
    """Keep the personal settings file out of commits via .git/info/exclude (local to this clone)."""
    if gitutil.run_git(session.project, "check-ignore", "-q", relative).returncode == 0:
        return
    git_dir = gitutil.git_dir(session.project)
    if git_dir is None:
        return
    exclude = git_dir / "info" / "exclude"
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    line = f"/{relative}  # added by hipson enable"
    if line not in current:
        session.notes.append(f"added /{relative} to .git/info/exclude")
        if not session.dry_run:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as handle:
                handle.write(("" if current.endswith("\n") or not current else "\n") + line + "\n")


def enable(project: Path, *, clients: list[str], shared: bool = False, mcp: bool = False, agents_md: bool = False,
           dry_run: bool = False) -> dict[str, Any]:
    session = _Session(project, dry_run)
    command = [sys.executable, "-m", "hipson"]
    cmd_text = hipson_command()
    skill_text = SKILL.replace("{cmd}", cmd_text)
    for client in dict.fromkeys(clients):
        if client == "claude":
            relative = ".claude/settings.json" if shared else ".claude/settings.local.json"
            skill_path = ".claude/skills/hipson-verify/SKILL.md"
        else:
            relative = ".codex/hooks.json"
            skill_path = ".agents/skills/hipson-verify/SKILL.md"
            session.notes.append("Codex runs project hooks only after you review and trust them: open Codex in this "
                                 "project and approve them with /hooks (Hipson does not change trust settings)")
        try:
            data = _merge_hooks(_load_json(project / relative), _hook_entries(client, command))
        except (ValueError, OSError) as exc:
            session.errors.append(f"{relative}: {exc}; left unchanged")
            continue
        session.write(relative, json.dumps(data, indent=2) + "\n", f"add {client} hooks")
        if client == "claude" and not shared:
            _exclude_locally(session, relative)
        session.write(skill_path, skill_text, "add skill")
    if mcp:
        try:
            data = _load_json(project / ".mcp.json")
            data.setdefault("mcpServers", {})["hipson-dev"] = {
                "command": sys.executable, "args": ["-m", "hipson", "mcp", "serve", "--stdio", "--profile", "dev",
                                                    "--project", "."]}
            session.write(".mcp.json", json.dumps(data, indent=2) + "\n", "add MCP server hipson-dev")
            session.notes.append("Claude Code asks once before using a project MCP server from .mcp.json")
        except (ValueError, OSError) as exc:
            session.errors.append(f".mcp.json: {exc}; left unchanged")
    if agents_md:
        path = project / "AGENTS.md"
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        if AGENTS_START not in current:
            block = AGENTS_SECTION.format(start=AGENTS_START, end=AGENTS_END, cmd=cmd_text)
            session.write("AGENTS.md", (current.rstrip("\n") + "\n\n" if current else "") + block, "add section")
    return session.finish("enable")


def disable(project: Path, *, dry_run: bool = False) -> dict[str, Any]:
    session = _Session(project, dry_run)
    for relative in (".claude/settings.local.json", ".claude/settings.json", ".codex/hooks.json"):
        path = project / relative
        if not path.exists():
            continue
        try:
            data, removed = _strip_hooks(_load_json(path))
        except (ValueError, OSError) as exc:
            session.errors.append(f"{relative}: {exc}; left unchanged")
            continue
        if removed:
            session.write(relative, json.dumps(data, indent=2) + "\n", f"remove {removed} hook group(s)")
    created = _created_files(project)
    for relative in (".claude/skills/hipson-verify/SKILL.md", ".agents/skills/hipson-verify/SKILL.md"):
        path = project / relative
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        if relative in created and created[relative] != _digest(text):
            session.notes.append(f"{relative} was edited after enable; kept")
            continue
        session.changes.append({"path": relative, "action": "delete skill"})
        if not dry_run:
            backup = session.backup_dir / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
            path.unlink()
            parent = path.parent
            while parent != project and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
    mcp = project / ".mcp.json"
    if mcp.exists():
        try:
            data = _load_json(mcp)
            if "hipson-dev" in data.get("mcpServers", {}):
                del data["mcpServers"]["hipson-dev"]
                session.write(".mcp.json", json.dumps(data, indent=2) + "\n", "remove MCP server hipson-dev")
        except (ValueError, OSError) as exc:
            session.errors.append(f".mcp.json: {exc}; left unchanged")
    agents = project / "AGENTS.md"
    if agents.exists():
        text = agents.read_text(encoding="utf-8")
        start, end = text.find(AGENTS_START), text.find(AGENTS_END)
        if start != -1 and end > start:
            stripped = (text[:start].rstrip("\n") + "\n" + text[end + len(AGENTS_END):].lstrip("\n")).rstrip("\n")
            session.write("AGENTS.md", stripped + "\n" if stripped else "", "remove section")
    return session.finish("disable")


def _created_files(project: Path) -> dict[str, str]:
    """sha256 of files that `enable` created (from manifests), to avoid deleting later user edits."""
    created: dict[str, str] = {}
    root = gitutil.state_dir(project) / "backups"
    for manifest in sorted(root.glob("*/manifest.json")):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("kind") != "enable":
            continue
        for change in data.get("changes", []):
            if not change.get("existed") and change.get("sha256"):
                created[change["path"]] = change["sha256"]
    return created


def render(result: dict[str, Any]) -> str:
    verb = "would change" if result.get("dry_run") else "changed"
    lines = [f"hipson {result['kind']}: {len(result['changes'])} file(s) {verb}"]
    lines += [f"  {item['action']}: {item['path']}" for item in result["changes"]]
    if result.get("backup_dir"):
        lines.append(f"backup: {result['backup_dir']}")
    lines += [f"note: {note}" for note in result.get("notes", [])]
    lines += [f"error: {error}" for error in result.get("errors", [])]
    if result["kind"] == "enable" and result["changes"] and not result.get("dry_run"):
        lines.append("undo: hipson disable")
    return "\n".join(lines)
