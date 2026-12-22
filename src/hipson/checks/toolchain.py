"""Executable resolution with project-local tools first and Windows/WSL awareness.

Order: `HIPSON_TOOL_<NAME>` override, the component's and project's virtualenv, `node_modules/.bin`,
then PATH. On WSL, Windows executables under /mnt/<drive>/ are ignored when a Linux one exists, because
running a Windows binary against a Linux tree mixes path conventions and is slow.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

WINDOWS = sys.platform == "win32"
_WSL_MOUNT = re.compile(r"^/mnt/[a-z]/")
_WSL_UNC = re.compile(r"^(?:\\\\|//)(?:wsl\$|wsl\.localhost)[\\/]([^\\/]+)[\\/]?(.*)$", re.IGNORECASE)


def is_wsl() -> bool:
    if WINDOWS:
        return False
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8").lower()
    except OSError:
        return False


def _env_override(name: str) -> str | None:
    key = "HIPSON_TOOL_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()
    value = os.environ.get(key, "").strip()
    return value or None


def _local_bins(root: Path) -> list[Path]:
    if WINDOWS:
        return [root / ".venv" / "Scripts", root / "node_modules" / ".bin"]
    return [root / ".venv" / "bin", root / "node_modules" / ".bin"]


def _candidate_names(name: str) -> list[str]:
    if not WINDOWS:
        return [name]
    extensions = [ext.lower() for ext in os.environ.get("PATHEXT", ".EXE;.CMD;.BAT").split(";") if ext]
    return [name + ext for ext in extensions] + [name]


def which_all(name: str) -> list[str]:
    """Every PATH hit in order (duplicate installations are a common source of version confusion)."""
    hits: list[str] = []
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        for candidate in _candidate_names(name):
            path = Path(directory) / candidate
            if path.is_file() and os.access(path, os.X_OK):
                resolved = str(path)
                if resolved not in hits:
                    hits.append(resolved)
                break
    return hits


def find_executable(name: str, *roots: Path) -> str | None:
    """Resolve `name`, preferring tools installed for the project itself."""
    override = _env_override(name)
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    for root in roots:
        for directory in _local_bins(root):
            for candidate in _candidate_names(name):
                path = directory / candidate
                if path.is_file():
                    return str(path)
    hits = which_all(name)
    if not hits:
        return None
    if is_wsl():
        linux = [hit for hit in hits if not _WSL_MOUNT.match(hit)]
        if linux:
            return linux[0]
    return hits[0]


def python_for(component: Path, project: Path) -> list[str] | None:
    """The interpreter that has the project's dependencies, as an argv prefix."""
    for root in (component, project):
        for relative in ((".venv", "Scripts", "python.exe") if WINDOWS else (".venv", "bin", "python"),):
            path = root.joinpath(*relative)
            if path.is_file():
                return [str(path)]
    for root in (component, project):
        if (root / "uv.lock").is_file():
            uv = find_executable("uv")
            if uv:
                # --project keeps the environment stable when a check runs from a scratch directory
                return [uv, "run", "--no-sync", "--project", str(root), "python"]
    for name in ("python", "python3") if WINDOWS else ("python3", "python"):
        found = find_executable(name)
        if found and not _is_store_placeholder(found):
            return [found]
    return None


@lru_cache(maxsize=8)
def _is_store_placeholder(executable: str) -> bool:
    """Windows puts `python3.exe` stubs on PATH that only advertise the Microsoft Store; a real one there runs."""
    if not WINDOWS or "windowsapps" not in executable.lower():
        return False
    try:
        return subprocess.run([executable, "-c", ""], capture_output=True, timeout=30).returncode != 0
    except (OSError, subprocess.SubprocessError):
        return True


_MODULE_PROBE = (
    "import importlib.util as u, json, sys\n"
    "print(json.dumps({m: u.find_spec(m) is not None for m in sys.argv[1:]}))"
)


@lru_cache(maxsize=32)
def python_paths(python: tuple[str, ...], cwd: str) -> tuple[str, ...]:
    """The interpreter's import path without the current directory, including what .pth files of editable installs add."""
    try:
        completed = subprocess.run([*python, "-X", "utf8", "-c", "import sys; print('\\n'.join(sys.path[1:]))"], cwd=cwd,
                                   capture_output=True, text=True, encoding="utf-8", timeout=30)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ()
    return tuple(line for line in completed.stdout.splitlines() if line) if completed.returncode == 0 else ()


def python_modules(python: tuple[str, ...], modules: tuple[str, ...], cwd: str) -> dict[str, bool]:
    """Which modules the project interpreter can import (one subprocess for all of them)."""
    return dict(_python_modules(python, modules, cwd))


@lru_cache(maxsize=32)
def _python_modules(python: tuple[str, ...], modules: tuple[str, ...], cwd: str) -> tuple[tuple[str, bool], ...]:
    import json

    try:
        completed = subprocess.run([*python, "-c", _MODULE_PROBE, *modules], cwd=cwd, capture_output=True,
                                   text=True, timeout=30)
        found = json.loads(completed.stdout or "{}") if completed.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        found = {}
    return tuple((module, bool(found.get(module, False))) for module in modules)


@lru_cache(maxsize=64)
def tool_version(executable: str) -> str:
    try:
        completed = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (completed.stdout or completed.stderr or "").strip().splitlines()
    return text[0][:120] if text else ""


def path_warnings(project: Path) -> list[str]:
    """Cross-OS pitfalls that make tools slow or wrong."""
    warnings: list[str] = []
    text = str(project)
    if WINDOWS:
        match = _WSL_UNC.match(text)
        if match:
            distro, rest = match.group(1), match.group(2).replace("\\", "/")
            warnings.append(
                f"project is inside WSL ({distro}); run tools there, not from Windows: "
                f"wsl.exe -d {distro} --cd /{rest} -- hipson ..."
            )
    elif is_wsl() and _WSL_MOUNT.match(text + "/"):
        warnings.append(
            "project is on a Windows drive mounted in WSL (/mnt/...): file access is slow and tools installed "
            "for Windows (node_modules, .venv) do not work from Linux; keep WSL projects under the Linux home"
        )
    return warnings
