"""`likelihood(x, p)`'s second argument, checked at prepare time (issue
#204, spec §3 "Errors", `_docs/decisions.md` 2026-12-31).

SQLite rejects a `p` that is not a REAL literal token with value at most
1.0 with `second argument to likelihood() must be a constant between 0.0
and 1.0`, as one more recorded error of the walk, in a wrong argument
count's slot. Every statement is decided at bind time, so the SQLite
side is an empty `blame`, asked through `EXPLAIN`; nothing is run and no
git is reached.

Three parts: the hand-written table of "The rule", the generated sweep
(26 clause shapes x second errors, and every other error of the walk in
both orders and nesting positions), and the command line.

Waiting on other issues, not skipped silently: `likelihood(x, 1e0)` and
`0x1` and `0.5_0` are parse errors in historian (#6, #70), so they are
asserted to be parse errors below and join the table when those land.
"""

from __future__ import annotations

import sqlite3
import subprocess

import pytest

from historian import cli
from historian.sql.lexer import LexError, tokenize
from historian.sql.parser import ParseError, parse
from historian.tables.blame import BLAME_SCHEMA

from differential.conftest import create_table_sql
from differential.test_builtin_functions import _compare, _historian, _is_unsupported, _oracle

MESSAGE = "second argument to {name}() must be a constant between 0.0 and 1.0"


@pytest.fixture(scope="module")
def empty_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(create_table_sql("blame", BLAME_SCHEMA))
    yield conn
    conn.close()


def _check(conn, query: str, expected: str | None) -> None:
    """The oracle says *expected* (`None`: accepts), and historian
    agrees: the same message, or the unsupported-built-in error."""
    assert _oracle(conn, query) == expected, f"the oracle now says otherwise: {query}"
    problem = _compare(conn, query, "likelihood")
    assert problem is None, problem
    if expected is None:
        assert _is_unsupported(_historian(query), "likelihood"), query
    else:
        assert str(_historian(query)) == expected, query


# --- The rule ----------------------------------------------------------------

_REJECTED_P = [
    "0", "1", "2", "-1", "99999999999999999999", "-0.5", "-0.0", "+0.5", "(+0.5)", "(-0.5)",
    "'0.5'", "'2'", "'abc'", "'nan'", "''", "NULL", "TRUE", "FALSE", "line_no", "count(*)",
    "0.25 + 0.25", "1 - 1", "0.5 * 4", "0.5 + 0", "1/0", "abs(0.5)", "NOT 1", "1 = 1", "3 IN (1,2)",
    "1.5", "2.0", "1.0000000000000002", "100.", "9.9", "((2.0))",
    "path",
]
_ACCEPTED_P = [
    "0.0", "0.", ".5", "00.5", "1.0", "1.", "0.5", "(0.5)", "((0.5))", "1.0000000000000001",
    "1.00000000000000011102230246251566", "0.0000", ".0", "0.99999999999999999999",
]


@pytest.mark.parametrize("p", _REJECTED_P)
def test_a_second_argument_that_is_not_a_small_real_token_is_the_error(empty_conn, p):
    _check(empty_conn, f"SELECT likelihood(line_no, {p}) FROM blame", MESSAGE.format(name="likelihood"))


@pytest.mark.parametrize("p", _ACCEPTED_P)
def test_a_real_token_at_most_one_is_an_ordinary_unsupported_builtin(empty_conn, p):
    _check(empty_conn, f"SELECT likelihood(line_no, {p}) FROM blame", None)


@pytest.mark.parametrize("spelling", ["likelihood", "LIKELIHOOD", "LikeLihood"])
@pytest.mark.parametrize("quoted", [False, True])
def test_the_name_is_reported_in_the_spelling_written(empty_conn, spelling, quoted):
    call = f'"{spelling}"' if quoted else spelling
    _check(empty_conn, f"SELECT {call}(line_no, 2) FROM blame", MESSAGE.format(name=spelling))
    assert _is_unsupported(_historian(f"SELECT {call}(line_no, 0.5) FROM blame"), spelling)


@pytest.mark.parametrize(
    "call",
    ["likelihood(line_no)", "likelihood(line_no, 2, 3)", "likelihood()", "likelihood(*)", "likely(line_no, 2)",
     "unlikely(line_no, 0.5)", "likely()", "LIKELIHOOD(1)"],
)
def test_arity_comes_first(empty_conn, call):
    query = f"SELECT {call} FROM blame"
    oracle = _oracle(empty_conn, query)
    assert oracle is not None and oracle.startswith("wrong number of arguments to function ")
    assert _compare(empty_conn, query) is None
    assert str(_historian(query)) == oracle


