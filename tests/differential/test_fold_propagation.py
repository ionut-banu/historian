"""Which `WHERE` conjuncts are propagation sources after SQLite's parse-time
folds, against SQLite (issue #191, spec §3 "Constant propagation in
`WHERE`" and "Parse-time folds").

SQLite folds `x AND 0` and `x IN ()` while parsing, so a dropped operand
is no propagation source and a constant guard `ERR` beside it is decided
by what is left. `LIKE` is the call that blocks a fold (`abs`/`length`
are not implemented, #183). `ERR` is `path LIKE 'a' ESCAPE 'ab'`, `ERRA`
the same over `author_name`, `CONSTERR` is `('a' LIKE 'a' ESCAPE 'ab')`;
`zz1` is no column. The folds are pinned in `test_parse_time_fold.py`;
this file pins the order - the fold before propagation reads the tree.

Every case pins SQLite's own outcome first (`ERROR` for the escape
message, or the exact rows, measured on the pinned oracle, Python
`sqlite3` 3.50.4) over `tiny` and over an empty `blame`, and then
`_check` compares historian with it with pushdown and `--no-pushdown`.
`_check` asserts the error message is SQLite's, so no case passes by
both engines failing for another reason. Each tuple is
`(query, over tiny, over the empty table)`.
"""

from __future__ import annotations

import pytest

from differential.test_constant_guard import (
    ALL,
    CONSTERR,
    EMPTY_TABLES,
    ERR,
    ERROR,
    _check,
    empty_conn,  # noqa: F401  (fixture)
    tiny_conn,  # noqa: F401  (fixture)
)

ERRA = "author_name LIKE 'a' ESCAPE 'ab'"
S = "SELECT path FROM blame WHERE"
G = "SELECT path FROM blame GROUP BY path HAVING"

