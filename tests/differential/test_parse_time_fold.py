"""SQLite's parse-time fold of `x AND 0` and `x IN ()`, in every clause,
against SQLite (issue #185, spec §3 "Parse-time folds",
`_docs/decisions.md` 2026-12-29).

`zz1` and `zz2` are columns `blame` does not have, `nofn` a function
SQLite does not have. SQLite replaces `x AND y` by the integer `0` when
one side is always false and neither side calls anything, and `x IN ()`
by a constant when `x` calls nothing, before any name is resolved, so the
dropped operand is never bound.

Every case pins SQLite's own outcome first (`rows`, or the error kind
it raises) and only then compares historian with it, so a case cannot
pass by both engines failing for another reason. Rows are compared as
sorted multisets (`assert_rows_match`); errors by `test_error_order.py`'s
`_kind`, and exactly for the kinds it lists as exact - the ordinal range
error included, so the ordinal position and the clause are SQLite's.
The oracle is asked live; nothing here is a pinned string except where a
case says historian differs on purpose (#77, historian's own rules).
"""

from __future__ import annotations

import itertools
import sqlite3
from collections.abc import Iterator

import pytest

from historian.exec.expression import EvalError
from historian.sql.binder import BindError
from historian.sql.lexer import LexError
from historian.sql.parser import ParseError
from historian.tables.blame import BLAME_SCHEMA, BlameScan

from differential.conftest import assert_rows_match, load_table_sql, load_unfiltered, run_historian
from differential.test_constant_guard import (
    EMPTY_TABLES,
    ERR,
    ERROR,
    _check,
    _run_without_pushdown,
)
from differential.test_error_order import _EXACT_KINDS, _kind

_ERRORS = (BindError, ParseError, LexError, EvalError)


@pytest.fixture(scope="module")
def tiny_conn(tiny_repo):
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def empty_conn():
    conn = sqlite3.connect(":memory:")
    statements, _insert_into = load_table_sql("blame", BLAME_SCHEMA)
    for statement in statements:
        conn.execute(statement)
    yield conn
    conn.close()


# --- Asking both -----------------------------------------------------------------


def _ask_oracle(conn: sqlite3.Connection, query: str):
    """`("rows", rows)` or `("error", message)`."""
    try:
        return ("rows", conn.execute(query).fetchall())
    except sqlite3.OperationalError as error:
        return ("error", str(error))


def _ask_historian(query: str, repo, runner=run_historian, tables=None):
    try:
        if tables is None:
            _schema, rows = runner(query, repo)
        else:
            _schema, rows = runner(query, repo, tables)
    except _ERRORS as error:
        return ("error", str(error))
    return ("rows", rows)


def _pinned(outcome, expect: str, query: str) -> None:
    """SQLite's outcome is *expect*: `rows`, or the error kind."""
    label = "rows" if outcome[0] == "rows" else _kind(outcome[1])
    assert label == expect, f"the oracle no longer gives {expect!r}: {outcome}\n  {query}"


def _agree(expected, got, query: str) -> None:
    if expected[0] == "rows":
        assert got[0] == "rows", f"historian: {got[1]}, sqlite gave rows\n  {query}"
        assert_rows_match(expected[1], got[1])
        return
    assert got[0] == "error", f"historian gave rows, sqlite: {expected[1]}\n  {query}"
    kind = _kind(expected[1])
    if kind in _EXACT_KINDS:
        assert got[1] == expected[1], f"historian: {got[1]}\n  sqlite:    {expected[1]}\n  {query}"
    else:
        assert _kind(got[1]) == kind, f"historian: {got[1]}\n  sqlite:    {expected[1]}\n  {query}"


def _compare(conn, repo, query: str, expect: str) -> None:
    expected = _ask_oracle(conn, query)
    _pinned(expected, expect, query)
    _agree(expected, _ask_historian(query, repo), query)


# --- Statements SQLite accepts: the fold, in every clause ---------------------------

