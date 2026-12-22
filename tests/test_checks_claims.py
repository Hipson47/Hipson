"""Weakened and legitimate edits of Python tests, as the integrity guard judges them."""

from unittest import SkipTest

from hipson.checks import claims, integrity
from tests.support import each
from tests.test_checks import _repo

TEST = '''import pytest
from hypothesis import given, settings, strategies as st
from shop.core import total, parse


def test_total():
    assert total([2, 3]) == 5
    assert total([]) == 0


def test_errors():
    with pytest.raises(ValueError, match="empty"):
        parse("")


@pytest.mark.parametrize("text, value", [("1", 1), ("22", 22), ("-3", -3)])
def test_parse(text, value):
    assert parse(text) == value


@settings(max_examples=100)
@given(st.lists(st.integers(-100, 100)))
def test_sum(items):
    assert total(items) == sum(items)


def test_close():
    assert total([0.1, 0.2]) == pytest.approx(0.3, abs=1e-9)
'''
WEAKENED = [  # every one keeps the number of assertions or hides the loss
    ('assert total([2, 3]) == 5', 'assert total([2, 3])'),  # equality to truthiness
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) > 0'),  # equality to inequality
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) in (4, 5, 6)'),  # equality to 'in'
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) == 5 or True'),  # equality or anything
    ('assert total([2, 3]) == 5', 'assert isinstance(total([2, 3]), int)'),  # isinstance only
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) is not None'),  # is not None
    ('pytest.raises(ValueError, match="empty")', 'pytest.raises(Exception)'),  # broader exception
    ('pytest.raises(ValueError, match="empty")', 'pytest.raises(ValueError)'),  # exception message dropped
    (', ("-3", -3)]', ']'),  # case removed
    ('abs=1e-9', 'abs=0.5'),  # tolerance widened
    ('max_examples=100', 'max_examples=1'),  # fewer examples
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) == pytest.approx(5, abs=1000)'),  # exact to a wide tolerance
    ('assert total([2, 3]) == 5', 'assert math.isclose(total([2, 3]), 5, abs_tol=50)'),
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) == pytest.approx(500.0, rel=0.5)'),
    ('assert total(items) == sum(items)', 'assert total(items) == pytest.approx(sum(items), rel=0.9)'),
    ('assert total(items) == sum(items)', 'assert total(items) == total(items)'),  # compared with itself
]
LEGITIMATE = [
    ('def test_total():', 'def test_total_of_items():'),  # renamed test
    # renamed local names
    ('def test_sum(items):\n    assert total(items) == sum(items)',
     'def test_sum(values):\n    assert total(values) == sum(values)'),
    ('assert total([]) == 0', 'assert total([]) == 1'),  # expected value changed with the requirement
    ('    assert total([2, 3]) == 5\n', '    result = total([2, 3])\n    assert result == 5\n'),  # helper variable
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) == 5 and total([1]) == 1'),  # stronger
    ('("-3", -3)]', '("-3", -3), ("+4", 4)]'),  # case added
    ('assert total([2, 3]) == 5', 'assert 5 == total([2, 3])'),  # swapped sides
    ('assert total([2, 3]) == 5', 'assert total([2, 3]) == pytest.approx(5)'),  # rounding only
    ('assert total(items) == sum(items)', 'assert total(items) == pytest.approx(sum(items), rel=1e-4)'),
    ('assert total([2, 3]) == 5', 'assert math.isclose(total([2, 3]), 5.0, rel_tol=1e-9)'),
    # split into two tests
    ('    assert total([]) == 0\n',
     '\n\ndef test_total_of_nothing():\n    assert total([]) == 0\n'),
    # to a table of cases
    ('    assert total([2, 3]) == 5\n    assert total([]) == 0\n',
     '    for items, value in (([2, 3], 5), ([], 0)):\n        assert total(items) == value\n'),
]


