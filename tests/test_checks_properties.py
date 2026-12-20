"""Property-based tests (Hypothesis) for the verification core's pure logic.

These run on Hipson's own behaviour: diff parsing, status aggregation, the string-literal-aware code view
used by the integrity guard, OpenAPI comparison and diagnostic de-duplication.
"""

from __future__ import annotations

import difflib
import json

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hipson.checks import contracts, integrity, parsers
from hipson.checks.model import CheckResult, Diagnostic, Status, overall_status

SETTINGS = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow], derandomize=True)

# Line contents that are easy to confuse with diff syntax, plus characters str.splitlines() treats as breaks.
TRICKY_LINES = st.sampled_from(["-- comment", "++ counter", "--- a/x", "+++ b/x", "@@ -1 +1 @@", "", " ", "\\ x",
                                "diff --git a/z b/z", "x\x0cy", "a\u2028b", "tab\there", "\r"])
LINE = st.one_of(TRICKY_LINES, st.text(st.characters(blacklist_characters="\n", blacklist_categories=("Cs",)),
                                       max_size=12))
FILE = st.lists(LINE, max_size=10)


def _git_diff(path: str, old: list[str], new: list[str]) -> str:
    body = list(difflib.unified_diff(old, new, f"a/{path}", f"b/{path}", n=0, lineterm=""))
    return "\n".join([f"diff --git a/{path} b/{path}", *body]) + "\n" if body else ""


@SETTINGS
@given(st.lists(st.tuples(FILE, FILE), min_size=1, max_size=3))
def test_parse_diff_maps_every_changed_line_to_its_file_and_line_number(pairs):
    text = "".join(_git_diff(f"pkg/f{index}.sql", old, new) for index, (old, new) in enumerate(pairs))
    changes = {change.path: change for change in integrity.parse_diff(text)}
    for index, (old, new) in enumerate(pairs):
        path = f"pkg/f{index}.sql"
        if old == new:
            assert path not in changes
            continue
        change = changes[path]
        for number, content in change.added:
            assert new[number - 1] == content
        for number, content in change.removed:
            assert old[number - 1] == content
        matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
        kept = sum(block.size for block in matcher.get_matching_blocks())
        assert len(change.removed) == len(old) - kept
        assert len(change.added) == len(new) - kept
    assert set(changes) <= {f"pkg/f{index}.sql" for index in range(len(pairs))}


STATUS = st.sampled_from(list(Status))


def _results(statuses):
    return [CheckResult(id=f"c{index}", kind="tests", status=status, summary="") for index, status in
            enumerate(statuses)]


@SETTINGS
@given(st.lists(STATUS, max_size=8), st.randoms(use_true_random=False))
def test_overall_status_is_order_independent_and_never_passes_a_check_that_did_not_pass(statuses, random):
    shuffled = list(statuses)
    random.shuffle(shuffled)
    result = overall_status(_results(statuses))
    assert result == overall_status(_results(shuffled))
    if Status.FAILED in statuses:
        assert result is Status.FAILED
    if result is Status.PASSED:
        assert Status.PASSED in statuses
        assert not set(statuses) & {Status.FAILED, Status.INCONCLUSIVE, Status.UNAVAILABLE}
    if {Status.UNAVAILABLE, Status.INCONCLUSIVE} & set(statuses) and Status.FAILED not in statuses:
        assert result is Status.INCONCLUSIVE


@SETTINGS
@given(st.lists(STATUS, max_size=6), STATUS)
def test_overall_status_is_monotonic_in_failure(statuses, extra):
    """Adding a check never turns a failed run into a non-failed one."""
    if overall_status(_results(statuses)) is Status.FAILED:
        assert overall_status(_results([*statuses, extra])) is Status.FAILED


SUPPRESSION_TEXT = st.sampled_from(["# type: ignore", "# noqa", "@pytest.mark.skip", "hipson: allow skip-added",
                                    "# ruff: noqa", "@ts-ignore", "it.skip("])


