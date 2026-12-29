"""SQLite's built-in functions in a query historian cannot run (issue
#183, spec §3 "Errors", `_docs/decisions.md` 2026-12-29).

historian implements no scalar function and only five aggregates, but
it knows every function name the pinned SQLite has
(`sql/sqlite_functions.py`). So a call is judged the way SQLite judges
it: an unknown name, a wrong argument count, a misused aggregate and a
window function without `OVER` are SQLite's own errors, recorded in the
walk of #144 and compared exactly; a call SQLite accepts and historian
does not implement is rejected late, after every error SQLite raises,
with a message that names the function. Never `no such function` for a
real one.

Every statement here is decided at bind time, so the SQLite side is an
empty `blame` and nothing reaches git (the CLI cases use an empty
repository to show it).

Three parts: the hand-written cases (each line of the issue's "What was
measured", with the three orders against `ghost`), the conformance
sweep (every name of the table x argument counts x four statement
shapes x lower and upper case, the oracle deciding what is rejected),
and the CLI.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess

import pytest

from historian import cli
from historian.ascii import ascii_fold
from historian.catalog import SCHEMAS
from historian.sql.binder import BindError, bind
from historian.sql.lexer import tokenize
from historian.sql.parser import parse
from historian.tables.blame import BLAME_SCHEMA

from differential.conftest import create_table_sql

# --- Comparing an oracle answer with historian's ---------------------------

_UNSUPPORTED = "{name}() is a SQLite built-in function that historian does not implement"

#: The five implemented aggregates, ASCII-folded, with the argument counts
#: they accept.
_IMPLEMENTED = {"count": (0, 1), "sum": (1,), "avg": (1,), "min": (1,), "max": (1,)}

#: Messages that must match SQLite's byte for byte.
_EXACT = (
    re.compile(r"no such column: .+"),
    re.compile(r"no such function: .+"),
    re.compile(r"wrong number of arguments to function .+\(\)"),
    re.compile(r"misuse of window function .+\(\)"),
    re.compile(r"aggregate functions are not allowed in the GROUP BY clause"),
)
_MISUSE = re.compile(r"misuse of (aggregate|aliased aggregate)\b.*")
_HAVING = re.compile(r"HAVING clause on a non-aggregate query|HAVING requires an aggregate query\b.*")


@pytest.fixture(scope="module")
def empty_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(create_table_sql("blame", BLAME_SCHEMA))
    yield conn
    conn.close()


def _oracle(conn, query: str) -> str | None:
    """SQLite's error for *query*, or `None` when it accepts it: asked
    of `EXPLAIN`, which prepares the statement and never runs it, so
    only the errors historian reports at bind time can come back."""
    try:
        conn.execute("EXPLAIN " + query)
    except sqlite3.OperationalError as error:
        return str(error)
    return None


def _historian(query: str) -> BindError | None:
    """What `bind()` says about *query*, `None` when it binds."""
    try:
        bind(parse(tokenize(query)), SCHEMAS)
    except BindError as error:
        return error
    return None


def _is_unsupported(error: BindError | None, written: str) -> bool:
    if error is None:
        return False
    message = str(error)
    return message.startswith(_UNSUPPORTED.format(name=written) + "\n") and "_docs/spec.md §1" in message


def _compare(conn, query: str, written: str | None = None, implemented: bool = False) -> str | None:
    """`None` when historian answers *query* as SQLite does, else what
    differs. Where SQLite accepts it, historian must reject it as an
    unsupported built-in naming *written*, or accept it (*implemented*:
    the call is one of the five aggregates)."""
    expected = _oracle(conn, query)
    got = _historian(query)
    if expected is None:
        if implemented and got is None:
            return None
        if written is not None and _is_unsupported(got, written):
            return None
        return f"sqlite accepts it; historian: {got!r}, expected the unsupported-function error for {written}\n  {query}"
    if expected.lower().startswith("second argument to likelihood()"):
        return None  # #204: SQLite's own prepare-time check, not implemented
    if got is None:
        return f"historian accepted it, sqlite: {expected}\n  {query}"
    if any(pattern.fullmatch(expected) for pattern in _EXACT):
        return None if str(got) == expected else f"historian: {got}\n  sqlite:    {expected}\n  {query}"
    if _MISUSE.fullmatch(expected) or _HAVING.fullmatch(expected):
        same = _MISUSE.fullmatch(str(got)) if _MISUSE.fullmatch(expected) else _HAVING.fullmatch(str(got))
        return None if same else f"historian: {got}\n  sqlite:    {expected}\n  {query}"
    return f"oracle raised an error this file does not classify: {expected}\n  {query}"


# --- Hand-written cases ----------------------------------------------------
#
# (query, what SQLite says): an exact message, "misuse" for an aggregate
# misuse (historian's wording is its own, #102), or `("unsupported", name)`
# for a call SQLite accepts. The oracle is asked live as well, so a change
# of the pinned SQLite that moves an answer fails here.

_ERR = [
    # The three bugs of the issue: SQLite's error comes first.
    ("SELECT abs(path), ghost FROM blame", "no such column: ghost"),
    ("SELECT ghost, abs(path) FROM blame", "no such column: ghost"),
    ("SELECT path FROM blame LIMIT abs(ghost)", "no such column: ghost"),
    ("SELECT abs(1, 2) + ghost FROM blame", "no such column: ghost"),
    ("SELECT max(line_no, 1) + ghost FROM blame", "no such column: ghost"),
    ("SELECT total(line_no) + ghost FROM blame", "no such column: ghost"),
    ("SELECT ghost + row_number() FROM blame", "no such column: ghost"),
    ("SELECT row_number() + ghost FROM blame", "no such column: ghost"),
    ("SELECT abs(path) FROM blame WHERE ghost = 1", "no such column: ghost"),
    ("SELECT path FROM blame ORDER BY abs(ghost)", "no such column: ghost"),
    ("SELECT path FROM blame GROUP BY abs(ghost)", "no such column: ghost"),
    # Argument counts: the name as written.
    ("SELECT abs() FROM blame", "wrong number of arguments to function abs()"),
    ("SELECT abs(1, 2) FROM blame", "wrong number of arguments to function abs()"),
    ("SELECT abs(*) FROM blame", "wrong number of arguments to function abs()"),
    ("SELECT ABS(1, 2) FROM blame", "wrong number of arguments to function ABS()"),
    ("SELECT ifnull(path) FROM blame", "wrong number of arguments to function ifnull()"),
    ("SELECT group_concat(path, ',', 1) FROM blame", "wrong number of arguments to function group_concat()"),
    ("SELECT max() FROM blame", "wrong number of arguments to function max()"),
    ("SELECT min() FROM blame", "wrong number of arguments to function min()"),
    ("SELECT path FROM blame WHERE total(1, 2) > 1", "wrong number of arguments to function total()"),
    ("SELECT coalesce(path) FROM blame", "wrong number of arguments to function coalesce()"),
    # Unknown names: as written, quoted or not.
    ("SELECT nofn(1) FROM blame", "no such function: nofn"),
    ("SELECT NOFN(1) FROM blame", "no such function: NOFN"),
    ('SELECT "NoFn"(1) FROM blame', "no such function: NoFn"),
    # Aggregate misuse, for every aggregate and wherever the five are.
    ("SELECT path FROM blame WHERE total(line_no) > 1", "misuse"),
    ("SELECT path FROM blame WHERE group_concat(path) > 1", "misuse"),
    ("SELECT path FROM blame LIMIT total(1)", "misuse"),
    ("SELECT path FROM blame LIMIT 1 OFFSET total(1)", "misuse"),
    ("SELECT sum(total(line_no)) FROM blame", "misuse"),
    ("SELECT total(count(*)) FROM blame", "misuse"),
    ("SELECT path FROM blame GROUP BY total(line_no)", "aggregate functions are not allowed in the GROUP BY clause"),
    ("SELECT path FROM blame ORDER BY total(line_no)", "misuse"),
    ("SELECT path, count(*) FROM blame WHERE total(line_no) > 1 GROUP BY path", "misuse"),
    ("SELECT path FROM blame HAVING total(line_no) > 1", "HAVING clause on a non-aggregate query"),
    # Window functions without OVER.
    ("SELECT row_number() FROM blame", "misuse of window function row_number()"),
    ("SELECT path FROM blame LIMIT row_number()", "misuse of window function row_number()"),
    ("SELECT sum(row_number()) FROM blame", "misuse of window function row_number()"),
    ("SELECT lag(line_no) FROM blame", "misuse of window function lag()"),
    ("SELECT path FROM blame WHERE ntile(2) > 1", "misuse of window function ntile()"),
    ("SELECT Row_Number() FROM blame", "misuse of window function Row_Number()"),
    ("SELECT row_number(1) FROM blame", "wrong number of arguments to function row_number()"),
]

# Accepted by SQLite, rejected by historian as an unsupported built-in.
_UNSUPPORTED_CASES = [
    ("SELECT abs(path) FROM blame", "abs"),
    ("SELECT path FROM blame LIMIT abs(2)", "abs"),
    ("SELECT path FROM blame LIMIT 1 OFFSET abs(2)", "abs"),
    ("SELECT path FROM blame ORDER BY abs(line_no)", "abs"),
    ("SELECT path FROM blame WHERE abs(line_no) > 1", "abs"),
    ("SELECT path FROM blame GROUP BY abs(line_no)", "abs"),
    ("SELECT sum(abs(line_no)) FROM blame", "abs"),
    ("SELECT abs(sum(line_no)) FROM blame", "abs"),
    ("SELECT coalesce(path, 'x') FROM blame", "coalesce"),
    ("SELECT ABS(line_no) FROM blame", "ABS"),
    ('SELECT "abs"(line_no) FROM blame', "abs"),
    ("SELECT max(line_no, 1) FROM blame", "max"),
    ("SELECT max(1, 2, 3, 4, 5, 6, 7, 8, 9, 10) FROM blame", "max"),
    ("SELECT min(line_no, 1) FROM blame", "min"),
    ("SELECT max(DISTINCT line_no, 1) FROM blame", "max"),
    ("SELECT path FROM blame WHERE max(line_no, 1) > 1", "max"),
    ("SELECT path FROM blame LIMIT max(1, 2)", "max"),
    ("SELECT path FROM blame GROUP BY path ORDER BY max(line_no, 1)", "max"),
    ("SELECT total(line_no) FROM blame", "total"),
    ("SELECT group_concat(path) FROM blame", "group_concat"),
    ("SELECT path, total(line_no) FROM blame", "total"),
    ("SELECT path, count(*) FROM blame GROUP BY path HAVING total(line_no) > 1", "total"),
    ("SELECT total(line_no) FROM blame HAVING total(line_no) > 1", "total"),
    ("SELECT path FROM blame GROUP BY path ORDER BY total(line_no)", "total"),
    # An unsupported built-in comes before historian's own rejections.
    ("SELECT path, abs(line_no), count(*) FROM blame", "abs"),
    ("SELECT DISTINCT path FROM blame ORDER BY abs(line_no)", "abs"),
    ("SELECT abs(path) FROM blame LIMIT 0", "abs"),
    ("SELECT abs(path) FROM blame WHERE 0", "abs"),
    ("SELECT path FROM blame WHERE 0 LIMIT abs(1)", "abs"),
    # The first in resolution order is named.
    ("SELECT path FROM blame WHERE abs(line_no) > 1 LIMIT length('ab')", "length"),
    ("SELECT length(path), abs(line_no) FROM blame", "length"),
    ("SELECT path FROM blame WHERE length(path) > abs(line_no)", "length"),
    ("SELECT count(*) FROM blame GROUP BY path HAVING abs(count(*)) > 1 ORDER BY length(path)", "abs"),
    ("SELECT path FROM blame WHERE abs(line_no) > 1 ORDER BY length(path)", "abs"),
    ("SELECT path FROM blame ORDER BY length(path) GROUP BY abs(line_no)", None),
]
_UNSUPPORTED_CASES = [case for case in _UNSUPPORTED_CASES if case[1] is not None]


def _kind_matches(message: str, expected: str) -> bool:
    if expected == "misuse":
        return _MISUSE.fullmatch(message) is not None
    if expected.startswith("HAVING clause"):
        return _HAVING.fullmatch(message) is not None
    return message == expected


@pytest.mark.parametrize(("query", "expected"), _ERR)
def test_sqlite_error_for_a_call(empty_conn, query, expected):
    oracle = _oracle(empty_conn, query)
    assert oracle is not None and _kind_matches(oracle, expected), f"{query}: the oracle now says {oracle}"
    problem = _compare(empty_conn, query)
    assert problem is None, problem


@pytest.mark.parametrize(("query", "written"), _UNSUPPORTED_CASES)
def test_accepted_call_is_an_unsupported_builtin(empty_conn, query, written):
    assert _oracle(empty_conn, query) is None, "the oracle now rejects it"
    error = _historian(query)
    assert _is_unsupported(error, written), f"{query}: {error!r}"
    assert "no such function" not in str(error)


def test_the_unsupported_error_is_positioned_at_the_call():
    error = _historian("SELECT path, abs(path) FROM blame")
    assert _is_unsupported(error, "abs")
    assert error.position.column == len("SELECT path, ") + 1


def test_an_unsupported_builtin_does_not_overwrite_the_walk(empty_conn):
    """The unsupported call is not recorded in the walk, so the last
    error the walk records is still the one reported."""
    for query in (
        "SELECT abs(path), ghost FROM blame",
        "SELECT abs(path) + ghost FROM blame",
        "SELECT max(line_no, 1) + nofn(1) FROM blame",
        "SELECT nofn(1) + max(line_no, 1) FROM blame",
    ):
        assert _compare(empty_conn, query) is None


def test_unsupported_builtin_precedes_historians_own_rejections():
    """Bare column, `SELECT DISTINCT ... ORDER BY`, literal-only LIMIT:
    all historian's own, all after an unsupported built-in."""
    for query in (
        "SELECT path, count(*), abs(line_no) FROM blame",
        "SELECT DISTINCT path FROM blame ORDER BY line_no, abs(line_no)",
        "SELECT abs(line_no) FROM blame LIMIT 1 + 1",
        "SELECT path FROM blame LIMIT 1 + 1 OFFSET abs(1)",
    ):
        error = _historian(query)
        assert error is not None and "is a SQLite built-in function" in str(error), query


