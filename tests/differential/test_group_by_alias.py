"""An alias naming an aggregate, reached inside a larger `GROUP BY` term
(issue #184, spec §3 "Errors", `_docs/decisions.md` 2026-12-29).

SQLite reports `misuse of aggregate: count()` for `GROUP BY +c` and the
`aggregate functions are not allowed in the GROUP BY clause` message
only for a term that is the aggregate whole. Every statement here fails
at prepare time in SQLite, so the SQLite side is an empty `blame` and
historian's is `run_historian`, which raises `BindError` from `bind()`
before any scan exists. The comparison is `test_error_order.py`'s
`_compare`: exact for column, function, arity, range and group_agg,
by kind for every misuse. The oracle's answer is asked live.

Three parts: the statements of the issue's table, grouped by row; the
19 x 19 table of two-term `GROUP BY` clauses over the decision's
fragments (a pair the oracle accepts is skipped); and the cases the
issue says stay as they are.
"""

from __future__ import annotations

import itertools
import sqlite3

import pytest

from historian.sql.binder import BindError
from historian.tables.blame import BLAME_SCHEMA

from differential.conftest import create_table_sql, run_historian
from differential.test_error_order import _compare, _kind

_HEAD = "SELECT count(*) AS c, sum(line_no) AS d, path FROM blame "


@pytest.fixture(scope="module")
def empty_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(create_table_sql("blame", BLAME_SCHEMA))
    yield conn
    conn.close()


def _oracle_error(conn, query: str) -> str:
    try:
        conn.execute("EXPLAIN " + query)
    except sqlite3.OperationalError as error:
        return str(error)
    return ""


# Row 1: SQLite and historian already agree, the GROUP BY message.
WHOLE_TAILS = [
    "GROUP BY c",
    "GROUP BY (c)",
    "GROUP BY ((c))",
    "GROUP BY 1",
    "GROUP BY (1)",
    "GROUP BY +1",
    "GROUP BY count(*)",
    "GROUP BY count(*) + c",
    "GROUP BY +c + count(*)",
    "GROUP BY c, +c",
    "GROUP BY +c, 1",
    "GROUP BY +c, count(*)",
]

# Row 2: `misuse of aggregate: count()` in SQLite.
MISUSE_TAILS = [
    "GROUP BY +c",
    "GROUP BY -c",
    "GROUP BY c + 1",
    "GROUP BY abs(c)",
    "GROUP BY c IS NULL",
    "GROUP BY c IS NOT NULL",
    "GROUP BY coalesce(c, 1)",
    "GROUP BY max(c, 1)",
    "GROUP BY c IN (1)",
    "GROUP BY path IN (c)",
    "GROUP BY c BETWEEN 1 AND 2",
    "GROUP BY path LIKE c",
    "GROUP BY NOT c",
    "GROUP BY +(c)",
    "GROUP BY (+c)",
    "GROUP BY (c) + 0",
    "GROUP BY +c + +c",
    "GROUP BY path, +c",
    "GROUP BY 3, +c",
    "GROUP BY +c ORDER BY path",
    "GROUP BY +c ORDER BY c",
    "GROUP BY +c HAVING c > 1",
    "GROUP BY +c, +d",
    "GROUP BY +d, +c",
]

# Row 4 of the table: the range error, then names and functions.
OTHER_TAILS = [
    "GROUP BY +c, 99",
    "GROUP BY 99, +c",
    "GROUP BY +c, 0",
    "GROUP BY +c, ghost",
    "GROUP BY ghost, +c",
    "GROUP BY +c + ghost",
    "GROUP BY nofn(1) + c",
    "GROUP BY c + nofn(1)",
    "GROUP BY +c ORDER BY ghost",
    "GROUP BY +c HAVING ghost = 1",
]

HAND_WRITTEN = [_HEAD + tail for tail in WHOLE_TAILS + MISUSE_TAILS + OTHER_TAILS] + [
    "SELECT count(*) AS c, ghost FROM blame GROUP BY +c",
    "SELECT count(*) AS c FROM blame WHERE ghost = 1 GROUP BY +c",
    "SELECT count(*) + 1 AS c FROM blame GROUP BY +c",
    "SELECT max(line_no) AS c FROM blame GROUP BY +c",
    "SELECT total(line_no) AS c FROM blame GROUP BY +c",
    "SELECT count(DISTINCT path) AS c FROM blame GROUP BY +c",
    "SELECT count(*) AS c FROM blame WHERE c > 1",
    "SELECT count(*) AS c FROM blame WHERE +c > 1",
    "SELECT count(*) AS c FROM blame HAVING sum(c) > 1",
    "SELECT count(*) AS c FROM blame LIMIT c",
    "SELECT count(*) AS c FROM blame WHERE count(*) > 1 GROUP BY +c",
]


def test_hand_written_list_is_at_least_forty():
    assert len(HAND_WRITTEN) >= 40


@pytest.mark.parametrize("query", HAND_WRITTEN)
def test_hand_written(tiny_repo, empty_conn, query):
    problem = _compare(empty_conn, tiny_repo, query)
    assert problem is None, problem


@pytest.mark.parametrize("tail", MISUSE_TAILS[:22])
def test_misuse_rows_are_misuses_for_the_oracle(empty_conn, tail):
    """The table's claim, asked of the oracle: these are misuses."""
    assert _kind(_oracle_error(empty_conn, _HEAD + tail)) == "misuse"