@pytest.mark.parametrize("call", ["likely(line_no)", "unlikely(line_no)", "likely(2)", "unlikely(NULL)"])
def test_likely_and_unlikely_have_no_such_check(empty_conn, call):
    name = call.split("(")[0]
    assert _oracle(empty_conn, f"SELECT {call} FROM blame") is None
    assert _is_unsupported(_historian(f"SELECT {call} FROM blame"), name)


@pytest.mark.parametrize("first", ["NULL", "ghost_not", "line_no", "'x'", "1", "-1.5"])
def test_the_first_argument_is_never_checked(empty_conn, first):
    query = f"SELECT likelihood({first}, 0.5) FROM blame"
    if first == "ghost_not":
        assert str(_historian(query)) == "no such column: ghost_not"
        return
    assert _oracle(empty_conn, query) is None
    assert _is_unsupported(_historian(query), "likelihood")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("SELECT likelihood(line_no, ghost) FROM blame", "no such column: ghost"),
        ("SELECT likelihood(ghost, 2) FROM blame", "no such column: ghost"),
        ("SELECT likelihood(nofn(1), 2) FROM blame", "no such function: nofn"),
        ("SELECT likelihood(line_no, nofn(1)) FROM blame", "no such function: nofn"),
        ("SELECT likelihood(abs(1, 2), 2) FROM blame", "wrong number of arguments to function abs()"),
        ("SELECT likelihood(likelihood(line_no, 2), 0.5) FROM blame", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(likelihood(line_no, 0.5), 2) FROM blame", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2), ghost FROM blame", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2), abs(1,2) FROM blame", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2) + ghost FROM blame", "no such column: ghost"),
        ("SELECT likelihood(line_no, 2) + abs(1,2) FROM blame", "wrong number of arguments to function abs()"),
        ("SELECT likelihood(line_no, 2) + nofn(1) FROM blame", "no such function: nofn"),
        ("SELECT abs(1,2) + likelihood(line_no, 2) FROM blame", MESSAGE.format(name="likelihood")),
        ("SELECT nofn(1) + likelihood(line_no, 2) FROM blame", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2) FROM blame WHERE ghost", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2) FROM blame ORDER BY ghost", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2) FROM blame ORDER BY 99", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2) FROM blame GROUP BY 99", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2) FROM blame HAVING 1", MESSAGE.format(name="likelihood")),
        ("SELECT likelihood(line_no, 2) FROM blame LIMIT ghost", "no such column: ghost"),
        ("SELECT likelihood(line_no, 2) FROM blame LIMIT 1 OFFSET ghost", "no such column: ghost"),
        ("SELECT line_no FROM blame WHERE likelihood(line_no, 2) AND likelihood(line_no, 3)", MESSAGE.format(name="likelihood")),
        ("SELECT line_no FROM blame ORDER BY likelihood(line_no, 2), ghost", MESSAGE.format(name="likelihood")),
    ],
)
def test_the_slot_of_the_walk(empty_conn, query, expected):
    _check(empty_conn, query, expected)


def test_a_valid_call_in_where_is_unsupported_not_pushed_down(empty_conn):
    query = "SELECT path FROM blame WHERE likelihood(line_no, 0.5) > 1"
    assert _oracle(empty_conn, query) is None
    assert _is_unsupported(_historian(query), "likelihood")


@pytest.mark.parametrize("p", ["1e0", "0x1", "0.5_0"])
def test_waiting_on_the_lexer_issues_6_and_70(p):
    """Parse errors in historian today, accepted or rejected by SQLite as
    a numeric token. When #6 (exponents, hex) and #70 (separators) land
    these move into the tables above and this test fails to remind us."""
    with pytest.raises((LexError, ParseError)):
        parse(tokenize(f"SELECT likelihood(line_no, {p}) FROM blame"))


# --- The sweep ---------------------------------------------------------------

_SHAPES = [
    "SELECT {c} FROM blame",
    "SELECT {c}, ghost FROM blame",
    "SELECT ghost, {c} FROM blame",
    "SELECT {c} + ghost FROM blame",
    "SELECT ghost + {c} FROM blame",
    "SELECT {c} + abs(1, 2) FROM blame",
    "SELECT abs(1, 2) + {c} FROM blame",
    "SELECT {c}, abs(1, 2) FROM blame",
    "SELECT {c} + nofn(1) FROM blame",
    "SELECT nofn(1) + {c} FROM blame",
    "SELECT path FROM blame WHERE {c}",
    "SELECT path FROM blame WHERE {c} AND ghost",
    "SELECT path FROM blame WHERE ghost AND {c}",
    "SELECT path FROM blame GROUP BY {c}",
    "SELECT path FROM blame GROUP BY {c}, ghost",
    "SELECT path FROM blame GROUP BY path HAVING {c}",
    "SELECT path FROM blame ORDER BY {c}",
    "SELECT path FROM blame ORDER BY {c}, ghost",
    "SELECT path FROM blame ORDER BY ghost, {c}",
    "SELECT path FROM blame LIMIT {c}",
    "SELECT path FROM blame LIMIT 1 OFFSET {c}",
    "SELECT DISTINCT {c} FROM blame ORDER BY ghost",
    "SELECT sum({c}) FROM blame",
    "SELECT count(*) FROM blame HAVING sum({c}) > 1",
    "SELECT {c} FROM blame WHERE ghost",
    "SELECT path FROM blame WHERE {c} ORDER BY 99",
]
_SECOND_ERRORS = ["2", "1", "-0.5", "'0.5'", "NULL", "line_no", "0.25 + 0.25", "1.5"]


