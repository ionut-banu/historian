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


# --- Text with a minus and no number (issue #198) ----------------------------
#
# Same rule as above: the REAL reading of text whose first character
# after SQLite's whitespace is `-` is `-0.0` whenever its number is zero
# or absent. `'-'`, `'-abc'`, `'--0'`, `'- 5'` have no number at all.
# The first group is wrong today (sign), the second is the rule's edge
# and is green before and after the fix.

#: `(expression, SQLite's value)`, wrong today.
MINUS_NO_NUMBER_FAIL_TODAY = [
    ("'-' * 1.0", NEG0),
    ("'-abc' * 1.0", NEG0),
    ("'- 0' * 1.0", NEG0),
    ("'--0' * 1.0", NEG0),
    ("'-.' * 1.0", NEG0),
    ("'-e5' * 1.0", NEG0),
    ("'-+0' * 1.0", NEG0),
    ("'-x' * 1.0", NEG0),
    ("'- 5' * 1.0", NEG0),
    ("'-e' * 1.0", NEG0),
    ("'-.e5' * 1.0", NEG0),
    ("'-.x' * 1.0", NEG0),
    ("'-,' * 1.0", NEG0),
    ("'- -1' * 1.0", NEG0),
    ("'--0' - 0.0", NEG0),
    ("'--0' + '-0.0'", NEG0),
    ("1.0 * '-'", NEG0),
    ("'-' - 0.0", NEG0),
    ("'-' / 2.0", NEG0),
    ("'-' * 0.0", NEG0),
    ("'-' * 5.0", NEG0),
    ("'-' * '1.0'", NEG0),
    ("'-' + '-0.0'", NEG0),
    ("'-' * 1.0 * 1", NEG0),
    ("' -' * 1.0", NEG0),
    ("'\t-' * 1.0", NEG0),
    ("'\n-' * 1.0", NEG0),
    ("'\v-' * 1.0", NEG0),
    ("'\f-' * 1.0", NEG0),
    ("'\r-' * 1.0", NEG0),
    ("'  \t\n-' * 1.0", NEG0),
    ("' -abc' * 1.0", NEG0),
    ("'-\n' * 1.0", NEG0),
    ("'-\uff11' * 1.0", NEG0),
    ("'-\u0661' * 1.0", NEG0),
    ("'--0' * -1.0", POS0),
    ("'-' * '-1.0'", POS0),
    ("'-' * 1.0 * -1.0", POS0),
    ("'-' * 1.0 / -1", POS0),
    # What reads the zero once the operand is right.
    ("+('-' * 1.0)", NEG0),
    ("('-' * 1.0) + ('-' * 1.0)", NEG0),
    ("'-' * 1.", NEG0),
    ("'-' * .5", NEG0),
    ("min('-' * 1.0)", NEG0),
    ("max('-' * 1.0)", NEG0),
]
#: Wrong sign never reached: an integer partner, `%`, unary minus, a
#: `+`, no sign, a number after the minus, and what does not see a sign.
MINUS_NO_NUMBER_STAY_GREEN = [
    ("'-' * 1", 0),
    ("'-' + 0", 0),
    ("'-' * '-'", 0),
    ("-'-'", 0),
    ("sum('-')", POS0),
    ("'-' % 1.5", POS0),
    ("1.5 % '-'", None),
    ("'-' + 0.0", POS0),
    ("'-' + '1.0'", 1.0),
    ("0.0 - '-'", POS0),
    ("1.0 / '-'", None),
    ("'-' * '-'", 0),
    ("'-' = 0.0", 0),
    ("'-' * 1.0 = 0.0", 1),
    ("('-' * 1.0) || ''", "0.0"),
    ("'+' * 1.0", POS0),
    ("'+-0' * 1.0", POS0),
    ("'+abc' * 1.0", POS0),
    ("'' * 1.0", POS0),
    ("' ' * 1.0", POS0),
    ("'abc' * 1.0", POS0),
    ("'a-' * 1.0", POS0),
    ("'-.5' * 1.0", -0.5),
    ("'-5' * 1.0", -5.0),
    ("'-5x' * 1.0", -5.0),
    ("'-1' * 1.0", -1.0),
    ("'-0.0' * 1.0", NEG0),
    ("'-0' * 1.0", NEG0),
    ("NULL * 1.0", None),
]
MINUS_NO_NUMBER = MINUS_NO_NUMBER_FAIL_TODAY + MINUS_NO_NUMBER_STAY_GREEN


