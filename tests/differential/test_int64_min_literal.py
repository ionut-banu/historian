"""The int64 minimum has one spelling as a literal, against SQLite (#181).

A `-` over an INTEGER literal whose digits read exactly
9223372036854775808 is the INTEGER -9223372036854775808. A `-` over any
other literal that is 2**63 as a double (a decimal point, a fraction, an
integer that overflows past it) is the REAL -2**63. The two compare
equal and print the same digits, so the select-list cases below pin the
class and `float.hex()` of SQLite's own answer first, and the `||`,
`+ 0` and `* 1` forms make the difference visible. Spec §3, "Values and
three-valued logic", the paragraph after the unary-minus table.

Every expected value was measured with the pinned oracle (Python
`sqlite3` 3.50.4, `tests/oracle.py`), including the one the groomed
issue left open: `-9223372036854775808.0 || ''` is
`'-9.22337203685478e+18'`, and a TEXT column compared to the REAL
literal is replaced by the text SQLite stores, `'-9.22337203685478e+18'`
(#142), not by `'-9223372036854775808'`. Rows come from `tiny`'s `blame`
with the pushdown on and again through `plan()` alone; the propagation
section loads a stub `t (s TEXT, i INTEGER, r REAL)` by binding.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence

import pytest

from historian.catalog import SCAN_FACTORIES, SCHEMAS
from historian.plan.planner import plan
from historian.schema import Column, ColumnType, Row, Schema
from historian.sql.binder import bind
from historian.sql.lexer import tokenize
from historian.sql.parser import parse
from historian.tables.blame import BLAME_SCHEMA, BlameScan

from differential.conftest import assert_rows_match, load_unfiltered, run_historian

INT_MIN = -9223372036854775808
REAL_MIN = -9223372036854775808.0
REAL_MIN_TEXT = "-9.22337203685478e+18"

#: The REAL -2**63: every one is a `-` over a literal that is not the
#: INTEGER spelling, or arithmetic over one.
REAL_EXPRS = [
    "-9223372036854775808.0",
    "-9223372036854775808.00",
    "-9223372036854775808.",
    "-0009223372036854775808.0",
    "-9223372036854775808.5",
    "-9223372036854775807.0",
    "-9223372036854775809.0",
    "-9223372036854775809",
    "-(9223372036854775809)",
    "- 9223372036854775808.0",
    "-(9223372036854775808.0)",
    "-((9223372036854775808.0))",
    "-(+9223372036854775808.0)",
    "-+9223372036854775808.0",
    "-(+9223372036854775809)",
    "-9223372036854775808.0 + 0",
    "-9223372036854775808.0 * 1",
    "-9223372036854775808.0 - 0",
    "-9223372036854775808 + 0.0",
    "-9223372036854775808.0 - 1",
    "-9223372036854775809 + 0",
    "-9223372036854775808 / -1 * -1",
    "-9223372036854775808 / -1",
]
#: The INTEGER -9223372036854775808.
INT_EXPRS = [
    "-9223372036854775808",
    "- 9223372036854775808",
    "-(9223372036854775808)",
    "-((9223372036854775808))",
    "-(+9223372036854775808)",
    "-+9223372036854775808",
    "-(+(9223372036854775808))",
    "-09223372036854775808",
    "-9223372036854775808 + 0",
    "-9223372036854775808 * 1",
    "-9223372036854775807 - 1",
]
#: `(expression, SQLite's value)`.
OTHER_EXPRS = [
    ("-9223372036854775808 + 1", -9223372036854775807),
    ("-9223372036854775808 % -1", 0),
    ("9223372036854775807.0", 9223372036854775807.0),
    ("9223372036854775808.0", 9223372036854775808.0),
    ("9223372036854775808", 9223372036854775808.0),
    ("- -9223372036854775808.0", 9223372036854775808.0),
    ("- -9223372036854775808", 9223372036854775808.0),
]
TEXT_EXPRS = [
    ("-9223372036854775808.0 || ''", REAL_MIN_TEXT),
    ("-9223372036854775809 || ''", REAL_MIN_TEXT),
    ("-(9223372036854775808.0) || ''", REAL_MIN_TEXT),
    ("-(+9223372036854775809) || ''", REAL_MIN_TEXT),
    ("-9223372036854775808.5 || ''", REAL_MIN_TEXT),
    ("-9223372036854775808 || ''", "-9223372036854775808"),
    ("-(9223372036854775808) || ''", "-9223372036854775808"),
    ("-(+9223372036854775808) || ''", "-9223372036854775808"),
    ("(-9223372036854775808 + 0) || ''", "-9223372036854775808"),
    ("(-9223372036854775808.0 + 0) || ''", REAL_MIN_TEXT),
]
COMPARISONS = [
    "-9223372036854775808.0 = -9223372036854775808",
    "-9223372036854775808.0 < 0",
    "-9223372036854775808.0 IS -9223372036854775808",
    "-9223372036854775809 = -9223372036854775808",
]
CASES: list[tuple[str, object]] = (
    [(e, REAL_MIN) for e in REAL_EXPRS[:-2]]
    + [("-9223372036854775808 / -1 * -1", REAL_MIN), ("-9223372036854775808 / -1", 9223372036854775808.0)]
    + [(e, INT_MIN) for e in INT_EXPRS]
    + OTHER_EXPRS
    + TEXT_EXPRS
)


def _same(actual, expected) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, float):
        return actual.hex() == expected.hex()
    return actual == expected


def _without_pushdown(query: str, repo):
    tree = plan(bind(parse(tokenize(query)), catalog=SCHEMAS), repo, tables=SCAN_FACTORIES)
    return tree.schema, list(tree.rows())


RUNNERS = (run_historian, _without_pushdown)


@pytest.fixture(scope="module")
def conn(tiny_repo):
    connection = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    yield connection
    connection.close()


def _check(conn, repo, query: str, **compare) -> list:
    sqlite_rows = conn.execute(query).fetchall()
    for runner in RUNNERS:
        _schema, historian_rows = runner(query, repo)
        assert_rows_match(sqlite_rows, historian_rows, **compare)
    return sqlite_rows


@pytest.mark.parametrize(("expr", "expected"), CASES)
def test_select_list_matches_sqlite(conn, tiny_repo, expr, expected):
    query = f"SELECT {expr} FROM blame WHERE path = 'src/utils.py'"
    rows = _check(conn, tiny_repo, query)
    assert len(rows) == 2
    for (cell,) in rows:
        assert _same(cell, expected), f"oracle moved: {cell!r}\n  {query}"


@pytest.mark.parametrize("expr", [e for e, _ in CASES])
def test_the_exact_class_and_digits_in_historian(tiny_repo, expr):
    """Not only 'agrees with the oracle': the cell historian returns has
    SQLite's Python class and, for a REAL, its exact bits."""
    expected = dict(CASES)[expr]
    query = f"SELECT {expr} FROM blame WHERE path = 'src/utils.py'"
    for runner in RUNNERS:
        _schema, rows = runner(query, tiny_repo)
        assert rows
        for (cell,) in rows:
            assert _same(cell, expected), f"historian: {cell!r}, wanted {expected!r}\n  {query}"


