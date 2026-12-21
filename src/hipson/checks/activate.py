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
from collections.abc import Collection
from itertools import count
from pathlib import Path
from typing import Any

from hipson.checks import gitutil
from hipson.checks.hooks import hipson_command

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
   `--baseline` replays failures on the base and splits them into new, changed, inherited and uncertain.
   Leave inherited ones alone unless the task asks for them, and mention them. The status stays failed.
2. Fix what failed. Each failure lists file:line, the counterexample or `curl` reproduction, and a rerun command.
3. Bug fix? Write the regression test first, then `{cmd} prove` - it must fail on the base revision and pass now.
   `{cmd} prove --gaps` lists the parts of the change that no test notices, `{cmd} prove --gap <id> <test>` shows
   whether a test closes one. A gap is a missing test or an unintended change, not a proven bug: decide which.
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


def _hook_entries(client: str, command: list[str], stop_policy: str = "strict",
                  surface_gaps: bool = False) -> dict[str, list[dict[str, Any]]]:
    base = shlex.join(command)
    policy = "" if stop_policy == "strict" else f" --policy {stop_policy}"
    policy += " --gaps" if surface_gaps else ""
    return {
        "SessionStart": [{"hooks": [{"type": "command", "command": f"{base} hook session-start --client {client}{policy}",
                                     "timeout": 30}]}],
        "Stop": [{"hooks": [{"type": "command", "command": f"{base} hook stop --client {client}{policy}",
                             "timeout": 300}]}],
    }


def _is_ours(hook: Any) -> bool:
    command = hook.get("command") if isinstance(hook, dict) else None
    if not isinstance(command, str):
        return False
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    if any(token in ("&&", "||", ";", "|", "&", ">", ">>", "<") or token.endswith(";") for token in args):
        return False  # a compound command is the user's, even if it calls Hipson
    return args[1:4] == ["-m", "hipson", "hook"] or (
        args[1:2] == ["hook"] and Path(args[0]).name in ("hipson", "hipson.exe")
    )


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class _Session:
    def __init__(self, project: Path, dry_run: bool) -> None:
        self.project = project
        self.dry_run = dry_run
        self.changes: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.notes: list[str] = []
        self._backup_dir: Path | None = None

    @property
    def backup_dir(self) -> Path:
        if self._backup_dir is not None:
            return self._backup_dir
        root = gitutil.state_dir(self.project) / "backups"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for attempt in count():  # a unique directory even for two runs in the same second
            directory = root / (stamp if attempt == 0 else f"{stamp}-{attempt:08d}")
            try:
                directory.mkdir(parents=True)
            except FileExistsError:
                continue
            self._backup_dir = directory
            return directory
        raise RuntimeError("unreachable: count() is infinite")

    def write(self, relative: str, text: str, action: str) -> None:
        path = self.project / relative
        existed = path.exists()
        raw = path.read_bytes() if existed else b""
        before = raw.decode("utf-8").replace("\r\n", "\n") if existed else None
        if before == text:
            return
        newline = "\r\n" if b"\r\n" in raw else "\n"  # keep an existing file's line endings
        content = text.replace("\n", newline).encode("utf-8")
        entry: dict[str, Any] = {"path": relative, "action": action, "existed": existed, "sha256": _digest(content)}
        if existed:
            entry["previous_sha256"] = _digest(raw)
        if not self.dry_run:
            if existed:
                backup = self.backup_dir / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, backup)
                entry["backup"] = str(backup)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.changes.append(entry)

    def delete(self, relative: str, action: str) -> None:
        """Remove a file that Hipson created, and the directories this leaves empty."""
        self.changes.append({"path": relative, "action": action})
        if self.dry_run:
            return
        path = self.project / relative
        backup = self.backup_dir / relative
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup)
        path.unlink()
        parent = path.parent
        while parent != self.project and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent

    def finish(self, kind: str) -> dict[str, Any]:
        manifest = {"kind": kind, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "project": str(self.project),
                    "changes": self.changes, "notes": self.notes, "errors": self.errors, "dry_run": self.dry_run}
        if not self.dry_run and self.changes:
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
    _strip_hooks(data, entries)
    if data.get("hooks") is None:
        data["hooks"] = {}
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks is not a JSON object")
    for event, groups in entries.items():
        existing = hooks.get(event)
        if existing is None:
            existing = []
        if not isinstance(existing, list):
            raise ValueError(f"hooks.{event} is not a JSON array")
        hooks[event] = existing + groups
    return data


