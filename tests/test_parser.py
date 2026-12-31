"""Tests for historian.sql.parser and historian.sql.ast.

Issue #8 (Part A) and issue #17 (the int64 literal boundary), grooming
and all sqlite3-verified precedence/overflow evidence in the issue
threads for both. Every expected precedence or overflow behaviour here
was checked against the `sqlite3` command-line tool (3.51.0) during
grooming rather than reasoned about from memory - the query used is
quoted above each group, matching `tests/test_lexer.py` and `tests/
test_values.py`'s convention.
"""

import dataclasses

import pytest

from historian.sql.ast import (
    And,
    Between,
    BinaryOp,
    ColumnRef,
    Expr,
    FunctionCall,
    In,
    Is,
    Like,
    Literal,
    Not,
    Operator,
    OrderDirection,
    Or,
    SelectStatement,
    Star,
    Stmt,
    UnaryOp,
    UnaryOperator,
)
from historian.sql.lexer import Position, tokenize
from historian.sql.parser import ParseError, UnsupportedGrammarError, parse

INT64_MAX = 9223372036854775807


def _parse(sql: str) -> SelectStatement:
    return parse(tokenize(sql))


def _where(sql: str) -> Expr:
    """Parse *sql* and return its WHERE expression, asserting it is
    present."""
    stmt = _parse(sql)
    assert stmt.where is not None
    return stmt.where


def _select_expr(sql: str) -> Expr:
    """Parse *sql* and return its single select-list item's
    expression."""
    stmt = _parse(sql)
    assert len(stmt.select_list) == 1
    return stmt.select_list[0].expr


# --- The target query and basic SELECT/FROM/WHERE shape ------------------


def test_target_query_shape():
    """`_docs/spec.md`'s M2 target query: two bare columns, a FROM
    table name, and an `=` predicate between a ColumnRef and a string
    Literal."""
    stmt = _parse("SELECT path, author_name FROM blame WHERE path = 'src/a.py'")
    assert isinstance(stmt, SelectStatement)
    assert isinstance(stmt, Stmt)
    assert len(stmt.select_list) == 2
    first, second = stmt.select_list
    assert first.expr == ColumnRef(
        table=None, name="path", position=first.expr.position
    )
    assert second.expr == ColumnRef(
        table=None, name="author_name", position=second.expr.position
    )
    assert stmt.from_table == "blame"
    assert isinstance(stmt.where, BinaryOp)
    assert stmt.where.op is Operator.EQ
    assert stmt.where.left == ColumnRef(
        table=None, name="path", position=stmt.where.left.position
    )
    assert stmt.where.right == Literal(
        value="src/a.py", position=stmt.where.right.position
    )


def test_select_star():
    stmt = _parse("SELECT * FROM blame")
    assert len(stmt.select_list) == 1
    item = stmt.select_list[0]
    assert isinstance(item.expr, Star)
    assert not isinstance(item.expr, ColumnRef)
    assert item.expr.table is None


def test_qualified_star():
    stmt = _parse("SELECT blame.* FROM blame")
    item = stmt.select_list[0]
    assert isinstance(item.expr, Star)
    assert item.expr.table == "blame"


def test_alias_and_qualified_column_are_captured_separately():
    stmt = _parse("SELECT path AS p, blame.author_name FROM blame")
    first, second = stmt.select_list
    assert first.expr == ColumnRef(
        table=None, name="path", position=first.expr.position
    )
    assert first.alias == "p"
    assert second.alias is None
    assert isinstance(second.expr, ColumnRef)
    assert second.expr.table == "blame"
    assert second.expr.name == "author_name"


def test_where_is_optional():
    stmt = _parse("SELECT path FROM blame")
    assert stmt.where is None


def test_expression_alias_requires_as_keyword():
    """The v1 grammar (`_docs/spec.md` §1) writes `<expr> [AS alias]`
    - `AS` is mandatory when an alias is present, not the optional-AS
    SQLite itself also allows."""
    stmt = _parse("SELECT path FROM blame")
    assert stmt.select_list[0].alias is None


# --- FunctionCall (bare IDENTIFIER LPAREN ... RPAREN) ---------------------