@pytest.mark.parametrize("expr", COMPARISONS)
def test_comparisons_are_exact(conn, tiny_repo, expr):
    _check(conn, tiny_repo, f"SELECT {expr} FROM blame WHERE path = 'src/utils.py'")


@pytest.mark.parametrize(
    "predicate",
    [
        "-9223372036854775808.0 = -9223372036854775808.0",
        "-9223372036854775808.0 = -9223372036854775808",
        "-9223372036854775808.0 < 0",
        "-9223372036854775808.0 + 0 < 0",
        "-9223372036854775808.0 || '' = '-9.22337203685478e+18'",
        "-9223372036854775808 || '' = '-9.22337203685478e+18'",
        "-9223372036854775808 || '' = '-9223372036854775808'",
        "-9223372036854775809 || '' = '-9.22337203685478e+18'",
        "-(9223372036854775808.0) || '' = '-9.22337203685478e+18'",
        "-(+9223372036854775808) || '' = '-9223372036854775808'",
    ],
)
def test_where(conn, tiny_repo, predicate):
    query = f"SELECT line_no FROM blame WHERE {predicate}"
    rows = _check(conn, tiny_repo, query)
    assert isinstance(rows, list)


def test_where_selects_the_right_rows_not_all_or_none(conn, tiny_repo):
    """The `||` predicates split on spelling, so a result that is all
    rows or no rows for both would hide a wrong fold."""
    real = _check(conn, tiny_repo, "SELECT line_no FROM blame WHERE -9223372036854775808.0 || '' = '-9.22337203685478e+18'")
    exact = _check(conn, tiny_repo, "SELECT line_no FROM blame WHERE -9223372036854775808 || '' = '-9.22337203685478e+18'")
    assert real
    assert exact == []


def test_order_by(conn, tiny_repo):
    for expr in ("-9223372036854775808.0 || ''", "-9223372036854775808 || ''", "-9223372036854775809 + 0"):
        query = f"SELECT line_no, {expr} FROM blame ORDER BY {expr}, line_no"
        _check(conn, tiny_repo, query, ordered=True, key_positions=(0,))
    query = "SELECT line_no FROM blame ORDER BY -9223372036854775808.0 || '', line_no"
    _check(conn, tiny_repo, query, ordered=True, key_positions=(0,))


