"""An empty `IN` over an erroring operand, in every clause, against SQLite
(issue #174, spec §3 "`HAVING` terms that move below the aggregate" and
"Expression evaluation").

`x IN ()` is false without evaluating `x` in condition context (`WHERE`,
a `HAVING` that is the root or an `AND`/`OR`/`NOT` operand) and evaluates
`x` in value context (the select list, `ORDER BY`, `GROUP BY`, or under
`+ 1`, `= 0`, `IS NULL`). Historian needs no clause flag for this: the
planner rewrites `x IN ()` to `0 AND x` and moves or keeps `x` as any
other term. These cases were written after the fact - they all passed the
day they were written, so there was no "fails first" step; the HAVING
ones were run once against a planner that left `x IN ()` unplanned to
confirm they can fail.

`ERR` is `path LIKE 'a' ESCAPE 'ab'`, `CONSTERR` the column-free
`'a' LIKE 'a' ESCAPE 'ab'`, `AGG` an aggregate operand. Each case pins
SQLite's outcome (`ERROR` or exact rows) over `tiny` and over an empty
`blame`, then checks historian with and without pushdown (`_check`).
"""

from __future__ import annotations

import pytest

from differential.test_constant_guard import (
    CONSTERR,
    EMPTY_TABLES,
    ERR,
    ERROR,
    _check,
    empty_conn,
    tiny_conn,
)

__all__ = ["empty_conn", "tiny_conn"]

AGG = "max(path) LIKE 'a' ESCAPE 'ab'"
G = "SELECT path FROM blame GROUP BY path HAVING"
C = "SELECT count(*) FROM blame HAVING"
TWO = [("feature/thing.py",), ("src/utils.py",)]
ALL = [("feature/thing.py",), ("src/utils.py",), ("src/utils.py",)]

# (query, expected over tiny, expected over an empty blame)
CASES = [
    # HAVING root, group-key operand.
    (f"{G} ({ERR}) IN ()", ERROR, []),
    (f"{G} NOT (({ERR}) IN ())", TWO, []),
    (f"{G} ({ERR}) NOT IN ()", TWO, []),
    (f"{G} NOT (({ERR}) NOT IN ())", [], []),
    # Group-key operand with an aggregate beside it.
    (f"{G} count(*) > 0 AND ({ERR}) IN ()", ERROR, []),
    (f"{G} ({ERR}) IN () AND count(*) > 0", ERROR, []),
    (f"{G} ({ERR}) IN () OR count(*) > 0", TWO, []),
    (f"{G} count(*) > 0 OR ({ERR}) IN ()", TWO, []),
    (f"{G} count(*) > 5 AND NOT (({ERR}) IN ())", [], []),
    (f"{G} count(*) > 5 AND ({ERR}) IN ()", ERROR, []),
    (f"{G} ({ERR}) IN () AND count(*) > 5", ERROR, []),
    # Aggregate operand, with a GROUP BY.
    (f"{G} ({AGG}) IN ()", [], []),
    (f"{G} ({AGG}) NOT IN ()", TWO, []),
    (f"{G} NOT (({AGG}) IN ())", TWO, []),
    (f"{G} (({AGG}) IN ()) = 0", ERROR, []),
    (f"{G} (({AGG}) IN ()) IS NULL", ERROR, []),
    (f"{G} (({AGG}) IN ()) + 1", ERROR, []),
    (f"{G} count(*) > 0 AND ({AGG}) IN ()", [], []),
    (f"{G} ({AGG}) IN () AND count(*) > 0", [], []),
    (f"{G} ({AGG}) IN () OR count(*) > 0", TWO, []),
    # Aggregate operand, no GROUP BY (one aggregate row always exists).
    (f"{C} ({AGG}) IN ()", [], []),
    (f"{C} ({AGG}) NOT IN ()", [(3,)], [(0,)]),
    (f"{C} (({AGG}) IN ()) = 0", ERROR, ERROR),
    (f"{C} (({AGG}) IN ()) IS NULL", ERROR, ERROR),
    (f"{C} (({AGG}) IN ()) + 1", ERROR, ERROR),
    (f"{C} count(*) > 0 AND ({AGG}) IN ()", [], []),
    (f"{C} ({AGG}) IN () AND count(*) > 0", [], []),
    (f"SELECT count(*) FROM blame WHERE line_no < 0 HAVING ({AGG}) IN ()", [], []),
    (f"SELECT count(*) FROM blame WHERE line_no < 0 HAVING (({AGG}) IN ()) = 0", ERROR, ERROR),
    # Column-free operand (an existing case covers some; the rest are cheap).
    (f"{G} ({CONSTERR}) IN ()", ERROR, ERROR),
    (f"{G} ({CONSTERR}) NOT IN ()", TWO, []),
    (f"{C} ({CONSTERR}) IN ()", [], []),
    (f"{C} ({CONSTERR}) NOT IN ()", [(3,)], [(0,)]),
]

# Value context over the group key: each raises over tiny, nothing over empty.
WRAPPERS = ["{e}", "({e}) + 1", "({e}) = 0", "({e}) IS NULL"]
OPERATORS = ["IN ()", "NOT IN ()"]
VALUE_CASES = []
for wrapper in WRAPPERS:
    for operator in OPERATORS:
        term = wrapper.format(e=f"({ERR}) {operator}")
        # HAVING needs a wrapped root: bare `x IN ()` is condition context.
        if wrapper != "{e}":
            VALUE_CASES.append((f"{G} {term}", ERROR, []))
        VALUE_CASES.append((f"SELECT path FROM blame ORDER BY {term}", ERROR, []))
        VALUE_CASES.append((f"SELECT count(*) FROM blame GROUP BY {term}", ERROR, []))
        VALUE_CASES.append((f"SELECT {term} FROM blame", ERROR, []))
        # Nothing matches: no row is ever evaluated.
        VALUE_CASES.append((f"SELECT path FROM blame WHERE line_no < 0 ORDER BY {term}", [], []))
        # WHERE: bare is condition context, wrapped is value context.
        if wrapper == "{e}":
            VALUE_CASES.append((f"SELECT path FROM blame WHERE {term}", [] if operator == "IN ()" else ALL, []))
        else:
            VALUE_CASES.append((f"SELECT path FROM blame WHERE {term}", ERROR, []))

ALL_CASES = CASES + VALUE_CASES


def _tiny(case):
    return case[0], case[1]


def _empty(case):
    return case[0], case[2]


@pytest.mark.parametrize("query, expected", [_tiny(c) for c in ALL_CASES])
def test_empty_in_over_an_erroring_operand(tiny_repo, tiny_conn, query, expected):
    _check(tiny_conn, tiny_repo, query, expected)


@pytest.mark.parametrize("query, expected", [_empty(c) for c in ALL_CASES])
def test_empty_in_over_an_erroring_operand_on_empty_input(tiny_repo, empty_conn, query, expected):
    _check(empty_conn, tiny_repo, query, expected, EMPTY_TABLES)
