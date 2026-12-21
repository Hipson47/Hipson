"""Weakened and legitimate edits of Python tests, as the integrity guard judges them."""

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