@SETTINGS
@given(st.text(max_size=20), SUPPRESSION_TEXT, st.booleans(), st.sampled_from(["", "r", "b", "f", "rb"]))
def test_code_view_blanks_string_contents_and_keeps_comments(prefix, marker, triple, string_prefix):
    literal_body = (prefix + marker).replace("\\", "").replace("{", "").replace("}", "")
    quote = '"""' if triple else '"'
    # Python source cannot contain NUL (the tokenizer refuses it; the guard then falls back to a regex strip).
    literal_body = literal_body.replace('"', "").replace("\r", "").replace("\x0c", "").replace("\x00", "")
    if not triple:
        literal_body = literal_body.replace("\n", "")
    if "b" in string_prefix:
        literal_body = literal_body.encode("ascii", "ignore").decode()
    source = f"VALUE = {string_prefix}{quote}{literal_body}{quote}\nOTHER = 1  # trailing comment\n"
    view = integrity._python_code_view(source)
    assert view is not None
    code = "\n".join(view[number] for number in sorted(view))
    assert marker not in code
    assert "# trailing comment" in code
    assert len(view) == source.count("\n") + 1  # one row per newline-separated line, as git numbers them
    assert all(len(view[number]) == len(line) for number, line in enumerate(source.split("\n"), 1))


@SETTINGS
@given(st.text(max_size=30), SUPPRESSION_TEXT)
def test_code_view_of_unparsable_source_falls_back_without_raising(noise, marker):
    view = integrity._python_code_view(f"x = (\n{noise}{marker}")
    assert view is None or isinstance(view, dict)


JSON_SCALAR_TYPE = st.sampled_from(["string", "integer", "number", "boolean"])
SCHEMA = st.recursive(
    st.builds(lambda kind: {"type": kind}, JSON_SCALAR_TYPE),
    lambda children: st.builds(
        lambda props, required: {"type": "object", "properties": props,
                                 "required": sorted(set(required) & set(props))},
        st.dictionaries(st.from_regex(r"[a-z]{1,6}", fullmatch=True), children, max_size=3),
        st.lists(st.from_regex(r"[a-z]{1,6}", fullmatch=True), max_size=3)),
    max_leaves=6)
OPERATION = st.builds(lambda schema: {"responses": {"200": {"description": "ok", "content": {
    "application/json": {"schema": schema}}}}}, SCHEMA)
DOCUMENT = st.builds(lambda paths: {"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": paths},
                     st.dictionaries(st.from_regex(r"/[a-z]{1,8}", fullmatch=True),
                                     st.dictionaries(st.sampled_from(["get", "post", "put", "delete"]), OPERATION,
                                                     min_size=1, max_size=2),
                                     max_size=3))


@SETTINGS
@given(DOCUMENT)
def test_openapi_compare_of_a_document_with_itself_reports_nothing(document):
    copy = json.loads(json.dumps(document))
    assert contracts.compare(document, copy) == ([], [])


@SETTINGS
@given(DOCUMENT, st.data())
def test_openapi_compare_reports_a_removed_operation_as_breaking(document, data):
    if not document["paths"]:
        return
    path = data.draw(st.sampled_from(sorted(document["paths"])))
    method = data.draw(st.sampled_from(sorted(document["paths"][path])))
    newer = json.loads(json.dumps(document))
    del newer["paths"][path][method]
    if not newer["paths"][path]:
        del newer["paths"][path]
    breaking, _ = contracts.compare(document, newer)
    assert breaking, (path, method)
    assert any(path in item for item in breaking)


DIAGNOSTIC = st.builds(Diagnostic, tool=st.just("t"), message=st.sampled_from(["a", "b", "Error: a", "c"]),
                       path=st.sampled_from(["", "x.py"]), line=st.sampled_from([None, 0, 3]))


@SETTINGS
@given(st.lists(DIAGNOSTIC, max_size=10))
def test_diagnostic_dedupe_is_idempotent_order_preserving_and_lossless_in_kind(items):
    once = parsers._dedupe(items)
    assert parsers._dedupe(once) == once
    assert [item for item in items if item in once][: len(once)] == once or all(item in items for item in once)
    keys = {(item.path or "", item.line or 0, item.message.removeprefix("Error: ")) for item in items}
    assert len(once) == len(keys)


@SETTINGS
@given(st.text(max_size=400))
def test_tool_output_parsers_never_raise_and_never_pass_on_a_nonzero_exit(output):
    for name in sorted(parsers.PARSERS):
        status, summary, diagnostics = parsers.parse(name, 1, output, name)
        assert isinstance(summary, str) and isinstance(diagnostics, list)
        assert status is not Status.PASSED, (name, output)


@SETTINGS
@given(st.text(st.characters(blacklist_characters='"\n\\', blacklist_categories=("Cs",)), max_size=20),
       SUPPRESSION_TEXT)
def test_added_code_hides_quoted_markers_even_when_tokenize_gives_up(noise, marker):
    change = integrity.FileChange(path="x.ts", added=[(1, f'const pattern = "{noise}{marker}";')])
    change.code[1] = integrity._STRING_LITERAL.sub('""', change.added[0][1])
    assert marker not in change.added_code()[0][1]
