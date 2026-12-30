"""Constant propagation in `WHERE` with expression constants and repeated
passes, against SQLite (issue #179, spec §3 "Constant propagation in
`WHERE`"; #142 is the literal form, `test_where_propagation.py`).

SQLite takes any column-free expression as the constant of a source
(`line_no = 2 + 3`), and repeats the rewrite on its own result until a
pass changes nothing, so a term that became `column = constant` is a
source for the next pass. Only an error is observable (the rewrite never
changes which rows pass), and `ESCAPE expression must be a single
character` is the one runtime error there is.

`ERR`, `ERRA`, `ERRE` are `LIKE 'a' ESCAPE 'ab'` over `path`,
`author_name` and `author_email`; `CONSTERR` is the column-free
`('a' LIKE 'a' ESCAPE 'ab')`. A guard such as `NOT (line_no = 7 AND
ERRA)` raises per row only once `line_no` has become `7` (no row of
`tiny` has `line_no` 7; its `line_no` is 1 or 2, so a guard on 1 or 2
raises anyway and proves nothing). `tiny`'s `blame` rows are
`feature/thing.py` 1, `src/utils.py` 1 and `src/utils.py` 2.

Every case pins SQLite's own outcome over `tiny` first (`ERROR`, a list
of rows, or `ROWS` for "some rows, no error") and then checks
historian's against it: in memory with no capabilities (a literal
`path` source is pushed by the real `BlameScan` and hides the error,
#172) with the optimizer on and off, once more through the real
pipeline when the query has no `path = literal`, and over an empty
table (where the two engines must simply agree; a few cases pin the
empty outcome too). The expectations of the pass-1 and second-pass
shapes were measured on the pinned oracle (Python `sqlite3` 3.50.4) on
current `main`, where historian returned no rows for every raising one.

Out of scope here: the contradiction family (pinned in
`test_contradiction_folding.py`, #180), which conjuncts are
sources after SQLite's parse-time `AND 0` / `IN ()` folds (pinned in
`test_fold_propagation.py`, #191), and folding a constant expression
to a literal for the scan (#199).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from historian.catalog import SCAN_FACTORIES, SCHEMAS
from historian.exec.expression import EvalError
from historian.plan.planner import plan
from historian.schema import Column, ColumnType, Row, Schema
from historian.sql.binder import bind
from historian.sql.lexer import tokenize
from historian.sql.parser import parse
from historian.tables.blame import BLAME_SCHEMA, BlameScan

from differential.conftest import (
    assert_rows_match,
    create_table_sql,
    load_unfiltered,
    scan_all_rows,
)
from historian.plan.optimizer import optimize

ESCAPE_MESSAGE = "ESCAPE expression must be a single character"
ERROR = "error"
#: "SQLite returns rows (possibly none) and does not raise".
ROWS = "rows"

ERR = "path LIKE 'a' ESCAPE 'ab'"
ERRA = "author_name LIKE 'a' ESCAPE 'ab'"
ERRE = "author_email LIKE 'a' ESCAPE 'ab'"
CONSTERR = "('a' LIKE 'a' ESCAPE 'ab')"
S = "SELECT path FROM blame WHERE"
ALL_ROWS = [("feature/thing.py",), ("src/utils.py",), ("src/utils.py",)]


# --- The harness --------------------------------------------------------------


def _sqlite_outcome(conn: sqlite3.Connection, query: str):
    try:
        return conn.execute(query).fetchall()
    except sqlite3.OperationalError as error:
        assert str(error) == ESCAPE_MESSAGE, f"oracle raised something else: {error}\n  {query}"
        return ERROR


def _historian_outcome(query: str, repo: Path, tables, *, optimized: bool):
    """`ERROR` when historian raises the `ESCAPE` error, else the rows."""
    stmt = parse(tokenize(query))
    try:
        tree = plan(bind(stmt, catalog=SCHEMAS), repo, tables=tables)
        if optimized:
            tree = optimize(tree)
        return list(tree.rows())
    except EvalError as error:
        assert str(error) == ESCAPE_MESSAGE, f"historian raised something else: {error}\n  {query}"
        return ERROR


def _agree(query: str, sqlite_outcome, historian_outcome, label: str) -> None:
    if sqlite_outcome == ERROR or historian_outcome == ERROR:
        assert historian_outcome == sqlite_outcome, f"{label}: sqlite {_show(sqlite_outcome)}, historian {_show(historian_outcome)}\n  {query}"
        return
    assert_rows_match(sqlite_outcome, historian_outcome)


def _show(outcome) -> str:
    return "raised" if outcome == ERROR else f"returned {outcome!r}"


class _CachedBlame:
    """`tiny`'s unfiltered rows from memory, no capabilities: nothing is
    pushed, so a `path = constant` source cannot hide an error (#172)."""

    schema = BLAME_SCHEMA
    rows: list[Row] = []

    def __init__(self, repo) -> None:
        pass

    def capabilities(self) -> set[str]:
        return set()

    def scan(self, pushed: Sequence[object] = ()) -> Iterator[Row]:
        assert not pushed
        yield from self.rows


@dataclass
class Env:
    repo: Path
    conn: sqlite3.Connection
    empty_conn: sqlite3.Connection
    cached: dict
    empty: dict


@pytest.fixture(scope="module")
def env(tiny_repo):
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    empty_conn = sqlite3.connect(":memory:")
    empty_conn.execute(create_table_sql("blame", BLAME_SCHEMA))
    rows = scan_all_rows(BlameScan, tiny_repo)

    class _Tiny(_CachedBlame):
        pass

    _Tiny.rows = rows

    class _Empty(_CachedBlame):
        pass

    yield Env(tiny_repo, conn, empty_conn, {"blame": _Tiny}, {"blame": _Empty})
    conn.close()
    empty_conn.close()


_PUSHES_PATH = re.compile(r"\bpath\s*(=|IN\b)|=\s*path\b|\bpath\s+LIKE\s+'[^']*'(\s+AND|\s*$)")


def check(env: Env, query: str, expected, *, empty=None) -> None:
    """SQLite's outcome over `tiny` is *expected*; historian's agrees
    with it in memory (optimizer on and off) and, when no `path = literal`
    could be pushed, through the real pipeline; over an empty table the
    two engines agree, and equal *empty* when it is given."""
    oracle = _sqlite_outcome(env.conn, query)
    if expected == ROWS:
        assert oracle != ERROR, f"the oracle no longer returns rows\n  {query}"
    else:
        assert oracle == expected, f"the oracle no longer gives the pinned outcome\n  {query}"
    for optimized in (True, False):
        got = _historian_outcome(query, env.repo, env.cached, optimized=optimized)
        _agree(query, oracle, got, f"in memory, optimizer {'on' if optimized else 'off'}")
    if _PUSHES_PATH.search(query) is None:
        got = _historian_outcome(query, env.repo, SCAN_FACTORIES, optimized=True)
        _agree(query, oracle, got, "real pipeline")
    empty_oracle = _sqlite_outcome(env.empty_conn, query)
    if empty is not None:
        assert empty_oracle == empty, f"the oracle's empty-table outcome changed\n  {query}"
    for optimized in (True, False):
        got = _historian_outcome(query, env.repo, env.empty, optimized=optimized)
        _agree(query, empty_oracle, got, f"empty table, optimizer {'on' if optimized else 'off'}")


def guard(column: str, value: str, err: str = ERRA) -> str:
    return f"NOT ({column} = {value} AND {err})"


G7 = guard("line_no", "7")


def _hguard(column: str, text: str, err: str = ERRA) -> str:
    """Guard on the column's text, `||` showing the converted value."""
    return f"NOT ({column} || 'x' = '{text}x' AND {err})"


# --- Pass 1: a source's constant is any column-free expression ---------------

PASS1_CONSTANTS = [
    "3 + 4", "7 + 0", "7 * 1", "10 - 3", "14 / 2", "17 % 10", "(3 + 4)", "3.5 * 2",
    "'7' + 0", "'7' || ''", "' ' || '7'", "'3.5' + 3.5", "(1 < 2) + 6",
    "(1 AND 1) + 6", "6 + (3 BETWEEN 1 AND 5)", "6 + ('a' LIKE 'A')",
    "6 + (1 IS 1)", "6 + (2 IN (2, 3))", "(1 OR 0) + 6",
]


@pytest.mark.parametrize("constant", PASS1_CONSTANTS)
def test_pass_one_a_constant_expression_is_a_source(env, constant):
    check(env, f"{S} {G7} AND line_no = {constant}", ERROR)


@pytest.mark.parametrize("constant", PASS1_CONSTANTS[:8])
def test_pass_one_the_constant_on_the_left(env, constant):
    check(env, f"{S} {G7} AND {constant} = line_no", ERROR)


SIDE_FORMS = [
    "(3 + 4) = (line_no)",
    "+(3 + 4) = line_no",
    "line_no IN (3 + 4)",
    "line_no IN (+7)",
    "line_no IN ((7))",
    "line_no IN ((3 + 4))",
    "(line_no) = 3 + 4",
    "((line_no = 3 + 4))",
    "blame.line_no = 3 + 4",
]


@pytest.mark.parametrize("form", SIDE_FORMS)
def test_pass_one_source_forms(env, form):
    check(env, f"{S} {G7} AND {form}", ERROR)


#: Unary chains over text and `NULL` are sources too (#142 listed them as
#: not); the guard value is the chain's value.
UNARY_CHAINS = [
    ("-'5'", "-5"),
    ("+'5'", "5"),
    ("- -'5'", "5"),
    ("-NULL", "NULL"),
    ("+NULL", "NULL"),
    ("7 + NULL", "NULL"),
    ("1 / 0", "NULL"),
]


@pytest.mark.parametrize("constant, value", UNARY_CHAINS)
def test_pass_one_unary_text_and_null_chains(env, constant, value):
    query = f"{S} NOT (line_no = {value} AND {ERRA}) AND line_no = {constant}"
    if value == "NULL":
        query = f"{S} NOT (line_no IS NULL AND {ERRA}) AND line_no = {constant}"
    check(env, query, ERROR)


def test_pass_one_text_and_path_columns(env):
    check(env, f"{S} NOT (line = '7' AND {ERRA}) AND line = 3 + 4", ERROR)
    check(env, f"{S} NOT (path = 'zzz' AND {ERRA}) AND path = 'zz' || 'z'", ERROR)
    check(env, f"{S} NOT (path = 'zzz' AND {ERRA}) AND 'zz' || 'z' = path", ERROR)
    check(env, f"{S} NOT (path = 'zzz' AND {ERRA}) AND path IN ('zz' || 'z')", ERROR)


# --- Not sources: the rewrite does not happen, nothing raises ---------------------

NOT_SOURCES = [
    "line_no IS 3 + 4",
    "line_no BETWEEN 3 + 4 AND 3 + 4",
    "line_no >= 3 + 4 AND line_no <= 3 + 4",
    "line_no NOT IN (3 + 4)",
    "line_no IN (7, 7)",
    "line_no IN (3 + 4, 3 + 4)",
    "+line_no = 3 + 4",
    "3 + 4 = +line_no",
    "line_no + 0 = 3 + 4",
    "line_no = line_no + 7",
    "(line_no = 3 + 4 OR line_no = 3 + 4)",
    "NOT (line_no = 3 + 4)",
    "line_no <> 3 + 4",
    "line_no = 3 + 4 OR line_no = 8",
]


@pytest.mark.parametrize("term", NOT_SOURCES)
def test_not_a_source_returns_rows_without_error(env, term):
    check(env, f"{S} {G7} AND {term}", ROWS)


# --- The constant is converted by the column's affinity -----------------------------

AFFINITY_CASES = [
    (f"{S} {_hguard('line_no', '7')} AND line_no = 7.0 * 1", ERROR),
    (f"{S} {_hguard('line_no', '7')} AND line_no = 3.5 + 3.5", ERROR),
    (f"{S} {_hguard('line_no', '7')} AND line_no = '3.5' + 3.5", ERROR),
    (f"{S} {_hguard('line_no', '7')} AND line_no = '7' || ''", ERROR),
    (f"{S} {_hguard('line_no', '7')} AND line_no = '0' || '7'", ERROR),
    (f"{S} {_hguard('line_no', '7')} AND line_no = ' ' || '7'", ERROR),
    # The result stays text, and a guard that is not the converted value.
    (f"{S} {_hguard('line_no', 'x7')} AND line_no = 'x' || '7'", ERROR),
    (f"{S} {_hguard('line_no', '7')} AND line_no = 'x' || '7'", []),
    (f"{S} {_hguard('line_no', '07')} AND line_no = '0' || '7'", []),
    (f"{S} {_hguard('line_no', '7.0')} AND line_no = 7.0 * 1", []),
    # TEXT `line`.
    (f"{S} {_hguard('line', '7')} AND line = 3 + 4", ERROR),
    (f"{S} {_hguard('line', '1.0')} AND line = 0.5 + 0.5", ERROR),
    (f"{S} {_hguard('line', '1')} AND line = 0.5 + 0.5", []),
]


@pytest.mark.parametrize("query, expected", AFFINITY_CASES)
def test_the_constant_has_the_columns_affinity(env, query, expected):
    check(env, query, expected)


# REAL / INTEGER, in memory over a plain table: through the harness's CAST
# view a REAL column is not a column to SQLite (#142's
# `test_the_cast_view_hides_a_real_source_from_sqlite`).

T_SCHEMA = Schema(
    columns=(
        Column("s", ColumnType.TEXT),
        Column("i", ColumnType.INTEGER),
        Column("r", ColumnType.REAL),
    )
)
T_ROWS: list[Row] = [("a", 2, 2.5), ("b", 3, 3.5)]
ERRS = "s LIKE 'a' ESCAPE 'ab'"


class _TSource:
    schema = T_SCHEMA

    def __init__(self, repo) -> None:
        pass

    def capabilities(self) -> set[str]:
        return set()

    def scan(self, pushed: Sequence[object] = ()) -> Iterator[Row]:
        assert not pushed
        yield from T_ROWS


@pytest.fixture(scope="module")
def t_conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(create_table_sql("t", T_SCHEMA))
    conn.executemany("INSERT INTO t VALUES (?, ?, ?)", T_ROWS)
    yield conn
    conn.close()


def _t_guard(column: str, text: str) -> str:
    return f"NOT ({column} || 'x' = '{text}x' AND {ERRS})"


REAL_INTEGER_CASES = [
    (f"SELECT s FROM t WHERE {_t_guard('r', '7.0')} AND r = 3 + 4", ERROR),
    (f"SELECT s FROM t WHERE {_t_guard('r', '7')} AND r = 3 + 4", []),
    (f"SELECT s FROM t WHERE {_t_guard('i', '7')} AND i = 3.5 + 3.5", ERROR),
    (f"SELECT s FROM t WHERE {_t_guard('r', '7.0')} AND i = 3 + 4 AND r = +i", ERROR),
    (f"SELECT s FROM t WHERE {_t_guard('r', '7')} AND i = 3 + 4 AND r = +i", []),
    # The converted value carries into the next pass.
    (f"SELECT s FROM t WHERE {_t_guard('r', '7.0')} AND i = '7' AND r = i + 0", ERROR),
    (f"SELECT s FROM t WHERE {_t_guard('r', '7')} AND i = '7' AND r = i + 0", []),
    (f"SELECT s FROM t WHERE {_t_guard('i', '7')} AND r = 3 + 4 AND i = +r", ERROR),
    (f"SELECT s FROM t WHERE {_t_guard('i', '7.0')} AND r = 3 + 4 AND i = +r", []),
    ("SELECT s FROM t WHERE r = 2.5 AND i = r - 0.5 AND i || 'x' = '2x'", [("a",)]),
]


@pytest.mark.parametrize("query, expected", REAL_INTEGER_CASES)
def test_real_and_integer_columns(tmp_path, t_conn, query, expected):
    oracle = _sqlite_outcome(t_conn, query)
    assert oracle == expected, f"the oracle no longer gives the pinned outcome\n  {query}"
    for optimized in (True, False):
        stmt = parse(tokenize(query))
        try:
            tree = plan(bind(stmt, catalog={"t": T_SCHEMA}), tmp_path, tables={"t": _TSource})
            if optimized:
                tree = optimize(tree)
            got = list(tree.rows())
        except EvalError as error:
            assert str(error) == ESCAPE_MESSAGE
            got = ERROR
        _agree(query, oracle, got, "in memory")


# --- Two sources for one column: the last is used -------------------------------------


def test_two_sources_literal_and_expression_mix(env):
    check(env, f"{S} {guard('line_no', '5')} AND line_no = 5 AND line_no = 2 + 3", ERROR)
    check(env, f"{S} {guard('line_no', '5')} AND line_no = 2 + 3 AND line_no = 5", ERROR)
    check(env, f"{S} {guard('line_no', '7')} AND line_no = 3 + 4 AND line_no = 8", [])
    check(env, f"{S} {guard('line_no', '8')} AND line_no = 8 AND line_no = 3 + 4", [])


#: The earlier source is rewritten with the later one's constant, so a
#: term decided before any row shows which one won (#171): with `8 = 8`
#: it runs `CONSTERR`, with `7 = 8` it does not.
WINNER_TERM = f"(line_no = 8 AND {CONSTERR})"


def test_the_last_source_is_the_one_used(env):
    check(env, f"{S} {WINNER_TERM} AND line_no = 8 AND line_no = 3 + 4", [], empty=[])
    check(env, f"{S} {WINNER_TERM} AND line_no = 3 + 4 AND line_no = 8", ERROR, empty=ERROR)


# --- A constant that raises is evaluated where it is read -----------------------------


def test_a_raising_constant_raises_per_row_not_before(env):
    check(env, f"{S} line_no = {CONSTERR}", ERROR, empty=[])


def test_a_raising_constant_beside_a_term_that_becomes_constant(env):
    check(env, f"{S} line_no = {CONSTERR} AND line_no > 5", ERROR, empty=ERROR)
    check(env, f"{S} line_no > 5 AND line_no = {CONSTERR} AND NULL", ERROR, empty=ERROR)


def test_a_raising_constant_behind_a_false_literal_never_runs(env):
    check(env, f"{S} line_no = {CONSTERR} AND 0 AND line_no > 5", [], empty=[])


def test_a_raising_constant_in_a_branch_that_is_not_taken(env):
    check(
        env,
        f"{S} line_no = 3 + (1 = 1 OR {CONSTERR}) * 4 AND line_no > 5",
        ERROR,
        empty=ERROR,
    )


# --- Every column becomes constant: the guard raises on an empty table -----------------


def test_columns_that_all_become_constant_raise_on_an_empty_table(env):
    check(
        env,
        f"{S} NOT (line_no = 5 AND {ERRA}) AND author_name = '2' AND line_no = author_name + 3",
        ERROR,
        empty=ERROR,
    )
    check(env, f"{S} {ERR} AND path = 'zzz' || '' AND 1 IN ()", ERROR, empty=ERROR)
    check(env, f"{S} line_no = 3 + 4 AND line_no LIKE 'a' ESCAPE 'ab'", ERROR, empty=ERROR)
    check(env, f"{S} line_no = 3 + 4 AND line_no < 5", [], empty=[])


# --- Second pass: a replaced column inside a larger expression is a constant -------------

#: `NOT (line = 'q' AND ERRA) AND path = 'q' AND line = W`
SECOND_PASS_TEXT = [
    "path || ''", "+path", "(path || '')", "(+path)", "path || path", "- -path"[:0] or "path || 'q'",
]
SECOND_PASS_TEXT_GUARDED = [
    ("path || ''", "q"), ("+path", "q"), ("(path || '')", "q"), ("(+path)", "q"), ("path || path", "qq"),
]


@pytest.mark.parametrize("w, text", SECOND_PASS_TEXT_GUARDED)
def test_second_pass_text_constants(env, w, text):
    check(env, f"{S} NOT (line = '{text}' AND {ERRA}) AND path = 'q' AND line = {w}", ERROR)


#: `NOT (line_no = G AND ERRA) AND path = '5' AND line_no = W`, `G` the
#: value of `W` with `path` = '5'.
SECOND_PASS_NUMBERS = [
    ("path + 0", "5"), ("+path", "5"), ("+ +path", "5"), ("+(path)", "5"), ("+(path + 0)", "5"),
    ("-path", "-5"), ("- -path", "5"), ("-(-path)", "5"), ("path * 1", "5"), ("path + 1 - 1", "5"),
    ("path + path - 5", "5"), ("(path) + 0", "5"), ("0 + path", "5"), ("path - 0", "5"),
    ("path || ''", "5"), ("(path IS NOT NULL) * 5", "5"),
]


@pytest.mark.parametrize("w, value", SECOND_PASS_NUMBERS)
def test_second_pass_numeric_constants(env, w, value):
    check(env, f"{S} NOT (line_no = {value} AND {ERRA}) AND path = '5' AND line_no = {w}", ERROR)


SECOND_PASS_LEFT = [
    (f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND path || '' = line", ERROR),
    (f"{S} NOT (line_no = 5 AND {ERRA}) AND path = '5' AND 0 + path = line_no", ERROR),
    (f"{S} NOT (line_no = 5 AND {ERRA}) AND path = '5' AND +path = line_no", ERROR),
    (f"{S} NOT (line_no = 5 AND {ERRA}) AND path = '5' AND (+path) = line_no", ERROR),
    (f"{S} NOT (line_no = 5 AND {ERRA}) AND path = '5' AND (path + 0) = (line_no)", ERROR),
]


@pytest.mark.parametrize("query, expected", SECOND_PASS_LEFT)
def test_second_pass_with_the_column_on_the_right(env, query, expected):
    check(env, query, expected)


#: A value from a condition: `line_no` gets 0.
SECOND_PASS_CONDITIONS = [
    "(path = '8')", "(path < '5')", "(path IS NULL)", "(path LIKE 'x')", "(path IN ('8'))",
    "(path BETWEEN '8' AND '9')", "(path IS '8')", "(path AND 0)", "(0 AND path)",
]


@pytest.mark.parametrize("w", SECOND_PASS_CONDITIONS)
def test_second_pass_a_value_from_a_condition(env, w):
    check(env, f"{S} NOT (line_no = 0 AND {ERRE}) AND path = '7' AND line_no = {w}", ERROR)


SECOND_PASS_POSITIONS = [
    f"{S} NOT (line = 'q' AND {ERRA}) AND line = path || '' AND path = 'q'",
    f"{S} NOT (line = 'q' AND {ERRA}) AND (line = path || '' AND (path = 'q'))",
    f"{S} NOT (line = 'q' AND {ERRA}) AND ((path = 'q') AND line = path || '')",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path IN ('q') AND line = path || ''",
    f"{S} NOT (line = 'q' AND {ERRA}) AND 'q' = path AND path || '' = line",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND (line = (path || ''))",
    f"{S} NOT (line_no = 5 AND {ERRA}) AND path = 'q' AND line = path || '' AND line_no IN (2 + 3)",
    f"{S} NOT (line_no = 5 AND {ERRA}) AND path = 'q' AND line_no IN (2 + 3)",
]


@pytest.mark.parametrize("query", SECOND_PASS_POSITIONS)
def test_second_pass_term_order_nesting_and_in(env, query):
    check(env, query, ERROR)


# --- Second pass, negative: the bare replaced column is not a constant ---------------------

SECOND_PASS_NOT_SOURCES = [
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND line = path",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND line = (path)",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND line = ((path))",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND path = line",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND +line = path",
    f"{S} NOT (line_no = 5 AND {ERRA}) AND path = '5' AND line_no = path",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND line IN (path)",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND line IN (path || '')",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND line IN (+path)",
    f"{S} NOT (line_no = 5 AND {ERRA}) AND path = '5' AND line_no IN (path + 0)",
    f"{S} NOT (line_no = 5 AND {ERRA}) AND path = '5' AND line_no IS path + 0",
    f"{S} NOT (line = 'q' AND {ERRA}) AND path = 'q' AND line = path LIKE 'q'",
]


@pytest.mark.parametrize("query", SECOND_PASS_NOT_SOURCES)
def test_second_pass_the_bare_replaced_column_and_one_element_in_are_not_sources(env, query):
    check(env, query, ROWS)


# --- Chains: passes continue until nothing changes ----------------------------------------

#: Every column of `blame`, in the order the value travels: the first
#: gets a literal, each later one the previous plus 0, `line_no` last.
CHAIN_COLUMNS = ["authored_at", "author_email", "commit_hash", "author_name", "path", "line", "line_no"]


def _chain_terms(links: int) -> list[str]:
    columns = CHAIN_COLUMNS[-links:]
    terms = [f"{columns[0]} = '7'"]
    for previous, column in zip(columns, columns[1:]):
        terms.append(f"{column} = {previous} + 0")
    return terms


def _ordered(terms: list[str], order: str) -> list[str]:
    if order == "reverse":
        return terms[::-1]
    if order == "shuffled":
        return terms[1::2] + terms[0::2]
    return terms


@pytest.mark.parametrize("order", ["forward", "reverse", "shuffled"])
@pytest.mark.parametrize("links", [2, 3, 4, 7])
def test_chains_of_links(env, links, order):
    terms = _ordered(_chain_terms(links), order)
    check(env, f"{S} {G7.replace(ERRA, ERRE)} AND " + " AND ".join(terms), ERROR)


def test_a_chain_that_ends_in_line_no_can_stop_a_guard_raising(env):
    """The last link replaces `line_no` by a value that makes the guard
    false: SQLite returns no rows, and so must historian (a single pass
    leaves the guard raising)."""
    check(
        env,
        f"{S} NOT (line_no = 1 AND {ERRA}) AND path = 'q' AND line = path || '' AND line_no = line || '1'",
        [],
    )


CHAIN_GUARDS = [
    f"{S} NOT (line_no = 1 AND {ERRA}) AND line_no = line + 0 AND line = '1'",
    f"{S} NOT (line_no = 1 AND {ERRA}) AND line_no = line + 0 AND line = path + 0 AND path = '1'",
    f"{S} NOT (line_no = 1 AND {ERRA}) AND line_no = line + 0 AND line = path + 0 AND path = author_name + 0 AND author_name = '1'",
    f"{S} NOT (line_no = 1 AND {ERRA}) AND line = path || '' AND path = commit_hash || '' "
    "AND commit_hash = author_email || '' AND author_email = '1'",
]


@pytest.mark.parametrize("query", CHAIN_GUARDS)
def test_the_issues_own_chain_shapes(env, query):
    check(env, query, ERROR)


# --- The replaced column holds its converted value into the next pass -------------------------

CARRY_CASES = [
    (f"{S} NOT (line = '5' AND {ERRE}) AND line_no = '05' AND line = line_no || ''", ERROR),
    (f"{S} NOT (line = '05' AND {ERRE}) AND line_no = '05' AND line = line_no || ''", []),
    (f"{S} NOT (line = '5' AND {ERRE}) AND line_no = 5.0 AND line = line_no || ''", ERROR),
    (f"{S} NOT (line = '5' AND {ERRE}) AND line_no = ' 5' AND line = line_no + 0", ERROR),
    (f"{S} NOT (line_no = 5 AND {ERRE}) AND path = 5.0 AND line_no = path + 0", ERROR),
    (f"{S} NOT (line_no = 5 AND {ERRE}) AND path = '5.0' AND line_no = path + 0", ERROR),
]


@pytest.mark.parametrize("query, expected", CARRY_CASES)
def test_the_converted_value_carries_into_the_next_pass(env, query, expected):
    check(env, query, expected)


# --- Rows, not only errors --------------------------------------------------------------------

ROW_CASES = [
    (f"{S} line_no = 1 + 1", [("src/utils.py",)]),
    ("SELECT line_no || 'x' FROM blame WHERE line_no = 2.0 * 1", [("2x",)]),
    ("SELECT count(*) FROM blame WHERE line_no = 1 + 0", [(2,)]),
    (f"{S} line_no = 1 AND line_no = 1.0 + 0", [("feature/thing.py",), ("src/utils.py",)]),
    (f"{S} line_no = '1' || ''", [("feature/thing.py",), ("src/utils.py",)]),
    (f"{S} line_no = 3 + 4", []),
    (f"{S} line_no = 3 + 4 AND line_no >= 1", []),
    (f"{S} 7 = line_no AND path >= ''", []),
    (f"{S} line_no IN (3 + 4)", []),
    (f"{S} line_no = -'5'", []),
    (f"{S} line_no = NULL + 1", []),
    (f"{S} line = path || ''", []),
    (f"{S} path = 'src/' || 'utils.py'", [("src/utils.py",), ("src/utils.py",)]),
    (f"{S} line_no = 1 AND path = 'x' || 'y' || ''", []),
    ("SELECT count(*) FROM blame WHERE path = 'feature/' || 'thing.py' AND line_no = 3 - 2", [(1,)]),
]


@pytest.mark.parametrize("query, expected", ROW_CASES)
def test_rows_are_unchanged_by_the_rewrite(env, query, expected):
    check(env, query, expected)


def test_every_guard_query_with_the_guard_removed_returns_what_it_returned(env):
    for constant in PASS1_CONSTANTS:
        check(env, f"{S} line_no = {constant}", [] if constant not in ("3.5 * 2",) else [])
    check(env, f"{S} line_no = line + 0 AND line = path || '' AND path = 'q'", [])


# --- Clause interplay ------------------------------------------------------------------------

G7E = f"{G7} AND line_no = 3 + 4"

CLAUSE_CASES = [
    (f"SELECT DISTINCT path FROM blame WHERE {G7E}", ERROR),
    (f"SELECT count(*) FROM blame WHERE {G7E}", ERROR),
    (f"SELECT count(*) FROM blame WHERE {G7E} GROUP BY path", ERROR),
    (f"{S} {G7E} ORDER BY path", ERROR),
    (f"{S} {G7E} LIMIT 0", []),
    (f"{S} {G7E} LIMIT 1", ERROR),
]


@pytest.mark.parametrize("query, expected", CLAUSE_CASES)
def test_clause_interplay(env, query, expected):
    check(env, query, expected)


# --- HAVING is neither a source nor a target ----------------------------------------------------

HAVING_NO_RAISE = [
    f"SELECT count(*) FROM blame WHERE line_no = 3 + 4 GROUP BY line_no, path HAVING NOT (line_no = 7 AND {ERR})",
    f"SELECT count(*) FROM blame GROUP BY line_no, path HAVING NOT (line_no = 7 AND {ERR}) AND line_no = 3 + 4",
    f"SELECT count(*) FROM blame WHERE NOT (line_no = 7 AND {ERR}) GROUP BY line_no, path HAVING line_no = 3 + 4",
]


@pytest.mark.parametrize("query", HAVING_NO_RAISE)
def test_having_is_not_touched(env, query):
    check(env, query, [])


def test_the_where_alone_raises_beside_a_having(env):
    check(
        env,
        f"SELECT count(*) FROM blame WHERE NOT (line_no = 7 AND {ERR}) AND line_no = 3 + 4 "
        "GROUP BY line_no, path HAVING line_no = 3 + 4",
        ERROR,
    )


# --- Through the real scan ----------------------------------------------------------------------


def test_a_line_no_expression_source_raises_through_the_real_scan(env):
    got = _historian_outcome(f"{S} {G7} AND line_no = 3 + 4", env.repo, SCAN_FACTORIES, optimized=True)
    assert got == ERROR
    got = _historian_outcome(f"{S} {G7} AND line_no = 3 + 4", env.repo, SCAN_FACTORIES, optimized=False)
    assert got == ERROR