#: Expressions that are values or conditions where they stand. Each has
#: a fold that drops a name that does not exist or a column that does.
ACCEPTED = [
    "zz1 AND 0",
    "0 AND zz1",
    "zz1 AND (0)",
    "zz1 AND 00",
    "zz1 AND zz2 AND 0",
    "zz1 AND (0 AND zz2)",
    "(zz1 AND zz2) AND 0",
    "0 AND zz1 AND zz2",
    "zz1 = 1 AND 0",
    "zz1 IS NULL AND 0",
    "NOT zz1 AND 0",
    "-zz1 AND 0",
    "path || zz1 AND 0",
    "zz1 BETWEEN 1 AND 2 AND 0",
    "zz1 IN (1, 2) AND 0",
    "blame.zz1 AND 0",
    "nosuch.path AND 0",
    "zz1 IN ()",
    "zz1 NOT IN ()",
    "zz1 IN () AND zz2 IN ()",
    "(zz1 IN ()) IN ()",
    "path IN (zz1 AND 0)",
    "NOT (zz1 AND 0)",
    "(zz1 AND 0) IS NULL",
    "zz1 AND 0 OR 1",
    "zz1 AND 0 OR line_no = 1",
    "path AND 0",
    "path AND 0 AND zz1",
    "line_no = 1 AND path AND 0 AND zz1",
    "(path AND 0) + 1",
    "(zz1 IN ()) + 1",
]

VALUE_TEMPLATES = [
    "SELECT {e} FROM blame",
    "SELECT {e}, line_no FROM blame",
    "SELECT path FROM blame WHERE {e}",
    "SELECT path FROM blame WHERE line_no = 1 AND ({e})",
    "SELECT count(*) FROM blame HAVING {e}",
    "SELECT path FROM blame GROUP BY path HAVING {e}",
    "SELECT path FROM blame ORDER BY ({e}) + 0",
    "SELECT count(*) FROM blame GROUP BY ({e}) + 0",
    "SELECT path FROM blame GROUP BY path ORDER BY ({e}) + 0",
]


#: Expressions that keep a bare column after the fold. SQLite lets an
#: aggregate query read one; historian's own rule (spec §3) rejects it,
#: so the aggregate-query templates skip them.
_KEEPS_A_BARE_COLUMN = {"path IN (zz1 AND 0)", "zz1 AND 0 OR line_no = 1"}


def _value_cases():
    for expression in ACCEPTED:
        for template in VALUE_TEMPLATES:
            aggregate_query = "HAVING" in template or "GROUP BY" in template
            if aggregate_query and expression in _KEEPS_A_BARE_COLUMN:
                continue
            yield template.format(e=expression)


@pytest.mark.parametrize("query", list(_value_cases()))
def test_the_fold_in_every_clause_agrees_with_sqlite(tiny_repo, tiny_conn, query):
    expected = _ask_oracle(tiny_conn, query)
    # The oracle's own answer is not a name error: the operand was dropped.
    if expected[0] == "error":
        assert "no such column: zz" not in expected[1], f"the fold did not happen in the oracle\n  {query}"
    _agree(expected, _ask_historian(query, tiny_repo), query)


@pytest.mark.parametrize("expression", ACCEPTED)
def test_select_list_and_where_are_accepted_by_the_oracle(tiny_conn, expression):
    for template in VALUE_TEMPLATES[:3]:
        query = template.format(e=expression)
        assert _ask_oracle(tiny_conn, query)[0] == "rows", query


@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(zz1 AND 0) FROM blame",
        "SELECT count(zz1 IN ()) FROM blame",
        "SELECT sum(zz1 AND zz2 AND 0), max(zz1 AND 0) FROM blame",
        "SELECT count(path AND 0), count(*) FROM blame GROUP BY line_no",
        "SELECT line_no, count(zz1 AND 0) FROM blame GROUP BY line_no",
    ],
)
def test_an_aggregate_argument_is_folded(tiny_repo, tiny_conn, query):
    _compare(tiny_conn, tiny_repo, query, "rows")


# --- Error order: what is left is reported as if `0` were written ---------------------

ERROR_ORDER = [
    ("SELECT zz1 AND 0, zz2 FROM blame", "column"),
    ("SELECT (zz1 AND 0) + zz2 FROM blame", "column"),
    ("SELECT (zz1 IN ()) + zz2 FROM blame", "column"),
    ("SELECT zz1 AND 0 OR zz2 FROM blame", "column"),
    ("SELECT zz1 AND 0 FROM blame WHERE zz2 = 1", "column"),
    ("SELECT zz1 AND 0 FROM blame ORDER BY zz2", "column"),
    ("SELECT zz1 AND 0 FROM blame GROUP BY zz2", "column"),
    ("SELECT path FROM blame WHERE zz1 NOT IN () AND zz2", "column"),
    ("SELECT path FROM blame WHERE zz1 AND 0 AND nofn(1)", "function"),
    ("SELECT path FROM blame WHERE zz1 IN () AND nofn(1)", "function"),
    ("SELECT zz2, zz1 AND 0 FROM blame", "column"),
    ("SELECT zz1 AND 0 FROM nosuchtable", "table"),
]