def test_a_scalar_max_is_not_an_aggregate_anywhere(empty_conn):
    # Not a misuse in WHERE, not an aggregate query: a bare column beside
    # it is fine for SQLite, and `HAVING` on it is `HAVING` on a plain query.
    assert _oracle(empty_conn, "SELECT path, max(line_no, 1) FROM blame WHERE max(line_no, 1) > 1") is None
    assert _is_unsupported(_historian("SELECT path, max(line_no, 1) FROM blame WHERE max(line_no, 1) > 1"), "max")
    problem = _compare(empty_conn, "SELECT path FROM blame HAVING max(line_no, 1) > 1")
    assert problem is None, problem
    assert "HAVING" in str(_historian("SELECT path FROM blame HAVING max(line_no, 1) > 1"))


def test_total_is_an_aggregate_for_the_aggregate_query_test(empty_conn):
    assert _oracle(empty_conn, "SELECT total(line_no) FROM blame HAVING total(line_no) > 1") is None
    assert _is_unsupported(_historian("SELECT total(line_no) FROM blame HAVING total(line_no) > 1"), "total")
    problem = _compare(empty_conn, "SELECT path FROM blame HAVING total(line_no) > 1")
    assert problem is None, problem


def test_the_five_aggregates_still_run():
    for query in (
        "SELECT count(*) FROM blame",
        "SELECT count() FROM blame",
        "SELECT sum(line_no), avg(line_no), min(line_no), max(line_no) FROM blame",
        "SELECT COUNT(path) FROM blame GROUP BY path HAVING MAX(line_no) > 1",
    ):
        assert _historian(query) is None, query


