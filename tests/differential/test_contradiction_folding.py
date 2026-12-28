"""The contradiction family after `WHERE` propagation, against SQLite
(issue #180, spec §3 "Constant propagation in `WHERE`" and "`WHERE`
terms with no column reference").

Constant propagation (#142) replaces `line_no` in every other conjunct
once `line_no = 1` is a top-level conjunct, so `ERR AND line_no = 1 AND
line_no = 2` is `ERR AND line_no = 1 AND 1 = 2`: the last term has no
column and is `FALSE`, SQLite decides it before any row (#171), and
`ERR` never runs. Every shape here was measured with the pinned oracle
(Python `sqlite3` 3.50.4) and agreed with historian on `main` when this
file was written, so it is a pin, not a fix: each case asserts the
oracle's own outcome (`ERROR` or the exact rows) before comparing
historian's, with pushdown (`SCAN_FACTORIES`, whose `BlameScan` pushes
`path = 'zzz'`) and with `--no-pushdown` (`plan()` alone).

`ERR` is `path LIKE 'a' ESCAPE 'ab'` and `CONSTERR` is `'a' LIKE 'a'
ESCAPE 'ab'`; both raise `ESCAPE expression must be a single
character`. Each query runs over `tiny` (`blame` rows `feature/thing.py`
1, `src/utils.py` 1, `src/utils.py` 2) and, in its own test, over an
empty table of `blame`'s schema, so a contradiction that "returns no
rows" is not passing only because the table has none. For every case
that returns no rows over `tiny`, dropping the contradicting term makes
the same query raise: the guard, not an empty input, ended it.
"""

from __future__ import annotations

import pytest

from differential.test_constant_guard import (  # noqa: F401  (fixtures)
    CONSTERR,
    EMPTY_TABLES,
    ERR,
    ERROR,
    _check,
    empty_conn,
    tiny_conn,
)

S = "SELECT path FROM blame WHERE"
ALL_TWO = [("src/utils.py",), ("src/utils.py",)]

#: What is left when the contradicting term is dropped from the
#: `ERR AND line_no = 1 AND ...` family: `ERR` runs per row and raises.
DROPPED = f"{ERR} AND line_no = 1"

# --- (where, where with the contradiction dropped): no rows over both inputs ---

NO_ROWS_CASES = [
    (f"{ERR} AND line_no = 1 AND line_no = 2", DROPPED),
    (f"{ERR} AND line_no = 2 AND line_no = 1", f"{ERR} AND line_no = 2"),
    (f"line_no = 1 AND line_no = 2 AND {ERR}", f"line_no = 1 AND {ERR}"),
    (f"(line_no = 1 AND {ERR}) AND line_no = 2", f"line_no = 1 AND {ERR}"),
    (f"{ERR} AND (line_no = 1 AND line_no = 2)", DROPPED),
    (f"{ERR} AND line_no = 1 AND line_no = 2 + 0", DROPPED),
    (f"{ERR} AND line_no = 1 AND line_no = 2 AND line_no = 3", DROPPED),
    (f"{ERR} AND line_no = 1 AND (line_no = 1 AND line_no = 2)", DROPPED),
    (f"{ERR} AND line_no IN (1) AND 2 = line_no", f"{ERR} AND line_no IN (1)"),
    (f"{ERR} AND 1 = line_no AND line_no = 2", f"{ERR} AND 1 = line_no"),
    # A NULL source: the second term is `NULL >= 1`.
    (f"({ERR} AND line_no = NULL) AND line_no >= 1", f"{ERR} AND line_no = NULL"),
    (f"{ERR} AND line_no = NULL AND line_no = 1", f"{ERR} AND line_no = NULL"),
    # Expression and second-pass sources (#179).
    (f"{ERR} AND line_no = 2 + 3 AND line_no > 9", f"{ERR} AND line_no = 2 + 3"),
    (
        f"{ERR} AND author_name = '5' AND line_no = author_name + 0 AND line_no > 9",
        f"{ERR} AND author_name = '5' AND line_no = author_name + 0",
    ),
    # `path` sources: the earlier source is the term that becomes constant FALSE.
    (f"path = 'src/utils.py' AND path = 'zzz' AND {ERR}", f"path = 'src/utils.py' AND {ERR}"),
    (f"path LIKE 'src/%' AND path = 'zzz' AND {ERR}", f"path LIKE 'src/%' AND {ERR}"),
    (f"path = 'zzz' AND path <> 'zzz' AND {ERR}", f"path = 'zzz' AND {ERR}"),
    (f"path IS NULL AND {ERR} AND path = 'a'", f"{ERR} AND path = 'a'"),
    # Order against another constant: the first non-TRUE one ends the guard.
    (f"line_no = 1 AND line_no = 2 AND {CONSTERR}", f"line_no = 1 AND {CONSTERR}"),
    (f"line_no = 1 AND {CONSTERR} AND line_no = 2", f"line_no = 1 AND {CONSTERR}"),
    (f"line_no = 1 AND line_no = 2 AND {ERR} AND {CONSTERR}", f"line_no = 1 AND {ERR}"),
]