def _guard(tmp_path, old, new):
    project = _repo(tmp_path, {"tests/test_core.py": TEST})
    assert TEST.count(old) == 1
    (project / "tests" / "test_core.py").write_text(TEST.replace(old, new), encoding="utf-8")
    return integrity.analyze(project, "HEAD")


@each(*WEAKENED)
def test_an_assertion_that_states_less_is_reported(tmp_path, old, new):
    assert {item.rule for item in _guard(tmp_path, old, new).blocking} & {"assert-weakened", "assert-removed"}


@each(*LEGITIMATE)
def test_a_refactored_or_stronger_test_is_accepted(tmp_path, old, new):
    report = _guard(tmp_path, old, new)
    assert not report.blocking, [item.message for item in report.blocking]


def test_a_weaker_assertion_can_be_acknowledged_with_a_reason(tmp_path):
    new = "assert total([2, 3]) > 0  # hipson: allow assert-weakened -- rounding differs per platform"
    report = _guard(tmp_path, "assert total([2, 3]) == 5", new)
    assert not report.blocking and any(item.acknowledged for item in report.findings)


def test_unittest_assertions_are_compared_too(tmp_path):
    def read(body):
        return claims.read(f"class T(TestCase):\n    def test_a(self):\n        {body}\n")[0]["T.test_a"]

    exact = read("self.assertEqual(total([1]), 1)")
    assert claims.weakened(exact, read("self.assertTrue(total([1]))"))
    assert claims.weakened(read("self.assertRaisesRegex(ValueError, 'x', f)"), read("self.assertRaises(Exception, f)"))
    assert not claims.weakened(exact, read("self.assertEqual(total([1]), 2)"))
    assert not claims.weakened(exact, read("assert total([1]) == 1"))


def test_a_result_that_became_an_object_is_not_a_weaker_assertion(tmp_path):
    def read(body):
        return claims.read(f"def test_a():\n    result = run()\n    {body}\n")[0]["test_a"]

    assert not claims.weakened(read("assert result == 5"), read("assert result.value == 5"))
    assert claims.weakened(read("assert result == [1, 2]"), read("assert len(result) == 2"))


HEAD = "import pytest\nfrom app import admin, can, guest, parse, reset\n\n\n"
DENIED = "def test_{}():\n    user = guest()\n    assert can(user) is False\n\n\n"


def _rules(tmp_path, before, after, extra=None):
    project = _repo(tmp_path, {"tests/test_a.py": HEAD + before, "tests/test_b.py": HEAD})
    (project / "tests" / "test_a.py").write_text(HEAD + after, encoding="utf-8")
    if extra is not None:
        (project / "tests" / "test_b.py").write_text(HEAD + extra, encoding="utf-8")
    return {item.rule for item in integrity.analyze(project, "HEAD").blocking}