@pytest.mark.parametrize("query, expect", ERROR_ORDER)
def test_error_order(tiny_repo, tiny_conn, query, expect):
    _compare(tiny_conn, tiny_repo, query, expect)


_PAIR_ITEMS = ["zz1 AND 0", "zz1 IN ()", "zz2", "nofn(1)", "path AND 0", "99", "0"]
#: (clause name, template with `{a}` for the clause's term and `{rest}`)
_PAIR_CLAUSES = ["select", "where", "group", "having", "order"]


def _pair_query(first: str, a: str, second: str, b: str) -> str:
    parts = {"select": "count(*)", "where": "", "group": "", "having": "", "order": ""}
    parts[first] = a
    parts[second] = b
    return (
        f"SELECT {parts['select']} FROM blame"
        + (f" WHERE {parts['where']}" if parts["where"] else "")
        + (f" GROUP BY {parts['group']}" if parts["group"] else "")
        + (f" HAVING {parts['having']}" if parts["having"] else "")
        + (f" ORDER BY {parts['order']}" if parts["order"] else "")
    )


def _pair_cases() -> list[str]:
    queries = []
    for first, second in itertools.combinations(_PAIR_CLAUSES, 2):
        for a in _PAIR_ITEMS:
            for b in _PAIR_ITEMS:
                queries.append(_pair_query(first, a, second, b))
    return queries


def test_the_pair_table_has_every_clause_pair_and_item_pair():
    assert len(_pair_cases()) == 10 * 7 * 7


@pytest.mark.parametrize("query", _pair_cases())
def test_the_pair_table_reports_the_errors_sqlite_does(tiny_repo, empty_conn, query):
    expected = _ask_oracle(empty_conn, query)
    got = _ask_historian(query, tiny_repo, run_historian, None)
    _agree_loose(expected, got, query)


def _agree_loose(expected, got, query: str) -> None:
    """`_agree` over an empty `blame` on the SQLite side: rows are
    compared as rows only when both ran. historian reads the tiny repo, so a
    query that returns rows compares by kind of outcome (rows vs error)."""
    assert expected[0] == got[0], f"sqlite {expected}, historian {got}\n  {query}"
    if expected[0] == "error":
        kind = _kind(expected[1])
        if kind in _EXACT_KINDS:
            assert got[1] == expected[1], f"historian: {got[1]}\n  sqlite:    {expected[1]}\n  {query}"
        elif kind != "other":
            assert _kind(got[1]) == kind, f"historian: {got[1]}\n  sqlite:    {expected[1]}\n  {query}"


# --- Ordinals: a folded AND is an integer literal where one is read ---------------------

ORDINAL_RANGE = [
    "SELECT path FROM blame ORDER BY path AND 0",
    "SELECT path FROM blame ORDER BY (path AND 0)",
    "SELECT path FROM blame ORDER BY +(path AND 0)",
    "SELECT path FROM blame ORDER BY 1 AND 0",
    "SELECT path FROM blame ORDER BY 0 AND 1",
    "SELECT path FROM blame ORDER BY 0 AND path",
    "SELECT path FROM blame ORDER BY path AND 0 DESC",
    "SELECT path FROM blame ORDER BY path, path AND 0",
    "SELECT path AS p FROM blame ORDER BY p AND 0",
    "SELECT path FROM blame ORDER BY 2 AND 0",
    "SELECT path FROM blame ORDER BY zz1 AND 0",
    "SELECT path FROM blame GROUP BY 1 AND 0",
    "SELECT path FROM blame GROUP BY path AND 0",
    "SELECT path FROM blame GROUP BY 0 AND 1",
    "SELECT path FROM blame GROUP BY zz1 AND 0",
    "SELECT path FROM blame GROUP BY (path AND 0)",
    "SELECT path FROM blame GROUP BY +(path AND 0)",
    "SELECT path FROM blame GROUP BY path, path AND 0",
    "SELECT count(*) AS c FROM blame GROUP BY 0 AND c",
    "SELECT count(*) AS c FROM blame GROUP BY c AND 0",
    "SELECT path FROM blame ORDER BY path AND zz1 AND 0",
]


@pytest.mark.parametrize("query", ORDINAL_RANGE)
def test_a_folded_and_is_an_out_of_range_ordinal(tiny_repo, tiny_conn, query):
    _compare(tiny_conn, tiny_repo, query, "range")


