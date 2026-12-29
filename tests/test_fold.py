"""The parse-time folds of `x AND 0` and `x IN ()` (issue #185, spec §3
"Parse-time folds", `_docs/decisions.md` 2026-12-29).

What `parse()` leaves in the tree: the dropped operand is gone, a
folded `AND` is the integer `Literal(0)` an ordinal can read, `x IN ()`
is a constant that no ordinal reads, and `OR`, an `AND` whose other side
is not an always-false integer literal, and any operand with a call are
left as written. Heights are taken on the tree as written. The planner
no longer folds a `HAVING` of its own.
"""

from __future__ import annotations

import pytest

from historian.plan import planner
from historian.plan.explain import format_plan
from historian.plan.optimizer import optimize
from historian.plan.planner import plan
from historian.catalog import SCAN_FACTORIES, SCHEMAS
from historian.sql.ast import And, BinaryOp, ColumnRef, Expr, FunctionCall, In, Literal, Not, Or
from historian.sql.binder import bind
from historian.sql.lexer import tokenize
from historian.sql.parser import ParseError, parse
from historian.sql.walk import children, expr_shape_equal


def _where(text: str) -> Expr:
    where = parse(tokenize(f"SELECT path FROM blame WHERE {text}")).where
    assert where is not None
    return where


def _item(text: str) -> Expr:
    return parse(tokenize(f"SELECT {text} FROM blame")).select_list[0].expr


def _is_literal(expr: Expr, value: int) -> bool:
    return isinstance(expr, Literal) and type(expr.value) is int and expr.value == value


# --- What the parser leaves -------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "zz1 AND 0",
        "0 AND zz1",
        "zz1 AND (0)",
        "zz1 AND 00",
        "zz1 AND zz2 AND 0",
        "zz1 AND (0 AND zz2)",
        "(zz1 AND zz2) AND 0",
        "0 AND zz1 AND zz2",
        "zz1 = 1 AND 0",
        "blame.zz1 AND 0",
        "nosuch.path AND 0",
        "zz1 IN () AND zz2",
        "zz1 IN () AND zz2 IN ()",
    ],
)
def test_a_folded_and_is_the_integer_literal_zero(text):
    folded = _item(text)
    assert _is_literal(folded, 0)
    assert folded.ordinal_capable is True


def test_a_folded_and_keeps_the_position_of_the_and():
    folded = _item("zz1 AND 0")
    assert (folded.position.line, folded.position.column) == (1, 8)  # the `AND` node: its left operand


def test_the_dropped_operand_is_not_carried():
    # The whole tree is one leaf: nothing of `zz1`, `zz2` is reachable.
    assert children(_item("zz1 AND zz2 AND 0")) == ()


@pytest.mark.parametrize("text, value", [("zz1 IN ()", 0), ("zz1 NOT IN ()", 1)])
def test_in_empty_is_a_constant_no_ordinal_reads(text, value):
    folded = _item(text)
    assert _is_literal(folded, value)
    assert folded.ordinal_capable is False


def test_a_fold_inside_a_larger_expression_is_replaced_in_place():
    expr = _item("(path AND 0) + 1")
    assert isinstance(expr, BinaryOp)
    assert _is_literal(expr.left, 0)
    assert _is_literal(expr.right, 1)


def test_in_empty_inside_and_is_always_false_for_the_outer_and():
    # `zz1 IN ()` is always false, so the `AND` above it folds too, and
    # that one is an ordinal-capable integer.
    assert _item("zz1 IN () AND zz2").ordinal_capable is True
    # `NOT IN ()` is true, not always false: `1 AND zz2` stays an `AND`.
    kept = _item("zz1 NOT IN () AND zz2")
    assert isinstance(kept, And) and _is_literal(kept.left, 1)


