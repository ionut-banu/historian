"""Which error SQLite reports when one expression holds several (issue
#144, spec §3 "Errors").

#115 fixed the order of the clauses; this file is about the order
inside one expression tree. SQLite resolves the names of a tree by
walking it, node first and then its children left to right, with one
error slot for the statement that each new error overwrites; whether
the walk goes on after an error depends on the node it meets (a
function call walks its arguments and returns normally, a column that
does not resolve stops the walk up to the nearest enclosing call, and
most other nodes stop at once when an error is already recorded). See
`_docs/decisions.md`, 2026-10-07, and `sql/bind_expr.py`'s docstring.

Every statement here fails at prepare time in SQLite, so the SQLite side
is an empty `blame` and nothing reaches git. The comparison is
`test_error_order.py`'s: exact for `no such column`, `no such
function` and `wrong number of arguments`, by kind for aggregate
misuse, whose wording is historian's own (#102). The oracle's answer
is always asked live. Where a case also names the answer the issue
measured, that is checked too, so a change of the pinned SQLite that
moves an answer fails loudly instead of quietly following it.

Three parts: the issue's table, one hand-written group per rule and
clause (with SQLite's one-element `IN` list of a constant, found by
QA on round 1), and two generated sweeps - random expression trees
placed in twelve statement shapes, the oracle deciding which are
rejected; the second mixes in one-element `IN` lists of a constant.
"""

from __future__ import annotations

import random
import sqlite3

import pytest

from historian.sql.binder import BindError
from historian.tables.blame import BLAME_SCHEMA

from differential.conftest import create_table_sql, run_historian
from differential.test_error_order import _compare, _kind


@pytest.fixture(scope="module")
def empty_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(create_table_sql("blame", BLAME_SCHEMA))
    yield conn
    conn.close()


def _assert_same_error(conn, repo, query: str) -> None:
    problem = _compare(conn, repo, query)
    assert problem is None, problem


def _oracle_message(conn, query: str) -> str:
    try:
        conn.execute(query)
    except sqlite3.OperationalError as error:
        return str(error)
    raise AssertionError(f"the oracle accepted a query the case expects to fail:\n  {query}")


def _assert_measured(conn, query: str, expected: str) -> None:
    """The oracle still gives the answer the issue measured: the exact
    message, or for a misuse only the kind."""
    actual = _oracle_message(conn, query)
    if expected == "misuse":
        assert _kind(actual) == "misuse", f"{query}: the oracle now says {actual}"
    else:
        assert actual == expected, f"{query}: the oracle now says {actual}"


# --- The issue's table -------------------------------------------------------

TABLE_CASES = [
    ("SELECT nofn(path), ghost FROM blame", "no such function: nofn"),
    ("SELECT ghost, nofn(path) FROM blame", "no such column: ghost"),
    ("SELECT path FROM blame WHERE nofn(path) = 1 AND ghost = 1", "no such function: nofn"),
    ("SELECT nofn(ghost) FROM blame", "no such column: ghost"),
    ("SELECT sum(ghost, 1) FROM blame", "no such column: ghost"),
    ("SELECT nofn(path) + ghost FROM blame", "no such column: ghost"),
    ("SELECT sum() + ghost FROM blame", "no such column: ghost"),
    ("SELECT ghost + nofn(path) FROM blame", "no such column: ghost"),
    ("SELECT ghost + sum() FROM blame", "no such column: ghost"),
    ("SELECT sum(ghost, 1) + nofn(path) FROM blame", "no such function: nofn"),
    ("SELECT nofn(path) + sum(ghost, 1) FROM blame", "no such column: ghost"),
    ("SELECT ghost_s FROM blame LIMIT nofn(1)", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT nofn(1)", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT avg() OFFSET -nosuch_l", "wrong number of arguments to function avg()"),
    ("SELECT path FROM blame LIMIT avg() OFFSET +nosuch_l", "wrong number of arguments to function avg()"),
    ("SELECT path FROM blame LIMIT avg() OFFSET nosuch_l+1", "wrong number of arguments to function avg()"),
    ("SELECT path FROM blame LIMIT avg() OFFSET count(*)+nosuch_l", "wrong number of arguments to function avg()"),
    ("SELECT path FROM blame ORDER BY count(*)", "misuse"),
]


def test_table_is_the_issues_table():
    assert len(TABLE_CASES) == 18
    assert len({query for query, _ in TABLE_CASES}) == len(TABLE_CASES)