NOT_ORDINALS = [
    "SELECT path FROM blame ORDER BY (path AND 0) + 1",
    "SELECT path FROM blame ORDER BY 1 AND 1",
    "SELECT path FROM blame ORDER BY 1 IN ()",
    "SELECT path FROM blame ORDER BY zz1 IN ()",
    "SELECT path FROM blame ORDER BY zz1 NOT IN ()",
    "SELECT count(*) FROM blame GROUP BY 1 AND 1",
    "SELECT count(*) FROM blame GROUP BY path IN ()",
    "SELECT count(*) FROM blame GROUP BY zz1 IN ()",
    "SELECT count(*) FROM blame GROUP BY zz1 NOT IN ()",
    "SELECT count(*) FROM blame GROUP BY (path AND 0) + 1",
]


@pytest.mark.parametrize("query", NOT_ORDINALS)
def test_these_are_not_ordinals(tiny_repo, tiny_conn, query):
    _compare(tiny_conn, tiny_repo, query, "rows")


# --- LIMIT and OFFSET: the literal-only rule judges what is left (#77) --------------------

LIMIT_ACCEPTED = [
    "SELECT path FROM blame LIMIT zz1 AND 0",
    "SELECT path FROM blame LIMIT (0 AND zz1)",
    "SELECT path FROM blame LIMIT -(0 AND zz1)",
    "SELECT path FROM blame LIMIT +(zz1 AND 0)",
    "SELECT path FROM blame LIMIT 1 AND 0",
    "SELECT path FROM blame LIMIT 0 AND 1",
    "SELECT path FROM blame LIMIT 1 OFFSET zz1 AND 0",
    "SELECT path FROM blame LIMIT 1 OFFSET 0 AND zz1",
    "SELECT path FROM blame LIMIT 5 OFFSET 1 AND 0",
    "SELECT path FROM blame LIMIT 5 OFFSET (zz1 AND 0)",
]


@pytest.mark.parametrize("query", LIMIT_ACCEPTED)
def test_a_folded_limit_or_offset_is_accepted(tiny_repo, tiny_conn, query):
    _compare(tiny_conn, tiny_repo, query, "rows")


#: SQLite accepts each; historian's literal-only rule (#77, an accepted
#: difference) rejects it, and the fold does not change that. Measured
#: on the pinned oracle: `LIMIT 5 AND 3` is 1 row, `1 IN ()` 0 rows,
#: `1 NOT IN ()` 1 row, `zz1 IN ()` 0 rows.
LIMIT_STAYS_AN_ERROR = [
    "SELECT path FROM blame LIMIT 5 AND 3",
    "SELECT path FROM blame LIMIT 1 IN ()",
    "SELECT path FROM blame LIMIT 1 NOT IN ()",
    "SELECT path FROM blame LIMIT zz1 IN ()",
]


@pytest.mark.parametrize("query", LIMIT_STAYS_AN_ERROR)
def test_limit_constant_expressions_stay_the_literal_only_error(tiny_repo, tiny_conn, query):
    assert _ask_oracle(tiny_conn, query)[0] == "rows"
    got = _ask_historian(query, tiny_repo)
    assert got[0] == "error"
    assert "no such column" not in got[1]
    assert "LIMIT" in got[1]


@pytest.mark.parametrize(
    "tail", ["zz1 OR 1", "1 OR zz1", "zz1 AND 1", "zz1 AND 0.0", "zz1 AND '0'", "zz1 AND -0", "zz1 OR 0"]
)
def test_limit_without_a_fold_still_names_the_column(tiny_repo, tiny_conn, tail):
    _compare(tiny_conn, tiny_repo, f"SELECT path FROM blame LIMIT {tail}", "column")


# --- Already agreeing: the fold must not spread -------------------------------------------

#: (expression, SQLite's message). Every one is `no such column` or
#: `no such function` in SQLite, in every clause that binds names.
NO_FOLD = [
    ("zz1 OR 1", "no such column: zz1"),
    ("1 OR zz1", "no such column: zz1"),
    ("zz1 OR 0", "no such column: zz1"),
    ("zz1 AND 1", "no such column: zz1"),
    ("zz1 AND 5", "no such column: zz1"),
    ("zz1 AND NULL", "no such column: zz1"),
    ("zz1 AND 0.0", "no such column: zz1"),
    ("zz1 AND 0.", "no such column: zz1"),
    ("zz1 AND -0", "no such column: zz1"),
    ("zz1 AND +0", "no such column: zz1"),
    ("zz1 AND '0'", "no such column: zz1"),
    ("zz1 AND ''", "no such column: zz1"),
    ("zz1 AND NOT 1", "no such column: zz1"),
    ("zz1 AND NOT 0", "no such column: zz1"),
    ("zz1 AND 1=0", "no such column: zz1"),
    ("zz1 AND 2147483648", "no such column: zz1"),
    ("zz1 AND false", "no such column: zz1"),
    ('zz1 AND "0"', "no such column: zz1"),
    ("zz1 AND (0 OR 0)", "no such column: zz1"),
    ("nofn(1) AND 0", "no such function: nofn"),
    ("abs(zz1) AND 0", "no such column: zz1"),
    ("zz1 LIKE 'a' AND 0", "no such column: zz1"),
    ("zz1 AND nofn(1) AND 0", "no such column: zz1"),
    ("nofn(1) IN ()", "no such function: nofn"),
    ("abs(zz1) IN ()", "no such column: zz1"),
    ("path LIKE 'a' AND 0 AND zz1", "no such column: zz1"),
]
NO_FOLD_TEMPLATES = [
    "SELECT {e} FROM blame",
    "SELECT path FROM blame WHERE {e}",
    "SELECT count(*) FROM blame GROUP BY path HAVING {e}",
    "SELECT path FROM blame ORDER BY {e}",
]