def _strip_hooks(data: dict[str, Any], events: Collection[str] | None = None) -> tuple[dict[str, Any], int]:
    removed = 0
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return data, 0
    for event, groups in list(hooks.items()):
        if (events is not None and event not in events) or not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            commands = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(commands, list):
                remaining = [hook for hook in commands if not _is_ours(hook)]
                if len(remaining) != len(commands):
                    removed += len(commands) - len(remaining)
                    if remaining:
                        kept.append({**group, "hooks": remaining})
                    continue
            kept.append(group)
        if kept:
            hooks[event] = kept
        elif groups:
            del hooks[event]
    if removed and not hooks:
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
    # gitignore has no trailing comments: the marker goes on its own line, before the pattern
    line = f"# added by hipson enable\n/{relative}"
    if line not in current:
        session.notes.append(f"added /{relative} to .git/info/exclude")
        if not session.dry_run:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as handle:
                handle.write(("" if current.endswith("\n") or not current else "\n") + line + "\n")


def enable(project: Path, *, clients: list[str], shared: bool = False, mcp: bool = False, agents_md: bool = False,
           dry_run: bool = False, stop_policy: str = "strict", surface_gaps: bool = False) -> dict[str, Any]:
    if stop_policy not in ("strict", "baseline"):
        raise ValueError(f"unknown stop policy {stop_policy!r}")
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
            data = _merge_hooks(_load_json(project / relative), _hook_entries(client, command, stop_policy, surface_gaps))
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
            if data.get("mcpServers") is None:
                data["mcpServers"] = {}
            servers = data["mcpServers"]
            if not isinstance(servers, dict):
                raise ValueError("mcpServers is not a JSON object")
            servers["hipson-dev"] = {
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
    created = _created_files(project)
    for relative in (".claude/settings.local.json", ".claude/settings.json", ".codex/hooks.json"):
        path = project / relative
        if not path.exists():
            continue
        try:
            data, removed = _strip_hooks(_load_json(path))
        except (ValueError, OSError) as exc:
            session.errors.append(f"{relative}: {exc}; left unchanged")
            continue
        if removed and not data and relative in created:
            session.delete(relative, "delete file created by enable")
        elif removed:
            session.write(relative, json.dumps(data, indent=2) + "\n", f"remove {removed} hook(s)")
    for relative in (".claude/skills/hipson-verify/SKILL.md", ".agents/skills/hipson-verify/SKILL.md"):
        path = project / relative
        if not path.exists():
            continue
        if relative not in created:
            session.notes.append(f"Hipson kept {relative} because it has no creation record")
            continue
        try:
            digest = _digest(path.read_bytes())
        except OSError as exc:
            session.notes.append(f"Hipson kept {relative} because it could not be read ({exc})")
            continue
        if created[relative] != digest:
            session.notes.append(f"Hipson kept {relative} because it was edited after enable")
            continue
        session.delete(relative, "delete skill")
    mcp = project / ".mcp.json"
    if mcp.exists():
        try:
            data = _load_json(mcp)
            servers = data.get("mcpServers")
            if isinstance(servers, dict) and "hipson-dev" in servers:
                del servers["hipson-dev"]
                if data == {"mcpServers": {}} and ".mcp.json" in created:
                    session.delete(".mcp.json", "delete file created by enable")
                else:
                    session.write(".mcp.json", json.dumps(data, indent=2) + "\n", "remove MCP server hipson-dev")
        except (ValueError, OSError) as exc:
            session.errors.append(f".mcp.json: {exc}; left unchanged")
    agents = project / "AGENTS.md"
    if agents.exists():
        text = agents.read_text(encoding="utf-8")
        start, end = text.find(AGENTS_START), text.find(AGENTS_END)
        if start != -1 and end > start:
            stripped = (text[:start].rstrip("\n") + "\n" + text[end + len(AGENTS_END):].lstrip("\n")).rstrip("\n")
            if not stripped.strip() and "AGENTS.md" in created:
                session.delete("AGENTS.md", "delete file created by enable")
            else:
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
        if not isinstance(data, dict):
            continue
        for change in data.get("changes", []):
            if data.get("kind") == "enable":
                path = change.get("path")
                if change.get("existed") is False and change.get("sha256"):
                    created[path] = change["sha256"]
                elif (change.get("sha256") and path in created
                      and change.get("previous_sha256") == created[path]):  # a later enable rewrote our own file
                    created[path] = change["sha256"]
                else:
                    created.pop(path, None)
            elif data.get("kind") == "disable" and str(change.get("action")).startswith("delete "):
                created.pop(change["path"], None)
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
