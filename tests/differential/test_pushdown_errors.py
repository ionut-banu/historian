"""Pushdown cannot change which error a query raises, against SQLite
(issue #172, spec §3 "Pushdown cannot change which error is raised").

SQLite evaluates the `WHERE` terms of a row left to right and stops at
the first one that is not `TRUE`, so a term raises only on rows every
term before it kept. A scan that drops rows for a pushed term takes
those rows away from every term before it: `WHERE ERR AND path LIKE
'zzz%'` raises in SQLite and, before #172, returned `0` from a scan
that blamed nothing. The rule: a term is offered to the scan only when
no term before it can raise.

`ERR` is `path LIKE 'a' ESCAPE 'ab'` and `CONSTERR` is `'a' LIKE 'a'
ESCAPE 'ab'`. Each case pins SQLite's own outcome (`ERROR` for
`ESCAPE expression must be a single character`, or the exact rows)
before checking historian against it, with pushdown and without, so a
case cannot pass by both engines failing for another reason. Every
outcome was measured with the pinned oracle (Python `sqlite3` 3.50.4,
#117) through this harness's own loader, over `tiny` (`blame` rows
`feature/thing.py` 1, `src/utils.py` 1, `src/utils.py` 2) and over an
empty table of `blame`'s schema.

Over `tiny` the real `BlameScan` is used, so pushdown is on: that is
what makes these cases fail on a build without the rule. Over the
empty table the scan declares no capability, so nothing is pushed and
only the evaluation order is under test.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

import pytest

from historian.catalog import SCAN_FACTORIES, SCHEMAS
from historian.exec.expression import EvalError
from historian.plan.planner import plan
from historian.sql.binder import bind
from historian.sql.lexer import tokenize
from historian.sql.parser import parse
from historian.tables.blame import BLAME_SCHEMA, BlameScan

from differential.conftest import (
    assert_rows_match,
    load_table_sql,
    load_unfiltered,
    run_historian,
)

ESCAPE_MESSAGE = "ESCAPE expression must be a single character"
ERROR = "error"

ERR = "path LIKE 'a' ESCAPE 'ab'"
CONSTERR = "'a' LIKE 'a' ESCAPE 'ab'"
S = "SELECT count(*) FROM blame WHERE"
G = "SELECT count(*) FROM blame"
ZERO = [(0,)]


def _run_without_pushdown(query: str, repo, tables):
    """`--no-pushdown`: `plan()` and nothing after it."""
    tree = plan(bind(parse(tokenize(query)), catalog=SCHEMAS), repo, tables=tables)
    return tree.schema, list(tree.rows())


def _check(conn, repo, query: str, expected, tables=SCAN_FACTORIES, *, ordered=False) -> None:
    """SQLite's outcome for *query* is *expected* - `ERROR` or a list of
    rows - and historian's agrees with it, with pushdown and without."""
    try:
        sqlite_rows = conn.execute(query).fetchall()
        sqlite_outcome = sqlite_rows if ordered else sorted(sqlite_rows)
    except sqlite3.OperationalError as error:
        assert str(error) == ESCAPE_MESSAGE, f"oracle raised something else: {error}\n  {query}"
        sqlite_outcome = ERROR
    pinned = expected if expected == ERROR or ordered else sorted(expected)
    assert sqlite_outcome == pinned, f"the oracle no longer gives the pinned outcome\n  {query}"

    for runner in (run_historian, _run_without_pushdown):
        if expected == ERROR:
            with pytest.raises(EvalError) as raised:
                runner(query, repo, tables)
            assert str(raised.value) == ESCAPE_MESSAGE
            continue
        _, historian_rows = runner(query, repo, tables)
        assert_rows_match(sqlite_rows, historian_rows, ordered=ordered, **({"key_positions": [0]} if ordered else {}))


@pytest.fixture(scope="module")
def tiny_conn(tiny_repo):
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    yield conn
    conn.close()


class _EmptyBlame:
    """`blame`'s schema, zero rows, no pushdown."""

    schema = BLAME_SCHEMA

    def __init__(self, repo) -> None:
        pass

    def capabilities(self) -> set[str]:
        return set()

    def scan(self, pushed=()) -> Iterator[tuple]:
        assert not pushed
        yield from ()


EMPTY_TABLES = {"blame": _EmptyBlame}


@pytest.fixture(scope="module")
def empty_conn():
    conn = sqlite3.connect(":memory:")
    statements, _insert_into = load_table_sql("blame", BLAME_SCHEMA)
    for statement in statements:
        conn.execute(statement)
    yield conn
    conn.close()