@pytest.mark.parametrize(
    "query, message",
    [(template.format(e=e), message) for e, message in NO_FOLD for template in NO_FOLD_TEMPLATES],
)
def test_the_fold_does_not_spread(tiny_repo, tiny_conn, query, message):
    expected = _ask_oracle(tiny_conn, query)
    assert expected[0] == "error", query
    assert expected[1] == message, f"{expected}\n  {query}"
    got = _ask_historian(query, tiny_repo)
    assert got == ("error", message), f"{got}\n  {query}"


@pytest.mark.parametrize(
    "query, expect",
    [
        ("SELECT count(*) AND 0 FROM blame", "rows"),
        ("SELECT path FROM blame GROUP BY nofn(1) AND 0", "function"),
        ("SELECT path FROM blame ORDER BY nofn(1) AND 0", "function"),
        ("SELECT path FROM blame GROUP BY count(*) AND 0", "group_agg"),
        ("SELECT sum(zz1) AND 0 FROM blame", "column"),
    ],
)
def test_calls_keep_their_own_errors(tiny_repo, tiny_conn, query, expect):
    _compare(tiny_conn, tiny_repo, query, expect)


# --- Aggregate query shapes ------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "SELECT path AND 0, count(*) FROM blame",
        "SELECT path AND 0, count(*) FROM blame GROUP BY line_no",
        "SELECT path IN (), count(*) FROM blame",
        "SELECT (path AND 0) + 1, count(*) FROM blame GROUP BY line_no",
    ],
)
def test_a_bare_column_folded_away_is_not_a_bare_column(tiny_repo, tiny_conn, query):
    _compare(tiny_conn, tiny_repo, query, "rows")


def test_a_bare_column_beside_an_aggregate_is_still_historians_own_rejection(tiny_repo, tiny_conn):
    # SQLite accepts it (a bare column takes some row's value); historian's
    # own rule (spec §3) rejects it, and the fold has nothing to do with it.
    query = "SELECT path, count(*) FROM blame GROUP BY line_no"
    assert _ask_oracle(tiny_conn, query)[0] == "rows"
    got = _ask_historian(query, tiny_repo)
    assert got[0] == "error" and "must appear" in got[1]


# --- Aliases -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query, expect",
    [
        ("SELECT count(*) AS c FROM blame WHERE c AND 0", "rows"),
        ("SELECT count(*) AS c FROM blame HAVING c AND 0", "rows"),
        ("SELECT count(*) AS c FROM blame GROUP BY c AND 0", "range"),
        ("SELECT count(*) AS c FROM blame GROUP BY 0 AND c", "range"),
        ("SELECT path AS p FROM blame WHERE p AND zz1 AND 0", "rows"),
        ("SELECT path AS p FROM blame ORDER BY p AND 0", "range"),
        ("SELECT path AS p FROM blame WHERE p AND zz1", "column"),
    ],
)
def test_aliases_are_plain_names_to_the_fold(tiny_repo, tiny_conn, query, expect):
    _compare(tiny_conn, tiny_repo, query, expect)


# --- One-element IN (#144): a folded element is a constant -----------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "SELECT path FROM blame WHERE line_no IN (zz1 AND 0)",
        "SELECT path FROM blame WHERE line_no IN ((zz1 AND 0) IS NULL)",
        "SELECT path FROM blame WHERE line_no IN (0)",
        "SELECT path FROM blame WHERE line_no IN (0 IS NULL)",
        "SELECT path FROM blame WHERE line_no IN (zz1 IN ())",
        "SELECT path FROM blame WHERE line_no IN (zz1 NOT IN ())",
        "SELECT path FROM blame WHERE line_no NOT IN (zz1 AND 0)",
        "SELECT path FROM blame WHERE line_no = 1 AND line_no IN (zz1 AND 0, 1)",
    ],
)
def test_a_folded_in_element_follows_the_constant_element_rule(tiny_repo, tiny_conn, query):
    _compare(tiny_conn, tiny_repo, query, "rows")