# --- The conformance sweep ---------------------------------------------------

_POOL = ("path", "line_no", "1", "'x'", "2", "line_no", "3", "4", "5", "6")

_SHAPES = (
    'SELECT {call} + ghost FROM blame',
    'SELECT {call} FROM blame',
    'SELECT path FROM blame LIMIT {call}',
    'SELECT path FROM blame WHERE {call} > 1',
)


def _oracle_names() -> list[str]:
    """Every function name the pinned SQLite lists, but the two it will
    not run without authorisation. Taken from the oracle, not from the
    table under test."""
    conn = sqlite3.connect(":memory:")
    names = [row[0] for row in conn.execute("SELECT DISTINCT name FROM pragma_function_list ORDER BY name")]
    conn.close()
    return [name for name in names if name not in ("load_extension", "fts3_tokenizer")]


#: The argument lists swept: 0 to 7 arguments, and `*`. No built-in
#: wants a minimum above seven (`geopoly_xform` wants seven;
#: `test_sqlite_functions.py` checks the table).
_ARGUMENT_LISTS = [", ".join(_POOL[:count]) for count in range(8)] + ["*"]


def _sweep_cases(name: str) -> list[tuple[str, str, bool]]:
    cases = []
    for written in (name, name.upper()):
        for arguments in _ARGUMENT_LISTS:
            count = 0 if arguments == "*" else len(arguments.split(", ")) if arguments else 0
            implemented = ascii_fold(written) in _IMPLEMENTED and count in _IMPLEMENTED[ascii_fold(written)]
            for shape in _SHAPES:
                query = shape.format(call=f'"{written}"({arguments})')
                cases.append((query, written, implemented))
    return cases


