"""Small, side-effect-free git helpers for change detection and tree fingerprints.

Configured clean/smudge/process filter drivers are disabled for every diff so reading a diff never
executes repository-configured commands; textconv and external diff drivers are disabled too.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

TIMEOUT = 60


class GitError(RuntimeError):
    """Git failed inside a repository, so the change is unknown. That must never look like "nothing changed"."""


def run_git(project: Path, *args: str, check: bool = False, timeout: int = TIMEOUT) -> subprocess.CompletedProcess[bytes]:
    completed = subprocess.run(["git", "-C", str(project), *args], capture_output=True, timeout=timeout)
    if check and completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr.decode('utf-8', 'replace').strip()}")
    return completed


def marked_root(path: Path) -> Path | None:
    """The nearest folder that holds a repository, whether or not git can open it."""
    here = path.resolve()
    return next((folder for folder in (here, *here.parents) if os.path.isfile(folder / ".git") or any(
        os.path.exists(folder / ".git" / name) for name in ("HEAD", "objects"))), None)


def git_root(path: Path) -> Path | None:
    """Root of the repository, None outside of one. A repository that git cannot open (damaged, owned by another user,
    git not installed) is an error."""
    try:
        completed = run_git(path, "rev-parse", "--show-toplevel")
        if completed.returncode == 0:
            return Path(completed.stdout.decode("utf-8", "surrogateescape").strip())
        said = completed.stderr.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        said = f"{type(exc).__name__}: {exc}"
    if marked_root(path) is not None:
        raise GitError(f"git could not open the repository: {said[:300]}")
    return None


def unknown_base(base: str) -> str:
    return f"unknown base revision {base}" + ("" if base == "HEAD" else "; in a shallow clone, fetch it first")


def git_dir(project: Path) -> Path | None:
    completed = run_git(project, "rev-parse", "--absolute-git-dir")
    if completed.returncode != 0:
        return None
    return Path(completed.stdout.decode("utf-8", "surrogateescape").strip())


def state_dir(project: Path) -> Path:
    """Per-worktree Hipson state inside the git dir (never tracked, never in the working tree)."""
    base = git_dir(project)
    if base is None and os.path.isdir(project / ".git" / "objects"):  # git cannot open it: `disable` still finds its records
        base = project / ".git"
    path = (base / "hipson") if base else (project / ".hipson" / "state")
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_atomic(path: Path, text: str) -> None:
    """Replace `path` in one step: two agent sessions in one worktree must never read half a file."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def resolve_ref(project: Path, ref: str) -> str | None:
    completed = run_git(project, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    if completed.returncode != 0:
        git_root(project)  # raises if the repository is the problem, not the revision
        if ref == "HEAD" and run_git(project, "rev-parse", "--verify", "--quiet", ref).returncode == 0:
            raise GitError("git could not read the commit that HEAD names")
        return None
    return completed.stdout.decode().strip()


def _filter_overrides(project: Path) -> list[str]:
    completed = run_git(project, "config", "--null", "--name-only", "--get-regexp", r"^filter\.")
    overrides: list[str] = []
    if completed.returncode == 0:
        for key in sorted(set(completed.stdout.split(b"\0")) - {b""}):
            leaf = key.rsplit(b".", 1)[-1]
            if leaf in (b"clean", b"smudge", b"process"):
                overrides += ["-c", os.fsdecode(key) + "="]
            elif leaf == b"required":
                overrides += ["-c", os.fsdecode(key) + "=false"]
    return overrides


def _output(project: Path, *args: str, errors: str = "surrogateescape") -> str:
    """What git says about the change."""
    completed = run_git(project, *args)
    if completed.returncode != 0 and git_dir(project) is not None:
        said = completed.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git could not read the change: {said[:300] or f'exit code {completed.returncode}'}")
    return completed.stdout.decode("utf-8", errors)


def untracked(project: Path) -> list[str]:
    return [name for name in _output(project, "ls-files", "-z", "--others", "--exclude-standard").split("\0") if name]


def changed_files(project: Path, base: str = "HEAD") -> list[str]:
    """Paths changed in the working tree relative to `base` (staged, unstaged, deleted) plus untracked files."""
    listed = _output(project, *_filter_overrides(project), "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
                     base, "--") if resolve_ref(project, base) else _output(project, "ls-files", "-z")
    names = [name for name in listed.split("\0") if name]
    for name in untracked(project):
        if name not in names:
            names.append(name)
    return names


def diff_text(project: Path, base: str = "HEAD", *, context: int = 0) -> str:
    """Unified diff of the working tree against `base`, plus untracked files rendered as additions."""
    parts: list[str] = []
    if resolve_ref(project, base):
        parts.append(_output(project, *_filter_overrides(project), "-c", "core.quotepath=off", "diff", "--no-ext-diff",
                             "--no-textconv", "--no-color", "--no-renames", f"-U{context}", base, "--", errors="replace"))
    for name in untracked(project):
        path = project / name
        try:
            data = path.read_bytes() if is_inside(project, name) else b"\0"
        except OSError:
            continue
        if b"\0" in data[:8000] or len(data) > 2_000_000:
            continue
        lines = data.decode("utf-8", "replace").splitlines()
        body = "\n".join("+" + line for line in lines)
        parts.append(f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
                     f"@@ -0,0 +1,{len(lines)} @@\n{body}\n")
    return "".join(parts)


def is_inside(project: Path, path: str) -> bool:
    """False for a link, and for a file reached through one that leads out of the project."""
    target = project / path
    return not target.is_symlink() and target.resolve().is_relative_to(project.resolve())


def read_text(project: Path, path: str) -> str | None:
    """Current content of a project file; None if it is missing or lies outside the project."""
    target = project / path
    if not is_inside(project, path) or not target.is_file():
        return None
    return target.read_text(encoding="utf-8-sig", errors="replace")


def is_ancestor(project: Path, ref: str) -> bool:
    """Whether `ref` is part of the history of HEAD, so its code has already been in this working tree."""
    return run_git(project, "merge-base", "--is-ancestor", ref, "HEAD").returncode == 0


def show(project: Path, ref: str, path: str) -> str | None:
    """Raw blob content of `path` (repository-root relative) at `ref`; no textconv, no filters."""
    completed = run_git(project, "cat-file", "blob", f"{ref}:{path}")
    if completed.returncode != 0:
        return None
    return completed.stdout.decode("utf-8", "replace")


def fingerprint(project: Path, base: str = "HEAD") -> str:
    """Identity of HEAD plus the content of every changed or untracked path (fast; no full-tree hash)."""
    digest = hashlib.sha256(b"hipson-check-fp-v1\0")
    head = resolve_ref(project, "HEAD") or "none"
    digest.update(head.encode() + b"\0")
    for name in sorted(changed_files(project, "HEAD")):
        digest.update(os.fsencode(name) + b"\0")
        path = project / name
        try:
            if path.is_file():
                digest.update(hashlib.sha256(path.read_bytes()).digest())
            else:
                digest.update(b"<missing>")
        except OSError:
            digest.update(b"<unreadable>")
    return digest.hexdigest()