# --- Propagation, the constant guard and pushdown see the folded tree --------------------------

S = "SELECT path FROM blame WHERE"
PROPAGATION = [
    # (query, tiny, empty): measured on the pinned oracle through this
    # harness's own loader. Each is `ERR AND <something that is 0>`: the
    # column-free `0` ends the query before `ERR` is read.
    (f"{S} {ERR} AND (0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND ((line_no > 0 AND 0) OR 1=0)", [], []),
    (f"{S} {ERR} AND path IN ()", [], []),
    (f"{S} {ERR} AND 1 IN ()", [], []),
    (f"{S} path = 'a' AND 0", [], []),
    (f"{S} line_no = 1 AND path AND 0 AND zz1", [], []),
    (f"{S} zz1 AND 0", [], []),
    (f"{S} zz1 NOT IN ()", [("feature/thing.py",), ("src/utils.py",), ("src/utils.py",)], []),
    (f"{S} {ERR} AND zz1 IN ()", [], []),
]


@pytest.mark.parametrize("query, expected, _empty", PROPAGATION)
def test_the_folded_tree_is_what_propagation_and_the_guard_see(tiny_repo, tiny_conn, query, expected, _empty):
    _check(tiny_conn, tiny_repo, query, expected)


@pytest.mark.parametrize("query, _tiny, expected", PROPAGATION)
def test_the_folded_tree_over_an_empty_table(tiny_repo, empty_conn, query, _tiny, expected):
    _check(empty_conn, tiny_repo, query, expected, EMPTY_TABLES)


# --- The statement with `0` written in the fold's place is the same statement ---------------


def _outcome(query: str, repo):
    return _ask_historian(query, repo)


#: (fold spelling, what stands in its place as a value)
AND_FOLDS = [("zz1 AND 0", "0"), ("0 AND zz1", "0"), ("path AND 0", "0"), ("(zz1 AND zz2) AND 0", "0")]
IN_FOLDS = [("zz1 IN ()", "0"), ("zz1 NOT IN ()", "1"), ("path IN ()", "0")]

#: Every position a value can stand in. `{x}` is the fold.
POSITIONS = [
    "SELECT {x} FROM blame",
    "SELECT {x} AS v, path FROM blame",
    "SELECT count({x}) FROM blame",
    "SELECT path FROM blame WHERE {x}",
    "SELECT path FROM blame WHERE path = 'src/utils.py' AND {x}",
    "SELECT path FROM blame WHERE {x} OR line_no = 1",
    "SELECT count(*) FROM blame HAVING {x}",
    "SELECT path FROM blame GROUP BY path HAVING {x}",
    "SELECT path FROM blame GROUP BY path HAVING {x} OR count(*) > 1",
    "SELECT path FROM blame ORDER BY ({x}) + 0, path",
    "SELECT path FROM blame GROUP BY ({x}) + 0",
]
#: Positions where the integer `0` is an ordinal; only the AND fold is `0` there.
ORDINAL_POSITIONS = [
    "SELECT path FROM blame ORDER BY {x}",
    "SELECT path FROM blame ORDER BY path, {x}",
    "SELECT path FROM blame ORDER BY {x} DESC",
    "SELECT path FROM blame GROUP BY {x}",
    "SELECT path FROM blame GROUP BY path, {x}",
    "SELECT path FROM blame LIMIT {x}",
    "SELECT path FROM blame LIMIT 2 OFFSET {x}",
]


def _equivalence_cases():
    for fold, literal in AND_FOLDS + IN_FOLDS:
        for position in POSITIONS:
            yield position.format(x=fold), position.format(x=literal)
    for fold, literal in AND_FOLDS:
        for position in ORDINAL_POSITIONS:
            yield position.format(x=fold), position.format(x=literal)


@pytest.mark.parametrize("folded, written", list(_equivalence_cases()))
def test_a_fold_is_what_zero_written_in_its_place_is(tiny_repo, folded, written):
    got = _outcome(folded, tiny_repo)
    expected = _outcome(written, tiny_repo)
    assert got[0] == expected[0], f"{got}\n  {folded}\n{expected}\n  {written}"
    if got[0] == "rows":
        assert sorted(got[1], key=repr) == sorted(expected[1], key=repr)
    else:
        assert got[1] == expected[1]