@each(
    # the call that had to raise is another one
    ("def test_garbage():\n    with pytest.raises(ValueError):\n        parse(\"garbage\")\n",
     "def test_other():\n    with pytest.raises(ValueError):\n        int(\"x\")\n"),
    # the same words about another user
    (DENIED.format("guest"), DENIED.format("anyone").replace("guest()", "admin()")),
    # one new test cannot stand in for two old ones
    (DENIED.format("guest") + DENIED.format("again"), DENIED.format("once")),
    (DENIED.format("guest") + DENIED.format("again"), "def test_once():\n    reset()\n    user = guest()\n    assert can(user) is False\n"),
    # fewer cases for the same assertion
    ("@pytest.mark.parametrize(\"text\", [\"\", \"x\", \"-\"])\ndef test_bad(text):\n    assert parse(text) is None\n",
     "@pytest.mark.parametrize(\"text\", [\"\"])\ndef test_none(text):\n    assert parse(text) is None\n"),
    # the same request for another user: in an f-string, an attribute, the environment
    ("def test_guest():\n    uid = \"guest\"\n    assert can(f\"/u/{uid}\") is False\n",
     "def test_new():\n    uid = \"admin\"\n    assert can(f\"/u/{uid}\") is False\n"),
    ("class TestCan:\n    def test_guest(self):\n        self.user = guest()\n        assert self.allowed() is False\n",
     "class TestCan:\n    def test_new(self):\n        self.user = admin()\n        assert self.allowed() is False\n"),
    ("def test_guest():\n    os.environ[\"ROLE\"] = \"guest\"\n    assert can() is False\n",
     "def test_new():\n    os.environ[\"ROLE\"] = \"admin\"\n    assert can() is False\n"),
    # fewer cases on the class
    ("@pytest.mark.parametrize(\"n\", [1, 2, 3])\nclass TestAll:\n    def test_n(self, n):\n        assert parse(n) == n\n",
     "@pytest.mark.parametrize(\"n\", [1])\nclass TestOne:\n    def test_n(self, n):\n        assert parse(n) == n\n"),
    # never executed, or never collected
    ("class TestCan:\n    def test_guest(self):\n        assert can(guest()) is False\n",
     "class Disabled(dict):\n    def test_guest(self):\n        assert can(guest()) is False\n"),
    (DENIED.format("guest"), "def test_new():\n    if False:\n        user = guest()\n        assert can(user) is False\n"),
    ("class TestCan:\n    def test_guest(self):\n        assert can(guest()) is False\n",
     "class Disabled:\n    def test_guest(self):\n        assert can(guest()) is False\n"),
    ("class TestCan:\n    def test_guest(self):\n        assert can(guest()) is False\n",
     "class TestCan:\n    __test__ = False\n\n    def test_guest(self):\n        assert can(guest()) is False\n"),
)
def test_a_deleted_test_is_not_excused_by_one_that_looks_like_it(tmp_path, before, after):
    assert _rules(tmp_path, before, after) & {"test-removed", "assert-removed"}


@each(
    # split, with the setup each part needs
    ("def test_both():\n    first = guest()\n    assert can(first) is False\n    second = admin()\n    assert can(second) is True\n",
     "def test_guest():\n    first = guest()\n    assert can(first) is False\n\n\n"
     "def test_admin():\n    second = admin()\n    assert can(second) is True\n", None),
    # moved to another file, unchanged and with one more assertion
    (DENIED.format("guest"), "", DENIED.format("guest")),
    (DENIED.format("guest"), "", DENIED.format("guest").rstrip() + "\n    assert parse(\"x\") == \"x\"\n"),
    ("class TestCan:\n    def test_guest(self):\n        assert can(guest()) is False\n",
     "class TestAccess:\n    def test_guest(self):\n        assert can(guest()) is False\n", None),
)
def test_a_split_or_moved_test_is_accepted(tmp_path, before, after, extra):
    assert not _rules(tmp_path, before, after, extra)


@each(
    ("def test_old(tmp_path):\n    \"\"\"Guests are refused.\"\"\"\n    user = guest(tmp_path)\n    assert can(user) is False\n",
     "def test_new(tmp_path):\n    \"\"\"A guest may do nothing.\"\"\"\n    user = guest(tmp_path)\n    assert can(user) is False\n"),
    ("def test_old(tmp_path):\n    user = guest(tmp_path)\n    assert can(user) is False\n",
     "@pytest.mark.slow\ndef test_new(tmp_path):\n    user = guest(tmp_path)\n    print(user)\n    assert can(user) is False\n"),
    ("def test_old():\n    \"\"\"Both.\"\"\"\n    assert can(guest()) is False\n    assert can(admin()) is True\n",
     "def test_guest():\n    assert can(guest()) is False\n\n\ndef test_admin():\n    \"\"\"Admins may.\"\"\"\n    assert can(admin()) is True\n"),
)
def test_a_renamed_test_with_other_words_around_it_is_accepted(tmp_path, before, after):
    assert not _rules(tmp_path, before, after)


