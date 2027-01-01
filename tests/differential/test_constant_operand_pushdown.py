"""Folding a constant operand to a text literal for the scan, against
SQLite (issue #199, spec §3 "Folding a constant operand to a literal").

The optimizer offers the scan a copy of a term in which each foldable
constant operand is its text literal; the `Filter` keeps the original.
The harness loads SQLite from an *unfiltered* scan, so a fold that
dropped a needed path shows up as a row mismatch. Every case runs with
pushdown and with `--no-pushdown` and pins SQLite's own outcome first
(measured with the pinned oracle, Python `sqlite3` 3.50.4, through this
harness's loader), so a case cannot pass by both engines being wrong the
same way.

Three tables: `tiny` (`feature/thing.py` 1 row, `src/utils.py` 2 rows),
a repository tracking files named `6`, `10`, `Ana`, `src/utils.py` and
`Src/Utils.py` (the numeric-looking names are what a wrong fold of `5 +
1` would lose), and an empty table of `blame`'s schema, over which no
scan pushes and only the evaluation is under test.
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

from differential.conftest import assert_rows_match, load_table_sql, load_unfiltered, run_historian
from pushdown.test_constant_operand_pushdown import build_numbered_repo

ESCAPE_MESSAGE = "ESCAPE expression must be a single character"
ERROR = "error"
S = "SELECT count(*) FROM blame WHERE"


def _run_without_pushdown(query: str, repo, tables):
    tree = plan(bind(parse(tokenize(query)), catalog=SCHEMAS), repo, tables=tables)
    return tree.schema, list(tree.rows())


def _check(conn, repo, query: str, expected, tables=SCAN_FACTORIES) -> None:
    """SQLite's outcome for *query* is *expected* - `ERROR` or a list of
    rows - and historian's agrees, with pushdown and without."""
    try:
        sqlite_rows = conn.execute(query).fetchall()
        outcome = sqlite_rows
    except sqlite3.OperationalError as error:
        assert str(error) == ESCAPE_MESSAGE, f"oracle raised something else: {error}\n  {query}"
        outcome = ERROR
    assert outcome == expected, f"the oracle no longer gives the pinned outcome\n  {query}"

    for runner in (run_historian, _run_without_pushdown):
        if expected == ERROR:
            with pytest.raises(EvalError) as raised:
                runner(query, repo, tables)
            assert str(raised.value) == ESCAPE_MESSAGE
            continue
        _, historian_rows = runner(query, repo, tables)
        assert_rows_match(sqlite_rows, historian_rows)


@pytest.fixture(scope="module")
def tiny_conn(tiny_repo):
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def numbered_repo(tmp_path_factory):
    return build_numbered_repo(tmp_path_factory.mktemp("numbered"))


@pytest.fixture(scope="module")
def numbered_conn(numbered_repo):
    conn = load_unfiltered(BlameScan, numbered_repo, BLAME_SCHEMA, "blame")
    yield conn
    conn.close()


class _EmptyBlame:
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


# --- The folded shapes, over tiny ---------------------------------------------------

TINY_SHAPES = [
    (f"{S} path = 'src/' || 'utils.py'", 2),
    (f"{S} 'src/' || 'utils.py' = path", 2),
    (f"{S} path IN ('src/' || 'utils.py')", 2),
    (f"{S} path IN ('src/' || 'utils.py', 'feature/' || 'thing.py')", 3),
    (f"{S} path IN ('feature/thing.py', 'src/' || 'utils.py')", 3),
    (f"{S} path LIKE 'src/' || '%'", 2),
    (f"{S} path LIKE 'SRC/' || '%'", 2),  # LIKE folds ASCII case
    (f"{S} path = ('src/' || 'utils') || '.py'", 2),
    (f"{S} path LIKE 'src/%' AND path = 'src/' || 'utils.py'", 2),
    (f"{S} path IN ('src/utils.py') AND path = 'src/' || 'utils.py'", 2),
    (f"{S} path = 'no/' || 'such'", 0),
    (f"{S} path = 'SRC/' || 'UTILS.PY'", 0),  # `=` is case-sensitive
    (f"{S} path = 'src/' || 'utils.py' AND line_no = 1", 1),
    # Nothing is folded, everything is blamed, the rows are SQLite's.
    (f"{S} path = path || ''", 3),
    (f"{S} path = line_no", 0),
    (f"{S} path <> 'src/' || 'utils.py'", 1),
    (f"{S} path NOT IN ('src/' || 'utils.py')", 1),
    (f"{S} path NOT LIKE 'src/' || '%'", 1),
    (f"{S} path LIKE 'src/' || '%' ESCAPE '!'", 2),
    (f"{S} path = NULL + 1", 0),
    (f"{S} path = 5 + 1", 0),
    (f"{S} path IN ('src/utils.py', 5 + 1)", 2),
    (f"{S} path = 6.0 - 0", 0),
]