_NAMES = _oracle_names()


def test_the_sweep_size():
    assert len(_NAMES) == 164
    assert sum(len(_sweep_cases(name)) for name in _NAMES) == 164 * 2 * 9 * 4


@pytest.mark.parametrize("name", _NAMES)
def test_every_function_name_as_sqlite_judges_it(empty_conn, name):
    problems = []
    cases = _sweep_cases(name)
    for query, written, implemented in cases:
        problem = _compare(empty_conn, query, written, implemented)
        if problem is not None:
            problems.append(problem)
    assert not problems, f"{len(problems)} of {len(cases)} cases differ:\n" + "\n".join(problems[:8])


# --- No rows, and the command line ---------------------------------------------


def test_rejected_at_bind_time_whatever_the_data(tmp_path, capsys):
    """An empty repository: the rejection is at bind time, never at the
    first row, and `--explain` of the query is the same error."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for extra in ((), ("--explain",)):
        code = cli.main(["-C", str(tmp_path), *extra, "SELECT abs(path) FROM blame LIMIT 0"])
        captured = capsys.readouterr()
        assert code == 1
        assert "abs() is a SQLite built-in function that historian does not implement" in captured.err
        assert "no such function" not in captured.err


def test_cli_exits_1_for_an_unsupported_builtin(tiny_repo, capsys):
    for query in (
        "SELECT abs(path) FROM blame",
        "SELECT path FROM blame LIMIT abs(2)",
        "SELECT max(line_no, 1) FROM blame",
        "SELECT total(line_no) FROM blame",
    ):
        assert cli.main(["-C", str(tiny_repo), query]) == 1
        err = capsys.readouterr().err
        assert "is a SQLite built-in function that historian does not implement" in err, query
        assert "_docs/spec.md §1" in err


def test_cli_reports_sqlites_error_not_the_builtin(tiny_repo, capsys):
    assert cli.main(["-C", str(tiny_repo), "SELECT abs(path), ghost FROM blame"]) == 1
    err = capsys.readouterr().err
    assert "no such column: ghost" in err
    assert "built-in" not in err


# --- A late aggregate misuse and an unsupported call in one query -----------------
#
# Both are raised after the walk (step 9), and SQLite's misuse comes
# first: it is an error SQLite raises, the unsupported call is one it
# accepts. Each query is measured on the oracle (misuse), then must
# surface as the misuse from historian, whichever of the two the walk
# met first. Swapping the two checks in `_step9_late_errors` fails these.

_LATE_MISUSE_WITH_UNSUPPORTED = [
    ("SELECT count(*) FROM blame WHERE count(*) > 0 AND abs(1) > 0", "count"),
    ("SELECT count(*) FROM blame WHERE abs(1) > 0 AND count(*) > 0", "count"),
    ("SELECT abs(1) FROM blame ORDER BY sum(line_no)", "sum"),
    ("SELECT abs(1), path FROM blame ORDER BY sum(line_no)", "sum"),
    ("SELECT path, abs(1) FROM blame ORDER BY sum(line_no)", "sum"),
    ("SELECT count(*) FROM blame WHERE count(*) > 0 AND abs(1) > 0 GROUP BY path LIMIT 1", "count"),
    ("SELECT count(*) FROM blame WHERE abs(1) > 0 AND count(*) > 0 GROUP BY path LIMIT abs(1)", "count"),
]


@pytest.mark.parametrize(("query", "aggregate"), _LATE_MISUSE_WITH_UNSUPPORTED)
def test_late_misuse_is_raised_before_an_unsupported_call(empty_conn, query, aggregate):
    oracle = _oracle(empty_conn, query)
    assert oracle == f"misuse of aggregate: {aggregate}()", f"{query}: the oracle now says {oracle}"
    error = _historian(query)
    assert error is not None, query
    assert _MISUSE.fullmatch(str(error)), f"{query}: historian says {error}"
    assert "built-in" not in str(error)
    assert _compare(empty_conn, query) is None


@pytest.mark.parametrize(("query", "aggregate"), _LATE_MISUSE_WITH_UNSUPPORTED)
def test_cli_reports_the_late_misuse_not_the_unsupported_call(tiny_repo, capsys, query, aggregate):
    assert cli.main(["-C", str(tiny_repo), query]) == 1
    err = capsys.readouterr().err
    assert f"misuse of aggregate function {aggregate}()" in err, query
    assert "built-in" not in err