@pytest.mark.parametrize("tail", WHOLE_TAILS)
def test_whole_rows_are_the_group_by_message_for_the_oracle(empty_conn, tail):
    assert _kind(_oracle_error(empty_conn, _HEAD + tail)) == "group_agg"


# --- Which aggregate the misuse names ---------------------------------------
#
# `_compare` checks a misuse by kind only. SQLite names an aggregate
# (`misuse of aggregate: sum()`); historian names the alias, so the
# check maps `c` -> count() and `d` -> sum() and compares the function.

_ALIAS_FUNCTION = {"c": "count()", "d": "sum()"}

NAMING_TAILS = [
    "c + d",
    "d + c",
    "path BETWEEN c AND d",
    "path BETWEEN d AND c",
    "1 BETWEEN d AND c",
    "1 BETWEEN c AND d",
    "c IN (d)",
    "d IN (c)",
    "max(c, d)",
    "max(d, c)",
    "c || d",
    "d || c",
    # Issue #206: `IS` / `IS NOT` with a bare column on the right.
    "c IS d",
    "d IS c",
    "c IS NOT d",
    "d IS NOT c",
    "(c) IS d",
    "c IS (d)",
    "(c IS d)",
    "+c IS d",
    "d + 1 IS c",
    "c IS NOT NULL IS d",
    "c IS +d",
    "c IS d + 1",
    "c IS d IS c",
    "c IS path",
    "path IS c",
    "c IS 1",
    "1 IS c",
    "c IS NULL",
    "c IS NOT NULL",
    "c IS TRUE",
    "c IS NOT TRUE",
    "c IS FALSE",
    "c IS NOT FALSE",
    "c IS true",
    "c = d",
    "c <> d",
    "c < d",
    "c AND d",
    "c OR d",
    "c + d",
    # Longer clauses: the last misuse in clause order.
    "+c, +d",
    "+d, +c",
    "c IS d, c IS d",
    "c IS d, d IS c",
    "c IS d, path",
    "path, c IS d",
    "path, d IS c",
    "+d, c IS d",
    "c IS d, +d",
]


def _historian_alias(repo, query: str) -> str:
    with pytest.raises(BindError) as caught:
        run_historian(query, repo)
    return str(caught.value).split("aliased column ")[1].split(" ")[0]


@pytest.mark.parametrize("tail", NAMING_TAILS)
def test_misuse_names_the_same_aggregate(tiny_repo, empty_conn, tail):
    query = _HEAD + "GROUP BY " + tail
    expected = _oracle_error(empty_conn, query)
    assert expected.startswith("misuse of aggregate: ")
    alias = _historian_alias(tiny_repo, query)
    assert expected == "misuse of aggregate: " + _ALIAS_FUNCTION[alias]


# --- The pair table ----------------------------------------------------------

FRAGMENTS = [
    "+c",
    "+d",
    "ghost",
    "nofn(1)",
    "99",
    "1",
    "3",
    "0",
    "count(*)",
    "c",
    "path",
    "+c + ghost",
    "nofn(1) + c",
    "c + nofn(1)",
    "ghost + c",
    "abs(1,2,3)",
    "+c + abs(1,2,3)",
    "sum(c)",
    "sum(line_no, 1)",
]

PAIRS = [f"{_HEAD}GROUP BY {a}, {b}" for a, b in itertools.product(FRAGMENTS, repeat=2)]


def test_pair_table_is_361_statements():
    assert len(FRAGMENTS) == 19
    assert len(PAIRS) == 361


@pytest.mark.parametrize("query", PAIRS)
def test_pair_table(tiny_repo, empty_conn, query):
    if not _oracle_error(empty_conn, query):
        pytest.skip("the oracle accepts it")
    problem = _compare(empty_conn, tiny_repo, query)
    assert problem is None, problem


# --- Unchanged ---------------------------------------------------------------


def test_real_column_of_the_alias_name_wins_in_group_by(empty_conn):
    """Accepted by the oracle; the binder test of the same statement
    (`tests/test_binder.py`) checks that historian binds it."""
    query = "SELECT sum(line_no) AS line_no FROM blame GROUP BY +line_no"
    assert _oracle_error(empty_conn, query) == ""


# --- Issue #206: precedence around an IS term is unchanged -------------------

IS_PRECEDENCE_TAILS = [
    "c IS ghost",
    "ghost IS c",
    "c IS d, ghost",
    "c IS d, 99",
    "c IS d, c",
    "c IS d, 1",
]


@pytest.mark.parametrize("tail", IS_PRECEDENCE_TAILS)
def test_is_term_precedence(tiny_repo, empty_conn, tail):
    problem = _compare(empty_conn, tiny_repo, _HEAD + "GROUP BY " + tail)
    assert problem is None, problem


@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(*) AS c, sum(line_no) AS d FROM blame HAVING sum(c) IS sum(d)",
        "SELECT count(*) AS c, sum(line_no) AS d FROM blame HAVING sum(d) IS sum(c)",
    ],
)
def test_having_names_the_aliased_aggregate_inside_the_call(tiny_repo, empty_conn, query):
    expected = _oracle_error(empty_conn, query)
    with pytest.raises(BindError) as caught:
        run_historian(query, tiny_repo)
    assert str(caught.value).startswith("misuse of aliased aggregate ")
    assert _kind(expected) == "misuse"