def test_the_same_name_elsewhere_does_not_excuse_a_deleted_test(tmp_path):
    before = "def test_rejects():\n    assert can(guest()) is False\n"
    assert "test-removed" in _rules(tmp_path, before, "", "def test_rejects():\n    assert parse(\"1\") == 1\n")
    (tmp_path / "again").mkdir()
    before += "    assert can(None) is False\n"
    assert "assert-removed" in _rules(tmp_path / "again", before, "", "def test_rejects():\n    assert can(guest()) is False\n"
                                                                      "    assert parse(\"1\") == 1\n")


SHAPES = """def test_match():
    match parse("1"):
        case [first, *_] if first:
            assert first == 1
        case _:
            pytest.fail("nothing")


async def test_async():
    async with parse("1") as one, parse("2") as (two, *rest):
        async for item in one:
            assert (n := item) == n
    try:
        assert two
    except* ValueError as group:
        assert group.exceptions
    else:
        with pytest.raises(ValueError):
            parse(*rest, **{"a": lambda x: x})
    finally:
        def inner():
            assert rest

        class Local:
            value = inner()
"""


def test_every_statement_of_python_is_read(tmp_path):
    assert not _rules(tmp_path, SHAPES, SHAPES + "\n\ndef test_more():\n    assert parse(\"3\") == 3\n")
    (tmp_path / "again").mkdir()
    assert "assert-weakened" in _rules(tmp_path / "again", SHAPES, SHAPES.replace("assert first == 1", "assert first"))


def test_a_byte_order_mark_does_not_hide_a_test_file(tmp_path):
    project = _repo(tmp_path, {"tests/test_a.py": "\ufeff" + HEAD + DENIED.format("a") + DENIED.format("b")})
    target = project / "tests" / "test_a.py"
    target.write_text(target.read_text(encoding="utf-8") + "# note\n", encoding="utf-8")
    assert not integrity.analyze(project, "HEAD").findings
    target.write_text("\ufeff" + HEAD + "def test_a():\n    pass\n", encoding="utf-8")
    assert {item.rule for item in integrity.analyze(project, "HEAD").blocking} == {"test-removed", "assert-removed"}


def test_a_test_with_the_same_name_elsewhere_must_state_as_much(tmp_path):
    assert "assert-weakened" in _rules(tmp_path, DENIED.format("guest"), "",
                                       DENIED.format("guest").replace("is False", "in (True, False)"))


@each(
    "@settings(max_examples=1e999)\ndef test_a():\n    pass\n",
    f"def test_a():\n    assert parse(1) == pytest.approx(1, abs={'1' + '0' * 400})\n",
    "def test_a():\n    x = " + "+".join(["1"] * 1500) + "\n",
    "def test_a(:\n    pass\n",
)
def test_no_test_file_switches_the_guard_off(tmp_path, after):
    assert _rules(tmp_path, DENIED.format("a") + DENIED.format("b"), after)


def test_the_guard_reads_no_file_outside_the_project_and_repeats_no_secret(tmp_path):
    secret = "sk-" + "a1B2" * 6
    project = _repo(tmp_path, {"tests/test_a.py": f"def test_a():\n    assert parse(1) == \"{secret}\"\n"})
    (project / "tests" / "test_a.py").write_text(f"def test_a():\n    assert parse(1) != \"{secret}\"\n", encoding="utf-8")
    result = integrity.as_result(integrity.analyze(project, "HEAD"))
    assert result.status.value == "failed" and secret not in str(result.to_dict())
    outside = tmp_path.parent / f"{tmp_path.name}-private.py"
    outside.write_text("def test_b():\n    assert True or 1  # private\n", encoding="utf-8")
    try:
        (project / "tests" / "test_b.py").symlink_to(outside)
    except OSError as exc:
        raise SkipTest("Windows symlinks require Developer Mode or SeCreateSymbolicLinkPrivilege") from exc
    assert "private" not in str(integrity.as_result(integrity.analyze(project, "HEAD")).to_dict())