CASES = [
    (f"{S} {ERR} AND ((0 AND path = 'x') AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (0 AND path = 'x')", [], []),
    (f"{S} 1 AND {ERR} AND (0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 0) AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (path = 'x' AND 0)", [], []),
    (f"{S} 1 AND {ERR} AND (path = 'x' AND 0)", [], []),
    (f"{S} {ERR} AND ((0 AND line_no = 1) AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (0 AND line_no = 1)", [], []),
    (f"{S} 1 AND {ERR} AND (0 AND line_no = 1)", [], []),
    (f"{S} {ERR} AND ((line_no = 1 AND 0) AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (line_no = 1 AND 0)", [], []),
    (f"{S} 1 AND {ERR} AND (line_no = 1 AND 0)", [], []),
    (f"{S} {ERR} AND ((0 AND 0 AND path = 'x') AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (0 AND 0 AND path = 'x')", [], []),
    (f"{S} 1 AND {ERR} AND (0 AND 0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND (((path = 'x' AND 0) AND 1) AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT ((path = 'x' AND 0) AND 1)", [], []),
    (f"{S} 1 AND {ERR} AND ((path = 'x' AND 0) AND 1)", [], []),
    (f"{S} {ERR} AND ((path IN () AND path = 'x') AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (path IN () AND path = 'x')", [], []),
    (f"{S} 1 AND {ERR} AND (path IN () AND path = 'x')", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 1 IN ()) AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (path = 'x' AND 1 IN ())", [], []),
    (f"{S} 1 AND {ERR} AND (path = 'x' AND 1 IN ())", [], []),
    (f"{S} {ERR} AND ((zz1 AND 0 AND path = 'x') AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (zz1 AND 0 AND path = 'x')", [], []),
    (f"{S} 1 AND {ERR} AND (zz1 AND 0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 00) AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (path = 'x' AND 00)", [], []),
    (f"{S} 1 AND {ERR} AND (path = 'x' AND 00)", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND (0)) AND 1)", [], []),
    (f"{S} {ERR} AND NOT NOT (path = 'x' AND (0))", [], []),
    (f"{S} 1 AND {ERR} AND (path = 'x' AND (0))", [], []),
    (f"{S} {ERR} AND (0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND 1 IN ()", [], []),
    (f"{S} {ERR} AND path IN ()", [], []),
    (f"{S} {ERR} AND (0 AND path = 'x')", [], []),
    (f"{S} (0 AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (0 AND path = 'x')", [], []),
    (f"{S} NOT ({ERR} AND (0 AND path = 'x'))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND NOT (0 AND path = 'x')", ERROR, []),
    (f"{S} {ERR} AND ((0 AND path = 'x') OR 1=0)", [], []),
    (f"{S} {ERR} AND ((0 AND path = 'x') OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (0 AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND (0 AND path = 'x') AND line_no = 2", [], []),
    (f"{S} {ERR} AND (path = 'x' AND 0)", [], []),
    (f"{S} (path = 'x' AND 0) AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (path = 'x' AND 0)", [], []),
    (f"{S} NOT ({ERR} AND (path = 'x' AND 0))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (path = 'x' AND 0)", [], []),
    (f"{S} {ERR} AND NOT (path = 'x' AND 0)", ERROR, []),
    (f"{S} {ERR} AND ((path = 'x' AND 0) OR 1=0)", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 0) OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (path = 'x' AND 0) AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (path = 'x' AND 0)", [], []),
    (f"{S} {ERR} AND (path = 'x' AND 0) AND line_no = 2", [], []),
    (f"{S} {ERR} AND (0 AND line_no = 1)", [], []),
    (f"{S} (0 AND line_no = 1) AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (0 AND line_no = 1)", [], []),
    (f"{S} NOT ({ERR} AND (0 AND line_no = 1))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (0 AND line_no = 1)", [], []),
    (f"{S} {ERR} AND NOT (0 AND line_no = 1)", ERROR, []),
    (f"{S} {ERR} AND ((0 AND line_no = 1) OR 1=0)", [], []),
    (f"{S} {ERR} AND ((0 AND line_no = 1) OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (0 AND line_no = 1) AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (0 AND line_no = 1)", [], []),
    (f"{S} {ERR} AND (0 AND line_no = 1) AND line_no = 2", [], []),
    (f"{S} {ERR} AND (line_no = 1 AND 0)", [], []),
    (f"{S} (line_no = 1 AND 0) AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (line_no = 1 AND 0)", [], []),
    (f"{S} NOT ({ERR} AND (line_no = 1 AND 0))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (line_no = 1 AND 0)", [], []),
    (f"{S} {ERR} AND NOT (line_no = 1 AND 0)", ERROR, []),
    (f"{S} {ERR} AND ((line_no = 1 AND 0) OR 1=0)", [], []),
    (f"{S} {ERR} AND ((line_no = 1 AND 0) OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (line_no = 1 AND 0) AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (line_no = 1 AND 0)", [], []),
    (f"{S} {ERR} AND (line_no = 1 AND 0) AND line_no = 2", [], []),
    (f"{S} {ERR} AND (0 AND 0 AND path = 'x')", [], []),
    (f"{S} (0 AND 0 AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (0 AND 0 AND path = 'x')", [], []),
    (f"{S} NOT ({ERR} AND (0 AND 0 AND path = 'x'))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (0 AND 0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND NOT (0 AND 0 AND path = 'x')", ERROR, []),
    (f"{S} {ERR} AND ((0 AND 0 AND path = 'x') OR 1=0)", [], []),
    (f"{S} {ERR} AND ((0 AND 0 AND path = 'x') OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (0 AND 0 AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (0 AND 0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND (0 AND 0 AND path = 'x') AND line_no = 2", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 0) AND 1)", [], []),
    (f"{S} ((path = 'x' AND 0) AND 1) AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND ((path = 'x' AND 0) AND 1)", [], []),
    (f"{S} NOT ({ERR} AND ((path = 'x' AND 0) AND 1))", ALL, []),
    (f"{S} ({ERR} OR 0) AND ((path = 'x' AND 0) AND 1)", [], []),
    (f"{S} {ERR} AND NOT ((path = 'x' AND 0) AND 1)", ERROR, []),
    (f"{S} {ERR} AND (((path = 'x' AND 0) AND 1) OR 1=0)", [], []),
    (f"{S} {ERR} AND (((path = 'x' AND 0) AND 1) OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND ((path = 'x' AND 0) AND 1) AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND ((path = 'x' AND 0) AND 1)", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 0) AND 1) AND line_no = 2", [], []),
    (f"{S} {ERR} AND (path IN () AND path = 'x')", [], []),
    (f"{S} (path IN () AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (path IN () AND path = 'x')", [], []),
    (f"{S} NOT ({ERR} AND (path IN () AND path = 'x'))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (path IN () AND path = 'x')", [], []),
    (f"{S} {ERR} AND NOT (path IN () AND path = 'x')", ERROR, []),
    (f"{S} {ERR} AND ((path IN () AND path = 'x') OR 1=0)", [], []),
    (f"{S} {ERR} AND ((path IN () AND path = 'x') OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (path IN () AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (path IN () AND path = 'x')", [], []),
    (f"{S} {ERR} AND (path IN () AND path = 'x') AND line_no = 2", [], []),
    (f"{S} {ERR} AND (path = 'x' AND 1 IN ())", [], []),
    (f"{S} (path = 'x' AND 1 IN ()) AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (path = 'x' AND 1 IN ())", [], []),
    (f"{S} NOT ({ERR} AND (path = 'x' AND 1 IN ()))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (path = 'x' AND 1 IN ())", [], []),
    (f"{S} {ERR} AND NOT (path = 'x' AND 1 IN ())", ERROR, []),
    (f"{S} {ERR} AND ((path = 'x' AND 1 IN ()) OR 1=0)", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 1 IN ()) OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (path = 'x' AND 1 IN ()) AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (path = 'x' AND 1 IN ())", [], []),
    (f"{S} {ERR} AND (path = 'x' AND 1 IN ()) AND line_no = 2", [], []),
    (f"{S} {ERR} AND (zz1 AND 0 AND path = 'x')", [], []),
    (f"{S} (zz1 AND 0 AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (zz1 AND 0 AND path = 'x')", [], []),
    (f"{S} NOT ({ERR} AND (zz1 AND 0 AND path = 'x'))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (zz1 AND 0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND NOT (zz1 AND 0 AND path = 'x')", ERROR, []),
    (f"{S} {ERR} AND ((zz1 AND 0 AND path = 'x') OR 1=0)", [], []),
    (f"{S} {ERR} AND ((zz1 AND 0 AND path = 'x') OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (zz1 AND 0 AND path = 'x') AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (zz1 AND 0 AND path = 'x')", [], []),
    (f"{S} {ERR} AND (zz1 AND 0 AND path = 'x') AND line_no = 2", [], []),
    (f"{S} {ERR} AND (path = 'x' AND 00)", [], []),
    (f"{S} (path = 'x' AND 00) AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (path = 'x' AND 00)", [], []),
    (f"{S} NOT ({ERR} AND (path = 'x' AND 00))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (path = 'x' AND 00)", [], []),
    (f"{S} {ERR} AND NOT (path = 'x' AND 00)", ERROR, []),
    (f"{S} {ERR} AND ((path = 'x' AND 00) OR 1=0)", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND 00) OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (path = 'x' AND 00) AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (path = 'x' AND 00)", [], []),
    (f"{S} {ERR} AND (path = 'x' AND 00) AND line_no = 2", [], []),
    (f"{S} {ERR} AND (path = 'x' AND (0))", [], []),
    (f"{S} (path = 'x' AND (0)) AND {ERR}", [], []),
    (f"{S} {ERR} AND 1 = 1 AND (path = 'x' AND (0))", [], []),
    (f"{S} NOT ({ERR} AND (path = 'x' AND (0)))", ALL, []),
    (f"{S} ({ERR} OR 0) AND (path = 'x' AND (0))", [], []),
    (f"{S} {ERR} AND NOT (path = 'x' AND (0))", ERROR, []),
    (f"{S} {ERR} AND ((path = 'x' AND (0)) OR 1=0)", [], []),
    (f"{S} {ERR} AND ((path = 'x' AND (0)) OR path = 'x')", ERROR, []),
    (f"{S} {ERRA} AND (path = 'x' AND (0)) AND {ERR}", [], []),
    (f"{S} {ERR} AND line_no = 2 AND (path = 'x' AND (0))", [], []),
    (f"{S} {ERR} AND (path = 'x' AND (0)) AND line_no = 2", [], []),
    (f"{S} {ERR} AND (('a' LIKE 'b') AND 0 AND path = 'x')", ERROR, ERROR),
    (f"{S} {ERR} AND (path = 'x' AND {CONSTERR} AND 0)", ERROR, ERROR),
    (f"{S} {ERR} AND (0 AND path = 'x' AND {CONSTERR})", [], []),
    (f"{S} {ERR} AND ((path LIKE 'x') AND 0 AND path = 'x')", ERROR, ERROR),
    (f"{S} {ERR} AND (path = 'x' AND ('a' LIKE 'b') IN ())", ERROR, ERROR),
    (f"{S} {ERR} AND ((path LIKE 'z') IN () AND path = 'x')", ERROR, ERROR),
    (f"{S} {ERR} AND ((path = 'x') LIKE 'z') IN ()", [], []),
    (f"{S} {ERR} AND (0 AND path = 'q') AND line = path || ''", [], []),
    (f"{S} {ERRA} AND path = 'q' AND (0 AND author_name = path || '')", [], []),
    (f"{S} {ERRA} AND path = 'q' AND (author_name = path || '' AND 0)", [], []),
    (f"{S} {ERR} AND (0 AND line_no = 2 + 3)", [], []),
    (f"{S} {ERR} AND (line_no = 2 + 3 AND 0)", [], []),
    (f"{S} {ERR} AND (0 AND path = 'a' || 'b')", [], []),
    (f"{S} {ERR} AND (line_no = {CONSTERR} AND 0)", [], []),
    (f"{S} line_no = {CONSTERR} AND (0 AND path = 'x')", [], []),
    (f"{S} NOT (line_no = 7 AND {ERR}) AND (0 AND line_no = 7)", [], []),
    (f"{S} NOT (line_no = 7 AND {ERR}) AND line_no = 7 AND (line_no = 8 AND 0)", [], []),
    (f"{S} {ERR} AND path = 'zzz' || '' AND 1 IN ()", ERROR, ERROR),
    (f"{S} {ERR} AND path = 'zzz' || '' AND 0", ERROR, ERROR),
    (f"{S} {ERR} AND path = 'zzz' || '' AND path = 'q'", ERROR, ERROR),
    (f"{G} max({ERR}) AND (0 AND path = 'x')", ERROR, []),
    (f"{G} (0 AND path = 'x') AND max({ERR})", ERROR, []),
    (f"{G} {ERR} AND path IN ()", ERROR, []),
    (f"{G} {ERR} AND 1 IN ()", ERROR, []),
    (f"SELECT count(*) FROM blame WHERE {ERR} AND (0 AND path = 'x')", [(0,)], [(0,)]),
    (f"SELECT path, count(*) FROM blame WHERE {ERR} AND (0 AND path = 'x') GROUP BY path", [], []),
    (f"SELECT count(*) FROM blame WHERE {ERR} AND 1 IN ()", [(0,)], [(0,)]),

]


def test_the_case_table_is_not_trivially_small():
    assert len(CASES) >= 100
    assert any(tiny == ERROR for _, tiny, _ in CASES)
    assert any(tiny == ALL for _, tiny, _ in CASES)


@pytest.mark.parametrize("query, expected, _empty", CASES)
def test_over_tiny(tiny_repo, tiny_conn, query, expected, _empty):
    _check(tiny_conn, tiny_repo, query, expected)


@pytest.mark.parametrize("query, _tiny, expected", CASES)
def test_over_an_empty_table(tiny_repo, empty_conn, query, _tiny, expected):
    _check(empty_conn, tiny_repo, query, expected, EMPTY_TABLES)