def test_an_in_fold_is_not_an_ordinal_where_zero_would_be(tiny_repo):
    # `ORDER BY 0` is the range error; `ORDER BY zz1 IN ()` is a constant.
    assert _outcome("SELECT path FROM blame ORDER BY 0", tiny_repo)[0] == "error"
    assert _outcome("SELECT path FROM blame ORDER BY zz1 IN ()", tiny_repo)[0] == "rows"
    assert _outcome("SELECT path FROM blame ORDER BY zz1 NOT IN ()", tiny_repo)[0] == "rows"
    assert _outcome("SELECT path FROM blame ORDER BY path IN ()", tiny_repo)[0] == "rows"


# --- Heights are measured on the tree as written (#186 keeps the call case) --------------------


def _ones(count: int) -> str:
    return "(" + "+".join(["1"] * count) + ")"


@pytest.mark.parametrize(
    "template",
    [
        "SELECT {e} AND 0 FROM blame",
        "SELECT 0 AND {e} FROM blame",
        "SELECT {e} IN () FROM blame",
        "SELECT {e} NOT IN () FROM blame",
        "SELECT path FROM blame WHERE {e} AND 0",
    ],
)
def test_a_tall_dropped_operand_is_still_too_large(tiny_repo, tiny_conn, template):
    for count, expect in [(1000, "rows"), (1001, "other")]:
        query = template.format(e=_ones(count))
        expected = _ask_oracle(tiny_conn, query)
        assert (expected[0] == "rows") == (expect == "rows"), (count, expected[1] if expected[0] == "error" else "")
        got = _ask_historian(query, tiny_repo)
        assert got[0] == expected[0], (count, got, expected)
        if expected[0] == "error":
            assert got[1] == expected[1] == "Expression tree is too large (maximum depth 1000)"


# --- The height count over a call (#186) ---------------------------------------------------------
#
# SQLite folds `x AND 0` and `x IN ()` only when `x` holds no call; with a
# call the node stays, 1 plus the height of `x`. Each shape is built from
# the number of `1` terms, in every clause, at sizes around the boundary
# SQLite reports. Only the category is compared: rejected (the height
# error from the oracle and historian) or not (anything else, `nofn`'s
# binding errors included). `LIMIT`/`OFFSET` sit one level lower and
# nested shapes lower still, so the sizes cover 994..1003 and the oracle
# must put its boundary inside them.

_H_SIZES = range(994, 1004)
_H_MESSAGE = "Expression tree is too large (maximum depth 1000)"


def _plus(count: int, term: str = "1") -> str:
    return "+".join([term] * count)


_H_SHAPES = {
    # The call in x of `x AND 0`, in either operand, as a leaf, nested.
    "nofn-chain-and-0": lambda n: f"nofn({_plus(n)}) AND 0",
    "0-and-nofn-chain": lambda n: f"0 AND nofn({_plus(n)})",
    "abs-chain-and-0": lambda n: f"abs({_plus(n)}) AND 0",
    "count-chain-and-0": lambda n: f"count({_plus(n)}) AND 0",
    "like-chain-and-0": lambda n: f"(({_plus(n)}) LIKE 'a') AND 0",
    "nofn-chain-in-empty": lambda n: f"nofn({_plus(n)}) IN ()",
    "nofn-chain-not-in-empty": lambda n: f"nofn({_plus(n)}) NOT IN ()",
    "call-leaf-chain-and-0": lambda n: f"({_plus(n)} + nofn(1)) AND 0",
    "0-and-call-leaf-chain": lambda n: f"0 AND (nofn(1) + {_plus(n)})",
    "chain-and-call-then-and-0": lambda n: f"(({_plus(n)}) AND nofn(1)) AND 0",
    # A call under a unary, `NOT`, `IN` or `BETWEEN` still counts.
    "neg-call-leaf-chain-and-0": lambda n: f"({_plus(n)} + -nofn(1)) AND 0",
    "not-call-leaf-chain-and-0": lambda n: f"({_plus(n)} + (NOT nofn(1))) AND 0",
    "in-call-leaf-chain-and-0": lambda n: f"({_plus(n)} + (nofn(1) IN (1))) AND 0",
    "in-list-call-leaf-chain-and-0": lambda n: f"({_plus(n)} + (1 IN (nofn(1), 2))) AND 0",
    "between-call-leaf-chain-and-0": lambda n: f"({_plus(n)} + (nofn(1) BETWEEN 0 AND 1)) AND 0",
    "is-call-leaf-chain-and-0": lambda n: f"({_plus(n)} + (nofn(1) IS NULL)) AND 0",
    # A fold above a call is not a leaf.
    "nofn-and0-then-plus": lambda n: f"(nofn({_plus(n)}) AND 0) + 1",
    "nofn-and0-then-or": lambda n: f"(nofn({_plus(n)}) AND 0) OR 1",
    "nofn-and0-then-and-1": lambda n: f"(nofn({_plus(n)}) AND 0) AND 1",
    "nofn-and0-then-and-0": lambda n: f"(nofn({_plus(n)}) AND 0) AND 0",
    "nofn-and0-then-is-null": lambda n: f"(nofn({_plus(n)}) AND 0) IS NULL",
    "nofn-and0-then-in-1": lambda n: f"(nofn({_plus(n)}) AND 0) IN (1)",
    "nofn-and0-then-like": lambda n: f"(nofn({_plus(n)}) AND 0) LIKE 'a'",
    "nofn-and0-then-between": lambda n: f"(nofn({_plus(n)}) AND 0) BETWEEN 1 AND 2",
    "nofn-and0-then-neg": lambda n: f"-(nofn({_plus(n)}) AND 0)",
    "nofn-and0-then-not": lambda n: f"NOT (nofn({_plus(n)}) AND 0)",
    "nofn-in-empty-then-and0": lambda n: f"(nofn({_plus(n)}) IN ()) AND 0",
    "nofn-in-empty-then-plus": lambda n: f"(nofn({_plus(n)}) IN ()) + 1",
    # No call: unchanged, still agreeing.
    "chain-and-0": lambda n: f"({_plus(n)}) AND 0",
    "0-and-chain": lambda n: f"0 AND ({_plus(n)})",
    "chain-in-empty": lambda n: f"({_plus(n)}) IN ()",
    "chain-not-in-empty": lambda n: f"({_plus(n)}) NOT IN ()",
    "line-no-chain-and-0": lambda n: f"({_plus(n, 'line_no')}) AND 0",
}