@pytest.mark.parametrize(("query", "expected"), TABLE_CASES)
def test_issue_table(tiny_repo, empty_conn, query, expected):
    _assert_measured(empty_conn, query, expected)
    _assert_same_error(empty_conn, tiny_repo, query)


def test_limit_of_a_builtin_historian_does_not_implement_is_rejected_as_such(tiny_repo, empty_conn):
    """The accepted difference (#183): SQLite accepts `LIMIT abs(2)`;
    historian knows `abs` is a SQLite built-in it does not implement
    and says so, instead of `no such function: abs`."""
    query = "SELECT path FROM blame LIMIT abs(2)"
    empty_conn.execute(query)
    with pytest.raises(BindError, match=r"^abs\(\) is a SQLite built-in function that historian does not implement\n"):
        run_historian(query, tiny_repo)


# --- One group per rule ------------------------------------------------------
#
# Each is `SELECT <expr> FROM blame` unless it is a whole statement.

RULE_CASES = [
    # Rule 1: a column that does not resolve records and stops the walk.
    ("ghost + nofn(1)", "no such column: ghost"),
    ("SELECT blame.ghost FROM blame", "no such column: blame.ghost"),
    ("SELECT ghost.path FROM blame", "no such column: ghost.path"),
    # Rule 2: a call records its own error before its arguments.
    ("nofn(ghost)", "no such column: ghost"),
    ("sum(ghost, 1)", "no such column: ghost"),
    ("nofn(nofn2(ghost))", "no such column: ghost"),
    ("sum(sum(ghost))", "no such column: ghost"),
    ("count(DISTINCT ghost)", "no such column: ghost"),
    ("nofn(*)", "no such function: nofn"),
    ("sum(*) + ghost", "no such column: ghost"),
    # The argument list stops at the first ABORT, and nothing else does.
    ("nofn(ghost1, ghost2)", "no such column: ghost1"),
    ("nofn(1, ghost)", "no such function: nofn"),
    ("nofn(path, ghost)", "no such column: ghost"),
    ("nofn(nofn2(1), ghost)", "no such column: ghost"),
    ("nofn(-ghost)", "no such function: nofn"),
    ("nofn(ghost + 1)", "no such function: nofn"),
    ("nofn(ghost1) + ghost2", "no such column: ghost2"),
    # Rule 3: LIKE is a call over (pattern, left, escape).
    ("ghost1 LIKE ghost2", "no such column: ghost2"),
    ("ghost1 LIKE ghost2 ESCAPE ghost3", "no such column: ghost2"),
    ("path LIKE 'a' ESCAPE ghost3", "no such column: ghost3"),
    ("nofn(1) + (ghost1 NOT LIKE ghost2)", "no such function: nofn"),
    ("nofn(1) + (ghost1 LIKE ghost2)", "no such column: ghost2"),
    # Rule 4: IS NULL walks its operand whatever is recorded.
    ("nofn(ghost IS NULL)", "no such column: ghost"),
    ("nofn(1) + (ghost IS NOT NULL)", "no such column: ghost"),
    # Rule 5: IS with a bare column on the right resolves it first.
    ("ghost1 IS ghost2", "no such column: ghost2"),
    ("ghost1 IS NOT ghost2", "no such column: ghost2"),
    ("nofn(1) + (path IS ghost2)", "no such column: ghost2"),
    ("nofn(ghost IS path)", "no such function: nofn"),
    ("nofn(1) IS path", "no such function: nofn"),
    ("(nofn(1) IS path) + ghost", "no such function: nofn"),
    ("ghost1 IS (ghost2)", "no such column: ghost2"),
    ("ghost1 IS blame.ghost2", "no such column: ghost1"),
    # Rule 6: every other node stops at once on a recorded error.
    ("nofn(1) + 1 + ghost", "no such function: nofn"),
    ("nofn(1) + path + ghost", "no such column: ghost"),
    ("path BETWEEN ghost1 AND ghost2", "no such column: ghost1"),
    ("nofn(1) + (path IN (ghost1, ghost2))", "no such function: nofn"),
    ("nofn(1) + (NOT ghost)", "no such function: nofn"),
    ("nofn(1) || -ghost", "no such function: nofn"),
    ("nofn(1) AND ghost", "no such column: ghost"),
    ("nofn(1) OR (ghost = 1)", "no such function: nofn"),
]


def _statement(case: str) -> str:
    return case if case.startswith("SELECT ") else f"SELECT {case} FROM blame"


