"""`current_date`, `current_time` and `current_timestamp` against SQLite
(issue #203, spec §3 "`current_date`, `current_time` and
`current_timestamp`", `_docs/decisions.md` 2026-12-31).

SQLite reads the three words, unquoted, as keywords that yield the
wall clock as TEXT. historian does not evaluate them (the value would
change between two runs of the same query, which §3's determinism rule
forbids, and no differential test could compare it), so it reads them
as SQLite does and rejects a query that has one late, as unsupported
grammar naming the keyword as written, after every error SQLite raises
and before historian's own rejections.

So this file never compares a clock value. Where SQLite raises, the
error is compared exactly (`_compare` of `test_error_order.py`, or the
syntax error's text). Where SQLite accepts the statement, the test
asserts that it does - prepared, and run over a two-row stand-in
`blame` for its column count only - and that historian says the
unsupported-keyword message. Every statement is decided at bind time,
so the SQLite side is a stand-in `blame`, the CLI cases use an empty
repository, and nothing reaches git.

Each query shape is run for the three keywords in lower, upper and
mixed case (`_SPELLINGS`).
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from historian import cli
from historian.catalog import SCHEMAS
from historian.sql.binder import BindError, bind
from historian.sql.lexer import tokenize
from historian.sql.parser import ParseError, parse
from historian.tables.blame import BLAME_SCHEMA

from differential.conftest import create_table_sql
from differential.test_error_order import _compare

_UNSUPPORTED = "{name} is a SQLite keyword that reads the clock, which historian does not implement"

#: Every keyword, in lower, upper and mixed case.
_SPELLINGS = [
    "current_date",
    "CURRENT_DATE",
    "Current_Date",
    "current_time",
    "CURRENT_TIME",
    "Current_Time",
    "current_timestamp",
    "CURRENT_TIMESTAMP",
    "Current_Timestamp",
]


@pytest.fixture(scope="module")
def conn():
    """A stand-in `blame` with two rows: enough to run a statement for
    its column count, never for a value."""
    connection = sqlite3.connect(":memory:")
    connection.execute(create_table_sql("blame", BLAME_SCHEMA))
    placeholders = ", ".join("?" for _ in BLAME_SCHEMA.columns)
    for number in (1, 2):
        values = [
            (number if column.type.value == "INTEGER" else f"v{number}") for column in BLAME_SCHEMA.columns
        ]
        connection.execute(f"INSERT INTO blame VALUES ({placeholders})", values)
    yield connection
    connection.close()


@pytest.fixture(scope="module")
def empty_repo(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("empty_repo")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _historian(query: str) -> Exception | None:
    """What parsing and binding *query* raise, `None` when both pass."""
    try:
        bind(parse(tokenize(query)), SCHEMAS)
    except (ParseError, BindError) as error:
        return error
    return None


def _is_unsupported(error: Exception | None, written: str) -> bool:
    if not isinstance(error, BindError):
        return False
    message = str(error)
    return message.startswith(_UNSUPPORTED.format(name=written) + "\n") and "_docs/spec.md §1" in message


def _sqlite_accepts(conn, query: str) -> None:
    """SQLite prepares *query*, and runs it when it can: the run is for
    the column count, never a value. `LIMIT current_date` is a runtime
    `datatype mismatch` (an accepted difference, below)."""
    conn.execute("EXPLAIN " + query)
    if "LIMIT" in query.upper() or "OFFSET" in query.upper():
        return
    cursor = conn.execute(query)
    cursor.fetchall()
    assert cursor.description is not None


# --- SQLite accepts, historian says unsupported --------------------------------
#
# `{k}` is the keyword as written. The cases are the issue's first
# criterion (every clause and every context), then the criteria that
# say the keyword is no name and no aggregate.

_UNSUPPORTED_QUERIES = [
    # Every clause.
    "SELECT {k} FROM blame",
    "SELECT DISTINCT {k} FROM blame",
    "SELECT line_no FROM blame WHERE {k}",
    "SELECT line_no FROM blame WHERE {k} = 1",
    "SELECT line_no FROM blame GROUP BY {k}",
    "SELECT count(*) FROM blame GROUP BY {k}",
    "SELECT count(*) FROM blame HAVING {k}",
    "SELECT line_no FROM blame ORDER BY {k}",
    "SELECT line_no FROM blame ORDER BY {k} DESC",
    # Inside calls and operators.
    "SELECT count({k}) FROM blame",
    "SELECT sum({k}) FROM blame",
    "SELECT min({k}) FROM blame",
    "SELECT max({k}) FROM blame",
    "SELECT {k} IS NULL FROM blame",
    "SELECT {k} IS NOT NULL FROM blame",
    "SELECT {k} IS TRUE FROM blame",
    "SELECT line_no IS {k} FROM blame",
    "SELECT {k} IN (1, 2) FROM blame",
    "SELECT 1 IN ({k}, 2) FROM blame",
    "SELECT 1 IN ({k}) FROM blame",
    "SELECT {k} BETWEEN 1 AND 2 FROM blame",
    "SELECT 1 BETWEEN {k} AND 2 FROM blame",
    "SELECT {k} || 'x' FROM blame",
    "SELECT {k} + 1 FROM blame",
    "SELECT {k} = {k} FROM blame",
    "SELECT -{k} FROM blame",
    "SELECT NOT {k} FROM blame",
    "SELECT {k} LIKE 'x' FROM blame",
    "SELECT {k} AND 1 FROM blame",
    "SELECT ({k}) FROM blame",
    "SELECT {k} AS x FROM blame",
    # Nothing shadows the keyword (the oracle, run below, keeps the
    # alias out of it: SQLite reads the keyword).
    "SELECT -line_no AS {k} FROM blame ORDER BY {k}",
    "SELECT -line_no AS {k} FROM blame ORDER BY {k} DESC",
    "SELECT 0 AS {k} FROM blame WHERE {k}",
    "SELECT count(*) AS {k} FROM blame HAVING {k} = 2",
    "SELECT line_no AS {k} FROM blame GROUP BY {k}",
    "SELECT line_no AS {k}, {k} FROM blame",
    # A non-aggregate, non-name expression for every clause rule.
    "SELECT {k}, count(*) FROM blame",
    "SELECT {k} FROM blame GROUP BY line_no",
    "SELECT line_no FROM blame GROUP BY line_no ORDER BY {k}",
    "SELECT line_no FROM blame ORDER BY 1, {k}",
    # Before historian's own rejections.
    "SELECT {k} FROM blame LIMIT 1 OFFSET 0 + 0",
    "SELECT line_no, {k} FROM blame GROUP BY path",
    "SELECT DISTINCT {k} FROM blame ORDER BY line_no",
    "SELECT DISTINCT line_no FROM blame ORDER BY {k}",
    # LIMIT / OFFSET: SQLite says `datatype mismatch` at run time, an
    # accepted difference.
    "SELECT line_no FROM blame LIMIT {k}",
    "SELECT line_no FROM blame LIMIT 1 OFFSET {k}",
    "SELECT line_no FROM blame LIMIT {k} OFFSET 1",
    # A constant-false guard never makes a query with the keyword run.
    "SELECT line_no FROM blame WHERE 1 = 0 AND {k}",
    "SELECT line_no FROM blame WHERE {k} AND 1 = 0",
    "SELECT line_no FROM blame WHERE {k} IN ()",
    "SELECT line_no FROM blame WHERE 0 AND {k}",
    "SELECT {k} FROM blame WHERE line_no = 1",
]


def _spelled(template: str, spelling: str) -> str:
    return template.replace("{k}", spelling)


def _cases() -> list[tuple[str, str]]:
    """Every template for every spelling. The written spelling of the
    keyword is what the message must name."""
    return [(_spelled(template, spelling), spelling) for template in _UNSUPPORTED_QUERIES for spelling in _SPELLINGS]


@pytest.mark.parametrize(("query", "written"), _cases())
def test_accepted_by_sqlite_is_unsupported_in_historian(conn, query, written):
    _sqlite_accepts(conn, query)
    error = _historian(query)
    assert _is_unsupported(error, written), f"historian: {error!r}\n  {query}"


@pytest.mark.parametrize(
    "query",
    [
        "SELECT line_no FROM blame LIMIT {k}",
        "SELECT line_no FROM blame LIMIT 1 OFFSET {k}",
    ],
)
def test_limit_with_the_keyword_is_an_accepted_difference(conn, query):
    """SQLite: `datatype mismatch`, for the value is TEXT that is never
    an integer. historian says unsupported (recorded, not hidden)."""
    for spelling in ("current_date", "CURRENT_TIME", "Current_Timestamp"):
        sql = _spelled(query, spelling)
        with pytest.raises(sqlite3.Error, match="datatype mismatch"):
            conn.execute(sql).fetchall()
        assert _is_unsupported(_historian(sql), spelling), sql


def test_the_message_names_the_spelling_and_points_at_section_1():
    error = _historian("SELECT CURRENT_TIME FROM blame")
    assert str(error) == (
        "CURRENT_TIME is a SQLite keyword that reads the clock, which historian does not implement\n"
        "  historian implements a subset of SQL. See\n"
        "  _docs/spec.md §1."
    )


def test_the_error_is_positioned_at_the_keyword():
    error = _historian("SELECT line_no, current_date FROM blame")
    assert isinstance(error, BindError)
    assert error.position.column == len("SELECT line_no, ") + 1


# --- The alias never wins: SQLite's side, value-free -----------------------------


def test_sqlite_keeps_scan_order_for_an_alias_named_like_the_keyword(conn):
    """`ORDER BY current_date` is a constant key to SQLite, whatever
    the alias: the rows stay in scan order, both ways (a check on the
    oracle, not on the clock)."""
    plain = conn.execute("SELECT line_no FROM blame").fetchall()
    for keyword in ("current_date", "current_time", "current_timestamp"):
        for direction in ("", " DESC"):
            ordered = conn.execute(
                f"SELECT -line_no AS {keyword} FROM blame ORDER BY {keyword}{direction}"
            ).fetchall()
            assert [row[0] for row in ordered] == [-row[0] for row in plain], (keyword, direction)


def test_sqlite_keeps_every_row_for_where_over_an_alias_named_like_the_keyword(conn):
    kept = conn.execute("SELECT 0 AS current_date FROM blame WHERE current_date").fetchall()
    assert len(kept) == 2


def test_quoted_alias_still_wins_as_for_any_name(conn):
    """`"current_date"` is a name: the alias wins in `ORDER BY` as it
    does for any name, and the rows equal SQLite's. Over the `tiny`
    fixture, so there are rows to order."""
    query = 'SELECT -line_no AS "current_date" FROM blame ORDER BY "current_date"'
    expected = [row[0] for row in conn.execute(query).fetchall()]
    assert expected == sorted(expected)
    assert _historian(query) is None


def test_quoted_alias_returns_rows_equal_to_sqlite(tiny_repo):
    from differential.conftest import load_unfiltered  # noqa: PLC0415
    from historian.tables.blame import BlameScan  # noqa: PLC0415

    query = 'SELECT -line_no AS "current_date" FROM blame ORDER BY "current_date"'
    sqlite_conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    try:
        expected = sqlite_conn.execute(query).fetchall()
    finally:
        sqlite_conn.close()
    _schema, rows = _run(query, tiny_repo)
    assert [tuple(row) for row in rows] == [tuple(row) for row in expected]
    assert len(rows) > 1


def _run(query: str, repo: Path):
    from differential.conftest import run_historian  # noqa: PLC0415

    return run_historian(query, repo)


# --- SQLite's errors come first, in SQLite's order -------------------------------

_ERROR_QUERIES = [
    ("SELECT {k} + ghost FROM blame"),
    ("SELECT {k}, ghost FROM blame"),
    ("SELECT ghost, {k} FROM blame"),
    ("SELECT nofn(1) + {k} FROM blame"),
    ("SELECT {k} + nofn(1) FROM blame"),
    ("SELECT {k} FROM blame WHERE count(*) > 0"),
    ("SELECT count(*) FROM blame WHERE count(*) > {k}"),
    ("SELECT count({k}, 1) FROM blame"),
    ("SELECT {k} FROM ghost"),
    ("SELECT line_no FROM blame WHERE {k} AND ghost"),
    ("SELECT line_no FROM blame WHERE ghost LIMIT {k}"),
    ("SELECT line_no FROM blame WHERE {k} ORDER BY ghost"),
    ("SELECT line_no FROM blame GROUP BY {k}, ghost"),
    ("SELECT line_no FROM blame ORDER BY {k}, ghost"),
    ("SELECT {k} FROM blame HAVING ghost"),
    ("SELECT 1 FROM blame HAVING {k}"),
    ("SELECT {k} FROM blame LIMIT ghost"),
    ("SELECT abs(1, 2), {k} FROM blame"),
    ("SELECT blame.{k} FROM blame"),
    ("SELECT line_no FROM blame WHERE blame.{k}"),
]


@pytest.mark.parametrize("spelling", _SPELLINGS)
@pytest.mark.parametrize("template", _ERROR_QUERIES)
def test_sqlites_error_comes_first(conn, empty_repo, template, spelling):
    query = _spelled(template, spelling)
    problem = _compare(conn, empty_repo, query)
    assert problem is None, problem


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("SELECT current_date + ghost FROM blame", "no such column: ghost"),
        ("SELECT nofn(1) + current_date FROM blame", "no such function: nofn"),
        ("SELECT current_date + nofn(1) FROM blame", "no such function: nofn"),
        ("SELECT current_date FROM blame WHERE count(*) > 0", "misuse of aggregate function count()"),
        ("SELECT count(*) FROM blame WHERE count(*) > current_date", "misuse of aggregate: count()"),
        ("SELECT count(current_date, 1) FROM blame", "wrong number of arguments to function count()"),
        ("SELECT current_date FROM ghost", "no such table: ghost"),
        ("SELECT line_no FROM blame WHERE current_date AND ghost", "no such column: ghost"),
        ("SELECT line_no FROM blame WHERE ghost LIMIT current_date", "no such column: ghost"),
        ("SELECT blame.current_date FROM blame", "no such column: blame.current_date"),
        ('SELECT "current_date" FROM blame', "no such column: current_date"),
        ("SELECT 1 FROM blame HAVING current_date", "HAVING clause on a non-aggregate query"),
    ],
)
def test_the_pinned_messages(conn, query, expected):
    """The messages of the issue, asserted against the oracle where
    SQLite raises (the string fallback of `"current_date"` is #211,
    not tested against the oracle: historian's own message)."""
    error = _historian(query)
    assert isinstance(error, BindError), query
    if query.startswith('SELECT "current_date"'):
        assert expected in str(error)
        return
    if expected.startswith("misuse of aggregate"):
        assert str(error).startswith("misuse of aggregate") and "count()" in str(error)
        assert _sqlite_message(conn, query).startswith("misuse of aggregate")
        return
    if expected.startswith("HAVING"):
        assert str(error).startswith("HAVING requires an aggregate query")
        assert _sqlite_message(conn, query) == expected
        return
    assert str(error) == expected or str(error).startswith(expected)
    assert _sqlite_message(conn, query).startswith(expected.split(":")[0])


def _sqlite_message(conn, query: str) -> str:
    try:
        conn.execute("EXPLAIN " + query)
    except sqlite3.OperationalError as error:
        return str(error)
    raise AssertionError(f"the oracle accepted {query}")


def test_a_quoted_name_is_a_name_and_no_column():
    """`"current_date"` stays an ordinary name: no such column, as for
    any name (SQLite's string fallback is #211)."""
    error = _historian('SELECT "current_date" FROM blame')
    assert isinstance(error, BindError)
    assert str(error).startswith("no such column")
    assert "keyword" not in str(error)


# --- The syntax forms are parse errors, before any binding -----------------------

_SYNTAX = [
    ("SELECT {k}() FROM blame", '(', "near \"(\": syntax error"),
    ("SELECT {k}(1) FROM blame", '(', "near \"(\": syntax error"),
    ("SELECT {k}(*) FROM blame", '(', "near \"(\": syntax error"),
    ("SELECT {k}.x FROM blame", '.', "near \".\": syntax error"),
    ("SELECT {k}.* FROM blame", '.', "near \".\": syntax error"),
    ("SELECT line_no FROM blame WHERE {k}()", '(', "near \"(\": syntax error"),
    ("SELECT line_no FROM blame ORDER BY {k}.x", '.', "near \".\": syntax error"),
    # Parse order: the syntax error wins over any binding error.
    ("SELECT ghost, {k}() FROM ghost_table", '(', "near \"(\": syntax error"),
]


@pytest.mark.parametrize("spelling", _SPELLINGS)
@pytest.mark.parametrize(("template", "_near", "message"), _SYNTAX)
def test_syntax_forms_are_parse_errors_with_sqlites_text(conn, template, _near, message, spelling):
    query = _spelled(template, spelling)
    if "ghost_table" not in query:
        assert _sqlite_message(conn, query) == message, query
    error = _historian(query)
    assert isinstance(error, ParseError), f"{error!r}\n  {query}"
    assert str(error) == message


@pytest.mark.parametrize("spelling", ["current_date", "CURRENT_TIMESTAMP"])
def test_a_qualified_call_is_rejected_by_both(conn, spelling):
    """`blame.current_date()`: SQLite rejects it, and so does historian,
    in its own words."""
    query = f"SELECT blame.{spelling}() FROM blame"
    with pytest.raises(sqlite3.OperationalError):
        conn.execute(query)
    assert isinstance(_historian(query), ParseError)


# --- Several unsupported things: the first in clause order -----------------------


@pytest.mark.parametrize(
    ("query", "named"),
    [
        ("SELECT abs(1), current_date FROM blame", "abs()"),
        ("SELECT current_date, abs(1) FROM blame", "current_date"),
        ("SELECT line_no FROM blame WHERE current_date ORDER BY abs(1)", "current_date"),
        ("SELECT line_no FROM blame WHERE abs(1) ORDER BY current_date", "abs()"),
        ("SELECT line_no FROM blame ORDER BY abs(1), current_date", "abs()"),
        ("SELECT abs(current_date) FROM blame", "abs()"),
        ("SELECT length(current_time) FROM blame", "length()"),
        ("SELECT sum(abs(1)), current_date FROM blame", "abs()"),
        ("SELECT line_no FROM blame ORDER BY current_date, abs(1)", "current_date"),
        ("SELECT current_time, current_date FROM blame", "current_time"),
        ("SELECT CURRENT_DATE + Current_Time FROM blame", "CURRENT_DATE"),
        ("SELECT line_no FROM blame LIMIT abs(1) OFFSET current_date", "abs()"),
    ],
)
def test_the_first_in_clause_order_is_the_one_named(conn, query, named):
    _sqlite_accepts(conn, query)
    message = str(_historian(query))
    assert message.startswith(named + " is a SQLite "), message


def test_the_keyword_ranks_before_historians_own_rejections():
    """`OFFSET 0 + 0` is a rejection of historian's own (a LIMIT/OFFSET
    that is not a literal); the keyword in the select list is first."""
    assert "OFFSET" not in str(_historian("SELECT current_date FROM blame LIMIT 1 OFFSET 0 + 0"))
    assert _is_unsupported(_historian("SELECT current_date FROM blame LIMIT 1 OFFSET 0 + 0"), "current_date")
    # The bare column that is not a GROUP BY key.
    assert _is_unsupported(_historian("SELECT line_no, current_date FROM blame GROUP BY path"), "current_date")


def test_the_keyword_does_not_make_an_aggregate_query():
    """`HAVING` on a query whose only claim to aggregation is the
    keyword is SQLite's error."""
    assert str(_historian("SELECT current_date FROM blame HAVING 1")).startswith("HAVING requires an aggregate query")


# --- The command line --------------------------------------------------------------


@pytest.mark.parametrize("spelling", ["current_date", "CURRENT_TIME", "Current_Timestamp"])
def test_cli_exits_1_and_names_the_keyword(empty_repo, capsys, spelling):
    for extra in ((), ("--explain",)):
        code = cli.main(["-C", str(empty_repo), *extra, f"SELECT {spelling} FROM blame"])
        captured = capsys.readouterr()
        assert code == 1
        assert f"{spelling} is a SQLite keyword that reads the clock" in captured.err
        assert "_docs/spec.md §1" in captured.err
        assert "no such column" not in captured.err
        assert captured.out == ""


def test_cli_reports_sqlites_error_first(empty_repo, capsys):
    assert cli.main(["-C", str(empty_repo), "SELECT current_date, ghost FROM blame"]) == 1
    err = capsys.readouterr().err
    assert "no such column: ghost" in err
    assert "keyword" not in err


def test_cli_syntax_forms_exit_1(empty_repo, capsys):
    assert cli.main(["-C", str(empty_repo), "SELECT current_date() FROM blame"]) == 1
    err = capsys.readouterr().err
    assert 'near "(": syntax error' in err


def test_cli_with_rows_in_the_repository_never_returns_rows(tiny_repo, capsys):
    assert cli.main(["-C", str(tiny_repo), "SELECT current_timestamp FROM blame"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "reads the clock" in captured.err