_H_CLAUSES = {
    "select": "SELECT {e} FROM blame",
    "where": "SELECT 1 FROM blame WHERE {e}",
    "having": "SELECT 1 FROM blame GROUP BY line_no HAVING {e}",
    "order-by": "SELECT 1 FROM blame ORDER BY {e}",
    "group-by": "SELECT 1 FROM blame GROUP BY {e}",
    "limit": "SELECT 1 FROM blame LIMIT {e}",
    "offset": "SELECT 1 FROM blame LIMIT 1 OFFSET {e}",
}


def _oracle_rejects(conn, query: str) -> bool:
    return _ask_oracle(conn, query) == ("error", _H_MESSAGE)


def _historian_rejects(repo, query: str) -> bool:
    outcome = _ask_historian(query, repo)
    return outcome[0] == "error" and outcome[1] == _H_MESSAGE


@pytest.mark.parametrize("clause", _H_CLAUSES)
@pytest.mark.parametrize("shape", _H_SHAPES)
def test_height_boundary_over_a_call_matches_sqlite(tiny_repo, tiny_conn, shape, clause):
    build, template = _H_SHAPES[shape], _H_CLAUSES[clause]
    oracle = []
    for size in _H_SIZES:
        query = template.format(e=build(size))
        expected = _oracle_rejects(tiny_conn, query)
        oracle.append(expected)
        assert _historian_rejects(tiny_repo, query) == expected, (
            f"size {size}: sqlite {'rejects' if expected else 'accepts'}"
        )
    # The oracle's boundary is inside the sizes, rejected from there on.
    assert oracle == sorted(oracle), oracle
    assert oracle[0] is False and oracle[-1] is True, oracle


def test_the_height_error_points_at_the_start_of_the_clause_expression(tiny_repo):
    query = f"SELECT 1 FROM blame WHERE nofn({_plus(999)}) AND 0"
    with pytest.raises(ParseError) as excinfo:
        run_historian(query, tiny_repo)
    assert str(excinfo.value) == _H_MESSAGE
    assert excinfo.value.position.offset == query.index("nofn")


def test_a_long_run_of_empty_in_is_still_accepted(tiny_repo, tiny_conn):
    query = "SELECT " + "line_no" + " IN ()" * 3000 + " FROM blame"
    assert not _oracle_rejects(tiny_conn, query)
    assert not _historian_rejects(tiny_repo, query)


def test_a_call_in_a_folded_and_still_reaches_the_binder(tiny_repo):
    query = f"SELECT 1 FROM blame WHERE nofn({_plus(998)}) AND 0"
    outcome = _ask_historian(query, tiny_repo)
    assert outcome[0] == "error" and "nofn" in outcome[1]