@pytest.mark.parametrize(("case", "expected"), RULE_CASES)
def test_rule(tiny_repo, empty_conn, case, expected):
    query = _statement(case)
    _assert_measured(empty_conn, query, expected)
    _assert_same_error(empty_conn, tiny_repo, query)


# --- Aggregate misuse inside an expression -----------------------------------

MISUSE_CASES = [
    ("SELECT sum(count(*)) + ghost FROM blame", "no such column: ghost"),
    ("SELECT ghost + sum(count(*)) FROM blame", "no such column: ghost"),
    ("SELECT nofn(1) + sum(count(*)) FROM blame", "misuse"),
    ("SELECT sum(count(*)) FROM blame", "misuse"),
    ("SELECT sum(1 + count(*)) FROM blame", "misuse"),
    ("SELECT sum(count(*), 1) FROM blame", "wrong number of arguments to function sum()"),
    ("SELECT path FROM blame WHERE count(*) + ghost > 1", "no such column: ghost"),
    ("SELECT path FROM blame WHERE nofn(1) + count(*) > 1", "misuse"),
    ("SELECT path FROM blame WHERE sum(count(*)) > 1", "misuse"),
    ("SELECT count(*) FROM blame WHERE sum(path) + ghost > 1", "no such column: ghost"),
    ("SELECT count(*) FROM blame WHERE nofn(1) + sum(path) > 1", "no such function: nofn"),
    ("SELECT count(*) FROM blame WHERE sum(count(*)) > 1 AND ghost = 1", "misuse"),
    ("SELECT count(*) FROM blame WHERE ghost = 1 AND sum(count(*)) > 1", "no such column: ghost"),
    ("SELECT count(*) AS c FROM blame HAVING nofn(1) + sum(c) > 1", "misuse"),
    ("SELECT count(*) AS c FROM blame HAVING sum(c) + nofn(1) > 1", "no such function: nofn"),
    ("SELECT count(*) AS c FROM blame HAVING sum(path IS c) > 0", "misuse"),
    ("SELECT count(*) AS c FROM blame HAVING sum(c IS path) > 0", "misuse"),
    ("SELECT count(*) AS c FROM blame WHERE sum(c) + nofn(1) > 1", "no such function: nofn"),
    ("SELECT count(*) AS c FROM blame WHERE nofn(1) + sum(c) > 1", "misuse"),
    ("SELECT count(*) AS c FROM blame ORDER BY sum(c) + ghost", "no such column: ghost"),
    ("SELECT path FROM blame ORDER BY count(*) + ghost", "no such column: ghost"),
    ("SELECT path FROM blame ORDER BY nofn(1) + count(*)", "no such function: nofn"),
    ("SELECT DISTINCT path FROM blame ORDER BY count(*)", "misuse"),
]


@pytest.mark.parametrize(("query", "expected"), MISUSE_CASES)
def test_aggregate_misuse(tiny_repo, empty_conn, query, expected):
    _assert_measured(empty_conn, query, expected)
    _assert_same_error(empty_conn, tiny_repo, query)


# --- LIMIT and OFFSET: one root, LIMIT first ---------------------------------

