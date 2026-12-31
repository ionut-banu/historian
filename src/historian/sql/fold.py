"""SQLite's parse-time folds of `x AND y` and `x IN ()` (issue #185,
spec §3 "Parse-time folds", `_docs/decisions.md` 2026-12-29).

`sql/parser.py` applies `fold_expr` to every clause expression once its
height has been measured and before any name is resolved, so a dropped
operand is never bound and is not in the tree any later stage reads.

- `x AND y` is the integer `Literal(0)` when one operand is always false
  and neither contains a function call (`and_folds`). Always false is
  an integer literal `0` (`0`, `00`, `(0)`; not `-0`, `+0`, `0.0`,
  `'0'`, `NOT 0`), `x IN ()` with no call in `x`, or an `AND` already
  folded. A function call is a `FunctionCall` (aggregates included) or
  a `LIKE`. The fold works up from the innermost `AND` as written.
- `x IN ()` and `x NOT IN ()` with no call in `x` are the constants
  `Literal(0)` and `Literal(1)`. They are not ordinals: their
  `ordinal_capable` is False, where the `AND` fold's is True (a
  `TK_INTEGER` in SQLite, which an `ORDER BY`/`GROUP BY` term reads as
  a position). With a call in `x` they are `0 AND x` and `1 OR x`,
  built without the fold, so `x` is still bound and evaluated.
- Nothing else folds. `OR` never does.

Plain functions over `sql/ast.py` nodes. Bottom-up over an explicit
stack (#107): a clause expression can be a chain thousands of terms
long. Imports only the stdlib, `sql/ast.py` and `sql/walk.py`: no git,
no subprocess.
"""

from __future__ import annotations

from historian.sql.ast import And, ClockKeyword, Expr, FunctionCall, In, Like, Literal, Or
from historian.sql.walk import children, with_children

#: What the fold knows about one finished subtree: the subtree after the
#: fold, whether it is always false (SQLite's `ExprAlwaysFalse`), and
#: whether a function call is anywhere in it.
_Folded = tuple[Expr, bool, bool]


def and_folds(left_always_false: bool, right_always_false: bool, calls_function: bool) -> bool:
    """Whether SQLite's parser replaces `left AND right` by `0`
    (`sqlite3ExprAnd`): one operand is always false and neither operand
    holds a function call. The one place this is written; the parser's
    height count (#186) calls it too."""
    return (left_always_false or right_always_false) and not calls_function


def is_call(node: Expr) -> bool:
    """Whether *node* itself is a function call to SQLite's parser: a
    `FunctionCall` (aggregates included), a `LIKE` (`like()`) or one of
    the clock keywords, which SQLite's parser builds as a call (#203)."""
    return isinstance(node, (FunctionCall, Like, ClockKeyword))


def _is_integer_zero(node: Expr) -> bool:
    return isinstance(node, Literal) and type(node.value) is int and node.value == 0


def _fold_in_empty(node: In, done: list[_Folded], calls: bool) -> _Folded:
    """`x IN ()` / `x NOT IN ()` once `x` is folded (*done* holds just
    it): a constant, or `0 AND x` / `1 OR x` over a call."""
    literal = Literal(1 if node.negated else 0, node.position, ordinal_capable=False)
    if not calls:
        return literal, not node.negated, False
    left = done[0][0]
    if node.negated:
        return Or(literal, left, node.position), False, True
    return And(literal, left, node.position), False, True


def _fold_node(node: Expr, kids: tuple[Expr, ...], done: list[_Folded]) -> _Folded:
    """*node* over its folded children *done* (one entry for each of
    *kids*, its children as written): the folded subtree, whether it is
    always false, whether it holds a call."""
    calls = is_call(node)
    for _expr, _false, kid_calls in done:
        calls = calls or kid_calls
    if isinstance(node, And):
        if and_folds(done[0][1], done[1][1], calls):
            return Literal(0, node.position), True, False
    elif isinstance(node, In) and len(node.values) == 0:
        return _fold_in_empty(node, done, calls)
    changed = False
    for old, entry in zip(kids, done):
        if old is not entry[0]:
            changed = True
    rebuilt = with_children(node, [entry[0] for entry in done]) if changed else node
    return rebuilt, _is_integer_zero(node), calls


def fold_expr(root: Expr) -> Expr:
    """*root* as SQLite's parser leaves it: every foldable `AND` and
    `x IN ()` replaced as the module docstring says; *root* itself
    (the same object) when nothing folds. *root* is not changed. Works
    on an explicit stack of `(node, children_done)` pairs and a stack of
    finished entries, so tree depth costs no Python recursion."""
    work: list[tuple[Expr, bool]] = [(root, False)]
    results: list[_Folded] = []
    while work:
        node, expanded = work.pop()
        kids = children(node)
        if not expanded and len(kids) > 0:
            work.append((node, True))
            for kid in reversed(kids):
                work.append((kid, False))
            continue
        first = len(results) - len(kids)
        done = results[first:]
        del results[first:]
        results.append(_fold_node(node, kids, done))
    return results[0][0]