@pytest.mark.parametrize("expr", ["-9223372036854775808.0", "-9223372036854775808", "-9223372036854775809", "-9223372036854775808.0 + 0"])
def test_group_by_and_having(conn, tiny_repo, expr):
    _check(conn, tiny_repo, f"SELECT {expr} || '', count(*) FROM blame GROUP BY {expr} || ''")
    _check(conn, tiny_repo, f"SELECT {expr}, count(*) FROM blame GROUP BY {expr}")
    _check(conn, tiny_repo, f"SELECT path, count(*) FROM blame GROUP BY path HAVING {expr} || '' = '-9.22337203685478e+18'")
    _check(conn, tiny_repo, f"SELECT path, count(*) FROM blame GROUP BY path HAVING {expr} + 0 < 0")


@pytest.mark.parametrize("expr", ["-9223372036854775808.0", "-9223372036854775808", "-9223372036854775809", "-(+9223372036854775808.0)"])
def test_nothing_matching_and_limit(conn, tiny_repo, expr):
    assert _check(conn, tiny_repo, f"SELECT {expr} || '' FROM blame WHERE 0") == []
    assert _check(conn, tiny_repo, f"SELECT {expr} || '' FROM blame LIMIT 0") == []
    rows = _check(conn, tiny_repo, f"SELECT count(*), max({expr}), max({expr} || '') FROM blame WHERE 0")
    assert rows == [(0, None, None)]
    rows = _check(conn, tiny_repo, f"SELECT max({expr} || ''), min({expr} + 0) FROM blame")
    assert len(rows) == 1


def test_pushdown_leaves_the_literal_term_alone(conn, tiny_repo):
    query = "SELECT line_no, -9223372036854775808.0 + 0 FROM blame WHERE path = 'src/utils.py' AND -9223372036854775808.0 + 0 < 0"
    sqlite_rows = conn.execute(query).fetchall()
    assert sqlite_rows
    _schema, pushed = run_historian(query, tiny_repo)
    _schema, unpushed = _without_pushdown(query, tiny_repo)
    assert_rows_match(sqlite_rows, pushed)
    assert_rows_match(sqlite_rows, unpushed)
    assert_rows_match(pushed, unpushed)


# --- Propagation into a column's affinity (#142) -----------------------------

T_SCHEMA = Schema(
    columns=(
        Column("s", ColumnType.TEXT),
        Column("i", ColumnType.INTEGER),
        Column("r", ColumnType.REAL),
    )
)
T_CATALOG = {"t": T_SCHEMA}
T_ROWS: list[Row] = [
    (REAL_MIN_TEXT, 1, 1.5),
    ("-9223372036854775808", 2, REAL_MIN),
    ("-9223372036854775808.0", INT_MIN, 3.5),
    ("x", 4, 4.5),
]


class _TSource:
    schema = T_SCHEMA

    def __init__(self, rows: Sequence[Row] = ()) -> None:
        self._rows = T_ROWS

    def capabilities(self) -> set[str]:
        return set()

    def scan(self, pushed: Sequence[object] = ()) -> Iterator[Row]:
        yield from self._rows


def _t_factory(repo):
    return _TSource()


SPELLINGS = [
    "-9223372036854775808.0",
    "-9223372036854775808",
    "-9223372036854775809",
    "-(9223372036854775808.0)",
    "-(+9223372036854775808)",
]


@pytest.fixture(scope="module")
def t_conn(tmp_path_factory):
    connection = load_unfiltered(_t_factory, tmp_path_factory.mktemp("t"), T_SCHEMA, "t")
    yield connection
    connection.close()


@pytest.mark.parametrize("literal", SPELLINGS)
@pytest.mark.parametrize("column", ["s", "i", "r"])
def test_propagation_matches_sqlite(tmp_path, t_conn, column, literal):
    for query in (
        f"SELECT s, i FROM t WHERE {column} = {literal} AND {column} || '' = {column}",
        f"SELECT s, i, {column} || '' FROM t WHERE {column} = {literal}",
        f"SELECT s, i FROM t WHERE {column} = {literal} AND s || 'x' = s || 'x'",
    ):
        sqlite_rows = t_conn.execute(query).fetchall()
        _schema, rows = run_historian(query, tmp_path, tables={"t": _t_factory}, catalog=T_CATALOG)
        assert_rows_match(sqlite_rows, rows)


def test_the_text_column_holds_each_rendering(tmp_path, t_conn):
    """`s = -9223372036854775808.0` finds the row holding SQLite's
    `'-9.22337203685478e+18'`, and `s = -9223372036854775808` the one
    holding `'-9223372036854775808'`."""
    cases = [
        ("-9223372036854775808.0", [(REAL_MIN_TEXT, 1)]),
        ("-9223372036854775809", [(REAL_MIN_TEXT, 1)]),
        ("-9223372036854775808", [("-9223372036854775808", 2)]),
    ]
    for literal, expected in cases:
        query = f"SELECT s, i FROM t WHERE s = {literal} AND s || '' = s"
        assert t_conn.execute(query).fetchall() == expected
        _schema, rows = run_historian(query, tmp_path, tables={"t": _t_factory}, catalog=T_CATALOG)
        assert rows == expected


def test_oracle_is_sqlite_3_50_4():
    assert sqlite3.sqlite_version == "3.50.4"