def _both(tiny_repo, tiny_conn, empty_conn, query, on_tiny, on_empty):
    _check(tiny_conn, tiny_repo, query, on_tiny)
    _check(empty_conn, tiny_repo, query, on_empty, EMPTY_TABLES)


# --- Differ before #172: SQLite raises, a pushed term hid it -------------------
# (query, outcome over an empty blame): no row reaches ERR there.

RAISERS = [
    # ERR first, second and third; a pushed term before or after it.
    f"{S} {ERR} AND path LIKE 'zzz%'",
    f"{S} {ERR} AND path IN ('zzz', 'yyy')",
    f"{S} {ERR} AND path LIKE 'src%' AND path LIKE 'zzz%'",
    f"{S} path LIKE 'src%' AND {ERR} AND path LIKE 'zzz%'",
    f"{S} {ERR} AND line_no = 1 AND path LIKE 'zzz%'",
    f"{S} line_no > 0 AND {ERR} AND path LIKE 'zzz%'",
    f"{S} line_no > 0 AND line_no < 10 AND {ERR} AND path LIKE 'zzz%'",
    # The raiser inside another construct.
    f"{S} ({ERR} OR line_no = 1) AND path = 'zzz'",
    f"{S} (line_no < 0 OR {ERR}) AND path = 'zzz'",
    f"{S} ({ERR} OR line_no = 1) AND path LIKE 'zzz%'",
    f"{S} NOT ({ERR}) AND path LIKE 'zzz%'",
    f"{S} ({ERR}) IS NULL AND path LIKE 'zzz%'",
    f"{S} ({ERR}) IN (0, 1) AND path LIKE 'zzz%'",
    f"{S} ({ERR}) BETWEEN 0 AND 1 AND path LIKE 'zzz%'",
    f"{S} (({ERR}) || 'x') = '1x' AND path LIKE 'zzz%'",
    f"{S} ({ERR}) AND path LIKE 'zzz%'",
    # Other escapes that raise.
    f"{S} path LIKE 'a' ESCAPE '' AND path LIKE 'zzz%'",
    f"{S} path LIKE 'a' ESCAPE 10 AND path LIKE 'zzz%'",
    f"{S} path LIKE 'a' ESCAPE path AND path LIKE 'zzz%'",
    f"{S} path LIKE 'a' ESCAPE (line_no || 'x') AND path LIKE 'zzz%'",
    f"{S} path NOT LIKE 'a' ESCAPE 'ab' AND path LIKE 'zzz%'",
    # The pushed shapes after the raiser, tracked and untracked.
    f"{S} {ERR} AND path = 'src/utils.py'",
    f"{S} {ERR} AND path IN ('src/utils.py', 'feature/thing.py')",
    f"{S} {ERR} AND path LIKE 'src%'",
    f"{S} {ERR} AND path = 'zzz'",
    f"{S} line_no > 0 AND {ERR} AND path IN ('x', 'y')",
    f"{S} line_no > 0 AND {ERR} AND path LIKE 'x%'",
    # Other query shapes around the same WHERE.
    f"SELECT path, count(*) FROM blame WHERE {ERR} AND path LIKE 'zzz%' GROUP BY path",
    f"{S} {ERR} AND path LIKE 'zzz%' ORDER BY 1",
    f"SELECT DISTINCT path FROM blame WHERE {ERR} AND path LIKE 'zzz%'",
    f"SELECT path FROM blame WHERE {ERR} AND path LIKE 'zzz%' ORDER BY path",
]


def _empty_outcome(query: str):
    """Over an empty `blame` no row reaches `ERR`: an aggregate without
    `GROUP BY` returns its one row, anything else no rows."""
    if query.startswith(G) and "GROUP BY" not in query:
        return ZERO
    return []


# These raise over an empty blame too: after constant propagation `ERR`
# has no column left and the guard decides it before any row (#171).
PROPAGATED = {
    f"{S} {ERR} AND path = 'src/utils.py'",
    f"{S} {ERR} AND path = 'zzz'",
}


@pytest.mark.parametrize("query", RAISERS)
def test_a_term_after_a_raiser_does_not_hide_the_error(tiny_repo, tiny_conn, empty_conn, query):
    on_empty = ERROR if query in PROPAGATED else _empty_outcome(query)
    _both(tiny_repo, tiny_conn, empty_conn, query, ERROR, on_empty)


# --- Agree already, and must keep agreeing -----------------------------------