def test_function_call_with_star_arg():
    expr = _select_expr("SELECT count(*) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == "count"
    assert len(expr.args) == 1
    assert isinstance(expr.args[0], Star)
    assert expr.args[0].table is None


def test_function_call_with_column_arg():
    expr = _select_expr("SELECT sum(line_no) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == "sum"
    assert expr.args == (
        ColumnRef(table=None, name="line_no", position=expr.args[0].position),
    )


def test_function_call_with_multiple_args():
    expr = _select_expr("SELECT foo(a, b) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == "foo"
    assert len(expr.args) == 2


def test_function_call_with_no_args():
    expr = _select_expr("SELECT foo() FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.args == ()


def test_function_call_with_expression_arg():
    expr = _select_expr("SELECT foo(a + 1) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert isinstance(expr.args[0], BinaryOp)


# --- FunctionCall DISTINCT (issue #84) --------------------------------------
#
# `DISTINCT` is read immediately after `(`, but only on the ordinary
# comma-separated expression-list branch of `_parse_function_call` - the
# no-argument `name()` shape and the bare-`*` `name(*)` shape are both
# checked first and return before `DISTINCT` is ever consulted. Confirmed
# live against `sqlite3` 3.51.0 (issue #84's grooming): `count(distinct *)`
# and `abs(distinct *)` are both "near \"*\": syntax error" for any
# function name, and `count(distinct)` alone is a `sqlite3` prepare-time
# error too - here it falls out of `_parse_expr()` failing on the `)`
# straight after `DISTINCT` is consumed.


def test_function_call_without_distinct_defaults_to_false():
    expr = _select_expr("SELECT sum(line_no) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.distinct is False


def test_function_call_with_distinct_sets_the_flag():
    expr = _select_expr("SELECT count(DISTINCT line_no) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == "count"
    assert expr.distinct is True
    assert expr.args == (ColumnRef(table=None, name="line_no", position=expr.args[0].position),)


def test_function_call_distinct_is_accepted_for_any_function_name():
    """The parser has never known which names are real functions - the
    same reason it already accepts a bare `*` for any name. Whether
    `foo` is a real aggregate is a binder concern (`no such function`),
    not a parser one."""
    expr = _select_expr("SELECT foo(DISTINCT a) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == "foo"
    assert expr.distinct is True


def test_function_call_distinct_with_expression_argument():
    expr = _select_expr("SELECT count(DISTINCT line_no % 3) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.distinct is True
    assert isinstance(expr.args[0], BinaryOp)


def test_function_call_distinct_with_multiple_arguments_still_parses():
    """Arity is a binder concern (#84's own grooming): `count(DISTINCT
    a, b)` parses fine here and is rejected later by the pre-existing
    arity check in `sql/binder.py`."""
    expr = _select_expr("SELECT count(DISTINCT a, b) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.distinct is True
    assert len(expr.args) == 2


def test_function_call_distinct_star_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT count(DISTINCT *) FROM blame")


def test_function_call_distinct_star_is_a_parse_error_for_a_non_aggregate_name():
    """Not `count`-specific - the grammar change applies to any
    function name, matching how bare `*` already does."""
    with pytest.raises(ParseError):
        _parse("SELECT abs(DISTINCT *) FROM blame")


def test_function_call_distinct_with_nothing_after_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT count(DISTINCT) FROM blame")


def test_function_call_no_args_shape_never_reads_distinct():
    """`name()` is a different shape, unrelated to `DISTINCT` - a stray
    `DISTINCT` before the closing paren of the zero-argument form is
    not the grammar this issue adds, and must still fail."""
    with pytest.raises(ParseError):
        _parse("SELECT count(DISTINCT) FROM blame")


def test_function_call_star_shape_never_reads_distinct_after_the_star():
    """`count(* DISTINCT)` is nonsense in either order - confirming the
    star branch still expects `)` immediately after `*`, unaffected by
    the new `DISTINCT` handling in the general branch."""
    with pytest.raises(ParseError):
        _parse("SELECT count(* DISTINCT) FROM blame")


def test_count_star_and_no_args_forms_are_unaffected_by_distinct_support():
    """Re-pinning existing shapes so the `_parse_function_call` change
    cannot silently break them."""
    star_expr = _select_expr("SELECT count(*) FROM blame")
    assert isinstance(star_expr, FunctionCall)
    assert star_expr.distinct is False

    noargs_expr = _select_expr("SELECT count() FROM blame")
    assert isinstance(noargs_expr, FunctionCall)
    assert noargs_expr.distinct is False


# --- Star positions (issue #31) --------------------------------------------
#
# `*`/`table.*` is legal in exactly two grammar positions: a whole,
# alias-less select-list item, and a function call's sole, unqualified
# argument. Every shape below was confirmed against `sqlite3` 3.51.0
# during grooming - see the issue thread for the full mapping and the
# reasoning for why the parser must not special-case `count`.


def test_bare_star_is_legal_anywhere_in_the_select_list():
    """`sqlite3`: `SELECT *, path FROM blame` and `SELECT path, * FROM
    blame` both parse - a bare `*` is not restricted to the first
    position."""
    stmt = _parse("SELECT *, path FROM blame")
    assert isinstance(stmt.select_list[0].expr, Star)
    assert stmt.select_list[1].expr == ColumnRef(
        table=None, name="path", position=stmt.select_list[1].expr.position
    )

    stmt = _parse("SELECT path, * FROM blame")
    assert stmt.select_list[0].expr == ColumnRef(
        table=None, name="path", position=stmt.select_list[0].expr.position
    )
    assert isinstance(stmt.select_list[1].expr, Star)


def test_qualified_star_is_legal_anywhere_in_the_select_list():
    """`sqlite3`: `SELECT blame.*, path FROM blame` and
    `SELECT path, blame.* FROM blame` both parse, the same rule as the
    bare-star case above."""
    stmt = _parse("SELECT blame.*, path FROM blame")
    assert isinstance(stmt.select_list[0].expr, Star)
    assert stmt.select_list[0].expr.table == "blame"

    stmt = _parse("SELECT path, blame.* FROM blame")
    assert isinstance(stmt.select_list[1].expr, Star)
    assert stmt.select_list[1].expr.table == "blame"


def test_bare_star_cannot_take_an_alias():
    """`sqlite3 3.51.0`: `SELECT * AS x FROM blame` ->
    `near "AS": syntax error`, at the `AS` token."""
    sql = "SELECT * AS x FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    as_token = tokenize(sql)[2]
    assert as_token.type.name == "AS"
    assert excinfo.value.position == as_token.position


def test_qualified_star_cannot_take_an_alias():
    """`sqlite3 3.51.0`: `SELECT blame.* AS x FROM blame` ->
    `near "AS": syntax error`, same rule as the bare-star case."""
    sql = "SELECT blame.* AS x FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    as_token = tokenize(sql)[4]
    assert as_token.type.name == "AS"
    assert excinfo.value.position == as_token.position


def test_qualified_star_illegal_as_a_function_argument():
    """`sqlite3 3.51.0`: `SELECT count(blame.*) FROM blame` ->
    `near "*": syntax error`, at the `*` token. Not special-cased to
    `count` - `sum(blame.*)` fails the same way, checked next."""
    sql = "SELECT count(blame.*) FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    star_token = tokenize(sql)[5]
    assert star_token.type.name == "STAR"
    assert excinfo.value.position == star_token.position


def test_qualified_star_illegal_as_argument_to_any_function_name():
    """`sqlite3 3.51.0`: `SELECT sum(blame.*) FROM blame` ->
    `near "*": syntax error` - `table.*` is illegal as an argument to
    any function, not only `count`."""
    sql = "SELECT sum(blame.*) FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    star_token = tokenize(sql)[5]
    assert star_token.type.name == "STAR"
    assert excinfo.value.position == star_token.position


def test_bare_star_illegal_as_a_non_first_function_argument():
    """`sqlite3 3.51.0`: `SELECT foo(1, *) FROM blame` ->
    `near "*": syntax error`, at the `*` token."""
    sql = "SELECT foo(1, *) FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    star_token = tokenize(sql)[5]
    assert star_token.type.name == "STAR"
    assert excinfo.value.position == star_token.position


def test_bare_star_must_be_the_sole_function_argument():
    """`sqlite3 3.51.0`: `SELECT foo(*, 1) FROM blame` ->
    `near ",": syntax error` - a bare `*` may not be followed by more
    arguments, at the `,` token."""
    sql = "SELECT foo(*, 1) FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    comma_token = tokenize(sql)[4]
    assert comma_token.type.name == "COMMA"
    assert excinfo.value.position == comma_token.position


def test_count_star_must_be_the_sole_function_argument():
    """`sqlite3 3.51.0`: `SELECT count(*, path) FROM blame` ->
    `near ",": syntax error`, same rule as `foo(*, 1)` above, on the
    aggregate most likely to be tried first."""
    sql = "SELECT count(*, path) FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    comma_token = tokenize(sql)[4]
    assert comma_token.type.name == "COMMA"
    assert excinfo.value.position == comma_token.position


def test_bare_star_illegal_trailing_a_function_argument():
    """`sqlite3 3.51.0`: `SELECT count(blame.path, *) FROM blame` ->
    `near "*": syntax error` - same rule as `foo(1, *)`, with the star
    trailing instead of leading."""
    sql = "SELECT count(blame.path, *) FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    star_token = tokenize(sql)[7]
    assert star_token.type.name == "STAR"
    assert excinfo.value.position == star_token.position


@pytest.mark.parametrize("name", ["sum", "min", "max", "avg", "foo"])
def test_bare_star_sole_argument_is_legal_for_any_function_name(name):
    """`sqlite3 3.51.0` accepts `sum(*)`, `min(*)`, `max(*)`, `avg(*)`,
    and even `foo(*)` for a name that is not a real function, as
    syntactically valid calls - it rejects the first four afterward
    with "wrong number of arguments to function X()" and the last with
    "no such function: foo", neither of which is a syntax error. The
    parser must not special-case `count`: arity and function-name
    validation are out of scope for this issue."""
    expr = _select_expr(f"SELECT {name}(*) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == name
    assert len(expr.args) == 1
    assert isinstance(expr.args[0], Star)
    assert expr.args[0].table is None


def test_count_star_unchanged_by_the_restructure():
    """`FunctionCall(name="count", args=(Star(table=None),))` is what
    #9's binder depends on for `count(*)` - pinned again here so the
    `_parse_function_call` restructure cannot silently change it."""
    expr = _select_expr("SELECT count(*) FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == "count"
    assert expr.args == (
        Star(table=None, position=expr.args[0].position),
    )


def test_count_star_alias_attaches_to_the_call_not_the_star():
    """`sqlite3`: `SELECT count(*) AS n FROM blame` parses - unlike a
    bare select-list `*`, a function call's result can be aliased. The
    alias belongs to the `SelectItem` wrapping the `FunctionCall`, not
    to the `Star` argument inside it."""
    stmt = _parse("SELECT count(*) AS n FROM blame")
    item = stmt.select_list[0]
    assert item.alias == "n"
    assert isinstance(item.expr, FunctionCall)
    assert isinstance(item.expr.args[0], Star)


def test_zero_argument_function_call_unaffected():
    """`sqlite3`: `SELECT count() FROM blame` parses - a different,
    already-working shape, unrelated to this fix and re-pinned so the
    `_parse_function_call` restructure cannot break it."""
    expr = _select_expr("SELECT count() FROM blame")
    assert isinstance(expr, FunctionCall)
    assert expr.name == "count"
    assert expr.args == ()


def test_multiplication_still_parses_unaffected_by_star_position_rules():
    """The lexer emits one `STAR` token type for both the multiplication
    operator and the star forms above; the parser must keep
    disambiguating by position alone, with no new token type."""
    expr = _select_expr("SELECT 2 * 3 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.MUL

    where = _where("SELECT path FROM blame WHERE line_no > 1 * 2")
    assert isinstance(where, BinaryOp)
    assert where.op is Operator.GT
    assert isinstance(where.right, BinaryOp)
    assert where.right.op is Operator.MUL


def test_where_star_still_raises_parse_error():
    """Already correct today, not a defect - `sqlite3 3.51.0` also
    rejects `SELECT path FROM blame WHERE *` (`near "*": syntax
    error`). Re-pinned as a regression test so a future change cannot
    silently reintroduce it: `STAR` is not a valid `_parse_primary`
    token and `WHERE`'s expression parsing has no star special-case."""
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame WHERE *")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * + 1 FROM blame",
        "SELECT (*) FROM blame",
        "SELECT -* FROM blame",
        "SELECT path FROM blame WHERE line_no IN (*, 1)",
        "SELECT path FROM blame WHERE line_no IN (1, *)",
    ],
)
def test_star_already_illegal_shapes_stay_illegal(sql):
    """Already correctly rejected today - re-pinned as regression tests
    since they share the same underlying rule this issue fixes: a bare
    `*` may only start an expression at the two sanctioned call sites,
    and `_parse_primary` has no other case that accepts a `STAR`
    token."""
    with pytest.raises(ParseError):
        _parse(sql)


# --- Precedence -----------------------------------------------------------
#
# `select 3 = 0 < 3;` -> 0, confirmed against sqlite3 during grooming:
# only possible if `<` binds tighter than `=`, giving `3 = (0 < 3)`.


def test_and_binds_tighter_than_or():
    expr = _where("SELECT path FROM blame WHERE a=1 AND b=2 OR c=3")
    assert isinstance(expr, Or)
    assert isinstance(expr.left, And)
    assert expr.right == BinaryOp(
        op=Operator.EQ,
        left=ColumnRef(table=None, name="c", position=expr.right.left.position),
        right=Literal(value=3, position=expr.right.right.position),
        position=expr.right.position,
    )


def test_not_binds_tighter_than_and_looser_than_comparison():
    expr = _where("SELECT path FROM blame WHERE NOT a=1 AND b=2")
    assert isinstance(expr, And)
    assert isinstance(expr.left, Not)
    assert isinstance(expr.left.operand, BinaryOp)
    assert expr.left.operand.op is Operator.EQ


def test_between_and_does_not_swallow_trailing_predicate():
    """`select 5 between 1 and 10 and 0;` -> 0, confirmed against
    sqlite3 during grooming: BETWEEN's own AND must not consume the
    trailing `AND y=1`."""
    expr = _where("SELECT path FROM blame WHERE x BETWEEN 1 AND 10 AND y=1")
    assert isinstance(expr, And)
    assert isinstance(expr.left, Between)
    assert expr.left.low == Literal(value=1, position=expr.left.low.position)
    assert expr.left.high == Literal(value=10, position=expr.left.high.position)
    assert expr.right == BinaryOp(
        op=Operator.EQ,
        left=ColumnRef(table=None, name="y", position=expr.right.left.position),
        right=Literal(value=1, position=expr.right.right.position),
        position=expr.right.position,
    )


def test_concat_binds_tighter_than_plus():
    """`select 'a' || 1 + 1;` -> 1, confirmed against sqlite3 during
    grooming: matches `('a' || 1) + 1`, not `'a' || (1 + 1)` (= 'a2')."""
    expr = _select_expr("SELECT 'a' || 1 + 1 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD
    assert isinstance(expr.left, BinaryOp)
    assert expr.left.op is Operator.CONCAT
    assert expr.left.left == Literal(value="a", position=expr.left.left.position)
    assert expr.left.right == Literal(value=1, position=expr.left.right.position)
    assert expr.right == Literal(value=1, position=expr.right.position)


def test_multiplication_binds_tighter_than_addition():
    expr = _select_expr("SELECT 2 + 3 * 4 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD
    assert expr.left == Literal(value=2, position=expr.left.position)
    assert isinstance(expr.right, BinaryOp)
    assert expr.right.op is Operator.MUL


def test_percent_parses_at_multiplicative_precedence():
    """`%` (issue #75) sits in `_MULTIPLICATIVE_OPERATORS` alongside
    `*`/`/`, inside the existing `_parse_multiplicative` tier."""
    expr = _select_expr("SELECT line_no % 2 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.MOD
    assert expr.left == ColumnRef(table=None, name="line_no", position=expr.left.position)
    assert expr.right == Literal(value=2, position=expr.right.position)


def test_percent_binds_tighter_than_addition():
    """`select 2 + 7 % 3;` -> 3, confirmed against sqlite3: only
    possible as `2 + (7 % 3)`."""
    expr = _select_expr("SELECT 2 + 7 % 3 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD
    assert expr.left == Literal(value=2, position=expr.left.position)
    assert isinstance(expr.right, BinaryOp)
    assert expr.right.op is Operator.MOD


def test_percent_is_left_associative_with_star():
    """`select 7 % 3 * 2;` -> 2, confirmed against sqlite3: only
    possible as `(7 % 3) * 2`, left-associative within the
    multiplicative tier."""
    expr = _select_expr("SELECT 7 % 3 * 2 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.MUL
    assert isinstance(expr.left, BinaryOp)
    assert expr.left.op is Operator.MOD
    assert expr.right == Literal(value=2, position=expr.right.position)


def test_concat_binds_tighter_than_multiplication():
    """`select 'a' || 1 * 2;` -> 0, confirmed against sqlite3: matches
    `('a' || 1) * 2` (= 0, numeric affinity of 'a1' is 0), not
    `'a' || (1 * 2)` (= 'a2'). `||` binding tighter than `*` means it
    grabs the shared operand `1` first, so `*` ends up as the
    outermost node with the concat as its left operand."""
    expr = _select_expr("SELECT 'a' || 1 * 2 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.MUL
    assert isinstance(expr.left, BinaryOp)
    assert expr.left.op is Operator.CONCAT


def test_unary_minus_binds_tighter_than_concat():
    expr = _select_expr("SELECT -1 || 'x' FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.CONCAT
    assert isinstance(expr.left, UnaryOp)
    assert expr.left.op is UnaryOperator.NEG


def test_relational_binds_tighter_than_equality():
    """`select 3 = 0 < 3;` -> 0, confirmed against sqlite3 during
    grooming."""
    expr = _select_expr("SELECT 3 = 0 < 3 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.EQ
    assert expr.left == Literal(value=3, position=expr.left.position)
    assert isinstance(expr.right, BinaryOp)
    assert expr.right.op is Operator.LT


def test_arithmetic_binds_tighter_than_relational():
    expr = _select_expr("SELECT 2 + 3 < 10 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.LT
    assert isinstance(expr.left, BinaryOp)
    assert expr.left.op is Operator.ADD


def test_chained_equality_is_left_associative():
    """`select 1 = 1 = 1;` -> 1, confirmed against sqlite3 during
    grooming: comparison-tier operators chain rather than requiring
    parentheses."""
    expr = _select_expr("SELECT 1 = 1 = 1 FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.EQ
    assert isinstance(expr.left, BinaryOp)
    assert expr.left.op is Operator.EQ
    assert expr.right == Literal(value=1, position=expr.right.position)


def test_between_operands_may_contain_arithmetic():
    """`select 3 between 1+1 and 10;` -> 1, confirmed against sqlite3
    during grooming: BETWEEN's bounds parse at tier 1, which includes
    everything tighter, arithmetic included."""
    expr = _where("SELECT path FROM blame WHERE x BETWEEN 1 + 1 AND 10")
    assert isinstance(expr, Between)
    assert isinstance(expr.low, BinaryOp)
    assert expr.low.op is Operator.ADD


# --- NOT-compound forms parse without error --------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT a NOT LIKE 'x%' FROM blame",
        "SELECT a NOT IN (1, 2) FROM blame",
        "SELECT a NOT BETWEEN 1 AND 2 FROM blame",
        "SELECT a IS NOT NULL FROM blame",
    ],
)
def test_not_compound_forms_parse_without_error(sql):
    _parse(sql)  # must not raise


def test_not_like():
    expr = _select_expr("SELECT a NOT LIKE 'x%' FROM blame")
    assert isinstance(expr, Like)
    assert expr.negated is True


# --- LIKE ... ESCAPE (issue #51) ----------------------------------------
#
# sqlite3 3.51.0: `select '100%' like '100|%' escape '|';` -> 1. The
# escape operand is an arbitrary expression at tier 1 (`_parse_relational`),
# the same as `pattern` - confirmed: `select '10%' like '10' || '!%'
# escape ('!');` -> 1 and `select '10%' like '10!%' escape
# substr('!x',1,1);` -> 1, both run without error in sqlite3.


def test_like_without_escape_has_none_escape_field():
    expr = _select_expr("SELECT a LIKE 'x%' FROM blame")
    assert isinstance(expr, Like)
    assert expr.escape is None


def test_like_escape_parses_a_string_literal():
    expr = _select_expr("SELECT a LIKE '100|%' ESCAPE '|' FROM blame")
    assert isinstance(expr, Like)
    assert expr.negated is False
    assert expr.escape == Literal(value="|", position=expr.escape.position)


def test_not_like_escape_parses_a_string_literal():
    expr = _select_expr("SELECT a NOT LIKE '100|%' ESCAPE '|' FROM blame")
    assert isinstance(expr, Like)
    assert expr.negated is True
    assert expr.escape == Literal(value="|", position=expr.escape.position)


def test_like_escape_accepts_an_arbitrary_expression_not_just_a_literal():
    """`ESCAPE (1=1)` - confirmed against sqlite3: `select '10%' like
    '10!%' escape (1=1);` -> 0 (runs without a parse error; #63's
    coercion is what turns the comparison result into text at eval
    time, not this parser rule)."""
    expr = _select_expr("SELECT a LIKE 'x%' ESCAPE (1=1) FROM blame")
    assert isinstance(expr, Like)
    assert isinstance(expr.escape, BinaryOp)
    assert expr.escape.op is Operator.EQ


def test_like_escape_operand_parses_at_tier_one_includes_concat():
    """`ESCAPE '1' || '0'` must parse as one `||` expression, not stop
    at the first operand - `_parse_relational` (tier 1) includes
    concatenation, same as `pattern`."""
    expr = _select_expr("SELECT a LIKE 'x%' ESCAPE '1' || '0' FROM blame")
    assert isinstance(expr, Like)
    assert isinstance(expr.escape, BinaryOp)
    assert expr.escape.op is Operator.CONCAT


def test_not_in():
    expr = _select_expr("SELECT a NOT IN (1, 2) FROM blame")
    assert isinstance(expr, In)
    assert expr.negated is True
    assert len(expr.values) == 2


def test_not_between():
    expr = _select_expr("SELECT a NOT BETWEEN 1 AND 2 FROM blame")
    assert isinstance(expr, Between)
    assert expr.negated is True


def test_is_not_null():
    """`x IS NOT NULL` is `Is(x, Literal(None), negated=True)` - see
    sql/ast.py's module docstring for why IS NULL/IS NOT NULL are not
    their own node types."""
    expr = _select_expr("SELECT a IS NOT NULL FROM blame")
    assert isinstance(expr, Is)
    assert expr.negated is True
    assert expr.right == Literal(value=None, position=expr.right.position)


def test_is_null():
    expr = _select_expr("SELECT a IS NULL FROM blame")
    assert isinstance(expr, Is)
    assert expr.negated is False
    assert expr.right == Literal(value=None, position=expr.right.position)


def test_plain_is():
    expr = _select_expr("SELECT a IS b FROM blame")
    assert isinstance(expr, Is)
    assert expr.negated is False
    assert expr.right == ColumnRef(table=None, name="b", position=expr.right.position)


def test_in_empty_list():
    """`select 1 in ();` -> 0 (always false, not an error), confirmed
    against sqlite3 during grooming."""
    expr = _select_expr("SELECT a IN () FROM blame")
    # The parser folds it to the constant false, as SQLite's does (#185);
    # `tests/test_fold.py` has the rest of that rule.
    assert isinstance(expr, Literal)
    assert expr.value == 0 and expr.ordinal_capable is False


# --- Literal construction and the int64 boundary (issue #17) -------------
#
# `sqlite3 :memory: "select 9223372036854775807, typeof(...);"` ->
# `9223372036854775807|integer`. One past that ->
# `9.22337203685478e+18|real`. Confirmed during grooming.


def test_int64_max_stays_an_int():
    expr = _select_expr("SELECT 9223372036854775807 FROM blame")
    assert isinstance(expr, Literal)
    assert expr.value == 9223372036854775807
    assert isinstance(expr.value, int)


def test_one_past_int64_max_becomes_a_float():
    expr = _select_expr("SELECT 9223372036854775808 FROM blame")
    assert isinstance(expr, Literal)
    assert isinstance(expr.value, float)
    assert expr.value == 9223372036854775808.0


def test_arbitrarily_large_integer_becomes_a_float_not_an_error():
    """Python's own `int()` never overflows, so this only happens
    because literal construction explicitly checks the int64 bound."""
    expr = _select_expr("SELECT 99999999999999999999999999999999 FROM blame")
    assert isinstance(expr, Literal)
    assert isinstance(expr.value, float)
    assert not isinstance(expr.value, int)


def test_negative_int64_min_parses_without_error():
    """`-9223372036854775808` is `UnaryOp(NEG, Literal)` - the minus is
    not folded into the literal - and the literal records that it was
    written as the INTEGER 9223372036854775808 (issue #181)."""
    expr = _select_expr("SELECT -9223372036854775808 FROM blame")
    assert isinstance(expr, UnaryOp)
    assert expr.op is UnaryOperator.NEG
    assert isinstance(expr.operand, Literal)
    assert -expr.operand.value == -9223372036854775808
    assert expr.operand.int64_min_spelling is True


@pytest.mark.parametrize(
    "text",
    [
        "-9223372036854775808.0",
        "-9223372036854775808.",
        "-9223372036854775807.0",
        "-9223372036854775809",
        "-9223372036854775809.0",
        "-99999999999999999999",
    ],
)
def test_no_other_spelling_records_the_int64_minimum(text):
    """The record is about how the literal was written, not about its
    value: each of these is `2**63` or beyond as a double and none is
    the INTEGER spelling (issue #181)."""
    expr = _select_expr(f"SELECT {text} FROM blame")
    assert isinstance(expr, UnaryOp)
    assert isinstance(expr.operand, Literal)
    assert isinstance(expr.operand.value, float)
    assert expr.operand.int64_min_spelling is False


def test_the_minimum_spelling_survives_unary_plus_and_parentheses():
    expr = _select_expr("SELECT -(+9223372036854775808) FROM blame")
    assert isinstance(expr, UnaryOp)
    assert expr.op is UnaryOperator.NEG
    assert isinstance(expr.operand, UnaryOp)
    assert expr.operand.op is UnaryOperator.POS
    assert isinstance(expr.operand.operand, Literal)
    assert expr.operand.operand.int64_min_spelling is True


def test_leading_zeros_do_not_change_the_minimum_spelling():
    expr = _select_expr("SELECT -09223372036854775808 FROM blame")
    assert isinstance(expr, UnaryOp)
    assert expr.operand.int64_min_spelling is True


def test_the_unsigned_spelling_and_its_real_twin_differ_in_the_tree():
    """`9223372036854775808` and `9223372036854775808.0` hold the same
    float; only the record tells them apart."""
    integer = _select_expr("SELECT 9223372036854775808 FROM blame")
    real = _select_expr("SELECT 9223372036854775808.0 FROM blame")
    assert integer.value == real.value
    assert integer.int64_min_spelling is True
    assert real.int64_min_spelling is False


def test_real_literal_is_a_float():
    expr = _select_expr("SELECT 1.5 FROM blame")
    assert expr == Literal(value=1.5, position=expr.position, real_spelling=True)


def test_string_literal_is_a_str():
    expr = _select_expr("SELECT 'x' FROM blame")
    assert expr == Literal(value="x", position=expr.position)


def test_null_literal_is_none():
    expr = _select_expr("SELECT NULL FROM blame")
    assert expr == Literal(value=None, position=expr.position)
    assert isinstance(expr, Literal)


# --- Parse errors -----------------------------------------------------


def test_missing_from_raises_parse_error_at_offending_token():
    with pytest.raises(ParseError) as excinfo:
        _parse("SELECT path WHERE path = 'x'")
    assert isinstance(excinfo.value.position, Position)
    # WHERE, not SELECT or path, is where FROM was expected.
    assert excinfo.value.position.column == tokenize(
        "SELECT path WHERE path = 'x'"
    )[2].position.column


def test_empty_select_list_raises_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT FROM blame")


def test_dangling_where_raises_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame WHERE")


def test_parse_error_message_names_what_was_expected():
    with pytest.raises(ParseError) as excinfo:
        _parse("SELECT path WHERE path = 'x'")
    assert "FROM" in str(excinfo.value)


def test_bare_alias_error_names_as():
    """#25 (`_docs/decisions.md`, 2026-09-18): AS stays mandatory, but
    the message for the bare form must say so - `expected FROM, found
    identifier 'p'` never mentioned AS, so a user hit a generic error
    with no hint that `AS p` was what was missing."""
    with pytest.raises(ParseError) as excinfo:
        _parse("SELECT path p FROM blame")
    assert "AS" in str(excinfo.value)


def test_trailing_garbage_after_statement_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame EXTRA")


def test_trailing_semicolon_is_consumed():
    stmt = _parse("SELECT path FROM blame;")
    assert stmt.from_table == "blame"


def test_no_traceback_reaches_caller_as_syntax_or_value_error():
    """The parser raises exactly ParseError for malformed input, never
    a bare SyntaxError/ValueError leaking from Python's own int()/
    float() or list indexing."""
    for sql in [
        "SELECT path WHERE path = 'x'",
        "SELECT FROM blame",
        "SELECT path FROM blame WHERE",
        "SELECT path FROM",
        "SELECT (1 FROM blame",
        "SELECT 1 +",
    ]:
        with pytest.raises(ParseError):
            _parse(sql)


# --- A leading run of `(` closing at different points (issue #100) --------
#
# `sql/parser.py`'s LPAREN branch in `_parse_primary` used to strip a
# whole leading run of `(` and then demand that same count of `)` in a
# row immediately afterward - correct only when every paren in the run
# closes at the very end of the same inner term (`(((1)))`), and wrong
# whenever an outer `(` in the run closes later, after other tokens
# (`((1) + 1)`, whose outer `)` comes after ` + 1`, not immediately
# after the inner `)`). Every expected value below was confirmed
# against `uv run python tests/oracle.py`, per issue #100 and
# `_docs/process.md`'s "The oracle" - not reasoned out by hand.


def test_leading_two_parens_closing_separately_adds_correctly():
    """`SELECT ((1) + 1)` -> `2` (oracle-confirmed). Today (before this
    fix) this raised `error: expected ')', found '+'` - the outer `(`
    was assumed to close immediately after the inner `(1)`, which it
    does not."""
    expr = _select_expr("SELECT ((1) + 1) FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD
    assert expr.left == Literal(value=1, position=expr.left.position)
    assert expr.right == Literal(value=1, position=expr.right.position)


def test_three_leading_parens_each_closing_after_more_tokens():
    """`SELECT (((1) + 1) + 1)` -> `3` (oracle-confirmed) - not special-
    cased to exactly two leading parens: a third outer `(` closing
    still later works the same way."""
    expr = _select_expr("SELECT (((1) + 1) + 1) FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD
    assert expr.right == Literal(value=1, position=expr.right.position)
    inner = expr.left
    assert isinstance(inner, BinaryOp)
    assert inner.op is Operator.ADD
    assert inner.left == Literal(value=1, position=inner.left.position)
    assert inner.right == Literal(value=1, position=inner.right.position)


def test_leading_parens_not_special_cased_to_the_outer_one_closing_last():
    """`SELECT ((1 + (2)) + 1)` -> `4` (oracle-confirmed) - the *inner*
    `(2)` here closes immediately (like the old pure-nesting case), but
    it sits to the right of a `+` inside a leading run whose own outer
    paren closes later, so this is not merely the two cases above
    reordered."""
    expr = _select_expr("SELECT ((1 + (2)) + 1) FROM blame")
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD
    assert expr.right == Literal(value=1, position=expr.right.position)
    inner = expr.left
    assert isinstance(inner, BinaryOp)
    assert inner.op is Operator.ADD
    assert inner.left == Literal(value=1, position=inner.left.position)
    assert inner.right == Literal(value=2, position=inner.right.position)


def test_extra_unmatched_closing_paren_still_raises_parse_error():
    """`SELECT (1 + 1)) FROM blame` (one extra, unmatched `)`) is
    rejected by both engines - oracle: `sqlite3.OperationalError: near
    ")": syntax error`. This fix must not make the parser more
    permissive than SQLite, only less strict where it currently
    disagrees by being *too* strict."""
    with pytest.raises(ParseError):
        _parse("SELECT (1 + 1)) FROM blame")


def test_genuinely_missing_closing_paren_still_raises_parse_error():
    """A leading run that never gets enough `)` at all - not merely
    staggered - must still be a `ParseError`, not an infinite loop or a
    silent wrong parse."""
    with pytest.raises(ParseError):
        _parse("SELECT ((1) + 1 FROM blame")


# --- Nesting depth: no RecursionError may ever escape (issue #8, round 1) -
#
# QA found `parse()` crashing with a raw, unhandled `RecursionError`
# on deeply nested parentheses: 89 levels of `(...)` parsed, 90 raised
# a bare traceback. `sqlite3 3.51.0` accepts 90 levels of bare parens
# and returns `1`. Two requirements follow, per AGENTS.md ("where
# historian and SQLite disagree, SQLite is right") and spec §5 ("never
# a traceback"): historian must parse everything SQLite parses here,
# and must raise `ParseError` - never let `RecursionError` escape -
# wherever it does decline to go further.
#
# Measured directly against this build of `sqlite3 3.51.0` (see
# `_docs/decisions.md` for the full numbers and how they were taken):
# its *documented* limit is `SQLITE_MAX_EXPR_DEPTH` = 1000 (confirmed
# via `PRAGMA compile_options`), but its own parser's internal stack
# overflows well before that in practice - at 93 levels of bare
# parens, and at 31 levels of nested function calls or nested
# `IN`-lists. `sql/parser.py`'s two limits below (`_MAX_NESTING_DEPTH`
# and `_MAX_RECURSION_DEPTH`) are chosen to clear all three of those
# numbers with room to spare, while staying safely inside Python's own
# recursion budget regardless of how much stack the caller of parse()
# has already used - see the module docstring for why there are two
# limits and not one.

_MAX_NESTING_DEPTH = 1000  # sql/parser.py's _MAX_NESTING_DEPTH
_MAX_RECURSION_DEPTH = 50  # sql/parser.py's _MAX_RECURSION_DEPTH


def _nested_parens(depth: int) -> str:
    return f"SELECT {'(' * depth}1{')' * depth} FROM blame"


def _not_chain(depth: int) -> str:
    return f"SELECT {'NOT ' * depth}1 FROM blame"


def _unary_chain(depth: int) -> str:
    # Space-separated: `--` lexes as a SQL line comment, which would
    # swallow the rest of the query instead of producing `depth`
    # separate MINUS tokens.
    return f"SELECT {'- ' * depth}1 FROM blame"


def _nested_in(depth: int) -> str:
    return f"SELECT {'a IN (' * depth}1{')' * depth} FROM blame"


def _nested_calls(depth: int) -> str:
    return f"SELECT {'f(' * depth}1{')' * depth} FROM blame"


def test_qa_reported_depth_parses_like_sqlite():
    """The exact case QA reported: `sqlite3` accepts 90 levels of bare
    parens and returns `1`. historian must too - a depth limit is only
    correct if it sits above what SQLite actually accepts."""
    expr = _select_expr(_nested_parens(90))
    assert expr == Literal(value=1, position=expr.position)


def test_nested_parens_up_to_max_depth_parse():
    expr = _select_expr(_nested_parens(_MAX_NESTING_DEPTH))
    assert expr == Literal(value=1, position=expr.position)


def test_nested_parens_beyond_max_depth_raise_parse_error():
    with pytest.raises(ParseError) as excinfo:
        _parse(_nested_parens(_MAX_NESTING_DEPTH + 1))
    assert isinstance(excinfo.value.position, Position)


def test_absurdly_deep_nested_parens_raise_parse_error_not_recursion_error():
    """No RecursionError may escape at any depth, including far beyond
    anything a real query - or a fuzzer - would plausibly generate."""
    with pytest.raises(ParseError):
        _parse(_nested_parens(20_000))


# --- Mixed nesting: no RecursionError may escape a staggered run either
# (issue #100) --------------------------------------------------------------
#
# The pure-nesting shape above (`_nested_parens`) never exercises the new
# staggered-close handling `_parse_primary`'s LPAREN branch gained for
# issue #100, because every paren in it closes at the very end - the
# exact case the loop-based fast path already covered before this
# issue. Two different mixed shapes are tested below, because they
# stress two different things:
#
# - `_mixed_nested_parens`: the shape issue #100's own acceptance
#   criteria name directly - many leading opens, one inner literal, one
#   `+ 1`, then the matching closes. The `+ 1` sits *before* any `)`,
#   so the whole run still closes together and this stays on the cheap
#   loop path - it reaches the same `_MAX_NESTING_DEPTH` ceiling as
#   `_nested_parens` (measured directly below, not assumed).
# - `_staggered_batch_chain`: each level's outer `(` deliberately does
#   NOT close until after an operator, and that operator's other
#   operand is the *next* level's own such group - reached only by
#   genuinely re-entering `_parse_primary` while the current one is
#   still on the stack (`_continue_expr`'s operand fetch bypasses
#   `_parse_expr`'s own counter). This is real Python-stack recursion,
#   bounded by `_MAX_RECURSION_DEPTH`, not `_MAX_NESTING_DEPTH` - see
#   `_docs/decisions.md`, 2026-09-27, for how this was found (a bare
#   `RecursionError` around 1000 levels before the LPAREN branch
#   counted its own full duration) and what it measures to.


def _mixed_nested_parens(depth: int) -> str:
    """`depth` leading `(`, then `1 + 1`, then `depth` trailing `)` -
    the exact shape issue #100's acceptance criteria describe: "many
    opens, one inner literal, one `+ 1`, then the matching closes"."""
    return f"SELECT {'(' * depth}1 + 1{')' * depth} FROM blame"


def _staggered_batch_chain(levels: int) -> str:
    """`levels` copies of `((1)+<prev>)`, nested in `<prev>`'s own
    operand position rather than adjacent to each other's opening
    parens - see the section comment above."""
    expr = "1"
    for _ in range(levels):
        expr = f"((1)+{expr})"
    return f"SELECT {expr} FROM blame"


def test_mixed_nested_parens_up_to_max_depth_parse():
    expr = _select_expr(_mixed_nested_parens(_MAX_NESTING_DEPTH))
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD
    assert expr.left == Literal(value=1, position=expr.left.position)
    assert expr.right == Literal(value=1, position=expr.right.position)


def test_mixed_nested_parens_beyond_max_depth_raise_parse_error():
    with pytest.raises(ParseError) as excinfo:
        _parse(_mixed_nested_parens(_MAX_NESTING_DEPTH + 1))
    assert isinstance(excinfo.value.position, Position)


def test_absurdly_deep_mixed_nested_parens_raise_parse_error_not_recursion_error():
    """No RecursionError may escape a staggered-but-still-loop-bounded
    run either, at any depth."""
    with pytest.raises(ParseError):
        _parse(_mixed_nested_parens(20_000))


def test_staggered_batch_chain_well_under_recursion_depth_parses():
    """Measured directly: 48 levels of `_staggered_batch_chain` parse,
    49 raise `ParseError` - see `_docs/decisions.md`, 2026-09-27. This
    pins a level with margin under that boundary, not the boundary
    itself, matching this file's existing convention for the
    off-by-one-sensitive IN-list/function-call cases above."""
    expr = _select_expr(_staggered_batch_chain(_MAX_RECURSION_DEPTH - 10))
    assert isinstance(expr, BinaryOp)
    assert expr.op is Operator.ADD


def test_staggered_batch_chain_beyond_recursion_depth_raises_parse_error():
    with pytest.raises(ParseError) as excinfo:
        _parse(_staggered_batch_chain(_MAX_RECURSION_DEPTH))
    assert isinstance(excinfo.value.position, Position)


def test_absurdly_deep_staggered_batch_chain_raises_parse_error_not_recursion_error():
    """The regression this issue's fix closes: before the LPAREN branch
    counted its own full duration on `self._depth` (not only its one
    `_parse_expr` call), this shape raised a bare `RecursionError`
    around 1000 levels - confirmed directly against the pre-fix code
    during this issue's implementation."""
    with pytest.raises(ParseError):
        _parse(_staggered_batch_chain(5_000))


def test_not_chain_up_to_max_depth_parses():
    # Issue #107: `_MAX_NESTING_DEPTH` NOTs around a literal is a tree
    # of height 1001, which SQLite's own `SQLITE_MAX_EXPR_DEPTH` (1000)
    # rejects, so the tallest NOT chain that parses is one shorter. The
    # loop that reads the run is unchanged; see the height tests below.
    expr = _select_expr(_not_chain(_MAX_NESTING_DEPTH - 1))
    assert isinstance(expr, Not)


def test_not_chain_beyond_max_depth_raises_parse_error():
    with pytest.raises(ParseError) as excinfo:
        _parse(_not_chain(_MAX_NESTING_DEPTH + 1))
    assert isinstance(excinfo.value.position, Position)


def test_absurdly_long_not_chain_raises_parse_error_not_recursion_error():
    with pytest.raises(ParseError):
        _parse(_not_chain(20_000))


def test_unary_chain_up_to_max_depth_parses():
    # Issue #107: one shorter than `_MAX_NESTING_DEPTH`, for the same
    # reason as the NOT chain above - 1000 operators and a literal is a
    # tree of height 1001.
    expr = _select_expr(_unary_chain(_MAX_NESTING_DEPTH - 1))
    assert isinstance(expr, UnaryOp)


def test_unary_chain_beyond_max_depth_raises_parse_error():
    with pytest.raises(ParseError) as excinfo:
        _parse(_unary_chain(_MAX_NESTING_DEPTH + 1))
    assert isinstance(excinfo.value.position, Position)


def test_absurdly_long_unary_chain_raises_parse_error_not_recursion_error():
    with pytest.raises(ParseError):
        _parse(_unary_chain(20_000))


def test_nested_in_list_up_to_recursion_depth_parses():
    # Each of the `depth` nested `IN (...)` layers costs one
    # `_parse_expr` re-entry *on top of* the one already spent parsing
    # the select-list item itself, so `depth` layers reach
    # `depth + 1` on `self._depth` - `_MAX_RECURSION_DEPTH - 1` layers
    # is the deepest that stays at exactly `_MAX_RECURSION_DEPTH`.
    expr = _select_expr(_nested_in(_MAX_RECURSION_DEPTH - 1))
    assert isinstance(expr, In)


def test_nested_in_list_beyond_recursion_depth_raises_parse_error():
    with pytest.raises(ParseError) as excinfo:
        _parse(_nested_in(_MAX_RECURSION_DEPTH))
    assert isinstance(excinfo.value.position, Position)


def test_absurdly_deep_nested_in_list_raises_parse_error_not_recursion_error():
    with pytest.raises(ParseError):
        _parse(_nested_in(20_000))


def test_nested_function_calls_up_to_recursion_depth_parse():
    # Same off-by-one as the IN-list case above: `depth` nested calls
    # cost `depth + 1` on `self._depth`.
    expr = _select_expr(_nested_calls(_MAX_RECURSION_DEPTH - 1))
    assert isinstance(expr, FunctionCall)


def test_nested_function_calls_beyond_recursion_depth_raises_parse_error():
    with pytest.raises(ParseError) as excinfo:
        _parse(_nested_calls(_MAX_RECURSION_DEPTH))
    assert isinstance(excinfo.value.position, Position)


def test_absurdly_deep_nested_function_calls_raise_parse_error_not_recursion_error():
    with pytest.raises(ParseError):
        _parse(_nested_calls(20_000))


def test_deep_nesting_parse_error_message_names_the_problem():
    with pytest.raises(ParseError) as excinfo:
        _parse(_nested_parens(_MAX_NESTING_DEPTH + 1))
    assert "nest" in str(excinfo.value).lower()


def test_long_and_chain_still_parses_unaffected_by_depth_limit():
    """AND/OR/comparison chaining is loop-based, not recursive, so it
    was never at risk of RecursionError - unaffected by this fix. QA
    already checked a 500-clause chain by hand; this pins it as a
    regression test.

    Issue #107: a left-deep chain of n terms is a tree of height n, so
    the longest chain SQLite accepts has 1000 terms; this used to pin
    5000, which SQLite rejects. The 5000-term chain now raises the
    height error (`test_expression_height_*` below)."""
    sql = "SELECT " + " AND ".join(["a"] * 1000) + " FROM blame"
    expr = _select_expr(sql)
    assert isinstance(expr, And)


# --- Expression tree height: SQLite's SQLITE_MAX_EXPR_DEPTH (issue #107) ---
#
# SQLite rejects, at prepare time, any expression tree taller than
# `SQLITE_MAX_EXPR_DEPTH` (1000) with "Expression tree is too large
# (maximum depth 1000)". A leaf is height 1 and a node is 1 plus its
# tallest child, but the per-node accounting is SQLite's own, not
# uniform: `x IN (c)` with one constant `c` is rewritten to `x = +c` (one
# extra level), `x IN ()` becomes a bare TRUE/FALSE leaf, `BETWEEN`'s
# bounds cost nothing, `NOT IN`/`NOT LIKE`/`NOT BETWEEN` add a NOT node,
# `t.c` is a two-level DOT node, and `LIMIT`/`OFFSET` sit under one extra
# LIMIT node. Every boundary below is read from the oracle in the test
# itself (both sizes), not assumed, and then required of historian.

_DEPTH_MESSAGE = "Expression tree is too large (maximum depth 1000)"


def _oracle_depth_accepts(sql: str) -> bool:
    """Whether the oracle (Python's `sqlite3`) accepts *sql* as far as
    the expression-height limit goes: `False` only for SQLite's own
    height error. Any other outcome - rows, or a different error such
    as `ESCAPE expression must be a single character` - means the tree
    was within the limit."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE blame (path TEXT, line_no INTEGER)")
        conn.execute("INSERT INTO blame VALUES ('a', 1)")
        try:
            conn.execute(sql).fetchall()
        except sqlite3.OperationalError as exc:
            if str(exc) == _DEPTH_MESSAGE:
                return False
        return True
    finally:
        conn.close()


def _chain(n: int, term: str = "1", op: str = "+") -> str:
    return f" {op} ".join([term] * n)


def _in_chain(n: int, value: str, negated: bool = False) -> str:
    keyword = "NOT IN" if negated else "IN"
    return "1" + f" {keyword} ({value})" * n


#: (id, query builder taking n, the last n SQLite accepts).
_HEIGHT_BOUNDARIES = [
    ("select-plus", lambda n: f"SELECT {_chain(n)} FROM blame", 1000),
    ("select-concat", lambda n: f"SELECT {_chain(n, 'path', '||')} FROM blame", 1000),
    ("select-eq", lambda n: f"SELECT {_chain(n, '1', '=')} FROM blame", 1000),
    ("select-lt", lambda n: f"SELECT {_chain(n, '1', '<')} FROM blame", 1000),
    ("select-and", lambda n: f"SELECT {_chain(n, '1', 'AND')} FROM blame", 1000),
    ("select-or", lambda n: f"SELECT {_chain(n, '1', 'OR')} FROM blame", 1000),
    ("select-like", lambda n: f"SELECT {_chain(n, 'path', 'LIKE')} FROM blame", 1000),
    ("select-is", lambda n: f"SELECT {_chain(n, '1', 'IS')} FROM blame", 1000),
    ("select-is-not", lambda n: f"SELECT {_chain(n, '1', 'IS NOT')} FROM blame", 1000),
    ("where-and", lambda n: f"SELECT 1 FROM blame WHERE {_chain(n, 'path = ' + chr(39) + 'x' + chr(39), 'AND')}", 999),
    ("where-or", lambda n: f"SELECT 1 FROM blame WHERE {_chain(n, 'path = ' + chr(39) + 'x' + chr(39), 'OR')}", 999),
    ("where-plus-eq", lambda n: f"SELECT 1 FROM blame WHERE {_chain(n)} = 0", 999),
    ("group-by", lambda n: f"SELECT count(*) FROM blame GROUP BY {_chain(n, 'line_no')}", 1000),
    ("order-by", lambda n: f"SELECT path FROM blame ORDER BY {_chain(n, 'line_no')}", 1000),
    ("order-by-alias", lambda n: f"SELECT {_chain(n, 'line_no')} AS c FROM blame ORDER BY c", 1000),
    ("distinct", lambda n: f"SELECT DISTINCT {_chain(n, 'line_no')} FROM blame", 1000),
    ("having", lambda n: f"SELECT count(*) FROM blame GROUP BY line_no HAVING {_chain(n, 'line_no')} > 0", 999),
    ("abs-argument", lambda n: f"SELECT abs({_chain(n)}) FROM blame", 999),
    ("max-argument", lambda n: f"SELECT max({_chain(n, 'line_no')}) FROM blame", 999),
    ("count-distinct-argument", lambda n: f"SELECT count(DISTINCT {_chain(n)}) FROM blame", 999),
    ("count-star-terms", lambda n: f"SELECT {_chain(n, 'count(*)')} FROM blame", 1000),
    ("is-not-null-chain", lambda n: f"SELECT 1{' IS NOT NULL' * n} FROM blame", 999),
    ("in-constant-chain", lambda n: f"SELECT {_in_chain(n, '1')} FROM blame", 998),
    ("in-null-chain", lambda n: f"SELECT {_in_chain(n, 'NULL')} FROM blame", 998),
    ("in-negative-chain", lambda n: f"SELECT {_in_chain(n, '-1')} FROM blame", 997),
    ("in-two-values-chain", lambda n: f"SELECT {_in_chain(n, '1, 2')} FROM blame", 999),
    ("in-column-chain", lambda n: f"SELECT {_in_chain(n, 'line_no')} FROM blame", 999),
    ("in-qualified-column-chain", lambda n: f"SELECT {_in_chain(n, 'blame.line_no')} FROM blame", 998),
    ("in-count-star-chain", lambda n: f"SELECT {_in_chain(n, 'count(*)')} FROM blame", 999),
    # Was 998 on SQLite 3.45.1; on the pinned oracle a `LIKE` over
    # constants is itself constant, so the `IN` around it costs a level
    # more: re-measured 997 (#117).
    ("in-like-chain", lambda n: f"SELECT {_in_chain(n, chr(39) + 'a' + chr(39) + ' LIKE ' + chr(39) + 'a' + chr(39))} FROM blame", 997),
    ("in-in-chain", lambda n: f"SELECT {_in_chain(n, '1 IN (2)')} FROM blame", 996),
    ("in-not-in-chain", lambda n: f"SELECT {_in_chain(n, '1 NOT IN (1)')} FROM blame", 995),
    ("in-not-between-chain", lambda n: f"SELECT {_in_chain(n, '1 NOT BETWEEN 0 AND 1')} FROM blame", 996),
    ("in-in-column-chain", lambda n: f"SELECT {_in_chain(n, '1 IN (line_no)')} FROM blame", 998),
    ("not-in-constant-chain", lambda n: f"SELECT {_in_chain(n, '1', negated=True)} FROM blame", 499),
    ("not-in-two-values-chain", lambda n: f"SELECT {_in_chain(n, '1, 2', negated=True)} FROM blame", 499),
    ("chain-is-null", lambda n: f"SELECT ({_chain(n)}) IS NULL FROM blame", 999),
    ("chain-in-one", lambda n: f"SELECT ({_chain(n)}) IN (1) FROM blame", 999),
    ("chain-in-two", lambda n: f"SELECT ({_chain(n)}) IN (1, 2) FROM blame", 999),
    ("chain-between", lambda n: f"SELECT ({_chain(n)}) BETWEEN 0 AND 1 FROM blame", 999),
    ("chain-not-between", lambda n: f"SELECT ({_chain(n)}) NOT BETWEEN 0 AND 1 FROM blame", 998),
    ("chain-like", lambda n: f"SELECT ({_chain(n)}) LIKE 'a' FROM blame", 999),
    ("chain-not-like", lambda n: f"SELECT ({_chain(n)}) NOT LIKE 'a' FROM blame", 998),
    ("like-escape-chain", lambda n: f"SELECT 'a' LIKE 'a' ESCAPE ({_chain(n, chr(39) + '!' + chr(39), '||')}) FROM blame", 999),
    ("one-in-constant-chain", lambda n: f"SELECT 1 IN ({_chain(n)}) FROM blame", 998),
    ("one-in-column-chain", lambda n: f"SELECT 1 IN ({_chain(n, 'line_no')}) FROM blame", 999),
    ("one-in-chain-and-one", lambda n: f"SELECT 1 IN ({_chain(n)}, 1) FROM blame", 999),
    ("between-high-bound", lambda n: f"SELECT 0 BETWEEN 0 AND ({_chain(n)}) FROM blame", 1000),
    ("between-low-bound", lambda n: f"SELECT 0 BETWEEN ({_chain(n)}) AND 1 FROM blame", 1000),
    ("product-terms", lambda n: f"SELECT {_chain(n, '1 * 1')} FROM blame", 999),
    ("negative-terms", lambda n: f"SELECT {_chain(n, '-1')} FROM blame", 999),
    ("qualified-column-terms", lambda n: f"SELECT {_chain(n, 'blame.line_no')} FROM blame", 999),
    # `sqlite3ExprAnd` replaces `x AND <always false>` (either side) by
    # a bare `0` leaf; OR, a REAL 0.0 and a TRUE `NOT IN ()` do not.
    ("and-zero", lambda n: f"SELECT ({_chain(n)}) AND 0 FROM blame", 1000),
    ("zero-and", lambda n: f"SELECT 0 AND ({_chain(n)}) FROM blame", 1000),
    ("and-empty-in", lambda n: f"SELECT ({_chain(n)}) AND (1 IN ()) FROM blame", 1000),
    ("and-false-and", lambda n: f"SELECT ({_chain(n)}) AND (0 AND 1) FROM blame", 1000),
    ("and-empty-not-in", lambda n: f"SELECT ({_chain(n)}) AND (1 NOT IN ()) FROM blame", 999),
    ("and-real-zero", lambda n: f"SELECT ({_chain(n)}) AND 0.0 FROM blame", 999),
    ("and-negative-zero", lambda n: f"SELECT ({_chain(n)}) AND -0 FROM blame", 999),
    ("or-zero", lambda n: f"SELECT ({_chain(n)}) OR 0 FROM blame", 999),
    ("where-and-chain-then-zero", lambda n: f"SELECT 1 FROM blame WHERE {_chain(n, 'line_no', 'AND')} AND 0", 1000),
    ("limit", lambda n: f"SELECT 1 FROM blame LIMIT {_chain(n)}", 999),
    ("offset", lambda n: f"SELECT 1 FROM blame LIMIT 1 OFFSET {_chain(n)}", 999),
    ("limit-with-offset", lambda n: f"SELECT 1 FROM blame LIMIT {_chain(n)} OFFSET 1", 999),
]


# Heights over a call (#186): SQLite folds `x AND 0` and `x IN ()` only
# when `x` holds no call, so with one the node stays and costs a level.
# Each shape is built from n `1` terms, with the last n SQLite accepts
# in a select list (read from the oracle; `WHERE`, `HAVING`, `ORDER BY`
# and `GROUP BY` agree with it, `LIMIT` and `OFFSET` are one lower).
_CALL_SHAPES = [
    ("nofn-chain-and-0", lambda n: f"nofn({_chain(n)}) AND 0", 998),
    ("0-and-nofn-chain", lambda n: f"0 AND nofn({_chain(n)})", 998),
    ("abs-chain-and-0", lambda n: f"abs({_chain(n)}) AND 0", 998),
    ("count-chain-and-0", lambda n: f"count({_chain(n)}) AND 0", 998),
    ("like-chain-and-0", lambda n: f"(({_chain(n)}) LIKE 'a') AND 0", 998),
    ("nofn-chain-in-empty", lambda n: f"nofn({_chain(n)}) IN ()", 998),
    ("nofn-chain-not-in-empty", lambda n: f"nofn({_chain(n)}) NOT IN ()", 998),
    ("call-leaf-chain-and-0", lambda n: f"({_chain(n)} + nofn(1)) AND 0", 998),
    ("0-and-call-leaf-chain", lambda n: f"0 AND (nofn(1) + {_chain(n)})", 997),
    ("chain-and-call-then-and-0", lambda n: f"(({_chain(n)}) AND nofn(1)) AND 0", 998),
    ("neg-call-leaf-chain-and-0", lambda n: f"({_chain(n)} + -nofn(1)) AND 0", 998),
    ("not-call-leaf-chain-and-0", lambda n: f"({_chain(n)} + (NOT nofn(1))) AND 0", 998),
    ("in-call-leaf-chain-and-0", lambda n: f"({_chain(n)} + (nofn(1) IN (1))) AND 0", 998),
    ("in-list-call-leaf-chain-and-0", lambda n: f"({_chain(n)} + (1 IN (nofn(1), 2))) AND 0", 998),
    ("between-call-leaf-chain-and-0", lambda n: f"({_chain(n)} + (nofn(1) BETWEEN 0 AND 1)) AND 0", 998),
    ("is-call-leaf-chain-and-0", lambda n: f"({_chain(n)} + (nofn(1) IS NULL)) AND 0", 998),
    ("nofn-and0-then-plus", lambda n: f"(nofn({_chain(n)}) AND 0) + 1", 997),
    ("nofn-and0-then-or", lambda n: f"(nofn({_chain(n)}) AND 0) OR 1", 997),
    ("nofn-and0-then-and-1", lambda n: f"(nofn({_chain(n)}) AND 0) AND 1", 997),
    ("nofn-and0-then-and-0", lambda n: f"(nofn({_chain(n)}) AND 0) AND 0", 997),
    ("nofn-and0-then-is-null", lambda n: f"(nofn({_chain(n)}) AND 0) IS NULL", 997),
    ("nofn-and0-then-in-1", lambda n: f"(nofn({_chain(n)}) AND 0) IN (1)", 997),
    ("nofn-and0-then-like", lambda n: f"(nofn({_chain(n)}) AND 0) LIKE 'a'", 997),
    ("nofn-and0-then-between", lambda n: f"(nofn({_chain(n)}) AND 0) BETWEEN 1 AND 2", 997),
    ("nofn-and0-then-neg", lambda n: f"-(nofn({_chain(n)}) AND 0)", 997),
    ("nofn-and0-then-not", lambda n: f"NOT (nofn({_chain(n)}) AND 0)", 997),
    ("nofn-in-empty-then-and0", lambda n: f"(nofn({_chain(n)}) IN ()) AND 0", 997),
    ("nofn-in-empty-then-plus", lambda n: f"(nofn({_chain(n)}) IN ()) + 1", 997),
]

_CALL_CLAUSES = [
    ("select", "SELECT {e} FROM blame", 0),
    ("where", "SELECT 1 FROM blame WHERE {e}", 0),
    ("having", "SELECT 1 FROM blame GROUP BY line_no HAVING {e}", 0),
    ("order-by", "SELECT 1 FROM blame ORDER BY {e}", 0),
    ("group-by", "SELECT 1 FROM blame GROUP BY {e}", 0),
    ("limit", "SELECT 1 FROM blame LIMIT {e}", -1),
    ("offset", "SELECT 1 FROM blame LIMIT 1 OFFSET {e}", -1),
]

_HEIGHT_BOUNDARIES += [
    (f"call-{shape}-{clause}", lambda n, b=build, t=template: t.format(e=b(n)), last + delta)
    for shape, build, last in _CALL_SHAPES
    for clause, template, delta in _CALL_CLAUSES
]


@pytest.mark.parametrize(
    "build, last_accepted",
    [pytest.param(build, last, id=name) for name, build, last in _HEIGHT_BOUNDARIES],
)
def test_expression_height_boundary_matches_sqlite(build, last_accepted):
    """The last size SQLite accepts parses; one more raises
    `ParseError` with SQLite's own message. The oracle is asked about
    both sizes first, so a changed SQLite fails here rather than
    leaving the test pinning a stale number."""
    accepted, rejected = build(last_accepted), build(last_accepted + 1)
    assert _oracle_depth_accepts(accepted)
    assert not _oracle_depth_accepts(rejected)

    _parse(accepted)  # must not raise
    with pytest.raises(ParseError) as excinfo:
        _parse(rejected)
    assert str(excinfo.value) == _DEPTH_MESSAGE
    assert isinstance(excinfo.value.position, Position)


def test_expression_height_limit_is_the_oracles_own():
    """Historian's constant is SQLite's `SQLITE_LIMIT_EXPR_DEPTH`, read
    from the oracle, so drift in the oracle (#117) fails loudly."""
    import sqlite3

    from historian.sql import parser as parser_module

    conn = sqlite3.connect(":memory:")
    try:
        assert conn.getlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH) == parser_module._MAX_EXPR_DEPTH
    finally:
        conn.close()


def test_empty_in_list_resets_expression_height():
    """`x IN ()` is a bare TRUE/FALSE leaf in SQLite, whatever `x` is, so
    a chain of them never grows: 3000 of them are accepted by both."""
    sql = f"SELECT {_in_chain(3000, '')} FROM blame"
    assert _oracle_depth_accepts(sql)
    _parse(sql)  # must not raise


def test_expression_height_counts_each_clause_separately():
    """Heights do not add across select items or clauses: two
    1000-term chains side by side, and one in WHERE, are all accepted."""
    chain = _chain(1000, "line_no")
    sql = f"SELECT {chain}, {chain} FROM blame WHERE {_chain(999)} = 0 ORDER BY {chain}"
    assert _oracle_depth_accepts(sql)
    _parse(sql)  # must not raise


def test_20000_term_chain_raises_the_height_error_not_recursion_error():
    """The parser reads a left-deep chain with a loop and accepted
    20,000 terms before #107; the height check over it must not recurse
    either."""
    with pytest.raises(ParseError) as excinfo:
        _parse(f"SELECT {_chain(20_000)} FROM blame")
    assert str(excinfo.value) == _DEPTH_MESSAGE


@pytest.mark.parametrize("op", ["AND", "OR", "||", "="])
def test_20000_term_chains_of_other_operators_raise_the_height_error(op):
    with pytest.raises(ParseError) as excinfo:
        _parse(f"SELECT 1 FROM blame WHERE {_chain(20_000, 'line_no', op)}")
    assert str(excinfo.value) == _DEPTH_MESSAGE


def test_height_error_points_at_the_start_of_the_expression():
    sql = f"SELECT path, {_chain(1001)} FROM blame"
    with pytest.raises(ParseError) as excinfo:
        _parse(sql)
    assert excinfo.value.position.offset == sql.index("1 + 1")


def test_1000_unary_operators_are_height_1001_and_raise_the_height_error():
    """The parser's own 1000-operator run limit (#8) still reads 1000
    operators; the tree they build is one too tall for SQLite's limit.
    1001 operators still hit #8's run limit first, while parsing."""
    for chain in (_unary_chain(_MAX_NESTING_DEPTH), _not_chain(_MAX_NESTING_DEPTH)):
        with pytest.raises(ParseError) as excinfo:
            _parse(chain)
        assert str(excinfo.value) == _DEPTH_MESSAGE
    for chain in (_unary_chain(_MAX_NESTING_DEPTH + 1), _not_chain(_MAX_NESTING_DEPTH + 1)):
        with pytest.raises(ParseError) as excinfo:
            _parse(chain)
        assert "nested too deeply" in str(excinfo.value)


def test_order_by_and_limit_with_999_unary_minus():
    """`ORDER BY - - ... 1` with 999 operators is height 1000 and parses.
    `LIMIT` sits under SQLite's extra LIMIT node, so the same 999
    operators there are height 1001 and rejected, and 998 parse."""
    minus = "- " * 999
    stmt = _parse(f"SELECT path FROM blame ORDER BY {minus}1")
    assert isinstance(stmt.order_by[0].expr, UnaryOp)
    with pytest.raises(ParseError) as excinfo:
        _parse(f"SELECT path FROM blame LIMIT {minus}1")
    assert str(excinfo.value) == _DEPTH_MESSAGE
    stmt = _parse(f"SELECT path FROM blame LIMIT {'- ' * 998}1")
    assert isinstance(stmt.limit, UnaryOp)


# --- Module and node-shape constraints -------------------------------


def test_select_statement_is_a_stmt_not_an_expr():
    stmt = _parse("SELECT path FROM blame")
    assert isinstance(stmt, Stmt)
    assert not isinstance(stmt, Expr)


def test_ast_nodes_are_frozen():
    lit = Literal(value=1, position=Position(line=1, column=1, offset=0))
    with pytest.raises(dataclasses.FrozenInstanceError):
        lit.value = 2  # type: ignore[misc]


def test_every_expression_node_carries_a_position():
    stmt = _parse("SELECT path, 1 + 2, a AND b FROM blame WHERE x = 1")
    assert isinstance(stmt.position, Position)
    for item in stmt.select_list:
        assert isinstance(item.expr.position, Position)
    assert isinstance(stmt.where.position, Position)


def test_parser_module_has_no_git_or_subprocess_import():
    """AGENTS.md: 'The parser, the planner and the executor are plain
    Python with no git and no subprocess imports.'"""
    import ast as python_ast
    import inspect

    import historian.sql.parser as parser_module

    source = inspect.getsource(parser_module)
    tree = python_ast.parse(source)
    imported_names = set()
    for node in python_ast.walk(tree):
        if isinstance(node, python_ast.Import):
            imported_names.update(alias.name for alias in node.names)
        elif isinstance(node, python_ast.ImportFrom) and node.module:
            imported_names.add(node.module)
    assert "git" not in imported_names
    assert "subprocess" not in imported_names


def test_parser_never_imports_schema_row_or_table_catalog():
    """The parser is schema-blind: it never checks that `blame`, or any
    column, actually exists (issue #8's grooming, 'what this issue
    does not own')."""
    import inspect

    import historian.sql.parser as parser_module

    source = inspect.getsource(parser_module)
    assert "Schema" not in source
    assert "Row" not in source


def test_unresolved_column_ref_and_from_table():
    """A ColumnRef is unresolved (table: str | None, name: str) and
    FROM is a bare, unresolved table name - neither is checked against
    a catalog."""
    stmt = _parse("SELECT nonexistent_column FROM nonexistent_table")
    assert stmt.from_table == "nonexistent_table"
    assert stmt.select_list[0].expr == ColumnRef(
        table=None,
        name="nonexistent_column",
        position=stmt.select_list[0].expr.position,
    )


# --- GROUP BY / HAVING (issue #69) ----------------------------------------


def test_no_group_by_or_having_defaults_to_empty_and_none():
    stmt = _parse("SELECT path FROM blame")
    assert stmt.group_by == ()
    assert stmt.having is None


def test_group_by_single_column():
    stmt = _parse("SELECT author_name, count(*) FROM blame GROUP BY author_name")
    assert len(stmt.group_by) == 1
    assert stmt.group_by[0] == ColumnRef(
        table=None, name="author_name", position=stmt.group_by[0].position
    )
    assert stmt.having is None


def test_group_by_multiple_expressions():
    """`GROUP BY` is a plain comma-separated expression list, not just
    bare columns - an expression (`line_no % 2`) is as legal as a
    column reference."""
    stmt = _parse(
        "SELECT author_name, path, count(*) FROM blame "
        "GROUP BY author_name, path"
    )
    assert len(stmt.group_by) == 2


def test_group_by_ordinal_is_a_plain_integer_literal():
    """`GROUP BY 2` parses the ordinal as an ordinary `INTEGER`
    `Literal` - resolving it to a select-list position is the
    binder's job, not the parser's (see `sql/ast.py`'s docstring)."""
    stmt = _parse("SELECT author_name, count(*) FROM blame GROUP BY 1")
    assert stmt.group_by == (Literal(value=1, position=stmt.group_by[0].position),)


def test_group_by_expression():
    """`GROUP BY` on an expression, not just a bare column. `line_no +
    1` stands in for this general "not a bare column" shape; the `%`
    operator (issue #75) gets its own dedicated differential case in
    `tests/differential/test_blame.py`."""
    stmt = _parse("SELECT line_no FROM blame GROUP BY line_no + 1")
    assert isinstance(stmt.group_by[0], BinaryOp)
    assert stmt.group_by[0].op is Operator.ADD


def test_having_parses_as_a_predicate():
    stmt = _parse(
        "SELECT author_name, count(*) FROM blame "
        "GROUP BY author_name HAVING count(*) > 1"
    )
    assert isinstance(stmt.having, BinaryOp)
    assert stmt.having.op is Operator.GT


def test_having_without_group_by_parses():
    """`HAVING` with no `GROUP BY` at all is legal grammar - the
    binder (not this module) is what decides whether the query means
    anything, per issue #69."""
    stmt = _parse("SELECT count(*) FROM blame HAVING count(*) > 1")
    assert stmt.group_by == ()
    assert isinstance(stmt.having, BinaryOp)


def test_where_group_by_having_all_together():
    stmt = _parse(
        "SELECT author_name, count(*) FROM blame WHERE line_no > 0 "
        "GROUP BY author_name HAVING count(*) > 1"
    )
    assert stmt.where is not None
    assert len(stmt.group_by) == 1


# --- ORDER BY (issue #61) ---------------------------------------------


def test_no_order_by_defaults_to_empty():
    stmt = _parse("SELECT path FROM blame")
    assert stmt.order_by == ()


def test_order_by_single_column_defaults_to_ascending():
    stmt = _parse("SELECT path FROM blame ORDER BY path")
    assert len(stmt.order_by) == 1
    item = stmt.order_by[0]
    assert item.expr == ColumnRef(table=None, name="path", position=item.expr.position)
    assert item.direction is OrderDirection.ASC


def test_order_by_explicit_asc():
    stmt = _parse("SELECT path FROM blame ORDER BY path ASC")
    assert stmt.order_by[0].direction is OrderDirection.ASC


def test_order_by_desc():
    stmt = _parse("SELECT path FROM blame ORDER BY path DESC")
    assert stmt.order_by[0].direction is OrderDirection.DESC


def test_order_by_multiple_keys_mixed_direction():
    stmt = _parse("SELECT path, line_no FROM blame ORDER BY path ASC, line_no DESC")
    assert len(stmt.order_by) == 2
    assert stmt.order_by[0].direction is OrderDirection.ASC
    assert stmt.order_by[1].direction is OrderDirection.DESC


def test_order_by_ordinal_is_a_plain_integer_literal():
    """`ORDER BY 2` parses the ordinal as an ordinary `INTEGER`
    `Literal`, exactly like `GROUP BY`'s own ordinal - resolving it to
    a select-list position is the binder's job (issue #61's own
    grooming), not the parser's."""
    stmt = _parse("SELECT path, line_no FROM blame ORDER BY 2")
    item = stmt.order_by[0]
    assert item.expr == Literal(value=2, position=item.expr.position)
    assert item.direction is OrderDirection.ASC


def test_order_by_negative_ordinal_parses_as_unary_minus():
    """`ORDER BY -1` parses via the ordinary unary-minus path - the
    lexer never emits a signed `INTEGER` token - so it is `UnaryOp(NEG,
    Literal(1, ...))` here, not a negative `Literal`. Recognising this
    shape as an ordinal (confirmed against `sqlite3`: `ORDER BY -1` is
    "1st ORDER BY term out of range") is the binder's job."""
    stmt = _parse("SELECT path FROM blame ORDER BY -1")
    assert isinstance(stmt.order_by[0].expr, UnaryOp)
    assert stmt.order_by[0].expr.op is UnaryOperator.NEG


def test_order_by_expression_not_a_bare_column():
    stmt = _parse("SELECT line_no FROM blame ORDER BY line_no + 1")
    assert isinstance(stmt.order_by[0].expr, BinaryOp)
    assert stmt.order_by[0].expr.op is Operator.ADD


def test_order_by_after_where_group_by_having():
    stmt = _parse(
        "SELECT author_name, count(*) FROM blame WHERE line_no > 0 "
        "GROUP BY author_name HAVING count(*) > 1 ORDER BY count(*) DESC"
    )
    assert stmt.where is not None
    assert len(stmt.group_by) == 1
    assert stmt.having is not None
    assert len(stmt.order_by) == 1
    assert isinstance(stmt.order_by[0].expr, FunctionCall)


def test_order_by_missing_by_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame ORDER path")


def test_order_by_trailing_comma_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame ORDER BY path,")


# --- LIMIT / OFFSET (issue #77) ------------------------------------------
#
# `<n>` parses generically via `_parse_expr()`, exactly like `ORDER
# BY`'s own item - the literal-integer-vs-anything-else decision is
# `sql/binder.py`'s job (issue #77's own design), not this module's.
# The one thing this module does decide is the comma form (`LIMIT m,
# n`), out of scope per issue #77 and rejected with a named message
# rather than falling through to a generic "expected end of query".


def test_no_limit_defaults_to_none():
    stmt = _parse("SELECT path FROM blame")
    assert stmt.limit is None
    assert stmt.offset is None


def test_limit_bare_integer_literal():
    stmt = _parse("SELECT path FROM blame LIMIT 3")
    assert stmt.limit == Literal(value=3, position=stmt.limit.position)
    assert stmt.offset is None


def test_limit_with_offset():
    stmt = _parse("SELECT path FROM blame LIMIT 3 OFFSET 2")
    assert stmt.limit == Literal(value=3, position=stmt.limit.position)
    assert stmt.offset == Literal(value=2, position=stmt.offset.position)


def test_limit_after_order_by():
    stmt = _parse("SELECT path FROM blame ORDER BY path LIMIT 1")
    assert len(stmt.order_by) == 1
    assert stmt.limit == Literal(value=1, position=stmt.limit.position)


def test_limit_negative_parses_as_unary_minus():
    """`LIMIT -1` - the lexer never emits a signed `INTEGER` token, so
    this is `UnaryOp(NEG, Literal(1, ...))`, not a negative `Literal` -
    exactly `ORDER BY -1`'s own shape. Recognising this as a legal,
    negative `LIMIT` value (meaning "no limit", per issue #77's design)
    is the binder's job."""
    stmt = _parse("SELECT path FROM blame LIMIT -1")
    assert isinstance(stmt.limit, UnaryOp)
    assert stmt.limit.op is UnaryOperator.NEG


def test_limit_unary_paren_nested_literal_parses_generically():
    """`LIMIT -(-2)` parses as an ordinary expression tree - the
    parser does not special-case this shape any more than it does for
    `ORDER BY`; unwrapping it to an integer is `_ordinal_value`'s job
    (`sql/binder.py`, issue #77, reusing #61's own helper)."""
    stmt = _parse("SELECT path FROM blame LIMIT -(-2)")
    assert isinstance(stmt.limit, UnaryOp)
    assert stmt.limit.op is UnaryOperator.NEG
    assert isinstance(stmt.limit.operand, UnaryOp)


def test_limit_arithmetic_expression_parses_generically():
    """`LIMIT 1+1` parses fine here - confirmed against sqlite3 during
    this issue's own grooming, it is legal SQL there. Rejecting it as
    not a literal integer is `sql/binder.py`'s job (issue #77's
    narrowing decision), not this module's."""
    stmt = _parse("SELECT path FROM blame LIMIT 1+1")
    assert isinstance(stmt.limit, BinaryOp)
    assert stmt.limit.op is Operator.ADD


def test_offset_arithmetic_expression_parses_generically():
    stmt = _parse("SELECT path FROM blame LIMIT 5 OFFSET 1+1")
    assert isinstance(stmt.offset, BinaryOp)
    assert stmt.offset.op is Operator.ADD


def test_offset_without_limit_is_a_parse_error():
    """§1's grammar has no bare `OFFSET` clause - `OFFSET` with no
    preceding `LIMIT` is simply unconsumed trailing input, caught by
    `expect_end()` exactly like any other unsupported clause."""
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame OFFSET 2")


def test_limit_missing_expression_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame LIMIT")


def test_limit_offset_missing_expression_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT path FROM blame LIMIT 3 OFFSET")


def test_limit_comma_form_is_rejected_with_a_named_message_not_a_bare_token_error():
    """`LIMIT m, n` (issue #77's own out-of-scope decision) is
    recognised - a bound `LIMIT` expression immediately followed by a
    comma - and rejected with a message naming the comma form and
    pointing at `OFFSET` instead, not a generic "expected end of
    query, found ','"."""
    with pytest.raises(ParseError) as exc_info:
        _parse("SELECT path FROM blame LIMIT 3, 2")
    message = str(exc_info.value)
    assert "LIMIT" in message
    assert "OFFSET" in message


def test_limit_comma_form_error_position_is_the_comma():
    stmt_tokens_query = "SELECT path FROM blame LIMIT 3, 2"
    with pytest.raises(ParseError) as exc_info:
        _parse(stmt_tokens_query)
    # The comma sits right after "LIMIT 3 " - column 33 (1-based).
    assert exc_info.value.position.column == stmt_tokens_query.index(",") + 1


# --- DISTINCT (issue #78) --------------------------------------------------
#
# An optional `DISTINCT` keyword read immediately after `SELECT`,
# before the select list - `SelectStatement.distinct`, a bare `bool`,
# `False` when the keyword is absent. No new AST node: `DISTINCT` has
# no operand of its own, it modifies the whole select list.


def test_no_distinct_defaults_to_false():
    stmt = _parse("SELECT path FROM blame")
    assert stmt.distinct is False


def test_distinct_keyword_sets_the_flag():
    stmt = _parse("SELECT DISTINCT path FROM blame")
    assert stmt.distinct is True


def test_distinct_does_not_change_the_select_list_itself():
    stmt = _parse("SELECT DISTINCT path, line_no FROM blame")
    assert stmt.distinct is True
    assert len(stmt.select_list) == 2


def test_distinct_with_star():
    stmt = _parse("SELECT DISTINCT * FROM blame")
    assert stmt.distinct is True
    assert isinstance(stmt.select_list[0].expr, Star)


def test_distinct_combines_with_where_group_by_having_order_by_limit():
    stmt = _parse(
        "SELECT DISTINCT author_name FROM blame WHERE line_no > 0 "
        "GROUP BY author_name HAVING count(*) > 1 ORDER BY author_name LIMIT 5"
    )
    assert stmt.distinct is True
    assert stmt.where is not None
    assert len(stmt.group_by) == 1
    assert stmt.having is not None
    assert len(stmt.order_by) == 1
    assert stmt.limit is not None


def test_distinct_position_is_still_the_select_keyword():
    """`distinct` is a bare flag, not a node with its own position -
    the statement's own `position` is unaffected, still the `SELECT`
    keyword's, exactly like a `DISTINCT`-free query."""
    with_distinct = _parse("SELECT DISTINCT path FROM blame")
    without_distinct = _parse("SELECT path FROM blame")
    assert with_distinct.position == without_distinct.position


def test_distinct_missing_select_list_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT DISTINCT FROM blame")


def test_distinct_written_twice_is_a_parse_error():
    """`DISTINCT` is consumed at most once, immediately after
    `SELECT` - a second `DISTINCT` is not a select-list expression, so
    it falls through to `_parse_primary`'s generic "expected
    expression" rejection."""
    with pytest.raises(ParseError):
        _parse("SELECT DISTINCT DISTINCT path FROM blame")


# --- Unsupported grammar (issue #24) ---------------------------------------
#
# §1's six reachable non-goals - subqueries, CTEs, window functions,
# UNION/INTERSECT/EXCEPT, outer and cross joins, and correlated
# anything (folded into the subquery check, see #24's grooming) - each
# get their own `UnsupportedGrammarError` naming the feature and
# pointing at §1, in place of the generic `ParseError` this grammar
# would otherwise raise for the same unrecognised tokens. `INNER JOIN`
# and plain `JOIN` are deliberately NOT part of this: they are v1
# grammar phase 3 (§6) hasn't built yet, not a §1 non-goal, and must
# keep raising the ordinary generic `ParseError` -
# `tests/test_cli.py::test_unimplemented_grammar_exits_1` pins this
# with a plain `JOIN` and must keep passing unmodified. Likewise
# `NATURAL JOIN`, which §1's literal "outer and cross joins" wording
# does not name.
#
# None of `WITH`/`UNION`/`INTERSECT`/`EXCEPT`/`OVER`/`LEFT`/`RIGHT`/
# `FULL`/`OUTER`/`CROSS`/`NATURAL` are lexer keywords - all eleven lex
# as plain `IDENTIFIER` - so every check here is by token *text* at a
# specific grammar position, never by token type and never "this word
# anywhere is an error". That is what keeps these checks from
# colliding with the identifier-regression cases below, where the same
# words are used as ordinary columns/aliases elsewhere in the grammar.


def test_unsupported_grammar_error_is_a_parse_error():
    """`UnsupportedGrammarError` must subclass `ParseError`, not a new
    sibling exception - `cli.py`'s existing
    `except (LexError, ParseError, BindError, EvalError)` clause,
    locked in by issue #49 as covering exactly those four and no
    others, must keep catching it via `isinstance` with zero changes
    to `cli.py`."""
    assert issubclass(UnsupportedGrammarError, ParseError)


def test_unsupported_grammar_message_matches_spec_5_exactly():
    """§5's own literal example, verbatim:

        error: window functions are not supported
          historian implements a subset of SQL. See the non-goals in
          _docs/spec.md §1.

    `cli.py` prints `f"error: {exc}"` unchanged, so `str(exc)` must be
    exactly the two lines after `error: `."""
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT count(*) OVER (ORDER BY path) FROM blame")
    assert str(exc_info.value) == (
        "window functions are not supported\n"
        "  historian implements a subset of SQL. See the non-goals in\n"
        "  _docs/spec.md §1."
    )


# CTEs -----------------------------------------------------------------


def test_cte_with_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("WITH x AS (SELECT 1) SELECT * FROM x")
    message = str(exc_info.value)
    assert "CTE" in message
    assert "_docs/spec.md §1" in message


# Subqueries -------------------------------------------------------------


def test_subquery_in_parenthesised_expression_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame WHERE path = (SELECT path FROM blame)")
    assert "subquer" in str(exc_info.value)


def test_subquery_in_in_list_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame WHERE path IN (SELECT path FROM blame)")
    assert "subquer" in str(exc_info.value)


def test_subquery_in_from_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM (SELECT * FROM blame)")
    assert "subquer" in str(exc_info.value)


def test_subquery_in_exists_is_unsupported_grammar_for_free():
    """`EXISTS` is not a lexer keyword, so `EXISTS (SELECT ...)` parses
    as an ordinary function call whose sole argument hits the same
    `_parse_primary` check - no code of its own is needed for this
    case."""
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame WHERE EXISTS (SELECT 1 FROM blame)")
    assert "subquer" in str(exc_info.value)


def test_from_malformed_parenthesised_garbage_keeps_ordinary_parse_error():
    """`FROM (garbage)` is not a subquery, just malformed - the
    `FROM`-position check requires the token *after* `(` to be
    `SELECT`, so this keeps today's ordinary "expected a table name"
    message rather than the misleading subquery one."""
    with pytest.raises(ParseError) as exc_info:
        _parse("SELECT * FROM (garbage)")
    assert not isinstance(exc_info.value, UnsupportedGrammarError)
    assert "table name" in str(exc_info.value)


# Window functions ---------------------------------------------------------


def test_window_function_over_paren_clause_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT count(*) OVER (ORDER BY path) FROM blame")
    assert "window function" in str(exc_info.value)


def test_window_function_over_named_window_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT count(*) OVER win FROM blame")
    assert "window function" in str(exc_info.value)


def test_window_function_buried_in_larger_expression_is_unsupported_grammar():
    """A call is not necessarily a whole top-level select item - the
    check lives at the source of the call (`_parse_function_call`),
    not the select-item fallthrough, so a buried call is caught too."""
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT 1 + count(*) OVER (ORDER BY path) FROM blame")
    assert "window function" in str(exc_info.value)


# UNION / INTERSECT / EXCEPT ------------------------------------------------


def test_union_is_unsupported_grammar_and_names_union():
    """`UNION` is a singular keyword, not a plural feature name, so the
    shared "{feature} are not supported" template wraps it as
    "compound queries (UNION)" rather than passing it bare - a bare
    "UNION are not supported" reads wrong. Asserted by the full, exact
    message text, not just a substring, so a regression back to the
    bare-keyword phrasing is actually caught."""
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame UNION SELECT * FROM blame")
    assert str(exc_info.value) == (
        "compound queries (UNION) are not supported\n"
        "  historian implements a subset of SQL. See the non-goals in\n"
        "  _docs/spec.md §1."
    )


def test_intersect_is_unsupported_grammar_and_names_intersect():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame INTERSECT SELECT * FROM blame")
    assert str(exc_info.value) == (
        "compound queries (INTERSECT) are not supported\n"
        "  historian implements a subset of SQL. See the non-goals in\n"
        "  _docs/spec.md §1."
    )


def test_except_is_unsupported_grammar_and_names_except():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame EXCEPT SELECT * FROM blame")
    assert str(exc_info.value) == (
        "compound queries (EXCEPT) are not supported\n"
        "  historian implements a subset of SQL. See the non-goals in\n"
        "  _docs/spec.md §1."
    )


# Outer and cross joins ------------------------------------------------


def test_left_join_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame LEFT JOIN blame ON 1=1")
    assert "outer and cross joins" in str(exc_info.value)


def test_left_outer_join_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame LEFT OUTER JOIN blame ON 1=1")
    assert "outer and cross joins" in str(exc_info.value)


def test_right_join_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame RIGHT JOIN blame ON 1=1")
    assert "outer and cross joins" in str(exc_info.value)


def test_full_join_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame FULL JOIN blame ON 1=1")
    assert "outer and cross joins" in str(exc_info.value)


def test_cross_join_is_unsupported_grammar():
    with pytest.raises(UnsupportedGrammarError) as exc_info:
        _parse("SELECT * FROM blame CROSS JOIN blame")
    assert "outer and cross joins" in str(exc_info.value)


def test_left_join_detection_is_case_insensitive():
    """Matches the lexer's own `.upper()`-based keyword matching
    (`sql/lexer.py`'s `_read_identifier`)."""
    with pytest.raises(UnsupportedGrammarError):
        _parse("select * from blame left join blame on 1=1")


def test_natural_join_keeps_ordinary_parse_error():
    """§1 says "outer and cross joins," not joins in general -
    `NATURAL` (used alone) is neither, so it stays in the same bucket
    as plain `JOIN`/`INNER JOIN`: v1 grammar not built yet, not a
    permanent non-goal. Regression-tested explicitly so nobody later
    "completes" join detection by sweeping `NATURAL` in."""
    with pytest.raises(ParseError) as exc_info:
        _parse("SELECT * FROM blame NATURAL JOIN blame")
    assert not isinstance(exc_info.value, UnsupportedGrammarError)
    assert "NATURAL" in str(exc_info.value)


def test_plain_join_keeps_ordinary_parse_error():
    """`JOIN` is v1 grammar phase 3 (§6) hasn't built yet, not a §1
    non-goal - telling a user it is unsupported would be false."""
    with pytest.raises(ParseError) as exc_info:
        _parse("SELECT * FROM blame JOIN blame ON path = path")
    assert not isinstance(exc_info.value, UnsupportedGrammarError)


def test_inner_join_keeps_ordinary_parse_error():
    """The trap: `INNER JOIN` looks like it belongs with the other
    five, but §1's non-goal list says "outer and cross joins," not
    joins in general, and `INNER JOIN` is declared v1 grammar (§6
    phase 3) that simply hasn't been built yet."""
    with pytest.raises(ParseError) as exc_info:
        _parse("SELECT * FROM blame INNER JOIN blame ON 1=1")
    assert not isinstance(exc_info.value, UnsupportedGrammarError)


def test_bare_left_without_join_keeps_ordinary_parse_error():
    """Future-proofing per the orchestrator's amendment: strategy 5
    keys on the token sequence (`LEFT`/`RIGHT`/`FULL` followed by
    `JOIN` or `OUTER JOIN`, `CROSS` followed by `JOIN`), not the bare
    word - historian has no table aliases yet, so `FROM blame left`
    is an ordinary trailing-garbage error today, and it must stay that
    way so that adding table aliases later (`FROM blame left` as an
    alias named `left`) does not silently become a false "outer and
    cross joins are not supported" error with nothing to signal the
    regression. This test is what would catch that."""
    with pytest.raises(ParseError) as exc_info:
        _parse("SELECT * FROM blame left")
    assert not isinstance(exc_info.value, UnsupportedGrammarError)


# Identifier regressions ----------------------------------------------------
#
# Every trigger word above used as an ordinary, unreserved identifier
# somewhere other than the exact position that means the construct -
# each must keep parsing with no error raised, exactly as before this
# issue.


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT over FROM blame",
        "SELECT count(over) FROM blame",
        "SELECT count(*) FROM blame ORDER BY over",
        "SELECT path AS union FROM blame",
        "SELECT except FROM blame",
        "SELECT path FROM blame WHERE left = 1",
        "SELECT path AS left FROM blame",
        "SELECT path FROM blame WHERE full = 1",
        "SELECT path FROM blame WHERE outer = 1",
        "SELECT path FROM blame WHERE cross = 1",
        "SELECT path FROM blame WHERE natural = 1",
        "SELECT path FROM blame WHERE with = 1",
        "SELECT with FROM blame",
    ],
)
def test_identifier_regression_still_parses(sql):
    _parse(sql)  # must not raise


# --- A quoted bare name is marked, so it is never the keyword (issue #187) --------


def test_a_quoted_bare_name_is_a_quoted_column_ref():
    stmt = parse(tokenize('SELECT "true", true, blame.true FROM blame'))
    refs = [item.expr for item in stmt.select_list]
    assert [ref.quoted for ref in refs] == [True, False, False]
    assert refs[2].table == "blame"


# --- `current_date`, `current_time`, `current_timestamp` (#203) -------------------


@pytest.mark.parametrize("written", ["current_date", "CURRENT_TIME", "Current_Timestamp"])
def test_clock_keyword_parses_to_its_own_node(written):
    from historian.sql.ast import ClockKeyword

    expr = _select_expr(f"SELECT {written} FROM blame")
    assert isinstance(expr, ClockKeyword)
    assert expr.name == written
    assert not isinstance(expr, (ColumnRef, FunctionCall))


def test_clock_keyword_is_a_node_in_every_clause():
    from historian.sql.ast import ClockKeyword

    stmt = _parse("SELECT 1 FROM blame WHERE current_date GROUP BY current_time ORDER BY current_timestamp")
    assert isinstance(stmt.where, ClockKeyword)
    assert isinstance(stmt.group_by[0], ClockKeyword)
    assert isinstance(stmt.order_by[0].expr, ClockKeyword)


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT "current_date" FROM blame',
        'SELECT "CURRENT_TIME" FROM blame',
        "SELECT blame.current_date FROM blame",
        "SELECT current_dates FROM blame",
    ],
)
def test_quoted_qualified_and_longer_names_stay_column_refs(sql):
    assert isinstance(_select_expr(sql), ColumnRef)


@pytest.mark.parametrize(
    ("sql", "near"),
    [
        ("SELECT current_date() FROM blame", "("),
        ("SELECT current_timestamp(1) FROM blame", "("),
        ("SELECT CURRENT_TIME(*) FROM blame", "("),
        ("SELECT current_date.x FROM blame", "."),
        ("SELECT current_date.* FROM blame", "."),
        ("SELECT 1 FROM blame WHERE current_date()", "("),
    ],
)
def test_clock_keyword_followed_by_paren_or_dot_is_sqlites_syntax_error(sql, near):
    with pytest.raises(ParseError) as raised:
        _parse(sql)
    assert str(raised.value) == f'near "{near}": syntax error'


def test_clock_keyword_syntax_error_is_positioned_at_the_offending_token():
    with pytest.raises(ParseError) as raised:
        _parse("SELECT current_date() FROM blame")
    assert raised.value.position.column == len("SELECT current_date") + 1


def test_a_qualified_clock_call_is_a_parse_error():
    with pytest.raises(ParseError):
        _parse("SELECT blame.current_date() FROM blame")


def test_clock_keyword_is_an_alias_name_not_a_keyword_there():
    stmt = _parse("SELECT 1 AS current_date FROM blame")
    assert stmt.select_list[0].alias == "current_date"


@pytest.mark.parametrize("text", ["0.5", "1.", ".5", "00.5", "1.0", "9223372036854775808.0", "99999999999999999999.0"])
def test_a_real_token_records_its_spelling(text):
    """Issue #204: `likelihood`'s second-argument check is of the token."""
    expr = _select_expr(f"SELECT {text} FROM blame")
    assert isinstance(expr, Literal)
    assert expr.real_spelling is True


@pytest.mark.parametrize("text", ["0", "1", "99999999999999999999", "9223372036854775808", "'0.5'", "NULL"])
def test_no_other_literal_records_a_real_spelling(text):
    """An overflowing INTEGER token has a float value and is not a REAL
    token; strings and `NULL` are not numbers."""
    expr = _select_expr(f"SELECT {text} FROM blame")
    assert isinstance(expr, Literal)
    assert expr.real_spelling is False


def test_parentheses_keep_the_real_spelling_and_a_sign_hides_it():
    expr = _select_expr("SELECT ((0.5)) FROM blame")
    assert isinstance(expr, Literal) and expr.real_spelling is True
    signed = _select_expr("SELECT -0.5 FROM blame")
    assert isinstance(signed, UnaryOp)
    assert signed.operand.real_spelling is True