def _expected_rows(expr: str) -> int:
    return 1 if expr.startswith(("sum(", "avg(", "min(", "max(")) else 2


@pytest.mark.parametrize(("expr", "expected"), MINUS_NO_NUMBER)
def test_minus_no_number_select_list(conn, tiny_repo, expr, expected):
    query = f"SELECT {expr} FROM blame WHERE path = 'src/utils.py'"
    _check(conn, tiny_repo, query, expected, _expected_rows(expr))


@pytest.mark.parametrize(
    ("expr", "expected"), [c for c in MINUS_NO_NUMBER if _expected_rows(c[0]) == 2]
)
def test_minus_no_number_where_with_pushable_term(conn, tiny_repo, expr, expected):
    query = (
        f"SELECT {expr}, line_no FROM blame "
        f"WHERE path = 'src/utils.py' AND ({expr}) IS NOT NULL"
    )
    sqlite_rows = conn.execute(query).fetchall()
    for runner in (run_historian, _without_pushdown):
        _schema, historian_rows = runner(query, tiny_repo)
        assert_rows_match(sqlite_rows, historian_rows)
    _schema, pushed = run_historian(query, tiny_repo)
    _schema, unpushed = _without_pushdown(query, tiny_repo)
    assert_rows_match(pushed, unpushed)


@pytest.mark.parametrize("expr", ["'-' * 1.0", "min('-' * 1.0)", "sum('-' * 1.0)"])
def test_minus_no_number_zero_rows(conn, tiny_repo, expr):
    query = f"SELECT {expr} FROM blame WHERE 0"
    sqlite_rows = conn.execute(query).fetchall()
    for runner in (run_historian, _without_pushdown):
        _schema, historian_rows = runner(query, tiny_repo)
        assert_rows_match(sqlite_rows, historian_rows)
    assert sqlite_rows == ([] if expr == "'-' * 1.0" else [(None,)])


# From a TEXT column, bound. The texts with `\x00`, `\x1c`, `\xa0`, an
# emoji cannot be SQL literals, so they only appear here.

#: Texts that read `-0.0` against a REAL partner, wrong today.
NEG_TEXTS = [
    "-", "-abc", "- 0", "--0", "-.", "-e5", "-+0", "-x", "- 5", "-e", "-.e5", "-.x", "-,",
    "- -1", "-\n", "-\x00", "-\xa0", "-\U0001f600", "-\uff11", "-\u0661", "-\x1c",
    " -", "\t-", "\n-", "\v-", "\f-", "\r-", "  \t\n-", " -abc", "-\x00abc",
]
#: Texts that read `0.0` or a number: no sign, or a number after it.
GREEN_TEXTS = [
    "+", "+-0", "+abc", "", " ", "abc", "a-", "\xa0-", "\u2003-", "\x1c-", "\x1f-", "\x85-",
    "\x00-", "+0", "5", "-.5", "-5", "-5x", "-1", "-0.0", "-0", "-00", " -0 ", "-0abc",
]
#: Wrong today for `NEG_TEXTS`.
COL_FAIL_EXPRS = [
    "s * 1.0", "1.0 * s", "s - 0.0", "s / 2.0", "s * 0.0", "s * 5.0", "s * '1.0'",
    "s + '-0.0'", "s * 1.0 * 1", "s * -1.0", "s * '-1.0'", "s * 1.0 * -1.0",
    "s * 1.0 / -1", "+(s * 1.0)", "(s * 1.0) + (s * 1.0)", "s * 1.", "s * .5",
]
#: Green today and after, for every text.
COL_GREEN_EXPRS = [
    "s * 1", "s + 0", "s * s", "-s", "s % 1.5", "1.5 % s", "s + 0.0", "0.0 - s",
    "1.0 / s", "s = 0.0", "s * 1.0 = 0.0", "(s * 1.0) || ''", "s BETWEEN -1 AND 1",
    "s IN (0)", "s + '1.0'", "s * 1",
]