AGREE = [
    # Nothing reaches ERR: the pushed term is before it.
    (f"{S} path LIKE 'zzz%' AND {ERR}", ZERO),
    (f"{S} line_no < 0 AND {ERR} AND path LIKE 'zzz%'", ZERO),
    (f"{S} line_no IS NULL AND {ERR} AND path LIKE 'zzz%'", ZERO),
    # Escapes that do not raise.
    (f"{S} path LIKE 'a' ESCAPE '!' AND path LIKE 'zzz%'", ZERO),
    (f"{S} path LIKE 'a' ESCAPE NULL AND path LIKE 'zzz%'", ZERO),
    (f"{S} path LIKE 'a' ESCAPE 1 AND path LIKE 'zzz%'", ZERO),
    # ERR never runs, though the rule withholds the path term.
    (f"{S} ({ERR} OR 1) AND path LIKE 'zzz%'", ZERO),
    (f"{S} ({ERR} AND 0) AND path LIKE 'zzz%'", ZERO),
    (f"{S} NOT ({ERR} AND 0) AND path LIKE 'zzz%'", ZERO),
    # No row is asked for.
    (f"SELECT path FROM blame WHERE {ERR} AND path LIKE 'zzz%' LIMIT 0", []),
]


@pytest.mark.parametrize("query, expected", AGREE)
def test_cases_that_already_agreed(tiny_repo, tiny_conn, empty_conn, query, expected):
    _both(tiny_repo, tiny_conn, empty_conn, query, expected, expected)


# Raise through propagation or because the term cannot push; decided
# before any row or per row.
AGREE_RAISING = [
    f"{S} path = 'zzz' AND {ERR}",
    f"{S} {ERR} AND path IN ('zzz')",
    f"{S} path = 'src/utils.py' AND {ERR}",
    f"{S} {CONSTERR} AND path LIKE 'zzz%'",
    f"{S} path LIKE 'zzz%' AND {CONSTERR}",
    f"{S} line_no > 0 AND {CONSTERR} AND path LIKE 'zzz%'",
]


@pytest.mark.parametrize("query", AGREE_RAISING)
def test_constant_raisers_still_raise_before_any_row(tiny_repo, tiny_conn, empty_conn, query):
    _both(tiny_repo, tiny_conn, empty_conn, query, ERROR, ERROR)


def test_a_raiser_beside_a_term_that_cannot_push_still_raises(tiny_repo, tiny_conn, empty_conn):
    query = f"{S} {ERR} AND path > 'zzz'"
    _both(tiny_repo, tiny_conn, empty_conn, query, ERROR, ZERO)


# --- HAVING: moved terms are offered under the same rule (#194) ---------------

HAVING_CASES = [
    (f"{G} GROUP BY path HAVING {ERR} AND path LIKE 'zzz%'", ERROR),
    (f"{G} WHERE {ERR} GROUP BY path HAVING path LIKE 'zzz%'", ERROR),
    (f"{G} WHERE path LIKE 'src%' GROUP BY path HAVING {ERR} AND path = 'zzz'", ERROR),
    (f"{G} GROUP BY path HAVING path LIKE 'zzz%' AND {ERR}", []),
    # A raiser outside the term list neither stops the push nor is hidden.
    (f"SELECT max({ERR}) FROM blame GROUP BY path HAVING path = 'zzz'", []),
    (f"SELECT max({ERR}) FROM blame GROUP BY path HAVING path = 'src/utils.py'", ERROR),
    (f"SELECT {ERR}, count(*) FROM blame GROUP BY path HAVING path = 'zzz'", []),
    (f"SELECT {ERR}, count(*) FROM blame GROUP BY path HAVING path = 'src/utils.py'", ERROR),
    # A pushed moved term next to a WHERE term.
    (f"{G} WHERE path LIKE 'src%' GROUP BY path HAVING path = 'src/utils.py'", [(2,)]),
    (f"{G} WHERE path = 'src/utils.py' GROUP BY path HAVING path = 'feature/thing.py'", []),
]


@pytest.mark.parametrize("query, expected", HAVING_CASES)
def test_moved_having_terms_obey_the_raise_rule(tiny_repo, tiny_conn, query, expected):
    _check(tiny_conn, tiny_repo, query, expected)


# --- Empty blame: nothing reaches ERR --------------------------------------------


def test_nothing_reaches_the_raiser_over_an_empty_blame(tiny_repo, empty_conn):
    _check(empty_conn, tiny_repo, f"{S} {ERR} AND path LIKE 'zzz%'", ZERO, EMPTY_TABLES)


def test_the_raiser_is_reached_over_tiny_and_never_returns_zero(tiny_repo, tiny_conn):
    _check(tiny_conn, tiny_repo, f"{S} {ERR} AND path LIKE 'zzz%'", ERROR)
