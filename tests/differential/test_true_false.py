"""`TRUE` and `FALSE`, and `x IS [NOT] TRUE|FALSE`, against SQLite
(issue #187, spec §3 "`NOT`, `TRUE` and `FALSE`").

SQLite reads a bare `true` or `false` as the integer 1 or 0 when no
column and no select-list alias has the name, and `x IS TRUE` (the
right side of `IS`, parentheses stripped, being that keyword) is a
truth test, not `x IS 1`: `2 IS TRUE` is 1 where `2 IS 1` is 0. Every
case runs on both engines - SQLite over rows loaded from an unfiltered
scan - and the answers must be identical, values, Python types, row
order where there is an `ORDER BY`, and the error where SQLite
rejects the statement (`_compare`, the error-order file's comparison).
The expected values written next to a case were measured on the pinned
oracle (Python `sqlite3` 3.50.4) and are asserted against the oracle
too, so a change of the pinned SQLite fails loudly.

Three tables: `blame` over the `tiny` fixture, whose `path`, `line_no`
and `line` columns have no NULL; `t (s TEXT, i INTEGER, r REAL)`, a
stub with NULLs and the values the truth test is checked against; and
`u ("true" INTEGER, "false" TEXT)`, a stub whose columns are named like
the keywords, where the real column must win.

Not tested against the oracle, by design: a double-quoted name that is
no column is a string literal in SQLite (`SELECT "true" FROM blame` is
`'true'`) and `no such column` in historian, the v2 gap of #211; and
`LIMIT true`, which SQLite accepts and historian rejects as it rejects
every non-literal (#77). Both pin historian's own message.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from historian.plan.optimizer import optimize
from historian.plan.planner import plan
from historian.schema import Column, ColumnType, Row, Schema
from historian.sql.binder import BindError
from historian.sql.parser import ParseError
from historian.sql.lexer import tokenize
from historian.sql.parser import parse
from historian.tables.blame import BLAME_SCHEMA, BlameScan

from differential.conftest import assert_rows_match, load_unfiltered, run_historian
from differential.test_error_order import _compare

T_SCHEMA = Schema(
    columns=(
        Column("s", ColumnType.TEXT),
        Column("i", ColumnType.INTEGER),
        Column("r", ColumnType.REAL),
    )
)
#: One row per value the truth test is checked on: NULL, the integers
#: 0, 1, 2, -1, the reals 0.0 and 2.5, and the texts '1', '0', 'a',
#: '0.5', ' 1', '1abc' and ''. `s`, `i` and `r` are read one by one;
#: a row's three cells are independent.
T_ROWS: list[Row] = [
    (None, None, None),
    ("0", 0, 0.0),
    ("1", 1, 2.5),
    ("a", 2, -0.5),
    ("0.5", -1, 1.0),
    (" 1", 2, 0.25),
    ("1abc", 0, None),
    ("", None, 3.0),
]

U_SCHEMA = Schema(columns=(Column("true", ColumnType.INTEGER), Column("false", ColumnType.TEXT)))
U_ROWS: list[Row] = [(5, "x"), (0, "y"), (None, "z")]


class _Stub:
    def __init__(self, schema: Schema, rows: Sequence[Row]) -> None:
        self.schema = schema
        self._rows = list(rows)

    def capabilities(self) -> set[str]:
        return set()

    def scan(self, pushed: Sequence[object] = ()) -> Iterator[Row]:
        yield from self._rows


CATALOG = {"t": T_SCHEMA, "u": U_SCHEMA}
FACTORIES = {
    "t": lambda repo: _Stub(T_SCHEMA, T_ROWS),
    "u": lambda repo: _Stub(U_SCHEMA, U_ROWS),
}


@pytest.fixture(scope="module")
def blame_conn(tiny_repo):
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def stub_conn(tmp_path_factory):
    repo = tmp_path_factory.mktemp("stub")
    conn = load_unfiltered(FACTORIES["t"], repo, T_SCHEMA, "t")
    for statement in (
        'CREATE TABLE "u" ("true" INTEGER, "false" TEXT)',
    ):
        conn.execute(statement)
    conn.executemany("INSERT INTO u VALUES (?, ?)", U_ROWS)
    yield conn
    conn.close()


def _historian_stub(query: str, repo: Path):
    return run_historian(query, repo, tables=FACTORIES, catalog=CATALOG)


def _both(conn, query: str, historian):
    """`(sqlite_rows, sqlite_names, schema, historian_rows)`, the oracle
    asked live."""
    cursor = conn.execute(query)
    sqlite_rows = cursor.fetchall()
    names = [column[0] for column in cursor.description]
    schema, rows = historian(query)
    return sqlite_rows, names, schema, rows


def _check_rows(
    conn,
    historian,
    query: str,
    expected=None,
    *,
    keys: tuple[int, ...] | None = None,
    header: bool = False,
) -> None:
    """The oracle's rows equal historian's (ordered by *keys* when
    given: the output positions of the `ORDER BY` keys, a constant
    key having none) and, when *expected* is given, the oracle's rows
    equal *expected* (as multisets unless *keys* is given). *header*
    also compares the column names."""
    sqlite_rows, names, schema, rows = _both(conn, query, historian)
    if expected is not None:
        if keys is None:
            assert sorted(sqlite_rows, key=repr) == sorted(expected, key=repr), (
                f"the oracle no longer gives the measured rows\n  {query}"
            )
        else:
            assert sqlite_rows == expected, f"the oracle no longer gives the measured rows\n  {query}"
    if keys is None:
        assert_rows_match(sqlite_rows, rows)
    else:
        assert_rows_match(sqlite_rows, rows, ordered=True, key_positions=keys)
    if header:
        assert [column.name for column in schema.columns] == names, query


def _blame(conn, repo):
    return lambda query: run_historian(query, repo)


def _check_error(conn, repo, query: str) -> None:
    problem = _compare(conn, repo, query)
    assert problem is None, problem


# --- The keyword, in every clause --------------------------------------------

ALL_3 = [("feature/thing.py", 1), ("src/utils.py", 1), ("src/utils.py", 2)]

SELECT_CASES = [
    ("SELECT true, false, TRUE, False FROM blame", [(1, 0, 1, 0)] * 3),
    ("SELECT tRuE, FaLsE FROM blame", [(1, 0)] * 3),
    ("SELECT true || false, true + true, -true, +false, not true FROM blame", [("10", 2, -1, 0, 0)] * 3),
    ("SELECT true = 1, true = '1', true < 2, false IS NULL, true IS NOT NULL FROM blame", [(1, 0, 1, 0, 1)] * 3),
    ("SELECT line_no = TRUE, line_no = FALSE FROM blame ORDER BY line_no, path", None),
    ("SELECT line_no BETWEEN false AND true, line_no LIKE true, path LIKE true FROM blame", None),
    ("SELECT line_no NOT BETWEEN false AND true, true NOT LIKE true FROM blame", None),
    ("SELECT true AS true, false AS false FROM blame", [(1, 0)] * 3),
    ("SELECT 9 AS true, true FROM blame", [(9, 1)] * 3),
]


@pytest.mark.parametrize(("query", "expected"), SELECT_CASES)
def test_keyword_in_the_select_list(tiny_repo, blame_conn, query, expected):
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query, expected)


WHERE_CASES = [
    ("SELECT path, line_no FROM blame WHERE TRUE", ALL_3),
    ("SELECT path, line_no FROM blame WHERE FALSE", []),
    ("SELECT path, line_no FROM blame WHERE NOT FALSE", ALL_3),
    ("SELECT path, line_no FROM blame WHERE NOT TRUE", []),
    ("SELECT path, line_no FROM blame WHERE true AND line_no = 1", ALL_3[:2]),
    ("SELECT path, line_no FROM blame WHERE false OR line_no = 2", ALL_3[2:]),
    ("SELECT path, line_no FROM blame WHERE line_no = TRUE", ALL_3[:2]),
    ("SELECT path, line_no FROM blame WHERE +true", ALL_3),
    ("SELECT path, line_no FROM blame WHERE (true)", ALL_3),
    ("SELECT path, line_no FROM blame WHERE -false", []),
    ("SELECT path, line_no FROM blame WHERE true = true", ALL_3),
    ("SELECT path, line_no FROM blame WHERE line_no IN (true)", ALL_3[:2]),
    ("SELECT path, line_no FROM blame WHERE line_no IN (true, false)", ALL_3[:2]),
    ("SELECT path, line_no FROM blame WHERE line_no NOT IN (true, 3)", ALL_3[2:]),
    ("SELECT path, line_no FROM blame WHERE TRUE IN (1)", ALL_3),
    ("SELECT path, line_no FROM blame WHERE true IN (true)", ALL_3),
    ("SELECT path, line_no FROM blame WHERE line_no BETWEEN false AND true", ALL_3[:2]),
    ("SELECT path, line_no FROM blame WHERE path LIKE true", []),
]


@pytest.mark.parametrize(("query", "expected"), WHERE_CASES)
def test_keyword_in_where(tiny_repo, blame_conn, query, expected):
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query, expected)


def test_where_false_has_its_header_and_no_row(tiny_repo, blame_conn):
    _check_rows(
        blame_conn, _blame(blame_conn, tiny_repo), "SELECT line_no FROM blame WHERE FALSE", [], header=True
    )


AGGREGATE_CASES = [
    ("SELECT count(*) FROM blame WHERE FALSE", [(0,)]),
    ("SELECT count(*) FROM blame WHERE TRUE", [(3,)]),
    ("SELECT sum(line_no) FROM blame WHERE line_no IS NULL AND TRUE", [(None,)]),
    ("SELECT count(*) FROM blame HAVING true", [(3,)]),
    ("SELECT count(*) FROM blame HAVING false", []),
    ("SELECT count(*) FROM blame HAVING NOT FALSE AND count(*) > 1", [(3,)]),
    ("SELECT path, count(*) FROM blame GROUP BY path HAVING TRUE", [("feature/thing.py", 1), ("src/utils.py", 2)]),
    ("SELECT path, count(*) FROM blame GROUP BY path HAVING FALSE", []),
    ("SELECT path, count(*) FROM blame GROUP BY path HAVING true AND count(*) > 1", [("src/utils.py", 2)]),
    ("SELECT count(*) FROM blame GROUP BY true", [(3,)]),
    ("SELECT count(*) FROM blame GROUP BY false", [(3,)]),
    ("SELECT count(*) FROM blame GROUP BY (true)", [(3,)]),
    ("SELECT count(*) FROM blame GROUP BY +true", [(3,)]),
    ("SELECT count(*) FROM blame GROUP BY -true", [(3,)]),
    ("SELECT path, count(*) FROM blame GROUP BY path, true", [("feature/thing.py", 1), ("src/utils.py", 2)]),
    ("SELECT true, count(*) FROM blame GROUP BY true", [(1, 3)]),
    ("SELECT count(*), true FROM blame", [(3, 1)]),
    ("SELECT count(true), count(DISTINCT false), sum(true), max(false) FROM blame", [(3, 1, 3, 0)]),
]


@pytest.mark.parametrize(("query", "expected"), AGGREGATE_CASES)
def test_keyword_around_aggregates_and_groups(tiny_repo, blame_conn, query, expected):
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query, expected)


#: `(query, key positions)`: an `ORDER BY` whose keys include the
#: keyword, a constant that is not an ordinal.
ORDER_CASES = [
    ("SELECT line_no, path FROM blame ORDER BY true DESC, line_no DESC, path", (0, 1)),
    ("SELECT line_no, path FROM blame ORDER BY false, line_no DESC, path", (0, 1)),
    ("SELECT line_no, path FROM blame ORDER BY (true) DESC, line_no DESC, path", (0, 1)),
    ("SELECT line_no, path FROM blame ORDER BY +true DESC, line_no DESC, path", (0, 1)),
    ("SELECT line_no, path FROM blame ORDER BY line_no DESC, true, path", (0, 1)),
    ("SELECT line_no, path FROM blame ORDER BY true DESC", ()),
    ("SELECT line_no, path FROM blame ORDER BY false", ()),
    ("SELECT line_no, path FROM blame ORDER BY true DESC, false ASC", ()),
    ("SELECT line_no, path FROM blame ORDER BY line_no = true DESC, path", (1,)),
    ("SELECT line_no, path FROM blame ORDER BY line_no IS TRUE DESC, line_no DESC, path", (0, 1)),
    ("SELECT line_no, path FROM blame ORDER BY 2, true", (1,)),
    ("SELECT path, count(*) FROM blame GROUP BY path ORDER BY true DESC, count(*) DESC", (1,)),
]


@pytest.mark.parametrize(("query", "keys"), ORDER_CASES)
def test_keyword_in_order_by_is_a_constant_not_an_ordinal(tiny_repo, blame_conn, query, keys):
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query, keys=keys)


def test_order_by_true_is_not_order_by_one(tiny_repo, blame_conn):
    """`ORDER BY true DESC` ties every row, so the scan order stays;
    `ORDER BY 1 DESC` sorts by `line_no`. Both engines keep the tie."""
    query = "SELECT line_no, path FROM blame ORDER BY true DESC"
    sqlite_rows = blame_conn.execute(query).fetchall()
    _, rows = run_historian(query, tiny_repo)
    assert [row[0] for row in rows] == [row[0] for row in sqlite_rows] == [1, 1, 2]
    _, ordinal = run_historian("SELECT line_no, path FROM blame ORDER BY 1 DESC", tiny_repo)
    assert [row[0] for row in ordinal] == [2, 1, 1]


# --- The truth test ----------------------------------------------------------

#: The values the issue names, as SQL text; each `v IS [NOT] TRUE|FALSE`
#: is asked of all of them in one statement.
VALUES = ["NULL", "0", "1", "2", "-1", "0.0", "2.5", "'1'", "'0'", "'a'", "'0.5'", "' 1'", "'1abc'", "''", "(line_no > 1)"]
TESTS = ["IS TRUE", "IS FALSE", "IS NOT TRUE", "IS NOT FALSE"]


def _truth_row(value: str) -> str:
    return ", ".join(f"{value} {test}" for test in TESTS)


@pytest.mark.parametrize("value", VALUES)
def test_truth_of_every_value_in_the_select_list(tiny_repo, blame_conn, value):
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), f"SELECT {_truth_row(value)} FROM blame")


def test_truth_known_answers(tiny_repo, blame_conn):
    """The cases the issue names, with their measured values: never
    NULL, and `2 IS TRUE` is not `2 IS 1`."""
    query = (
        "SELECT NULL IS TRUE, NULL IS FALSE, NULL IS NOT TRUE, NULL IS NOT FALSE, "
        "2 IS TRUE, 2 IS 1, '1' IS TRUE, 'a' IS TRUE, 'a' IS FALSE, 2.5 IS TRUE, 0.0 IS FALSE FROM blame"
    )
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query, [(0, 0, 1, 1, 1, 0, 1, 0, 1, 1, 1)] * 3)


@pytest.mark.parametrize("column", ["s", "i", "r"])
def test_truth_of_stored_values(tmp_path, stub_conn, column):
    for test in TESTS:
        _check_rows(
            stub_conn,
            lambda query: _historian_stub(query, tmp_path),
            f"SELECT s, i, r, {column} {test} FROM t",
        )


@pytest.mark.parametrize("test", TESTS)
def test_truth_in_where_having_order_by_and_group_by(tmp_path, stub_conn, test):
    def run(query: str):
        return _historian_stub(query, tmp_path)

    for query in (
        f"SELECT s, i, r FROM t WHERE s {test}",
        f"SELECT s, i, r FROM t WHERE i {test}",
        f"SELECT s, i, r FROM t WHERE r {test}",
        f"SELECT s, i, r FROM t WHERE NOT (r {test})",
        f"SELECT s, count(*) FROM t GROUP BY s HAVING s {test}",
        f"SELECT count(*) FROM t HAVING max(i) {test}",
        f"SELECT i {test}, count(*) FROM t GROUP BY i {test}",
        f"SELECT s, count(*) FROM t GROUP BY s {test}, s",
        f"SELECT sum(r {test}) FROM t",
    ):
        _check_rows(stub_conn, run, query)
    for query, keys in (
        (f"SELECT s, i, r, i {test} FROM t ORDER BY i {test}, r, s", (3, 2, 0)),
        (f"SELECT s, i, r, r {test} FROM t ORDER BY r {test} DESC, s", (3, 0)),
    ):
        _check_rows(stub_conn, run, query, keys=keys)


def test_truth_differs_from_is_one(tiny_repo, blame_conn):
    _check_rows(
        blame_conn,
        _blame(blame_conn, tiny_repo),
        "SELECT line_no IS TRUE, line_no IS 1, line_no IS NOT TRUE, line_no IS NOT 1 FROM blame",
        [(1, 1, 0, 0), (1, 1, 0, 0), (1, 0, 0, 1)],
    )


def test_null_rows_survive_is_not_true(tmp_path, stub_conn):
    """`s IS NOT TRUE` keeps the NULL row (three-valued logic)."""
    sqlite_rows, _, _, rows = _both(
        stub_conn, "SELECT s FROM t WHERE s IS NOT TRUE", lambda q: _historian_stub(q, tmp_path)
    )
    assert (None,) in sqlite_rows and (None,) in rows
    assert_rows_match(sqlite_rows, rows)
    sqlite_rows, _, _, rows = _both(
        stub_conn, "SELECT s FROM t WHERE s IS TRUE", lambda q: _historian_stub(q, tmp_path)
    )
    assert (None,) not in sqlite_rows and (None,) not in rows


# --- Which `IS` is a truth test ----------------------------------------------

WHICH_IS = [
    ("SELECT 2 IS TRUE, 2 IS (TRUE), 2 IS ((TRUE)), 2 IS NOT TRUE, 2 IS NOT (TRUE) FROM blame", (1, 1, 1, 0, 0)),
    ("SELECT 2 IS +TRUE, 2 IS -TRUE, 2 IS (1 + TRUE), 2 IS 'true', 2 IS +FALSE FROM blame", (0, 0, 1, 0, 0)),
    ("SELECT 1 IS +TRUE, 0 IS +FALSE, 1 IS (0 + TRUE), 'a' IS +FALSE, 'a' IS FALSE FROM blame", (1, 1, 1, 0, 1)),
    ("SELECT 1 IS TRUE IS TRUE, 1 IS FALSE IS TRUE, 1 IS FALSE IS FALSE FROM blame", (1, 0, 1)),
    ("SELECT NOT 1 IS TRUE, NOT 2 IS FALSE, NOT NULL IS TRUE FROM blame", (0, 1, 1)),
    ("SELECT 2 IS NOT TRUE IS NOT TRUE, (2 IS TRUE) IS FALSE, (NULL IS TRUE) IS FALSE FROM blame", (1, 0, 1)),
    ("SELECT 'a' IS TRUE = 0, 2 IS TRUE + 1, 3 IS TRUE || 1 FROM blame", None),
    ("SELECT true IS TRUE, false IS TRUE, true IS FALSE, false IS FALSE, true IS NOT FALSE FROM blame", (1, 0, 0, 1, 1)),
    ("SELECT 2 IS true, 2 IS NOT true FROM blame", (1, 0)),
    ("SELECT 2 IS TrUe, 0 IS fAlSe FROM blame", (1, 1)),
    # `x IN ()` is SQLite's `false` constant, so a truth test too.
    ("SELECT 'a' IS (3 IN ()), 'a' IS 0, 2 IS (3 NOT IN ()) FROM blame", (1, 0, 1)),
]


@pytest.mark.parametrize(("query", "known"), WHICH_IS)
def test_which_is_is_a_truth_test(tiny_repo, blame_conn, query, known):
    expected = None if known is None else [known] * 3
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query, expected)


CHAIN_CASES = [
    "SELECT (line_no IS TRUE) IS FALSE FROM blame",
    "SELECT max(line_no) IS NOT TRUE, max(line_no) IS TRUE, min(line_no) IS FALSE FROM blame",
    "SELECT path, max(line_no) IS NOT TRUE FROM blame GROUP BY path",
    "SELECT path FROM blame GROUP BY path HAVING max(line_no) IS NOT TRUE",
    "SELECT path FROM blame GROUP BY path HAVING max(line_no) IS TRUE",
    "SELECT path FROM blame GROUP BY path HAVING count(*) IS NOT TRUE",
    "SELECT path FROM blame GROUP BY path HAVING NOT (count(*) IS TRUE)",
    "SELECT path FROM blame GROUP BY path ORDER BY max(line_no) IS NOT TRUE, path",
    "SELECT path, line_no FROM blame WHERE line_no IS TRUE AND path IS NOT FALSE",
    "SELECT path, line_no FROM blame WHERE (line_no > 1) IS TRUE",
    "SELECT path, line_no FROM blame WHERE (line_no > 1) IS NOT TRUE",
    "SELECT path, line_no FROM blame WHERE (line_no > 1) IS FALSE",
    "SELECT path, line_no FROM blame WHERE path IS TRUE",
    "SELECT path, line_no FROM blame WHERE path IS NOT TRUE",
    "SELECT path, line_no FROM blame WHERE line_no IS TRUE OR 1 / 0 IS TRUE",
    "SELECT path, line_no FROM blame WHERE NOT line_no IS TRUE",
    "SELECT path, line_no FROM blame WHERE line_no IS TRUE IS TRUE",
]


@pytest.mark.parametrize("query", CHAIN_CASES)
def test_chains_and_aggregates(tiny_repo, blame_conn, query):
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query)


def test_true_is_not_a_column_of_the_wrong_kind_in_an_aggregate_header(tiny_repo, blame_conn):
    _check_rows(
        blame_conn,
        _blame(blame_conn, tiny_repo),
        "SELECT count(*) AS n FROM blame WHERE line_no IS TRUE",
        [(3,)],
        header=True,
    )


# --- A name with a real meaning wins -------------------------------------------

ALIAS_CASES = [
    # (query, keys, header)
    ("SELECT line_no AS true FROM blame WHERE true", None, True),
    ("SELECT line_no AS true FROM blame WHERE true = 2", None, True),
    ("SELECT line_no AS true FROM blame WHERE NOT true", None, True),
    ("SELECT line_no AS TRUE FROM blame WHERE true = 1", None, True),
    ("SELECT line_no AS true FROM blame ORDER BY true DESC, path", (0,), True),
    ("SELECT line_no AS true FROM blame ORDER BY true, path", (0,), True),
    ("SELECT line_no AS true, count(*) FROM blame GROUP BY true", None, False),
    ("SELECT line_no - 1 AS true, count(*) FROM blame GROUP BY true", None, False),
    ("SELECT line_no AS true FROM blame WHERE line_no IS true", None, True),
    ("SELECT line_no + 1 AS true FROM blame WHERE line_no IS true", None, True),
    ("SELECT line_no + 1 AS true FROM blame WHERE line_no IS NOT true", None, True),
    ("SELECT line_no + 1 AS true FROM blame WHERE line_no IS (true)", None, True),
    ("SELECT line_no AS false FROM blame WHERE false = 1", None, True),
    ("SELECT line_no AS false FROM blame WHERE NOT false", None, True),
    ("SELECT line_no AS false FROM blame WHERE line_no IS false", None, True),
    ("SELECT 0 AS false FROM blame WHERE line_no IS false", None, True),
    ("SELECT line_no AS true, true FROM blame", None, False),
    ("SELECT 9 AS true, true FROM blame", None, False),
    ("SELECT 9 AS true, 8 AS false, true, false FROM blame", None, False),
    ("SELECT true AS t, false AS f FROM blame WHERE t", None, True),
    ("SELECT true AS t, false AS f FROM blame WHERE f", None, True),
    # An alias of the keyword is the keyword: a truth test on its right.
    ("SELECT true AS t FROM blame WHERE line_no IS t", None, True),
    ("SELECT true AS t FROM blame WHERE 2 IS t", None, True),
    ("SELECT line_no AS true FROM blame WHERE true IN (1)", None, True),
    ("SELECT line_no AS true FROM blame WHERE true BETWEEN 2 AND 3", None, True),
    # An alias of an aggregate: accepted in HAVING, misuse in WHERE.
    ("SELECT count(*) AS c FROM blame HAVING c IS TRUE", None, True),
    ("SELECT count(*) AS true FROM blame HAVING true", None, True),
    ("SELECT count(*) AS true FROM blame HAVING true = 3", None, True),
    ("SELECT count(*) AS true FROM blame HAVING true IS 3", None, True),
    ("SELECT count(*) AS true FROM blame ORDER BY true", None, True),
]


@pytest.mark.parametrize(("query", "keys", "header"), ALIAS_CASES)
def test_alias_named_like_the_keyword_wins(tiny_repo, blame_conn, query, keys, header):
    _check_rows(blame_conn, _blame(blame_conn, tiny_repo), query, keys=keys, header=header)


ALIAS_ERRORS = [
    "SELECT count(*) AS true FROM blame WHERE true",
    "SELECT count(*) AS true FROM blame WHERE line_no IS true",
    "SELECT count(*) AS true FROM blame WHERE true = 1",
    "SELECT count(*) AS true FROM blame HAVING count(true) > 0",
    "SELECT count(*) AS false FROM blame WHERE NOT false",
    "SELECT path, count(*) AS true FROM blame GROUP BY true",
]


@pytest.mark.parametrize("query", ALIAS_ERRORS)
def test_alias_of_an_aggregate_is_misuse_where_a_call_would_be(tiny_repo, blame_conn, query):
    _check_error(blame_conn, tiny_repo, query)


def test_a_real_column_named_like_the_keyword_wins(tmp_path, stub_conn):
    def run(query: str):
        return _historian_stub(query, tmp_path)

    for query in (
        'SELECT "true", "false" FROM u',
        "SELECT true, false, TRUE FROM u",
        "SELECT true, false, u.true, u.false FROM u",
        "SELECT 1 FROM u WHERE true",
        "SELECT false FROM u WHERE true",
        "SELECT false FROM u WHERE NOT true",
        "SELECT false FROM u WHERE true IS 5",
        "SELECT false FROM u WHERE true IS TRUE",
        "SELECT false FROM u WHERE 5 IS true",
        "SELECT false FROM u WHERE 0 IS true",
        "SELECT false FROM u WHERE NULL IS NOT true",
        "SELECT false FROM u WHERE false = 'x'",
        "SELECT true IS TRUE, true IS FALSE, 5 IS true, true IS true FROM u",
        "SELECT true + 1, true || false FROM u",
        "SELECT count(*) FROM u GROUP BY true",
        "SELECT true, count(*) FROM u GROUP BY true",
        "SELECT false, count(*) FROM u GROUP BY false HAVING false",
        "SELECT count(*) FROM u WHERE true IN (true)",
    ):
        _check_rows(stub_conn, run, query)
    for query, keys in (
        ("SELECT true, false FROM u ORDER BY true DESC, false", (0, 1)),
        ("SELECT true, false FROM u ORDER BY false DESC", (1,)),
        ("SELECT false AS true FROM u ORDER BY true", (0,)),
        ("SELECT false AS true, true FROM u ORDER BY true, 2", (0, 1)),
    ):
        _check_rows(stub_conn, run, query, keys=keys)


def test_a_real_column_beats_an_alias_in_where_and_loses_in_order_by(tmp_path, stub_conn):
    def run(query: str):
        return _historian_stub(query, tmp_path)

    _check_rows(stub_conn, run, "SELECT 1 AS true FROM u WHERE true = 5")
    _check_rows(stub_conn, run, "SELECT false AS true, true AS x FROM u ORDER BY true", keys=(0,))
    _check_rows(stub_conn, run, "SELECT 'z' AS true, true AS x FROM u ORDER BY true, x", keys=(0, 1))


# --- Never the keyword ----------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ('SELECT "true" FROM blame', "no such column: true"),
        ('SELECT "false" FROM blame', "no such column: false"),
        ('SELECT path FROM blame WHERE "TRUE"', "no such column: TRUE"),
        ('SELECT path FROM blame WHERE line_no IS "true"', "no such column: true"),
        ('SELECT path FROM blame WHERE 2 IS NOT "false"', "no such column: false"),
        ('SELECT path FROM blame ORDER BY "true"', "no such column: true"),
        ("SELECT blame.true FROM blame", "no such column: blame.true"),
        ("SELECT path FROM blame WHERE blame.false", "no such column: blame.false"),
        ("SELECT path FROM blame WHERE 2 IS blame.true", "no such column: blame.true"),
        ("SELECT true() FROM blame", "no such function: true"),
        ("SELECT false(1) FROM blame", "no such function: false"),
        ("SELECT path FROM blame WHERE TRUE(path)", "no such function: TRUE"),
    ],
)
def test_never_the_keyword(tiny_repo, query, message):
    """A quoted name falling back to a string literal in SQLite is the
    v2 gap of #211, so only historian's own message is pinned for the
    quoted spellings; the rest also match the oracle."""
    with pytest.raises(BindError) as raised:
        run_historian(query, tiny_repo)
    assert str(raised.value) == message


@pytest.mark.parametrize(
    "query",
    [
        "SELECT blame.true FROM blame",
        "SELECT path FROM blame WHERE blame.false",
        "SELECT path FROM blame WHERE 2 IS blame.true",
        "SELECT true() FROM blame",
        "SELECT false(1) FROM blame",
        "SELECT path FROM blame WHERE TRUE(path)",
        "SELECT path FROM blame ORDER BY blame.true",
        "SELECT path FROM blame GROUP BY blame.false",
    ],
)
def test_never_the_keyword_matches_the_oracle(tiny_repo, blame_conn, query):
    _check_error(blame_conn, tiny_repo, query)


def test_a_string_with_the_keyword_text_is_a_string(tiny_repo, blame_conn):
    _check_rows(
        blame_conn,
        _blame(blame_conn, tiny_repo),
        "SELECT 'true', 'false' || 'x', 'true' = true, 1 IS 'true' FROM blame",
        [("true", "falsex", 0, 0)] * 3,
    )


# --- LIMIT and OFFSET ----------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "SELECT path FROM blame LIMIT true",
        "SELECT path FROM blame LIMIT 1 OFFSET true",
        "SELECT path FROM blame LIMIT false OFFSET false",
        "SELECT path FROM blame LIMIT +true",
    ],
)
def test_limit_true_is_the_literal_only_rejection(tiny_repo, blame_conn, query):
    """SQLite accepts the keyword here (the accepted difference of #77:
    historian takes literal integers only)."""
    blame_conn.execute(query).fetchall()
    with pytest.raises(BindError, match=r"^(LIMIT|OFFSET) must be a literal integer"):
        run_historian(query, tiny_repo)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT ghost FROM blame LIMIT true",
        "SELECT path FROM blame WHERE ghost LIMIT true",
        "SELECT path FROM blame LIMIT true OFFSET ghost",
        "SELECT path FROM blame LIMIT ghost OFFSET true",
        "SELECT path FROM blame ORDER BY ghost LIMIT false",
        "SELECT path FROM blame LIMIT true + ghost",
        "SELECT path FROM blame LIMIT true IS ghost",
        "SELECT path FROM blame LIMIT count(*) OFFSET true",
        "SELECT path FROM blame LIMIT nofn(true)",
    ],
)
def test_limit_true_comes_after_every_name_error(tiny_repo, blame_conn, query):
    _check_error(blame_conn, tiny_repo, query)


def test_limit_true_does_not_see_a_column_named_true(tmp_path):
    """LIMIT resolves against no table: a column or alias named `true`
    is no column there, so the keyword is read (SQLite accepts it) and
    historian rejects it as it rejects every non-literal."""
    with pytest.raises(BindError, match=r"^LIMIT must be a literal integer"):
        _historian_stub("SELECT false FROM u LIMIT true", tmp_path)
    with pytest.raises(BindError, match=r"^LIMIT must be a literal integer"):
        _historian_stub("SELECT false AS true FROM u LIMIT true", tmp_path)


# --- The order errors are reported in -------------------------------------------

ERROR_ORDER = [
    "SELECT ghost IS TRUE FROM blame",
    "SELECT ghost IS NOT FALSE FROM blame",
    "SELECT ghost IN (true) FROM blame",
    "SELECT true + ghost FROM blame",
    "SELECT ghost + true FROM blame",
    "SELECT ghost1 IS TRUE AND ghost2 > 1 FROM blame",
    "SELECT ghost1 > 1 AND ghost2 IS TRUE FROM blame",
    "SELECT ghost1 IS ghost2 FROM blame",
    "SELECT ghost IS true FROM blame",
    "SELECT ghost IS (true) FROM blame",
    "SELECT path FROM blame WHERE ghost IS TRUE",
    "SELECT path FROM blame WHERE true IS ghost",
    "SELECT path FROM blame WHERE ghost1 IS ghost2 AND true",
    "SELECT nofn(1) IS TRUE FROM blame",
    "SELECT nofn(1) IS true AND ghost FROM blame",
    "SELECT ghost IS TRUE AND nofn(1) FROM blame",
    "SELECT nofn(ghost) IS TRUE FROM blame",
    "SELECT true IS nofn(1) FROM blame",
    "SELECT ghost + 1 IS TRUE, nofn(1) FROM blame",
    "SELECT (ghost IS TRUE) + (nofn(1) IS TRUE) FROM blame",
    "SELECT nofn(1) + (ghost IS TRUE) FROM blame",
    "SELECT nofn(1) + (ghost IS NULL) FROM blame",
    "SELECT nofn(1) + (path IS true) FROM blame",
    "SELECT nofn(ghost IS true) FROM blame",
    "SELECT nofn(1) IS true FROM blame",
    "SELECT nofn(1) + true + ghost FROM blame",
    "SELECT nofn(1) + (true IN (true)) FROM blame",
    "SELECT ghost NOT IN (true, false) FROM blame",
    "SELECT ghost IN (true, ghost2) FROM blame",
    "SELECT path IN (true, ghost2) FROM blame",
    "SELECT path IN (ghost2) FROM blame",
    "SELECT nofn(1) + (path IN (true)) FROM blame",
    "SELECT (nofn() NOT IN ((sum() IS false))) FROM blame",
    "SELECT (nofn() IN ((sum() IS TRUE))) FROM blame",
    "SELECT (nofn() IN ((sum() IS (3 IN ())))) FROM blame",
    "SELECT nofn(1) + (ghost IS (3 IN ())) FROM blame",
    "SELECT nofn(1) + (ghost IS NOT (3 NOT IN ())) FROM blame",
    "SELECT nofn(1) + (path IS (3 IN ())) FROM blame",
    "SELECT nofn(1) + (path IN (ghost)) FROM blame",
    "SELECT ghost BETWEEN true AND false FROM blame",
    "SELECT true BETWEEN ghost AND false FROM blame",
    "SELECT path FROM blame ORDER BY ghost IS TRUE",
    "SELECT path FROM blame GROUP BY ghost IS TRUE",
    "SELECT path FROM blame LIMIT ghost IS TRUE",
    "SELECT count(*) AS c FROM blame HAVING ghost IS TRUE",
    "SELECT count(*) AS c FROM blame WHERE c IS TRUE",
    "SELECT count(*) AS c FROM blame HAVING count(c) IS TRUE",
    "SELECT count(*) AS c FROM blame GROUP BY c IS TRUE",
    "SELECT ghost FROM blame WHERE true IS ghost2",
    "SELECT true IS ghost FROM blame",
    "SELECT sum(ghost, 1) IS TRUE FROM blame",
    "SELECT count(*) IS TRUE, count(count(*)) FROM blame",
]


@pytest.mark.parametrize("query", ERROR_ORDER)
def test_error_order_is_sqlites(tiny_repo, blame_conn, query):
    _check_error(blame_conn, tiny_repo, query)


def test_rule_five_with_the_keyword_resolves(tiny_repo, blame_conn):
    """`x IS y` resolves `y` first and aborts when it does not: a bare
    `true` that names nothing does resolve, so the walk goes on to the
    left operand and its error is the one reported."""
    _check_error(blame_conn, tiny_repo, "SELECT ghost1 IS TRUE, ghost2 IS TRUE FROM blame")
    _check_error(blame_conn, tiny_repo, "SELECT nofn(1) + (ghost IS true) FROM blame")


# --- Where a value reaches a short-circuit ---------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "SELECT path FROM blame WHERE path LIKE 'a' ESCAPE 'ab' OR true",
        "SELECT path FROM blame WHERE path LIKE 'a' ESCAPE 'ab' AND false",
        "SELECT path FROM blame WHERE NOT (path LIKE 'a' ESCAPE 'ab' AND false)",
        "SELECT path FROM blame WHERE NOT (path LIKE 'a' ESCAPE 'ab' AND true)",
        "SELECT path FROM blame WHERE true OR path LIKE 'a' ESCAPE 'ab'",
        "SELECT path FROM blame WHERE path LIKE 'a' ESCAPE 'ab' OR FALSE",
        "SELECT path FROM blame WHERE (path LIKE 'a' ESCAPE 'ab') IS TRUE OR true",
        "SELECT path FROM blame WHERE path LIKE 'a' ESCAPE 'ab' OR (3 IN ())",
    ],
)
def test_the_keyword_decides_an_and_or_like_an_integer_literal(tiny_repo, blame_conn, query):
    """SQLite treats `true`/`false` as it treats `1`/`0` when it
    simplifies a condition (#189): the other operand never runs, so an
    error in it is not raised. Where it does run, both engines raise
    the same `ESCAPE` error."""
    try:
        sqlite_rows = blame_conn.execute(query).fetchall()
    except sqlite3.OperationalError as error:
        from historian.exec.expression import EvalError

        with pytest.raises(EvalError) as raised:
            run_historian(query, tiny_repo)
        assert str(raised.value) == str(error)
        return
    _, rows = run_historian(query, tiny_repo)
    assert_rows_match(sqlite_rows, rows)


# --- Deep inputs ------------------------------------------------------------------

DEPTH = 5000


def _deep_cases() -> list[str]:
    nots = "NOT " * DEPTH
    parens_open, parens_close = "(" * DEPTH, ")" * DEPTH
    return [
        f"SELECT -{'+' * DEPTH}true FROM blame",
        f"SELECT 1 {'IS TRUE ' * DEPTH} FROM blame",
        f"SELECT 1 {'IS NOT TRUE ' * DEPTH} FROM blame",
        f"SELECT true {'AND true ' * DEPTH} FROM blame",
        f"SELECT true {'OR false ' * DEPTH} FROM blame",
        f"SELECT {parens_open}true{parens_close} FROM blame",
        f"SELECT 2 IS {parens_open}true{parens_close} FROM blame",
        f"SELECT {'true + ' * DEPTH}true FROM blame",
        f"SELECT path FROM blame WHERE {nots}true",
        f"SELECT path FROM blame WHERE ghost {'IS TRUE ' * DEPTH}",
        f"SELECT path FROM blame WHERE {'(' * DEPTH}ghost IS TRUE{')' * DEPTH}",
        f"SELECT path FROM blame ORDER BY {'- ' * DEPTH}true",
        f"SELECT path FROM blame GROUP BY {'+' * DEPTH}true",
        f"SELECT count(*) FROM blame HAVING 1 {'IS TRUE ' * DEPTH}",
    ]


@pytest.mark.parametrize("index", range(14))
def test_deep_inputs_match_the_oracle_and_do_not_recurse(tiny_repo, blame_conn, index):
    """5000-deep chains: historian never hits a Python recursion limit
    and rejects with its own parse or bind error; where it accepts, the
    rows are SQLite's. (SQLite accepts some chains historian's parser
    limits refuse, e.g. 5000 unary signs: a limit that holds for `1`
    as much as for `true`.)"""
    query = _deep_cases()[index]
    try:
        _, rows = run_historian(query, tiny_repo)
    except (ParseError, BindError):
        return
    sqlite_rows = blame_conn.execute(query).fetchall()
    assert_rows_match(sqlite_rows, rows)


# --- Height boundary ---------------------------------------------------------------
#
# SQLite's expression-tree height limit is 1000. A node is counted as
# for any other: `x IS TRUE` is one `IS` node with two children, the
# keyword one more leaf. The 1000/1001 edge of each chain is asked of
# the oracle, and historian must agree at both sides of it.


def _chain(term: str, count: int) -> str:
    return f"SELECT 1 {term * count} FROM blame"


@pytest.mark.parametrize("count", [997, 998, 999, 1000, 1001])
@pytest.mark.parametrize("term", ["IS TRUE ", "IS NOT FALSE ", "IS (TRUE) "])
def test_height_boundary_of_a_truth_chain(tiny_repo, blame_conn, term, count):
    _check_height(blame_conn, tiny_repo, _chain(term, count))


@pytest.mark.parametrize("count", [997, 998, 999, 1000, 1001])
def test_height_boundary_of_keyword_leaves(tiny_repo, blame_conn, count):
    # A unary chain has its own limit in historian's parser (a message
    # of its own, as for `1`), so only that it is rejected is compared.
    _check_height(blame_conn, tiny_repo, f"SELECT {'- ' * count}true FROM blame", exact=False)
    _check_height(blame_conn, tiny_repo, f"SELECT true{' + true' * count} FROM blame")
    _check_height(blame_conn, tiny_repo, f"SELECT path FROM blame WHERE {'NOT ' * count}true", exact=False)


def _check_height(conn, repo, query: str, exact: bool = True) -> None:
    try:
        sqlite_rows = conn.execute(query).fetchall()
    except sqlite3.OperationalError as error:
        assert "too large" in str(error), error
        with pytest.raises(Exception) as raised:
            run_historian(query, repo)
        if exact:
            assert str(raised.value).split("\n")[0] == str(error), (query[:60], str(raised.value))
        return
    _, rows = run_historian(query, repo)
    assert_rows_match(sqlite_rows, rows)


# --- Error positions ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "offset"),
    [
        ("SELECT ghost IS TRUE FROM blame", 7),
        ("SELECT 1 IS TRUE, ghost + true FROM blame", 18),
        ("SELECT true + ghost FROM blame", 14),
        ("SELECT path FROM blame WHERE true IS ghost", 37),
        ("SELECT path FROM blame WHERE ghost IN (true)", 29),
        ("SELECT path FROM blame WHERE 2 IS (ghost)", 35),
        ("SELECT true() FROM blame", 7),
        ("SELECT blame.true FROM blame", 7),
        ('SELECT "true" FROM blame', 7),
        ("SELECT path FROM blame LIMIT true", 29),
    ],
)
def test_error_positions_point_at_the_offending_name(tiny_repo, query, offset):
    with pytest.raises((BindError,)) as raised:
        run_historian(query, tiny_repo)
    assert raised.value.position.offset == offset, (query, raised.value.position)


# --- One-element IN: SQLite reads the keyword while it asks "constant" ---------
#
# `x IN (e)` with one element is checked for being constant when the
# statement is parsed, and that check turns each bare `true`/`false` it
# walks past into the keyword, a column of that name or not, up to the
# first other name. A list of two or more is never asked.

IN_CASES = [
    "SELECT a FROM w WHERE a IN (true)",
    "SELECT a FROM w WHERE a IN (true + 0)",
    "SELECT a FROM w WHERE a IN (b + true)",
    "SELECT a FROM w WHERE a IN (true + b)",
    "SELECT a FROM w WHERE a IN (true + a)",
    "SELECT a FROM w WHERE a IN (b IS true)",
    "SELECT a FROM w WHERE a IN (true, 1)",
    "SELECT a FROM w WHERE a IN (true + b, 4)",
    "SELECT a FROM w WHERE a NOT IN (true)",
    "SELECT a FROM w WHERE a NOT IN (true + b)",
    "SELECT a FROM w WHERE a NOT IN (b + true)",
    "SELECT a FROM w WHERE true IN (true)",
    "SELECT a FROM w WHERE true IN (b)",
    "SELECT a FROM w WHERE a IN (-true)",
    "SELECT a FROM w WHERE a IN (\"true\")",
    "SELECT a FROM w WHERE a IN (w.true + true)",
    "SELECT a, b AS true FROM w WHERE a IN (true)",
    "SELECT a, b AS true FROM w WHERE a IN (b + true)",
]

W_SCHEMA = Schema(
    columns=(Column("a", ColumnType.INTEGER), Column("true", ColumnType.INTEGER), Column("b", ColumnType.INTEGER))
)
W_ROWS: list[Row] = [(3, 3, 0), (1, 9, 0), (4, 2, 2)]


@pytest.mark.parametrize("query", IN_CASES)
def test_one_element_in_reads_the_keyword_as_sqlite_does(tmp_path, query):
    factory = lambda repo: _Stub(W_SCHEMA, W_ROWS)  # noqa: E731
    conn = load_unfiltered(factory, tmp_path, W_SCHEMA, "w")
    try:
        try:
            sqlite_rows = conn.execute(query).fetchall()
        except sqlite3.OperationalError as error:
            with pytest.raises(BindError) as raised:
                run_historian(query, tmp_path, tables={"w": factory}, catalog={"w": W_SCHEMA})
            assert "no such column" in str(error)
            assert str(raised.value) == str(error)
            return
        _, rows = run_historian(query, tmp_path, tables={"w": factory}, catalog={"w": W_SCHEMA})
        assert_rows_match(sqlite_rows, rows)
    finally:
        conn.close()