@pytest.mark.parametrize(
    "text",
    [
        "zz1 OR 1",
        "1 OR zz1",
        "zz1 OR 0",
        "zz1 AND 1",
        "zz1 AND 5",
        "zz1 AND NULL",
        "zz1 AND 0.0",
        "zz1 AND 0.",
        "zz1 AND -0",
        "zz1 AND +0",
        "zz1 AND '0'",
        "zz1 AND ''",
        "zz1 AND NOT 0",
        "zz1 AND NOT 1",
        "zz1 AND 1 = 0",
        "zz1 AND 2147483648",
        "zz1 AND false",
        "zz1 AND (0 OR 0)",
        "zz1 AND 0 OR zz2",
    ],
)
def test_other_shapes_are_not_folded(text):
    expr = _item(text)
    assert isinstance(expr, (And, Or))


def test_or_over_a_folded_and_keeps_the_or():
    expr = _item("zz1 AND 0 OR zz2")
    assert isinstance(expr, Or)
    assert _is_literal(expr.left, 0)
    assert isinstance(expr.right, ColumnRef)


@pytest.mark.parametrize(
    "text",
    [
        "nofn(1) AND 0",
        "0 AND nofn(1)",
        "abs(zz1) AND 0",
        "sum(zz1) AND 0",
        "count(*) AND 0",
        "zz1 LIKE 'a' AND 0",
        "zz1 AND nofn(1) AND 0",
        "(zz1 AND 0) AND nofn(1)",
    ],
)
def test_a_call_anywhere_blocks_the_and_fold(text):
    assert isinstance(_item(text), And)


def test_the_outer_and_of_a_call_over_a_fold_is_a_plain_and():
    # `zz1 AND 0 AND nofn(1)`: the first two fold, the call stays.
    expr = _item("zz1 AND 0 AND nofn(1)")
    assert isinstance(expr, And)
    assert _is_literal(expr.left, 0)
    assert isinstance(expr.right, FunctionCall)


def test_in_empty_over_a_call_is_kept_as_false_and_x():
    expr = _item("abs(zz1) IN ()")
    assert isinstance(expr, And)
    assert _is_literal(expr.left, 0)
    assert isinstance(expr.right, FunctionCall)
    negated = _item("abs(zz1) NOT IN ()")
    assert isinstance(negated, Or)
    assert _is_literal(negated.left, 1)


def test_in_with_values_is_untouched():
    assert isinstance(_item("zz1 IN (1, 2)"), In)
    assert isinstance(_item("zz1 NOT IN (zz2 AND 0)"), In)


def test_every_clause_is_folded():
    stmt = parse(
        tokenize(
            "SELECT zz1 AND 0, count(zz2 AND 0) FROM blame WHERE zz3 AND 0 "
            "GROUP BY zz4 AND 0 HAVING zz5 AND 0 ORDER BY zz6 AND 0 LIMIT zz7 AND 0 OFFSET zz8 AND 0"
        )
    )
    exprs = [stmt.select_list[0].expr, stmt.where, stmt.group_by[0], stmt.having, stmt.order_by[0].expr, stmt.limit, stmt.offset]
    for expr in exprs:
        assert _is_literal(expr, 0)
    assert expr_shape_equal(stmt.select_list[1].expr.args[0], Literal(0, stmt.where.position)) is True


def test_a_fold_inside_a_function_argument_and_a_list():
    call = _item("count(zz1 AND 0)")
    assert isinstance(call, FunctionCall) and _is_literal(call.args[0], 0)
    inside = _where("path IN (zz1 AND 0)")
    assert isinstance(inside, In) and _is_literal(inside.values[0], 0)
    wrapped = _where("NOT (zz1 AND 0)")
    assert isinstance(wrapped, Not) and _is_literal(wrapped.operand, 0)


def test_a_select_list_alias_is_a_plain_name_to_the_fold():
    stmt = parse(tokenize("SELECT count(*) AS c FROM blame WHERE c AND 0"))
    assert _is_literal(stmt.where, 0)


# --- The predicate, written once -------------------------------------------