@pytest.mark.parametrize(("query", "count"), TINY_SHAPES)
def test_folded_and_unfolded_shapes_over_tiny(tiny_repo, tiny_conn, query, count):
    _check(tiny_conn, tiny_repo, query, [(count,)])


def test_a_plain_select_of_a_folded_path_returns_its_rows(tiny_repo, tiny_conn):
    _check(
        tiny_conn,
        tiny_repo,
        "SELECT path, line_no FROM blame WHERE path = 'src/' || 'utils.py' ORDER BY line_no",
        [("src/utils.py", 1), ("src/utils.py", 2)],
    )


def test_nothing_matches_returns_no_rows(tiny_repo, tiny_conn):
    _check(tiny_conn, tiny_repo, "SELECT path FROM blame WHERE path = 'no/' || 'such'", [])


# --- Numbers and NULL, over a repository tracking files named 6 and 10 ---------------

NUMBERED_SHAPES = [
    (f"{S} path = 5 + 1", 1),  # TEXT affinity converts the number: the file named 6
    (f"{S} path IN ('src/utils.py', 5 + 1)", 2),
    (f"{S} path IN (5 + 1, 'src/' || 'utils.py')", 2),
    (f"{S} path = 6.0 - 0", 0),  # '6.0'
    (f"{S} path = NULL + 1", 0),
    (f"{S} path = 1 || 0", 1),  # '10'
    (f"{S} path = '1' || 0", 1),
    (f"{S} path = 5 + 1 AND path = 'src/' || 'utils.py'", 0),
    (f"{S} author_name = 'Ana' AND path = author_name", 1),
    (f"{S} line_no = 1 AND path = line_no || '0'", 1),
    (f"{S} line_no = 1 AND path = line_no", 0),
    (f"{S} line_no = 1 AND path IN (line_no || '0', 5 + 1)", 2),
]


@pytest.mark.parametrize(("query", "count"), NUMBERED_SHAPES)
def test_numbers_and_propagated_columns_over_numbered_files(numbered_repo, numbered_conn, query, count):
    _check(numbered_conn, numbered_repo, query, [(count,)])


# --- A term that can raise is never folded, and the error is SQLite's -------------------

RAISERS = [
    # (query, outcome over tiny, outcome over an empty table)
    (f"{S} path = ('a' LIKE 'a' ESCAPE 'ab') || ''", ERROR, [(0,)]),
    (f"{S} path = 'src/' || 'utils.py' AND (author_name LIKE 'a' ESCAPE author_name)", ERROR, [(0,)]),
    (f"{S} (author_name LIKE 'a' ESCAPE author_name) AND path = 'a' || 'b'", ERROR, [(0,)]),
    (f"{S} 'ab' = ('a' LIKE 'a' ESCAPE 'ab') || ''", ERROR, ERROR),
    (f"{S} path = 'src/' || 'utils.py' AND 'ab' IN (('a' LIKE 'a' ESCAPE 'ab') || '')", ERROR, ERROR),
    # The folded term rejects every row first: the raiser never runs.
    (f"{S} path = 'a' || 'b' AND (author_name LIKE 'a' ESCAPE author_name)", [(0,)], [(0,)]),
    (f"{S} (path LIKE 'a' ESCAPE line_no) AND path = 'a' || 'b'", [(0,)], [(0,)]),
]


@pytest.mark.parametrize(("query", "on_tiny", "on_empty"), RAISERS)
def test_a_raiser_is_never_folded_and_raises_where_sqlite_does(
    tiny_repo, tiny_conn, empty_conn, query, on_tiny, on_empty
):
    _check(tiny_conn, tiny_repo, query, on_tiny)
    _check(empty_conn, tiny_repo, query, on_empty, EMPTY_TABLES)


# --- Over an empty table: only the evaluation is under test -----------------------------


@pytest.mark.parametrize(("query", "count"), TINY_SHAPES + NUMBERED_SHAPES)
def test_every_shape_over_an_empty_table_is_zero(tiny_repo, empty_conn, query, count):
    _check(empty_conn, tiny_repo, query, [(0,)], EMPTY_TABLES)