def _column_rows(texts: Sequence[str | None]) -> list[Row]:
    return [(text, index) for index, text in enumerate(texts)]


def _column_check(tmp_path, texts, query: str):
    rows = _column_rows(texts)
    factory = lambda repo: _TextSource(rows)  # noqa: E731
    connection = load_unfiltered(factory, tmp_path, T_SCHEMA, "t")
    try:
        sqlite_rows = connection.execute(query).fetchall()
    finally:
        connection.close()
    for runner in (run_historian,):
        _schema, historian_rows = runner(query, tmp_path, tables={"t": factory}, catalog=T_CATALOG)
        assert_rows_match(sqlite_rows, historian_rows)
    return sqlite_rows


@pytest.mark.parametrize("expr", COL_FAIL_EXPRS)
def test_minus_no_number_column_fail_today(tmp_path, expr):
    _column_check(tmp_path, NEG_TEXTS, f"SELECT i, {expr} FROM t")


@pytest.mark.parametrize("expr", COL_GREEN_EXPRS)
@pytest.mark.parametrize("texts", [NEG_TEXTS, GREEN_TEXTS], ids=["neg", "green"])
def test_minus_no_number_column_stay_green(tmp_path, expr, texts):
    _column_check(tmp_path, texts, f"SELECT i, {expr} FROM t")


@pytest.mark.parametrize("expr", COL_FAIL_EXPRS)
def test_minus_no_number_column_green_texts_all_operators(tmp_path, expr):
    _column_check(tmp_path, GREEN_TEXTS + [None], f"SELECT i, {expr} FROM t")


def test_minus_no_number_column_pinned_signs(tmp_path):
    """The oracle's per-row `float.hex()` of `s * 1.0`, pinned in the
    test so both engines cannot be wrong the same way."""
    neg = _column_check(tmp_path, NEG_TEXTS, "SELECT s * 1.0 FROM t")
    assert {c.hex() for (c,) in neg} == {"-0x0.0p+0"}
    pos = _column_check(tmp_path, ["+", "\xa0-", "\x1c-", "\x00-", "", " ", "a-", None], "SELECT s * 1.0 FROM t")
    assert [c if c is None else c.hex() for (c,) in pos] == ["0x0.0p+0"] * 7 + [None]
    mixed = ["-", " -", "-0", "+0", "5", "-.5"]
    rows = _column_check(tmp_path, mixed, "SELECT s * 1.0 FROM t")
    assert [c.hex() for (c,) in rows] == [
        "-0x0.0p+0", "-0x0.0p+0", "-0x0.0p+0", "0x0.0p+0", "0x1.4000000000000p+2", "-0x1.0000000000000p-1",
    ]


@pytest.mark.parametrize("fn", ["min", "max"])
def test_minus_no_number_column_min_max_fail_today(tmp_path, fn):
    rows = _column_check(tmp_path, NEG_TEXTS, f"SELECT {fn}(s * 1.0) FROM t")
    assert [c.hex() for (c,) in rows] == ["-0x0.0p+0"]


@pytest.mark.parametrize("fn", ["sum", "avg", "min", "max", "count"])
@pytest.mark.parametrize("texts", [NEG_TEXTS, GREEN_TEXTS], ids=["neg", "green"])
def test_minus_no_number_column_aggregates_of_s_stay_green(tmp_path, fn, texts):
    _column_check(tmp_path, texts, f"SELECT {fn}(s) FROM t")


def test_minus_no_number_column_null_and_empty(tmp_path):
    rows = _column_check(tmp_path, [None, "-"], "SELECT s * 1.0 FROM t")
    assert rows[0] == (None,) and rows[1][0].hex() == "-0x0.0p+0"
    assert _column_check(tmp_path, ["-"], "SELECT s * 1.0 FROM t WHERE 0") == []
    assert _column_check(tmp_path, ["-"], "SELECT sum(s * 1.0) FROM t WHERE 0") == [(None,)]


def test_oracle_is_sqlite_3_50_4():
    assert sqlite3.sqlite_version == "3.50.4"
