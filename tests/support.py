"""Stdlib-only policy shared by the pytest and standalone test runners."""

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A Hipson worker's own context. When the suite runs inside a Hipson builder (Hipson building Hipson), these
# would make lead verification refuse (`verify.worker_context`) and point ledger writes at the real ledger.
WORKER_CONTEXT_VARIABLES = ("HIPSON_ROLE", "HIPSON_ASSIGNMENT", "HIPSON_TASK", "HIPSON_RUN_DB",
                            "HIPSON_RUN_USAGE_FILE", "HIPSON_FLOW_RESULT", "HIPSON_FLOW_BRIEF", "HIPSON_FLOW_STAGE")


def isolate_test_environment(directory: str) -> None:
    """Keep every test away from the developer's real ledger and Hipson home, and out of any worker context.

    A test that forgets --db, or a mutant under mutation testing that breaks the ledger path, would otherwise
    write to ~/.config/hipson/ledger.sqlite (it did: test tasks and a schema migration reached a real ledger).
    Tests that need other values still set them explicitly. Both runners call this before importing tests.
    """
    for name in WORKER_CONTEXT_VARIABLES:
        os.environ.pop(name, None)
    os.environ["HIPSON_LEDGER"] = os.path.join(directory, "ledger.sqlite")
    os.environ["HIPSON_HOME"] = os.path.join(directory, "home")

# Exact reasons only: missing tools, broken imports and other unexpected skips fail CI.
# Linux/WSL2 runs every integration. macOS lacks Linux process inspection, while native
# Windows also lacks POSIX process groups, chmod directory permissions and guaranteed symlinks.
LINUX_ONLY_SKIPS = frozenset({
    "requires Linux prctl subreaper and /proc zombie inspection",
    "requires Linux prctl child subreaping, /proc boot identity and SIGKILL process groups",
    "agent e2e harness is Linux/WSL2-only: requires /proc, prctl and Linux process groups",
})
PLATFORM_SKIP_REASONS = {
    "darwin": LINUX_ONLY_SKIPS | {
        "requires a filesystem that accepts file names that are not UTF-8 and FIFOs",
    },
    "win32": LINUX_ONLY_SKIPS | {
        "agent-run.sh requires Linux/WSL2 or macOS POSIX process groups; native Windows is unsupported",
        "Windows chmod cannot enforce POSIX directory/sidecar permissions; ACL errors are mocked separately",
        "requires POSIX directory mode bits and geteuid; Windows ACL errors are mocked separately",
        "Windows symlinks require Developer Mode or SeCreateSymbolicLinkPrivilege",
        "requires POSIX signals to interrupt hipson task do; Windows shares console Ctrl+C",
        "requires POSIX process inspection for verification descendant cleanup",
        "native probe Claude hook requires POSIX directory descriptors and no-follow open flags",
        "POSIX no-clobber placement only; Windows rename refuses an existing destination",
        "Windows file names cannot contain ':'",
        "requires descriptor-relative filesystem operations (dir_fd); Windows checks each path component instead",
        "requires a filesystem that accepts file names that are not UTF-8 and FIFOs",
        "backslashes are path separators on Windows",
    },
}


def skip_failure(reason: str) -> str | None:
    """Explain disallowed CI skips; local runs may skip unavailable prerequisites."""
    if not os.environ.get("CI"):
        return None
    if sys.platform == "linux":
        return f"Linux CI requires zero skipped tests: {reason}"
    if sys.platform in PLATFORM_SKIP_REASONS and reason not in PLATFORM_SKIP_REASONS[sys.platform]:
        return f"Unexpected {sys.platform} CI skip: {reason}"
    return None


def each(*cases):
    """Run a test once per case, each time in its own directory (scripts/run_tests.py gives tests only `tmp_path`)."""
    def decorate(test):
        def run(tmp_path):
            for number, case in enumerate(cases):
                directory = tmp_path / f"case{number}"
                directory.mkdir()
                try:
                    test(directory, *(case if isinstance(case, tuple) else (case,)))
                except Exception as exc:
                    exc.add_note(f"case {number}: {case!r}")
                    raise
        run.__name__, run.__doc__ = test.__name__, test.__doc__
        return run
    return decorate


def hipson_cli() -> str | None:
    """The installed CLI: HIPSON_BIN, then PATH, then this checkout's .venv (CI installs without one)."""
    # An explicit override is authoritative; do not hide a broken override with a fallback.
    venv_cli = ROOT / ".venv" / ("Scripts/hipson.exe" if sys.platform == "win32" else "bin/hipson")
    candidate = os.environ.get("HIPSON_BIN") or shutil.which("hipson") or str(venv_cli)
    return shutil.which(candidate)
