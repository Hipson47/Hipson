"""Check statuses, specs, results and the report shape.

A missing tool, a timeout or an unparseable result is never reported as a pass: only a check that ran
to completion and whose tool reported success is `passed`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

REPORT_SCHEMA = "hipson.check/1"


class Status(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    UNAVAILABLE = "unavailable"
    INCONCLUSIVE = "inconclusive"
    NOT_APPLICABLE = "not_applicable"


# What a pass of each kind means. Every result carries this text so a pass is never read as more than it is.
GUARANTEES: dict[str, str] = {
    "lint": "configured lint rules hold for the checked files",
    "types": "the type checker found no errors in its configured scope (unannotated code is only partly checked)",
    "tests": "the selected example-based tests passed on this exact tree; behavior they do not exercise is unknown",
    "property": "no counterexample was found in the sampled inputs (property-based testing, not a proof)",
    "contract": "the API contract checks passed for the generated or compared cases (sampled, not exhaustive)",
    "model-sim": "no invariant violation in the sampled executions of the model (random simulation, not exhaustive)",
    "model-check": "no invariant violation in any execution up to the configured bound (bounded model checking)",
    "bounded-proof": "the property holds for every input within the harness bounds and unwinding limits "
                     "(bounded model checking; nothing is proved beyond those bounds)",
    "db": "migration and constraint checks passed on an isolated database",
    "integrity": "the diff contains no unacknowledged weakening of tests, assertions, type checks or specifications",
    "regression": "the test fails on the base tree and passes on the current tree, so it detects the change",
    "build": "the project builds or compiles in its configured scope",
}


@dataclass
class Diagnostic:
    tool: str
    message: str
    path: str = ""
    line: int = 0
    column: int = 0
    code: str = ""
    severity: str = "error"
    node: str = ""  # test id that selects exactly this failure, when the tool has one
    digest: str = ""  # of everything the tool printed about this failure; the message can be cut short

    def render(self) -> str:
        where = self.path
        if where and self.line:
            where += f":{self.line}"
            if self.column:
                where += f":{self.column}"
        code = f" [{self.code}]" if self.code else ""
        prefix = f"{where}: " if where else ""
        return f"{prefix}{self.message}{code}"


@dataclass
class CheckSpec:
    """One selected check. `argv` is run without a shell; `internal` checks run in-process."""

    id: str
    kind: str
    tier: int
    component: str
    reason: str
    argv: list[str] = field(default_factory=list)
    cwd: str = ""
    tool: str = ""
    parser: str = "generic"
    timeout: int = 600
    env: dict[str, str] = field(default_factory=dict)
    unavailable: str = ""
    fix: str = ""
    scope: list[str] = field(default_factory=list)
    internal: str = ""
    note: str = ""

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        if not data["env"]:
            data.pop("env")
        return {key: value for key, value in data.items() if value not in ("", [], None)}


@dataclass
class CheckResult:
    id: str
    kind: str
    status: Status
    summary: str
    component: str = "."
    duration_ms: int = 0
    exit_code: int | None = None
    argv: list[str] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    tail: str = ""
    fix: str = ""
    note: str = ""
    cached: bool = False

    @property
    def guarantee(self) -> str:
        return GUARANTEES.get(self.kind, "")

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "status": self.status.value,
            "summary": self.summary,
            "component": self.component,
            "duration_ms": self.duration_ms,
        }
        if self.exit_code is not None:
            data["exit_code"] = self.exit_code
        if self.argv:
            data["argv"] = self.argv
        if self.diagnostics:
            data["diagnostics"] = [{key: value for key, value in asdict(item).items() if key not in ("node", "digest") or value}
                                   for item in self.diagnostics]
        for key in ("tail", "fix", "note"):
            if getattr(self, key):
                data[key] = getattr(self, key)
        if self.status is Status.PASSED and self.guarantee:
            data["guarantee"] = self.guarantee
        if self.cached:
            data["cached"] = True
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CheckResult:
        return cls(
            id=str(data["id"]),
            kind=str(data["kind"]),
            status=Status(data["status"]),
            summary=str(data.get("summary", "")),
            component=str(data.get("component", ".")),
            duration_ms=int(data.get("duration_ms", 0)),
            exit_code=data.get("exit_code"),
            argv=list(data.get("argv", [])),
            diagnostics=[Diagnostic(**item) for item in data.get("diagnostics", [])],
            tail=str(data.get("tail", "")),
            fix=str(data.get("fix", "")),
            note=str(data.get("note", "")),
        )


def overall_status(results: list[CheckResult]) -> Status:
    """Failed beats everything; a check that could not run makes the whole result inconclusive.

    `skipped` is a deliberate selection (an earlier tier failed, or the mode left it out) and is reported,
    but it does not turn a run of passing checks into a failure.
    """
    statuses = {result.status for result in results}
    if Status.FAILED in statuses:
        return Status.FAILED
    if statuses & {Status.INCONCLUSIVE, Status.UNAVAILABLE}:
        return Status.INCONCLUSIVE
    if Status.PASSED in statuses:
        return Status.PASSED
    if Status.SKIPPED in statuses:
        return Status.SKIPPED
    return Status.NOT_APPLICABLE


def counts(results: list[CheckResult]) -> dict[str, int]:
    tally: dict[str, int] = {}
    for result in results:
        tally[result.status.value] = tally.get(result.status.value, 0) + 1
    return tally


MAX_DIAGNOSTICS_PER_CHECK = 8


def render_feedback(results: list[CheckResult], *, verbose: bool = False, max_diagnostics: int = MAX_DIAGNOSTICS_PER_CHECK
                    ) -> str:
    """Compact text for an agent: what failed, where, and the exact command to rerun. Passes stay one line."""
    lines: list[str] = []
    order = {Status.FAILED: 0, Status.INCONCLUSIVE: 1, Status.UNAVAILABLE: 2, Status.SKIPPED: 3,
             Status.PASSED: 4, Status.NOT_APPLICABLE: 5}
    for result in sorted(results, key=lambda item: (order[item.status], item.id)):
        seconds = f" {result.duration_ms / 1000:.1f}s" if result.duration_ms else ""
        cached = " (cached)" if result.cached else ""
        lines.append(f"{result.status.value.upper()} {result.id}{seconds}{cached}: {result.summary}")
        if result.status is Status.PASSED and not verbose:
            continue
        shown = result.diagnostics[:max_diagnostics]
        for diagnostic in shown:
            lines.append(f"  - {diagnostic.render()}")
        if len(result.diagnostics) > len(shown):
            lines.append(f"  ... {len(result.diagnostics) - len(shown)} more")
        if result.status in (Status.FAILED, Status.INCONCLUSIVE) and not shown and result.tail:
            for tail_line in result.tail.strip().splitlines()[-12:]:
                lines.append(f"  | {tail_line}")
        if result.fix:
            lines.append(f"  fix: {result.fix}")
        if result.note:
            lines.append(f"  note: {result.note}")
        if result.status is Status.FAILED and result.argv:
            lines.append(f"  rerun: {' '.join(quote(part) for part in result.argv)}")
    return "\n".join(lines)


def quote(part: str) -> str:
    if not part or any(char in part for char in " \t\"'$`\\|&;<>()*?[]{}"):
        return "'" + part.replace("'", "'\\''") + "'"
    return part