#: `ERR AND line_no = 1 AND T`, with `T` a term that becomes constant
#: FALSE or NULL once `line_no` is `1`.
CONTRADICTING_TERMS = [
    "line_no <> 1",
    "line_no IS NULL",
    "line_no IN (2, 3)",
    "line_no BETWEEN 2 AND 3",
    "line_no > 1",
    "NOT line_no = 1",
    "(line_no = 2 OR line_no = 3)",
    "line_no = 'x'",
    "line_no NOT IN (1, 2)",
    "line_no LIKE '2'",
    "line_no || '' = '2'",
    "line_no + 1 = 3",
    "NOT (line_no = 1)",
    "line_no = NULL",
]
NO_ROWS_CASES += [(f"{ERR} AND line_no = 1 AND {term}", DROPPED) for term in CONTRADICTING_TERMS]

#: Over `tiny`, ERROR; over the empty table, no rows: `ERR` stays per row.
PER_ROW_CASES = [
    # A constant TRUE decides nothing.
    f"{ERR} AND line_no = 1 AND line_no >= 1",
    f"{ERR} AND line_no = 1 AND line_no = 1",
    f"{ERR} AND line_no = 1 AND line_no = 1.0",
    f"{ERR} AND line_no = 1 AND line_no = '1'",
    f"{ERR} AND line_no = 1 AND line_no IS NOT NULL",
    f"{ERR} AND line_no = 1 AND line_no IN (1, 2)",
    # No range reasoning, and no AND below NOT or OR.
    f"{ERR} AND line_no > 5 AND line_no < 3",
    f"{ERR} AND NOT (line_no = 1 AND line_no = 2)",
    f"{ERR} AND (line_no = 1 AND line_no = 2 OR line_no = 3)",
]

#: ERROR over both inputs: the rewritten `ERR` is a constant term and
#: comes first, so a pushed `path = 'zzz'` cannot hide it.
PATH_RAISES_CASES = [
    f"path = 'zzz' AND {ERR}",
    f"{ERR} AND path = 'zzz'",
    f"{ERR} AND path = 'zzz' AND line_no = 1",
    f"{ERR} AND path = 'zzz' AND line_no = 1 AND line_no = 2",
    f"{ERR} AND line_no = 1 AND path = 'x'",
    # The first non-TRUE constant ends the guard; one that raises first raises.
    f"{CONSTERR} AND line_no = 1 AND line_no = 2",
]


@pytest.mark.parametrize("where, dropped", NO_ROWS_CASES)
def test_a_contradiction_returns_no_rows(tiny_repo, tiny_conn, where, dropped):
    _check(tiny_conn, tiny_repo, f"{S} {where}", [])
    # Without the contradiction the same query raises, so the guard ended it.
    _check(tiny_conn, tiny_repo, f"{S} {dropped}", ERROR)


@pytest.mark.parametrize("where, dropped", NO_ROWS_CASES)
def test_a_contradiction_returns_no_rows_on_an_empty_table(tiny_repo, empty_conn, where, dropped):
    _check(empty_conn, tiny_repo, f"{S} {where}", [], EMPTY_TABLES)


@pytest.mark.parametrize("where", PER_ROW_CASES)
def test_a_term_that_decides_nothing_leaves_err_per_row(tiny_repo, tiny_conn, where):
    _check(tiny_conn, tiny_repo, f"{S} {where}", ERROR)


