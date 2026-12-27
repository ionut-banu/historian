"""Integer-looking TEXT that is a signed zero, against SQLite (issue #175).

`'-0'` is the INTEGER `0` against an integer partner, but SQLite reads
it as the REAL `-0.0` when the other operand is REAL (a REAL literal, a
computed REAL, or text that scans to REAL), so the sign of a zero
result is observable: `'-0' * 1.0` is `-0.0`. Spec §3, "Values and
three-valued logic", the paragraph after the unary-minus table.

Every case pins SQLite's own value (class and `float.hex()`) before
checking historian against it, so a case cannot pass by both engines
being wrong the same way, and `0.0` can never pass as `-0.0` (#110).
Measured with the pinned oracle (Python `sqlite3` 3.50.4, #117,
`tests/oracle.py`). The rows come from `tiny`'s `blame`, once with the
pushdown on and once through `plan()` alone; a TEXT-column section
loads the same operands from a stub table as bound values.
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

NEG0 = -0.0
POS0 = 0.0

#: `(expression, SQLite's value)` - the first three groups of the issue.
OFF_BY_SIGN_TODAY = [
    ("'-0' * 1.0", NEG0),
    ("1.0 * '-0'", NEG0),
    ("'-0' * 1.5", NEG0),
    ("'-0' / 2.0", NEG0),
    ("'-0' / 1.0", NEG0),
    ("'-0' - 0.0", NEG0),
    ("'-0' * 0.0", NEG0),
    ("'-00' * 1.0", NEG0),
    ("' -0 ' * 1.0", NEG0),
    ("'-0abc' * 1.0", NEG0),
    ("'-0' * '1.0'", NEG0),
    ("'-0' + '-0.0'", NEG0),
    ("'-0' * 1.0 * 1", NEG0),
    ("'-0' * -1.0", POS0),
    ("'-0' * '-0.0'", POS0),
    ("'-0' * 1.0 * -1.0", POS0),
]
STAY_GREEN = [
    ("'-0' + 0.0", POS0),
    ("'-0' % 1.5", POS0),
    ("'+0' * 1.0", POS0),
    ("'-0' - 1.0 + 1.0", POS0),
    ("-'-0.0'", POS0),
    ("'-0' * 1", 0),
    ("'-0' + 0", 0),
    ("'-0' + '-0'", 0),
    ("-'-0'", 0),
    ("sum('-0')", 0),
    ("sum('-0.0')", POS0),
    ("avg('-0')", POS0),
    ("'-0.0' * 1", NEG0),
    ("'-0e0' * 1.0", NEG0),
    ("'-0.' * 1.0", NEG0),
    ("'0' * -1.0", NEG0),
    ("'5' * 1.0", 5.0),
    ("'9007199254740993' * 1.0", 9007199254740992.0),
    ("'9223372036854775808' * 1.0", 9223372036854775808.0),
    ("'1.0' / '-0'", None),
    ("1.0 / '-0'", None),
]
CASES = OFF_BY_SIGN_TODAY + STAY_GREEN


def _same(actual, expected) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, float):
        return actual.hex() == expected.hex()
    return actual == expected


def _without_pushdown(query: str, repo):
    tree = plan(bind(parse(tokenize(query)), catalog=SCHEMAS), repo, tables=SCAN_FACTORIES)
    return tree.schema, list(tree.rows())


@pytest.fixture(scope="module")
def conn(tiny_repo):
    connection = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    yield connection
    connection.close()


def _check(conn, repo, query: str, expected, rows_expected: int) -> None:
    sqlite_rows = conn.execute(query).fetchall()
    assert len(sqlite_rows) == rows_expected
    for (cell,) in sqlite_rows:
        assert _same(cell, expected), f"oracle moved: {cell!r}\n  {query}"
    for runner in (run_historian, _without_pushdown):
        _schema, historian_rows = runner(query, repo)
        assert_rows_match(sqlite_rows, historian_rows)


@pytest.mark.parametrize(("expr", "expected"), CASES)
def test_select_list_matches_sqlite(conn, tiny_repo, expr, expected):
    _check(conn, tiny_repo, f"SELECT {expr} FROM blame WHERE path = 'src/utils.py'", expected, 1 if "(" in expr and expr[:3] in ("sum", "avg") else 2)


@pytest.mark.parametrize(("expr", "expected"), [c for c in CASES if "sum(" not in c[0] and "avg(" not in c[0]])
def test_where_with_a_pushable_term_matches_sqlite(conn, tiny_repo, expr, expected):
    """The expression in a `WHERE` that also has a pushable `path = ...`
    term: same rows with the pushdown and without it, and the same as
    SQLite. `IS NULL` and `= 0` do not see a sign, so the select list
    carries the expression too."""
    query = f"SELECT {expr}, line_no FROM blame WHERE path = 'src/utils.py' AND ({expr}) IS NOT NULL"
    sqlite_rows = conn.execute(query).fetchall()
    for runner in (run_historian, _without_pushdown):
        _schema, historian_rows = runner(query, tiny_repo)
        assert_rows_match(sqlite_rows, historian_rows)
    _schema, pushed = run_historian(query, tiny_repo)
    _schema, unpushed = _without_pushdown(query, tiny_repo)
    assert_rows_match(pushed, unpushed)


@pytest.mark.parametrize(("expr", "expected"), CASES[:4] + [("sum('-0')", 0), ("avg('-0')", POS0)])
def test_zero_rows(conn, tiny_repo, expr, expected):
    """Over a scan that yields no rows: no rows for a plain expression,
    and the unchanged one-row answer for an aggregate over nothing."""
    query = f"SELECT {expr} FROM blame WHERE 0"
    sqlite_rows = conn.execute(query).fetchall()
    for runner in (run_historian, _without_pushdown):
        _schema, historian_rows = runner(query, tiny_repo)
        assert_rows_match(sqlite_rows, historian_rows)
    if "sum(" in expr or "avg(" in expr:
        assert sqlite_rows == [(None,)]
    else:
        assert sqlite_rows == []


# --- The same operands from a TEXT column ------------------------------------

T_SCHEMA = Schema(columns=(Column("s", ColumnType.TEXT), Column("i", ColumnType.INTEGER)))
T_CATALOG = {"t": T_SCHEMA}
T_ROWS: list[Row] = [("-0", 1), (" -0 ", 2), ("-00", 3), ("-0abc", 4), ("+0", 5), ("5", 6)]


class _TextSource:
    schema = T_SCHEMA

    def __init__(self, rows: Sequence[Row]) -> None:
        self._rows = list(rows)

    def capabilities(self) -> set[str]:
        return set()

    def scan(self, pushed: Sequence[object] = ()) -> Iterator[Row]:
        yield from self._rows


#: Measured on the oracle with `s` bound as text in a `TEXT` column.
COLUMN_CASES = [
    "s * 1.0",
    "1.0 * s",
    "s * 1",
    "s + 0.0",
    "s * -1.0",
    "s / 2.0",
    "s + s",
    "s * s",
    "s * '1.0'",
    "s + '-0.0'",
    "s * 1.0 * 1",
    "-s",
    "s % 1.5",
]


@pytest.mark.parametrize("expr", COLUMN_CASES)
def test_text_column_matches_literal_forms(tmp_path, expr):
    factory = lambda repo: _TextSource(T_ROWS)  # noqa: E731
    connection = load_unfiltered(factory, tmp_path, T_SCHEMA, "t")
    try:
        query = f"SELECT i, {expr} FROM t"
        sqlite_rows = connection.execute(query).fetchall()
    finally:
        connection.close()
    _schema, historian_rows = run_historian(query, tmp_path, tables={"t": factory}, catalog=T_CATALOG)
    assert_rows_match(sqlite_rows, historian_rows)
    if expr == "s * 1.0":
        assert [c.hex() for (_i, c) in sqlite_rows] == [
            "-0x0.0p+0", "-0x0.0p+0", "-0x0.0p+0", "-0x0.0p+0", "0x0.0p+0", "0x1.4000000000000p+2",
        ]
    if expr == "s * 1":
        assert [c for (_i, c) in sqlite_rows] == [0, 0, 0, 0, 0, 5]


def test_oracle_is_sqlite_3_50_4():
    assert sqlite3.sqlite_version == "3.50.4"
