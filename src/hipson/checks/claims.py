"""What a Python test states, so that the guard sees an assertion that got weaker while their number stayed the same.

`assert total == 5` pins `total` to a value. `assert total`, `assert total > 0` or `assert total == 5 or True` do not.
The comparison is syntactic: it follows the expression that was pinned, not variables or helper functions.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

_EQUAL_CALLS = re.compile(r"^assert(Is|Equals?|AlmostEquals?|(List|Dict|Set|Tuple|Count|MultiLine|Sequence)Equal)$")
_RAISES = {"raises", "warns", "assertRaises", "assertRaisesRegex", "assertWarns", "assertWarnsRegex"}
_ASSERT_CALLS = re.compile(r"^(assert\w*|fail\w*)$")
_BROAD = {"Exception", "BaseException", "Warning"}
_PARTIAL = {"len", "type", "bool", "str", "repr", "set"}  # `len(x) == 2` says less than `x == [1, 2]`
_TOLERANCE = {"abs", "rel", "abs_tol", "rel_tol", "delta", "atol", "rtol"}
_CLOSE_CALLS = {"isclose", "allclose", "assert_allclose"}  # `math.isclose(x, 0.3)` pins x like `x == approx(0.3)`
_ROUNDING = 1e-6  # tolerances up to this only absorb floating-point rounding
DEFAULT_EXAMPLES = 100


@dataclass(frozen=True)
class Claim:
    text: str  # normalised source: equal text means an equal claim
    line: int
    pinned: frozenset[str] = frozenset()  # expressions compared for equality
    parts: frozenset[str] = frozenset()  # every expression inside
    raises: frozenset[str] = frozenset()
    has_match: bool = False
    tolerance: float | None = None
    loose: bool = False  # the tolerance lets clearly different values pass
    key: str = ""  # the claim with everything in the test that decides what it is about


@dataclass
class TestClaims:
    claims: list[Claim] = field(default_factory=list)
    count: int = 0  # assertions, times the literal cases they run for
    examples: int = DEFAULT_EXAMPLES
    body: str = ""


def _name(func: ast.expr) -> str:
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _number(node: ast.expr) -> float | None:
    try:
        value = ast.literal_eval(node)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    except OverflowError:
        return float("inf")
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None


def _constant(node: ast.expr) -> bool:
    return all(isinstance(item, (ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set, ast.UnaryOp, ast.unaryop,
                                 ast.expr_context)) for item in ast.walk(node))


def _parts(node: ast.AST) -> frozenset[str]:
    return frozenset(ast.unparse(item) for item in ast.walk(node) if isinstance(item, ast.expr) and not _constant(item))


def _tolerance(node: ast.AST) -> float | None:
    found = []
    for call in (item for item in ast.walk(node) if isinstance(item, ast.Call)):
        found += [_number(word.value) for word in call.keywords if word.arg in _TOLERANCE]
        places = [word.value for word in call.keywords if word.arg == "places"]
        places += call.args[2:3] if _name(call.func).startswith("assertAlmostEqual") else []
        found += [10.0 ** -min(max(number, 0), 300) for item in places if (number := _number(item)) is not None]
    return max((value for value in found if value is not None), default=None)


def _is_loose(node: ast.AST, tolerance: float | None) -> bool:
    """Whether a tolerance is more than rounding: over 1% of the expected number, or anything beside a whole one."""
    if tolerance is None or tolerance <= _ROUNDING:
        return False
    expected = [abs(item.value) for item in ast.walk(node) if isinstance(item, ast.Constant) and isinstance(item.value, float)
                and item.value != tolerance]
    return not expected or tolerance > 0.01 * max(1.0, *expected)


def _pin(node: ast.AST, line: int, sides: list[ast.expr]) -> Claim:
    texts = {ast.unparse(side) for side in sides}
    pinned = frozenset(ast.unparse(side) for side in sides if not _constant(side)) if len(texts) > 1 else frozenset()
    tolerance = _tolerance(node)
    return Claim(ast.unparse(node), line, pinned, _parts(node), tolerance=tolerance, loose=_is_loose(node, tolerance))


def _expression(node: ast.expr, line: int) -> Iterator[Claim]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        for value in node.values:
            yield from _expression(value, line)
    elif isinstance(node, ast.Compare) and all(isinstance(op, (ast.Eq, ast.Is)) for op in node.ops):
        yield _pin(node, line, [node.left, *node.comparators])
    elif isinstance(node, ast.Call) and _name(node.func) in _CLOSE_CALLS and len(node.args) >= 2:
        yield _pin(node, line, node.args[:2])
    else:
        yield Claim(ast.unparse(node), line, parts=_parts(node))


def _call(node: ast.Call) -> Iterator[Claim]:
    name = _name(node.func)
    if name in _RAISES:
        kinds = node.args[0].elts if node.args and isinstance(node.args[0], ast.Tuple) else node.args[:1]
        match = any(word.arg in ("match", "expected_regex") for word in node.keywords) or name.endswith("Regex")
        yield Claim(ast.unparse(node), node.lineno, raises=frozenset(ast.unparse(kind).split(".")[-1] for kind in kinds),
                    has_match=match)
    elif (_EQUAL_CALLS.match(name) or name == "assert_allclose") and len(node.args) >= 2:
        yield _pin(node, node.lineno, node.args[:2])
    elif _ASSERT_CALLS.match(name):
        yield Claim(ast.unparse(node), node.lineno, parts=_parts(node))


def _length(node: ast.expr, constants: dict[str, int]) -> int:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)) and not any(isinstance(item, ast.Starred) for item in node.elts):
        return len(node.elts)
    if isinstance(node, ast.Dict):
        return len(node.keys)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("items", "keys", "values"):
        return _length(node.func.value, constants)
    return constants.get(node.id, 1) if isinstance(node, ast.Name) else 1


def _header(node: ast.stmt) -> str:
    """A statement without the statements inside it."""
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return f"for {ast.unparse(node.target)} in {ast.unparse(node.iter)}"
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return "with " + ", ".join(ast.unparse(item) for item in node.items)
    if isinstance(node, (ast.If, ast.While)):
        return f"{type(node).__name__.lower()} {ast.unparse(node.test)}"
    return type(node).__name__ if hasattr(node, "body") else ast.unparse(node)


def _names(text: str) -> set[str]:
    return set(re.findall(r"[^\W\d]\w*", re.sub(r"'[^'\n]*'|\"[^\"\n]*\"", "", text)))


def _keys(node: ast.FunctionDef | ast.AsyncFunctionDef, marks: list[ast.expr],
          found: list[tuple[Claim, ast.stmt]]) -> list[Claim]:
    """Give every claim a key: its text, the blocks around it, and the earlier statements about the same variables.

    `assert can(user) is False` is another claim after `user = admin()` than after `user = guest()`, and
    `pytest.raises(ValueError)` says nothing without the call inside it.
    """
    arguments = node.args
    parameters = {item.arg for item in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]} - {"self", "cls"}
    assigned = {item.id for item in ast.walk(node) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}
    order: list[tuple[ast.stmt, str, set[str]]] = []
    around: dict[int, tuple[str, ...]] = {}
    before: dict[int, int] = {}

    def flatten(statements: list[ast.stmt], outer: tuple[str, ...]) -> None:
        for item in statements:
            header = _header(item)
            around[id(item)], before[id(item)] = outer, len(order)
            order.append((item, header, _names(header)))
            for name in ("body", "handlers", "orelse", "finalbody"):
                inner = getattr(item, name, [])
                for handler in [part for part in inner if isinstance(part, ast.ExceptHandler)]:
                    flatten(handler.body, (*outer, "except " + (ast.unparse(handler.type) if handler.type else "")))
                flatten([part for part in inner if isinstance(part, ast.stmt)], (*outer, header))

    flatten(node.body, ())
    decorators = [ast.unparse(item) for item in [*marks, *node.decorator_list]]
    keyed = []
    for claim, owner in found:
        text = ast.unparse(owner) if claim.raises and isinstance(owner, (ast.With, ast.AsyncWith)) else claim.text
        needed = _names(" ".join([text, *around[id(owner)]])) & (assigned | parameters)
        about = []
        for item, header, names in reversed(order[:before[id(owner)]]):
            if isinstance(item, ast.Assert):
                continue
            # a call that names no variable of its own (`monkeypatch.setattr(...)`, `reset()`) may matter to any claim
            if names & needed or (isinstance(item, ast.Expr) and not names & assigned):
                needed |= names & (assigned | parameters)
                about.append(header)
        cases = decorators if needed & parameters else []
        keyed.append(replace(claim, key="\0".join([*cases, *reversed(about), *around[id(owner)], text])))
    return keyed


def _collect(node: ast.AST, times: int, constants: dict[str, int], into: TestClaims,
             owner: ast.stmt | None = None, owners: list[ast.stmt] | None = None) -> None:
    owner = node if isinstance(node, ast.stmt) else owner
    if isinstance(node, (ast.For, ast.AsyncFor)):
        times *= max(_length(node.iter, constants), 1)
    found: list[Claim] = []
    if isinstance(node, ast.Assert):
        found = list(_expression(node.test, node.lineno))
        into.count += times
    elif isinstance(node, ast.Call):
        found = list(_call(node))
        # `approx` counted as an assertion before this module; dropping it is still a change worth a question
        into.count += times * bool(found or _name(node.func) == "approx")
    into.claims.extend(found)
    if owners is not None and owner is not None:
        owners.extend([owner] * len(found))
    for child in ast.iter_child_nodes(node):
        _collect(child, times, constants, into, owner, owners)


def _test(node: ast.FunctionDef | ast.AsyncFunctionDef, constants: dict[str, int], marks: list[ast.expr]) -> TestClaims:
    times, examples = 1, DEFAULT_EXAMPLES
    for mark in [*marks, *node.decorator_list]:
        if isinstance(mark, ast.Call) and _name(mark.func) == "parametrize" and len(mark.args) >= 2:
            times *= max(_length(mark.args[1], constants), 1)
        elif isinstance(mark, ast.Call) and _name(mark.func) == "settings":
            limit = next((_number(word.value) for word in mark.keywords if word.arg == "max_examples"), None)
            examples = int(min(limit, 1e9)) if limit is not None and limit >= 0 else examples
    result = TestClaims(examples=examples, body="\n".join(ast.unparse(item) for item in [*node.decorator_list, node.args, *node.body]))
    owners: list[ast.stmt] = []
    for statement in node.body:
        _collect(statement, times, constants, result, None, owners)
    result.claims = _keys(node, marks, list(zip(result.claims, owners, strict=True)))
    return result


def _is_collected(node: ast.ClassDef) -> bool:
    """pytest runs methods of `Test*` classes and of unittest cases, which have a base class."""
    off = any(isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant) and not item.value.value
              and any(isinstance(target, ast.Name) and target.id == "__test__" for target in item.targets) for item in node.body)
    return not off and (node.name.startswith("Test") or any(ast.unparse(base) != "object" for base in node.bases))


def read(source: str) -> tuple[dict[str, TestClaims], TestClaims]:
    """Claims of every test function (qualified by class), and those outside tests.

    Raises SyntaxError or ValueError for text that is not Python, RecursionError or MemoryError for text nested too deep.
    """
    tree = ast.parse(source)
    constants = {target.id: _length(item.value, {}) for item in tree.body if isinstance(item, ast.Assign)
                 for target in item.targets if isinstance(target, ast.Name)}
    tests: dict[str, TestClaims] = {}
    other = TestClaims()

    def visit(node: ast.AST, prefix: str, marks: list[ast.expr]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef) and _is_collected(child):
                visit(child, f"{prefix}{child.name}.", [*marks, *child.decorator_list])
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test"):
                tests[prefix + child.name] = _test(child, constants, marks)
            else:
                _collect(child, 1, {}, other)

    visit(tree, "", [])
    return tests, other


def _less_exact(claim: Claim, subject: str) -> bool:
    """Whether `claim` talks about `subject` without pinning it, or anything derived from it, to a value."""
    return subject in claim.parts and all(
        text.endswith(f"({subject})") and text.partition("(")[0] in _PARTIAL for text in claim.pinned)


def weakened(before: TestClaims, after: TestClaims) -> list[tuple[int, str]]:
    """Claims of a test that were replaced by weaker ones: (line now, message)."""
    old, new = {claim.text for claim in before.claims}, {claim.text for claim in after.claims}
    added = [claim for claim in after.claims if claim.text not in old]
    pinned = {text for claim in after.claims for text in claim.pinned}
    found: dict[int, str] = {}
    for claim in before.claims:
        if claim.text in new:
            continue
        for subject in sorted(claim.pinned):
            if subject in pinned:
                looser = next((item for item in added if subject in item.pinned and item.tolerance is not None and (
                    item.loose if claim.tolerance is None else item.tolerance > claim.tolerance)), None)
            else:
                looser = next((item for item in added if _less_exact(item, subject)), None)
            if looser:
                found.setdefault(looser.line, f"`{claim.text}` became `{looser.text}`")
                break
        if claim.raises:
            rivals = [item for item in added if item.raises]
            looser = next((item for item in rivals if (item.raises & _BROAD and not claim.raises & _BROAD) or (
                item.raises >= claim.raises and claim.has_match and not item.has_match)), None)
            if looser and not any(item.raises <= claim.raises and item.has_match >= claim.has_match for item in rivals):
                found.setdefault(looser.line, f"`{claim.text}` became `{looser.text}`")
    if after.examples * 2 < before.examples:
        found.setdefault(0, f"generated examples went from {before.examples} to {after.examples}")
    return [(line, text) for line, text in sorted(found.items())]