LIMIT_CASES = [
    ("SELECT path FROM blame LIMIT nofn(1) OFFSET ghost", "no such column: ghost"),
    ("SELECT path FROM blame LIMIT ghost OFFSET nofn(1)", "no such column: ghost"),
    ("SELECT path FROM blame LIMIT 1 OFFSET nofn(1)", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT nofn(1) OFFSET 1", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT -nofn(1)", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT (nofn(1))", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT nofn(path)", "no such column: path"),
    ("SELECT path FROM blame LIMIT sum() OFFSET -1", "wrong number of arguments to function sum()"),
    ("SELECT path FROM blame LIMIT count(*) OFFSET nofn(1)", "no such function: nofn"),
    ("SELECT ghost_s FROM blame LIMIT nofn(1)", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT nofn(1) OFFSET path IS NULL", "no such column: path"),
    ("SELECT path FROM blame LIMIT nofn(1) OFFSET 1 IS path", "no such column: path"),
    ("SELECT path FROM blame LIMIT 1 OFFSET 'a' LIKE ghost", "no such column: ghost"),
    ("SELECT path AS p FROM blame LIMIT nofn(p)", "no such column: p"),
    ("SELECT path FROM blame LIMIT count(*) OFFSET sum(1)", "misuse"),
]


@pytest.mark.parametrize(("query", "expected"), LIMIT_CASES)
def test_limit_offset(tiny_repo, empty_conn, query, expected):
    _assert_measured(empty_conn, query, expected)
    _assert_same_error(empty_conn, tiny_repo, query)


# --- The same shapes in every clause, and a second root ----------------------

CLAUSE_CASES = [
    ("SELECT path FROM blame ORDER BY nofn(1) + ghost", "no such column: ghost"),
    ("SELECT path FROM blame ORDER BY nofn(1) + 1 + ghost", "no such function: nofn"),
    ("SELECT count(*) FROM blame HAVING sum() + ghost > 1", "no such column: ghost"),
    ("SELECT count(*) FROM blame HAVING sum() + 1 + ghost > 1", "wrong number of arguments to function sum()"),
    ("SELECT path FROM blame GROUP BY nofn(ghost)", "no such column: ghost"),
    ("SELECT path FROM blame GROUP BY nofn(1, ghost)", "no such function: nofn"),
    ("SELECT path FROM blame GROUP BY path, nofn(1) + path + ghost", "no such column: ghost"),
    ("SELECT path FROM blame WHERE ghost1 LIKE ghost2", "no such column: ghost2"),
    ("SELECT path FROM blame WHERE nofn(1) + (ghost IS NULL) > 0", "no such column: ghost"),
    # The second select item or ORDER BY term is never reached.
    ("SELECT nofn(1) + 1, ghost FROM blame", "no such function: nofn"),
    ("SELECT path, nofn(1) + ghost FROM blame", "no such column: ghost"),
    ("SELECT nofn(1), nofn2(ghost) FROM blame", "no such function: nofn"),
    ("SELECT path FROM blame ORDER BY nofn(1), ghost", "no such function: nofn"),
    ("SELECT path FROM blame ORDER BY path, nofn(ghost)", "no such column: ghost"),
    ("SELECT path FROM blame GROUP BY nofn(1), ghost", "no such function: nofn"),
]


@pytest.mark.parametrize(("query", "expected"), CLAUSE_CASES)
def test_clause_shapes(tiny_repo, empty_conn, query, expected):
    _assert_measured(empty_conn, query, expected)
    _assert_same_error(empty_conn, tiny_repo, query)


# --- A one-element IN list of a constant --------------------------------------
#
# Found by QA on round 1. SQLite's parser rewrites `x IN (e)`, with one
# element and that element constant - no column and no function call
# anywhere in it; `LIKE` is SQLite's constant `like()` - to `x = +e`
# (and `x NOT IN (e)` to `NOT (x = +e)`). The `+` is one more node that
# stops on an error recorded while `x` was walked, so the walk does not
# go on past the `IN`. It only shows when `e` itself would not stop
# (`IS NULL`, `LIKE`): any other element stops on its own. Two elements,
# or an element with a column or a call in it, stay an `IN` list.

IN_CASES = [
    # QA's two statements.
    ("SELECT zz2 LIKE (nofn2(zz1) IN (3 IS NULL)) FROM blame", "no such column: zz1"),
    ("SELECT path FROM blame LIMIT (nofn(line_no) IN ((-3 IS NOT NULL))) OFFSET zz2", "no such column: line_no"),
    # The element: what counts as constant, through any parentheses.
    ("(nofn(1) IN (3 IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) NOT IN (3 IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (((3 IS NULL)))) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (3 IS NOT NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (-3 IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ('a' IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (NULL IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (9223372036854775808 IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (1+2 IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ((1 IS NULL) IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ((1 IS 2) IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ((NOT 1) IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (((1 AND 0) OR 1) IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ((1 BETWEEN 2 AND 3) IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ((2 IN (3, 4)) IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ((2 IN (3)) IS NULL)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ('a' LIKE 'b')) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ('a' LIKE 'b' ESCAPE 'c')) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (('a' || 'b') LIKE 'c')) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (('a' LIKE 'b') IS NULL)) + ghost", "no such function: nofn"),
    # Not constant, or not one element: an IN list, which goes on.
    ("(nofn(1) IN (path IS NULL)) + ghost", "no such column: ghost"),
    ("(nofn(1) IN (blame.path IS NULL)) + ghost", "no such column: ghost"),
    ("(nofn(1) IN ((path + 1) IS NULL)) + ghost", "no such column: ghost"),
    ("(nofn(1) IN ((1 IS path) IS NULL)) + ghost", "no such column: ghost"),
    ("(nofn(1) IN ((ghost2 IN (1)) IS NULL)) + ghost", "no such column: ghost"),
    ("(nofn(1) IN ((nofn2(1) IS NULL) IS NULL)) + ghost", "no such column: ghost"),
    ("(nofn(1) IN ((count(*) IS NULL))) + ghost", "no such column: ghost"),
    ("(nofn(1) IN ('a' LIKE path)) + ghost", "no such column: ghost"),
    ("(nofn(1) IN (nofn2(1))) + ghost", "no such column: ghost"),
    ("(nofn(1) IN (count(*))) + ghost", "no such column: ghost"),
    ("(nofn(1) IN (3 IS NULL, 4 IS NULL)) + ghost", "no such column: ghost"),
    ("(nofn(1) NOT IN (3 IS NULL, 4 IS NULL)) + ghost", "no such column: ghost"),
    ("SELECT count(*) AS c FROM blame ORDER BY (nofn(1) IN (c IS NULL)) + ghost", "no such column: ghost"),
    # An element that stops on its own anyway: the same either way.
    ("(nofn(1) IN (3)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN ('a' NOT LIKE 'b')) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (1 IS 2)) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (+(1 IS NULL))) + ghost", "no such function: nofn"),
    ("(nofn(1) IN (3 IS NULL, 4)) + ghost", "no such function: nofn"),
    # The left side: whatever records an error without stopping.
    ("(path IN (1 IS NULL)) + ghost", "no such column: ghost"),
    ("(ghost2 IN (1 IS NULL)) + ghost", "no such column: ghost2"),
    ("((ghost2 IS NULL) IN (1 IS NULL)) + ghost", "no such column: ghost2"),
    ("((ghost2 LIKE 'a') IN (1 IS NULL)) + ghost", "no such column: ghost2"),
    ("(-nofn(1) IN (1 IS NULL)) + ghost", "no such function: nofn"),
    ("(sum(ghost2, 1) IN (1 IS NULL)) + ghost", "no such column: ghost2"),
    ("(sum() IN (1 IS NULL)) + ghost", "wrong number of arguments to function sum()"),
    ("SELECT (sum(count(*)) IN (1 IS NULL)) + ghost FROM blame", "misuse"),
    ("SELECT path FROM blame WHERE (count(*) IN (1 IS NULL)) + ghost", "misuse"),
    ("SELECT count(*) AS c FROM blame HAVING (sum(c) IN (1 IS NULL)) + ghost", "misuse"),
    # A late misuse is not recorded in the walk, so nothing stops.
    ("SELECT path FROM blame ORDER BY (count(*) IN (1 IS NULL)) + ghost", "no such column: ghost"),
    # The ABORT ends at the nearest call, LIKE or IS NULL, or the root.
    ("ghost LIKE (nofn(1) IN (1 IS NULL))", "no such function: nofn"),
    ("((nofn(1) IN (1 IS NULL)) IS NULL) + ghost", "no such column: ghost"),
    ("nofn3(nofn(1) IN (1 IS NULL), ghost)", "no such function: nofn3"),
    ("(nofn(1) IN (1 IS NULL)) || ghost", "no such function: nofn"),
    ("SELECT nofn(1) IN (1 IS NULL), ghost FROM blame", "no such function: nofn"),
    # Every clause.
    ("SELECT path FROM blame WHERE (nofn(1) IN (1 IS NULL)) AND ghost", "no such function: nofn"),
    ("SELECT count(*) AS c FROM blame WHERE (nofn(1) IN (1 IS NULL)) + ghost", "no such function: nofn"),
    ("SELECT count(*) FROM blame HAVING (nofn(1) IN (1 IS NULL)) + ghost", "no such function: nofn"),
    ("SELECT path FROM blame GROUP BY (nofn(1) IN (1 IS NULL)) + ghost", "no such function: nofn"),
    ("SELECT path FROM blame ORDER BY (nofn(1) IN (1 IS NULL)) + ghost", "no such function: nofn"),
    ("SELECT path FROM blame ORDER BY nofn(1) IN (1 IS NULL), ghost", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT nofn(1) IN (1 IS NULL) OFFSET ghost", "no such function: nofn"),
    ("SELECT path FROM blame LIMIT count(*) IN (1 IS NULL) OFFSET ghost", "misuse"),
    ("SELECT path FROM blame LIMIT 1 OFFSET (nofn(1) IN (1 IS NULL)) + ghost", "no such function: nofn"),
]


@pytest.mark.parametrize(("case", "expected"), IN_CASES)
def test_one_element_in_list(tiny_repo, empty_conn, case, expected):
    query = _statement(case)
    _assert_measured(empty_conn, query, expected)
    _assert_same_error(empty_conn, tiny_repo, query)


# --- An ordinal SQLite rejects at its own turn --------------------------------
#
# Found by the sweep below, outside the walk: SQLite checks an ORDER BY
# or GROUP BY term that is an integer (through any unary signs and
# parentheses) when it reaches that term, and rejects it there if it is
# below 1 or above 65535; an ordinal in between that is past the end of
# the select list is rejected only after every term's names (#115).
# A value outside a 32-bit int is no ordinal to SQLite at all.

ORDINAL_CASES = [
    ("SELECT path FROM blame ORDER BY 0, ghost", "1st ORDER BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame ORDER BY -1, ghost", "1st ORDER BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame ORDER BY - - 0, ghost", "1st ORDER BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame ORDER BY 65536, ghost", "1st ORDER BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame ORDER BY path, 0, ghost", "2nd ORDER BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame ORDER BY (-1), count(count(*))", "1st ORDER BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame ORDER BY ghost, 0", "no such column: ghost"),
    ("SELECT path FROM blame ORDER BY 65535, ghost", "no such column: ghost"),
    ("SELECT path FROM blame ORDER BY 2, ghost", "no such column: ghost"),
    ("SELECT path FROM blame ORDER BY 2147483648, ghost", "no such column: ghost"),
    ("SELECT path FROM blame GROUP BY 0, ghost", "1st GROUP BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame GROUP BY -1, ghost", "1st GROUP BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame GROUP BY 70000, ghost", "1st GROUP BY term out of range - should be between 1 and 1"),
    ("SELECT path FROM blame GROUP BY 2, ghost", "no such column: ghost"),
]


@pytest.mark.parametrize(("query", "expected"), ORDINAL_CASES)
def test_ordinal_rejected_at_its_turn(tiny_repo, empty_conn, query, expected):
    _assert_measured(empty_conn, query, expected)
    _assert_same_error(empty_conn, tiny_repo, query)


# --- The generated sweep -----------------------------------------------------
#
# Random expression trees up to three levels deep over the leaves and
# nodes the rule names, each placed in twelve statement shapes: the
# issue's nine (a select item, the first of two, WHERE, HAVING, GROUP
# BY, ORDER BY alone and as the second term, LIMIT with OFFSET, OFFSET
# alone) and three more for the clauses where an aggregate is a late
# error or an alias can name one (WHERE, ORDER BY and GROUP BY of an
# aggregate query with `count(*) AS c`; the GROUP BY one, with `c` as a
# leaf of the tree, is #184's shape: an alias reached inside a larger
# term). `c` is a leaf everywhere: an alias of an
# aggregate where the shape declares it, an unknown column elsewhere.
# The generator knows nothing of the rule: SQLite decides which
# statements are rejected (prepare only, through EXPLAIN) and what each
# one's error is. Seeded, so the statements are the same on every run.

_LEAVES = ("ghost1", "ghost2", "path", "line_no", "1", "'a'", "c")
_IS_RIGHT = ("ghost1", "ghost2", "path", "line_no", "c")
_CALLS = (
    ("nofn", 0),
    ("nofn", 1),
    ("nofn", 2),
    ("sum", 0),
    ("sum", 1),
    ("sum", 2),
    ("count", 1),
    ("count", "*"),
    ("count", "DISTINCT"),
    ("max", 1),
)
_KEYWORD_LEAVES = ("true", "FALSE")
_KEYWORD_RIGHTS = ("TRUE", "FALSE", "(true)", "false")
_BINARY = ("+", "*", "||", "=", "AND", "OR")


def _tree(rnd: random.Random, depth: int, in_lists: bool = False, keywords: bool = False) -> str:
    """A random tree. With *in_lists*, three non-leaf nodes in ten are a
    one-element `IN` list, its element most often a constant tree (see
    `_one_element_in`); without it, the draws are exactly the ones the
    first sweep was generated with, so its statements do not move."""
    if depth == 0 or rnd.random() < 0.25:
        return rnd.choice(_LEAVES + _KEYWORD_LEAVES if keywords else _LEAVES)
    below = depth - 1
    if keywords and rnd.random() < 0.12:
        return f"({_tree(rnd, below, in_lists, keywords)} IS {rnd.choice(('', 'NOT '))}{rnd.choice(_KEYWORD_RIGHTS)})"
    if in_lists and rnd.random() < 0.3:
        return _one_element_in(rnd, below, keywords)
    pick = rnd.random()
    if pick < 0.32:
        name, arity = rnd.choice(_CALLS)
        if arity == "*":
            return f"{name}(*)"
        if arity == "DISTINCT":
            return f"{name}(DISTINCT {_tree(rnd, below, in_lists, keywords)})"
        return f"{name}({', '.join(_tree(rnd, below, in_lists, keywords) for _ in range(arity))})"
    if pick < 0.40:
        form = rnd.randrange(3)
        if form == 0:
            return f"({_tree(rnd, below, in_lists, keywords)} LIKE {_tree(rnd, below, in_lists, keywords)})"
        if form == 1:
            return f"({_tree(rnd, below, in_lists, keywords)} NOT LIKE {_tree(rnd, below, in_lists, keywords)})"
        return (
            f"({_tree(rnd, below, in_lists, keywords)} LIKE {_tree(rnd, below, in_lists, keywords)}"
            f" ESCAPE {_tree(rnd, below, in_lists, keywords)})"
        )
    if pick < 0.47:
        return f"({_tree(rnd, below, in_lists, keywords)} IS {rnd.choice(('', 'NOT '))}NULL)"
    if pick < 0.54:
        right = rnd.choice(_IS_RIGHT + _KEYWORD_LEAVES if keywords else _IS_RIGHT) if rnd.random() < 0.7 else _tree(rnd, below, in_lists, keywords)
        return f"({_tree(rnd, below, in_lists, keywords)} IS {rnd.choice(('', 'NOT '))}{right})"
    if pick < 0.60:
        return (
            f"({_tree(rnd, below, in_lists, keywords)} {rnd.choice(('', 'NOT '))}BETWEEN"
            f" {_tree(rnd, below, in_lists, keywords)} AND {_tree(rnd, below, in_lists, keywords)})"
        )
    if pick < 0.66:
        values = ", ".join(_tree(rnd, below, in_lists, keywords) for _ in range(rnd.randrange(1, 3)))
        return f"({_tree(rnd, below, in_lists, keywords)} {rnd.choice(('', 'NOT '))}IN ({values}))"
    if pick < 0.74:
        return f"({rnd.choice(('-', '+', 'NOT '))}{_tree(rnd, below, in_lists, keywords)})"
    return f"({_tree(rnd, below, in_lists, keywords)} {rnd.choice(_BINARY)} {_tree(rnd, below, in_lists, keywords)})"


_CONSTANT_LEAVES = ("1", "-3", "'a'", "NULL")


def _constant_tree(rnd: random.Random, depth: int, keywords: bool = False) -> str:
    """A tree with no column and no function call anywhere in it - what
    SQLite's parser counts as constant - rooted, more often than not, at
    a node that does not stop on a recorded error (`IS NULL`, `LIKE`)."""
    if depth == 0 or rnd.random() < 0.3:
        return rnd.choice(_CONSTANT_LEAVES + _KEYWORD_LEAVES if keywords else _CONSTANT_LEAVES)
    below = depth - 1
    pick = rnd.random()
    if pick < 0.35:
        return f"({_constant_tree(rnd, below, keywords)} IS {rnd.choice(('', 'NOT '))}NULL)"
    if pick < 0.55:
        form = rnd.randrange(3)
        if form == 0:
            return f"({_constant_tree(rnd, below, keywords)} LIKE {_constant_tree(rnd, below, keywords)})"
        if form == 1:
            return f"({_constant_tree(rnd, below, keywords)} NOT LIKE {_constant_tree(rnd, below, keywords)})"
        return (
            f"({_constant_tree(rnd, below, keywords)} LIKE {_constant_tree(rnd, below, keywords)}"
            f" ESCAPE {_constant_tree(rnd, below, keywords)})"
        )
    if pick < 0.62:
        return f"({_constant_tree(rnd, below, keywords)} IS {rnd.choice(('', 'NOT '))}{_constant_tree(rnd, below, keywords)})"
    if pick < 0.69:
        return (
            f"({_constant_tree(rnd, below, keywords)} {rnd.choice(('', 'NOT '))}BETWEEN"
            f" {_constant_tree(rnd, below, keywords)} AND {_constant_tree(rnd, below, keywords)})"
        )
    if pick < 0.80:
        values = ", ".join(_constant_tree(rnd, below, keywords) for _ in range(rnd.randrange(1, 3)))
        return f"({_constant_tree(rnd, below, keywords)} {rnd.choice(('', 'NOT '))}IN ({values}))"
    if pick < 0.88:
        # The space keeps `- -3` from being read as a `--` comment.
        return f"({rnd.choice(('-', '+', 'NOT'))} {_constant_tree(rnd, below, keywords)})"
    return f"({_constant_tree(rnd, below, keywords)} {rnd.choice(_BINARY)} {_constant_tree(rnd, below, keywords)})"


def _one_element_in(rnd: random.Random, depth: int, keywords: bool = False) -> str:
    """`x [NOT] IN (e)` with one element: a constant tree three times in
    four, which SQLite's parser rewrites to `x = +e`, else any tree,
    which it keeps as an `IN` list."""
    if rnd.random() < 0.75:
        element = _constant_tree(rnd, depth, keywords)
    else:
        element = _tree(rnd, depth, True, keywords)
    return f"({_tree(rnd, depth, True, keywords)} {rnd.choice(('', 'NOT '))}IN ({element}))"


SWEEP_SHAPES = (
    "SELECT {t} FROM blame",
    "SELECT {t}, {u} FROM blame",
    "SELECT path FROM blame WHERE {t}",
    "SELECT count(*) AS c FROM blame HAVING {t}",
    "SELECT path FROM blame GROUP BY {t}",
    "SELECT path FROM blame ORDER BY {t}",
    "SELECT path FROM blame ORDER BY {u}, {t}",
    "SELECT path FROM blame LIMIT {t} OFFSET {u}",
    "SELECT path FROM blame LIMIT 1 OFFSET {t}",
    "SELECT count(*) AS c FROM blame WHERE {t}",
    "SELECT count(*) AS c FROM blame ORDER BY {t}",
    "SELECT count(*) AS c FROM blame GROUP BY {t}",
)

_SWEEP_SEED = 144
_SWEEP_TREES = 3000


def _rejected_sweep(seed: int, in_lists: bool, keywords: bool = False) -> list[str]:
    """The sweep's statements SQLite rejects at prepare time, in
    generation order, each once."""
    conn = sqlite3.connect(":memory:")
    conn.execute(create_table_sql("blame", BLAME_SCHEMA))
    rnd = random.Random(seed)
    seen: set[str] = set()
    rejected: list[str] = []
    for _ in range(_SWEEP_TREES):
        t = _tree(rnd, 3, in_lists, keywords)
        u = _tree(rnd, 2, in_lists, keywords)
        for shape in SWEEP_SHAPES:
            query = shape.format(t=t, u=u)
            if query in seen:
                continue
            seen.add(query)
            try:
                conn.execute("EXPLAIN " + query)
            except sqlite3.OperationalError:
                rejected.append(query)
    conn.close()
    return rejected


SWEEP = _rejected_sweep(_SWEEP_SEED, in_lists=False)


def test_sweep_size():
    """At least 20,000 rejected statements, as the issue requires."""
    assert len(SWEEP) >= 20_000


@pytest.mark.parametrize("query", SWEEP)
def test_sweep(tiny_repo, empty_conn, query):
    _assert_same_error(empty_conn, tiny_repo, query)


# The second sweep: the same shapes, with one-element IN lists of a
# constant mixed in (`_one_element_in`), which the first one almost
# never builds around an error that does not stop the walk - QA's
# round-1 probes found that class. Its own seed, so the first sweep's
# statements stay what they were.

_IN_SWEEP_SEED = 1442

IN_SWEEP = _rejected_sweep(_IN_SWEEP_SEED, in_lists=True)


def test_in_sweep_size():
    assert len(IN_SWEEP) >= 20_000


@pytest.mark.parametrize("query", IN_SWEEP)
def test_in_sweep(tiny_repo, empty_conn, query):
    _assert_same_error(empty_conn, tiny_repo, query)


# The third sweep (#187): `true`/`false` as leaves, as the right side of
# `IS`, and `IS [NOT] TRUE|FALSE` as a node, with one-element `IN` lists
# mixed in (a bare keyword in one is read as the keyword at parse time).
# Its own seed, so the earlier sweeps' statements stay what they were.

_KEYWORD_SWEEP_SEED = 187

KEYWORD_SWEEP = _rejected_sweep(_KEYWORD_SWEEP_SEED, in_lists=True, keywords=True)


def test_keyword_sweep_size():
    assert len(KEYWORD_SWEEP) >= 20_000


@pytest.mark.parametrize("query", KEYWORD_SWEEP)
def test_keyword_sweep(tiny_repo, empty_conn, query):
    _assert_same_error(empty_conn, tiny_repo, query)