@pytest.mark.parametrize("where", PER_ROW_CASES)
def test_a_term_that_decides_nothing_is_empty_over_an_empty_table(tiny_repo, empty_conn, where):
    _check(empty_conn, tiny_repo, f"{S} {where}", [], EMPTY_TABLES)


@pytest.mark.parametrize("where", PATH_RAISES_CASES)
def test_a_constant_that_comes_first_raises(tiny_repo, tiny_conn, where):
    _check(tiny_conn, tiny_repo, f"{S} {where}", ERROR)


@pytest.mark.parametrize("where", PATH_RAISES_CASES)
def test_a_constant_that_comes_first_raises_on_an_empty_table(tiny_repo, empty_conn, where):
    _check(empty_conn, tiny_repo, f"{S} {where}", ERROR, EMPTY_TABLES)


# --- Result shapes over the contradiction -------------------------------------
#
# `{w}` is the contradicting WHERE; `{d}` is the same with the
# contradiction dropped (None: the shape reads no row either way).

W = f"{ERR} AND line_no = 1 AND line_no = 2"

SHAPE_CASES = [
    ("SELECT count(*) FROM blame WHERE {w}", [(0,)]),
    ("SELECT max(line_no) FROM blame WHERE {w}", [(None,)]),
    ("SELECT sum(line_no), count(path) FROM blame WHERE {w}", [(None, 0)]),
    ("SELECT path, count(*) FROM blame WHERE {w} GROUP BY path", []),
    ("SELECT count(*) FROM blame WHERE {w} GROUP BY path", []),
    ("SELECT path FROM blame WHERE {w} LIMIT 1", []),
    ("SELECT DISTINCT path FROM blame WHERE {w}", []),
    ("SELECT path FROM blame WHERE {w} ORDER BY path", []),
    ("SELECT path, " + ERR + " FROM blame WHERE line_no = 1 AND line_no = 2", []),
    ("SELECT path FROM blame WHERE line_no = 1 AND line_no = 2 GROUP BY path HAVING " + ERR, []),
]


@pytest.mark.parametrize("template, expected", SHAPE_CASES)
def test_result_shapes_over_a_contradiction(tiny_repo, tiny_conn, template, expected):
    _check(tiny_conn, tiny_repo, template.format(w=W), expected)


@pytest.mark.parametrize("template, expected", SHAPE_CASES)
def test_result_shapes_over_a_contradiction_on_an_empty_table(tiny_repo, empty_conn, template, expected):
    _check(empty_conn, tiny_repo, template.format(w=W), expected, EMPTY_TABLES)


def test_limit_zero_reads_no_row(tiny_repo, tiny_conn):
    _check(tiny_conn, tiny_repo, f"{S} {W} LIMIT 0", [])


#: The contradiction dropped, each shape raises: it is the guard that
#: ended it, not an empty input.
SHAPE_DROPPED_CASES = [
    "SELECT count(*) FROM blame WHERE " + DROPPED,
    "SELECT max(line_no) FROM blame WHERE " + DROPPED,
    "SELECT path, count(*) FROM blame WHERE " + DROPPED + " GROUP BY path",
    "SELECT path FROM blame WHERE " + DROPPED + " LIMIT 1",
    "SELECT DISTINCT path FROM blame WHERE " + DROPPED,
    "SELECT path FROM blame WHERE " + DROPPED + " ORDER BY path",
    "SELECT path, " + ERR + " FROM blame WHERE line_no = 1",
    "SELECT path FROM blame WHERE line_no = 1 GROUP BY path HAVING " + ERR,
]


@pytest.mark.parametrize("query", SHAPE_DROPPED_CASES)
def test_dropping_the_contradiction_makes_each_shape_raise(tiny_repo, tiny_conn, query):
    _check(tiny_conn, tiny_repo, query, ERROR)


def test_the_no_rows_cases_are_not_all_empty_inputs(tiny_repo, tiny_conn):
    """`tiny` has rows: an unconstrained query returns them."""
    _check(tiny_conn, tiny_repo, "SELECT path FROM blame WHERE line_no >= 1 AND path = 'src/utils.py'", ALL_TWO)
