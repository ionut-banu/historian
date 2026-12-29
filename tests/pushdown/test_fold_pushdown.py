"""Work done under a parse-time fold (issue #185, spec §3 "Parse-time
folds"): `WHERE path = 'src/utils.py' AND 0` is the one term `0`, so the
scan is offered nothing and decided nothing: no path is blamed and git
is never started. `ConstantGuard` ends the query before the scan reads
its first row, as it does for a written `WHERE 0`.
"""

from __future__ import annotations

import pytest

from pushdown.test_blame_pushdown import _check

FOLDED = [
    "SELECT path FROM blame WHERE path = 'src/utils.py' AND 0",
    "SELECT path FROM blame WHERE 0 AND path = 'src/utils.py'",
    "SELECT path FROM blame WHERE path = 'src/utils.py' AND zz1 AND 0",
    "SELECT path FROM blame WHERE path IN () AND path = 'src/utils.py'",
    "SELECT path FROM blame WHERE path = 'src/utils.py' AND path IN ()",
    "SELECT path FROM blame WHERE path = 'src/utils.py' AND (line_no > 1 AND 0)",
    "SELECT path FROM blame WHERE path AND 0",
    "SELECT path FROM blame WHERE 0",
]


@pytest.mark.parametrize("query", FOLDED)
def test_a_folded_where_blames_nothing_and_starts_no_git(tiny_repo, query):
    rows = _check(query, tiny_repo, blamed=[], invocations=0, pushed=0)
    assert rows == []


def test_the_unfolded_neighbour_still_pushes(tiny_repo):
    # `AND 1` is not a fold: the path term is still offered to the scan.
    rows = _check(
        "SELECT path FROM blame WHERE path = 'src/utils.py' AND 1",
        tiny_repo,
        blamed=["src/utils.py"],
        invocations=2,
        pushed=1,
    )
    assert len(rows) == 2