@pytest.mark.parametrize(
    "left_false, right_false, calls, folds",
    [
        (True, False, False, True),
        (False, True, False, True),
        (True, True, False, True),
        (False, False, False, False),
        (True, False, True, False),
        (False, True, True, False),
        (False, False, True, False),
    ],
)
def test_and_folds_predicate(left_false, right_false, calls, folds):
    from historian.sql.fold import and_folds

    assert and_folds(left_false, right_false, calls) is folds


def test_fold_expr_returns_the_same_object_when_nothing_changes():
    from historian.sql.fold import fold_expr

    expr = _item("path || 'a'")
    assert fold_expr(expr) is expr


# --- Heights are measured before the fold ------------------------------------


def _ones(count: int) -> str:
    return "(" + "+".join(["1"] * count) + ")"


@pytest.mark.parametrize("shape", ["{e} AND 0", "0 AND {e}", "{e} IN ()", "{e} NOT IN ()"])
def test_a_dropped_operand_is_still_height_checked(shape):
    parse(tokenize("SELECT " + shape.format(e=_ones(1000)) + " FROM blame"))
    with pytest.raises(ParseError, match="Expression tree is too large"):
        parse(tokenize("SELECT " + shape.format(e=_ones(1001)) + " FROM blame"))


@pytest.mark.parametrize("clause", ["WHERE {x}", "GROUP BY {x}", "HAVING {x}", "ORDER BY {x}"])
def test_the_height_check_holds_in_every_clause(clause):
    parse(tokenize("SELECT 1 FROM blame " + clause.format(x=_ones(1000) + " AND 0")))
    with pytest.raises(ParseError, match="Expression tree is too large"):
        parse(tokenize("SELECT 1 FROM blame " + clause.format(x=_ones(1001) + " AND 0")))


def test_limit_heights_are_taken_as_written():
    # SQLite builds the dropped 1001-high operand before dropping it.
    parse(tokenize(f"SELECT 1 FROM blame LIMIT {_ones(1000)} AND 0"))
    with pytest.raises(ParseError, match="Expression tree is too large"):
        parse(tokenize(f"SELECT 1 FROM blame LIMIT {_ones(1001)} AND 0"))
    with pytest.raises(ParseError, match="Expression tree is too large"):
        parse(tokenize(f"SELECT 1 FROM blame LIMIT 0 AND {_ones(1001)}"))


# --- Depth ---------------------------------------------------------------------


@pytest.mark.parametrize("zero_at", [0, 1])
def test_a_5000_term_and_chain_with_one_zero_folds_without_recursion(zero_at):
    # Left-deep: every `AND` from the zero on has an always-false side,
    # so the whole chain is one leaf, whatever the 5000 terms were.
    terms = ["zz1"] * 5000
    terms[zero_at] = "0"
    stmt = parse(tokenize("SELECT 1 FROM blame WHERE " + " AND ".join(terms)))
    assert _is_literal(stmt.where, 0)


def test_a_folded_deep_tree_binds_plans_and_runs_without_recursion():
    chain = " OR ".join(["(zz1 AND 0)"] * 450 + ["line_no = 1"])
    stmt = parse(tokenize(f"SELECT path FROM blame WHERE {chain}"))
    tree = plan(bind(stmt, catalog=SCHEMAS), ".", tables=SCAN_FACTORIES)
    assert tree is not None


# --- The planner reads the parser's tree --------------------------------------


def test_the_planner_no_longer_folds_a_having_of_its_own():
    assert not hasattr(planner, "_as_parsed")


def test_explain_prints_the_folded_where():
    tree = optimize(plan(bind(parse(tokenize("SELECT path FROM blame WHERE path AND 0")), catalog=SCHEMAS), ".", tables=SCAN_FACTORIES))
    lines = format_plan(tree).splitlines()
    assert "  ConstantGuard (0)" in lines
    assert "    Filter (0)" in lines
    assert not any("path AND 0" in line for line in lines)