def test_the_sweep_has_the_measured_size():
    assert len(_SHAPES) == 26
    assert len(_SECOND_ERRORS) == 8


@pytest.mark.parametrize("p", _SECOND_ERRORS + ["0.5", "1.0"])
@pytest.mark.parametrize("shape", _SHAPES)
def test_every_clause_shape_matches_the_oracle(empty_conn, shape, p):
    if p in ("0.5", "1.0") and "99" in shape:
        pytest.skip("a valid p leaves SQLite's own ORDER BY range error, which _compare does not classify")
    query = shape.format(c=f"likelihood(line_no, {p})")
    assert _compare(empty_conn, query, "likelihood") is None, query


@pytest.mark.parametrize("p", _SECOND_ERRORS)
@pytest.mark.parametrize("shape", _SHAPES)
def test_the_slot_equals_a_wrong_count_calls(empty_conn, shape, p):
    """Internal consistency: the same shape with `ifnull(1)` in the
    call's place gives the same winner, the name apart."""
    if p == "line_no" and "LIMIT" in shape:
        pytest.skip("a column in LIMIT is its own error, which a constant count error does not have")
    likelihood = shape.format(c=f"likelihood(1.5, {p})")
    wrong_count = shape.format(c="ifnull(1)")
    got = str(_historian(likelihood)).replace(MESSAGE.format(name="likelihood"), "<slot>")
    base = str(_historian(wrong_count)).replace("wrong number of arguments to function ifnull()", "<slot>")
    assert got == base, likelihood


_CLAUSES = [
    "SELECT {x} FROM blame",
    "SELECT path FROM blame WHERE {x}",
    "SELECT path FROM blame GROUP BY {x}",
    "SELECT path FROM blame GROUP BY path HAVING {x}",
    "SELECT path FROM blame ORDER BY {x}",
    "SELECT path FROM blame LIMIT {x}",
    "SELECT path FROM blame LIMIT 1 OFFSET {x}",
    "SELECT DISTINCT {x} FROM blame",
    "SELECT sum({x}) FROM blame",
    "SELECT count(*) FROM blame GROUP BY path HAVING {x} > 1",
]
_OTHERS = ["ghost", "nofn(1)", "abs(1, 2, 3)", "row_number()", "sum(sum(1))", "count(1, 2)", "likelihood(line_no, 3)"]
_COMBINATIONS = [
    "{L} + {O}",
    "{O} + {L}",
    "ifnull({L}, {O})",
    "ifnull({O}, {L})",
    "ifnull(abs({L}), {O})",
    "ifnull(abs({O}), {L})",
]


@pytest.mark.parametrize("combination", _COMBINATIONS)
@pytest.mark.parametrize("other", _OTHERS)
@pytest.mark.parametrize("clause", _CLAUSES)
def test_the_likelihood_error_against_every_other_error(empty_conn, clause, other, combination):
    for p in ("2", "0.5"):
        expression = combination.format(L=f"likelihood(line_no, {p})", O=other)
        query = clause.format(x=expression)
        assert _compare(empty_conn, query, "likelihood") is None, query


# --- No git ------------------------------------------------------------------


def test_rejected_at_bind_time_before_any_git(tmp_path, capsys, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for extra in ((), ("--explain",)):
        code = cli.main(["-C", str(tmp_path), *extra, "SELECT likelihood(line_no, 2) FROM blame"])
        captured = capsys.readouterr()
        assert code == 1
        assert MESSAGE.format(name="likelihood") in captured.err
        assert "built-in" not in captured.err


def test_a_valid_call_is_unsupported_at_the_cli(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    code = cli.main(["-C", str(tmp_path), "SELECT path FROM blame WHERE likelihood(line_no, 0.5) > 1"])
    assert code == 1
    assert "likelihood() is a SQLite built-in function that historian does not implement" in capsys.readouterr().err
