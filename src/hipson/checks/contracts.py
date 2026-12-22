"""API contract checks without network access: OpenAPI breaking-change diff and schema drift.

`openapi-diff` compares a committed OpenAPI document with its version at the base revision.
`openapi-drift` asks the project's own ASGI app for its schema (`app.openapi()`, in a subprocess of the
project's interpreter) and compares it with the committed document.

The breaking-change rules are deliberately conservative and documented, not a full OpenAPI semantics:
removed paths/operations/2xx responses, new required parameters or request properties, newly required
request bodies, removed request enum values, removed or no-longer-required response properties and type
changes. Composition keywords (anyOf/oneOf/allOf) are compared only structurally. References to other files
are not followed: a document that needs them is never reported as compared.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from hipson.checks import gitutil
from hipson.checks.model import CheckResult, CheckSpec, Diagnostic, Status

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
MAX_DEPTH = 12


def load_document(text: str, name: str) -> dict[str, Any]:
    if name.lower().endswith((".yaml", ".yml")):
        try:
            import yaml
        except ImportError as exc:
            raise ValueError("YAML OpenAPI documents need PyYAML in Hipson's environment") from exc
        try:
            data = _json_value(yaml.safe_load(text))
        except (yaml.YAMLError, RecursionError) as exc:
            raise ValueError(str(exc)) from exc
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not an OpenAPI object")
    return data


def _json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key.isoformat() if isinstance(key, date) else str(key): _json_value(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, date):
        return value.isoformat()
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError(f"unsupported YAML value: {type(value).__name__}")


class _Differ:
    def __init__(self, old: dict[str, Any], new: dict[str, Any]) -> None:
        self.old_doc = old
        self.new_doc = new
        self.breaking: list[str] = []
        self.other: list[str] = []
        self.unread: set[str] = set()  # references that lead out of the document or nowhere

    def resolve(self, doc: dict[str, Any], schema: Any) -> Any:
        seen = 0
        while isinstance(schema, dict) and "$ref" in schema and seen < MAX_DEPTH:
            ref = str(schema["$ref"])
            node: Any = doc if ref.startswith("#/") else None
            for part in ref[2:].split("/"):
                node = node.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(node, dict) else None
            if node is None:
                self.unread.add(ref)
            schema = node
            seen += 1
        return schema if isinstance(schema, dict) else {}

    def run(self) -> None:
        old_paths = self.old_doc.get("paths", {}) or {}
        new_paths = self.new_doc.get("paths", {}) or {}
        for path in sorted(set(new_paths) - set(old_paths)):
            self.other.append(f"added path {path}")
        for path, old_item in sorted(old_paths.items()):
            new_item = new_paths.get(path)
            if not isinstance(new_item, dict):
                self.breaking.append(f"removed path {path}")
                continue
            old_item, new_item = self.resolve(self.old_doc, old_item), self.resolve(self.new_doc, new_item)
            for method in HTTP_METHODS:
                if method in new_item and method not in old_item:
                    self.other.append(f"added operation {method.upper()} {path}")
                if method not in old_item:
                    continue
                where = f"{method.upper()} {path}"
                if method not in new_item:
                    self.breaking.append(f"removed operation {where}")
                    continue
                self.operation(where, old_item, new_item, old_item[method], new_item[method])

    def operation(self, where: str, old_item: dict[str, Any], new_item: dict[str, Any],
                  old: dict[str, Any], new: dict[str, Any]) -> None:
        def params(item: dict[str, Any], operation: dict[str, Any], doc: dict[str, Any]) -> dict[tuple[str, str], Any]:
            found = {}
            for raw in [*(item.get("parameters") or []), *(operation.get("parameters") or [])]:
                param = self.resolve(doc, raw)
                if param.get("name"):
                    found[(str(param.get("in", "")), str(param["name"]))] = param
            return found

        old_params = params(old_item, old, self.old_doc)
        new_params = params(new_item, new, self.new_doc)
        for key, param in new_params.items():
            if param.get("required") and not (old_params.get(key) or {}).get("required"):
                self.breaking.append(f"{where}: new required {key[0]} parameter `{key[1]}`")
        for key in old_params.keys() - new_params.keys():
            self.other.append(f"{where}: {key[0]} parameter `{key[1]}` removed")
        for key in old_params.keys() & new_params.keys():
            self.schema(f"{where} parameter `{key[1]}`", old_params[key].get("schema"), new_params[key].get("schema"),
                        request=True)
        old_body = self.resolve(self.old_doc, old.get("requestBody") or {})
        new_body = self.resolve(self.new_doc, new.get("requestBody") or {})
        if new_body.get("required") and not old_body.get("required"):
            self.breaking.append(f"{where}: request body became required")
        self.schema(f"{where} request", _json_schema(old_body), _json_schema(new_body), request=True)
        old_responses = old.get("responses") or {}
        new_responses = new.get("responses") or {}
        for code, old_response in old_responses.items():
            if not str(code).startswith("2"):
                continue
            new_response = new_responses.get(code)
            if new_response is None:
                self.breaking.append(f"{where}: response {code} removed")
                continue
            self.schema(f"{where} response {code}", _json_schema(self.resolve(self.old_doc, old_response)),
                        _json_schema(self.resolve(self.new_doc, new_response)), request=False)

    def schema(self, where: str, old: Any, new: Any, *, request: bool, depth: int = 0) -> None:
        if depth > MAX_DEPTH or old is None or new is None:
            return
        old = self.resolve(self.old_doc, old)
        new = self.resolve(self.new_doc, new)
        old_type, new_type = old.get("type"), new.get("type")
        if old_type and new_type and old_type != new_type:
            self.breaking.append(f"{where}: type changed from {old_type} to {new_type}")
            return
        old_enum, new_enum = old.get("enum"), new.get("enum")
        if request and isinstance(old_enum, list) and isinstance(new_enum, list):
            removed = [value for value in old_enum if value not in new_enum]
            if removed:
                self.breaking.append(f"{where}: enum values no longer accepted: {removed}")
        if not request and isinstance(old_enum, list) and isinstance(new_enum, list):
            added = [value for value in new_enum if value not in old_enum]
            if added:
                self.other.append(f"{where}: response enum gained values {added} (strict clients may reject them)")
        old_props = old.get("properties") or {}
        new_props = new.get("properties") or {}
        old_required = set(old.get("required") or [])
        new_required = set(new.get("required") or [])
        if request:
            for name in sorted(new_required - old_required):
                self.breaking.append(f"{where}: property `{name}` became required")
        else:
            for name in sorted(old_props.keys() - new_props.keys()):
                self.breaking.append(f"{where}: field `{name}` removed")
            for name in sorted((old_required - new_required) & new_props.keys()):
                self.breaking.append(f"{where}: field `{name}` is no longer guaranteed (not required)")
            for name in sorted(new_props.keys() - old_props.keys()):
                self.other.append(f"{where}: field `{name}` added")
        for name in sorted(old_props.keys() & new_props.keys()):
            self.schema(f"{where}.{name}", old_props[name], new_props[name], request=request, depth=depth + 1)
        if "items" in old and "items" in new:
            self.schema(f"{where}[]", old["items"], new["items"], request=request, depth=depth + 1)


def _json_schema(container: dict[str, Any]) -> Any:
    content = container.get("content") or {}
    for media in ("application/json", *content.keys()):
        if media in content:
            return (content[media] or {}).get("schema")
    return container.get("schema")  # Swagger 2


def compare(old: dict[str, Any], new: dict[str, Any]) -> tuple[list[str], list[str]]:
    differ = _Differ(old, new)
    differ.run()
    return differ.breaking, differ.other


def _outside(document: Any) -> set[str]:
    """References to other files, also below keywords that the rules do not compare."""
    found, left = set(), [document]
    while left:
        node = left.pop()
        if isinstance(node, dict):
            if isinstance(node.get("$ref"), str) and not node["$ref"].startswith("#"):
                found.add(node["$ref"])
            left += node.values()
        elif isinstance(node, list):
            left += node
    return found


def not_compared(old: dict[str, Any], new: dict[str, Any]) -> str:
    """Why "no breaking changes" would say too much about these two documents; "" if they were read completely."""
    if old == new:
        return ""
    if "paths" not in old and "paths" not in new:
        return "it has no paths, so it is a part of a contract that is split over files"
    differ = _Differ(old, new)
    differ.run()
    if unread := differ.unread | _outside(old) | _outside(new):
        return f"{len(unread)} reference(s) lead to other files or nowhere, e.g. {min(unread)[:120]}"
    return ""


def _diagnostics(path: str, breaking: list[str], other: list[str]) -> list[Diagnostic]:
    found = [Diagnostic(tool="openapi", message=item, path=path, code="breaking", severity="error")
             for item in breaking]
    found += [Diagnostic(tool="openapi", message=item, path=path, code="change", severity="info")
              for item in other[:20]]
    return found


def openapi_diff_result(spec: CheckSpec, project: Path, base: str) -> CheckResult:
    path = spec.scope[0]
    current_file = project / path
    if not current_file.is_file():
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.NOT_APPLICABLE,
                           summary=f"{path} was deleted; the removal itself is flagged by the integrity guard")
    old_text = gitutil.show(project, base, path)
    if old_text is None:
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.NOT_APPLICABLE,
                           summary=f"{path} is new; there is no previous contract to break")
    try:
        old = load_document(old_text, path)
        new = load_document(current_file.read_text(encoding="utf-8"), path)
    except (ValueError, OSError) as exc:
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE, summary=f"cannot parse: {exc}")
    breaking, other = compare(old, new)
    if breaking:
        return CheckResult(
            id=spec.id, kind=spec.kind, status=Status.FAILED, diagnostics=_diagnostics(path, breaking, other),
            summary=f"{len(breaking)} breaking change(s) against {base}",
            fix="keep the old contract, or version the API; an intended break must be acknowledged with "
                "`hipson: allow spec-weakened -- <reason>` and communicated to consumers")
    if reason := not_compared(old, new):
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE, diagnostics=_diagnostics(path, [], other),
                           summary=f"{path} changed, but was not compared completely: {reason}",
                           fix="compare the bundled contract, or check the parts that changed by hand")
    return CheckResult(id=spec.id, kind=spec.kind, status=Status.PASSED, diagnostics=_diagnostics(path, [], other),
                       summary=f"no breaking changes against {base} ({len(other)} compatible change(s))")


DRIFT_SCRIPT = (
    "import importlib, json, sys\n"
    "module, _, attr = sys.argv[1].partition(':')\n"
    "app = getattr(importlib.import_module(module), attr.removesuffix('()'))\n"
    "app = app() if attr.endswith('()') else app\n"
    "print(json.dumps(app.openapi(), sort_keys=True))\n"
)


def openapi_drift_result(spec: CheckSpec, project: Path, *, timeout: float | None = None) -> CheckResult:
    from hipson.checks.runner import run_process

    app, committed_path = spec.scope[0], spec.scope[1]
    cwd = Path(spec.cwd)
    paths = [str(cwd)] + ([str(cwd / "src")] if (cwd / "src").is_dir() else [])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([*paths, env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryDirectory(prefix="hipson-drift-") as scratch:  # factories may create local files
        code, output, error = run_process([*spec.argv, "-c", DRIFT_SCRIPT, app], cwd=scratch,
                                          timeout=spec.timeout if timeout is None else timeout, env=env)
    if error or code != 0:
        status = Status.UNAVAILABLE if error == "missing" else Status.INCONCLUSIVE
        return CheckResult(id=spec.id, kind=spec.kind, status=status, exit_code=code,
                           summary=f"could not generate the schema from {app}", tail=output[-2000:])
    try:
        generated = json.loads(output.strip().splitlines()[-1])
        committed = load_document((project / committed_path).read_text(encoding="utf-8"), committed_path)
    except (ValueError, IndexError, OSError) as exc:
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.INCONCLUSIVE, summary=f"cannot compare: {exc}")
    if json.dumps(generated, sort_keys=True) == json.dumps(committed, sort_keys=True):
        return CheckResult(id=spec.id, kind=spec.kind, status=Status.PASSED,
                           summary=f"{app} serves exactly the committed {committed_path}")
    breaking, other = compare(committed, generated)
    detail = f"{len(breaking)} breaking, {len(other)} other difference(s)" if breaking or other else \
        "documents differ in details the breaking-change rules do not classify"
    return CheckResult(
        id=spec.id, kind=spec.kind, status=Status.FAILED, diagnostics=_diagnostics(committed_path, breaking, other),
        summary=f"the implementation no longer matches the committed contract {committed_path}: {detail}",
        fix=("restore the contract in the implementation; if the change is intended, regenerate "
             f"{committed_path} and treat breaking items as an API version change"))
