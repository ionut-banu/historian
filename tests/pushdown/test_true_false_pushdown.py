"""Work done with `TRUE`/`FALSE` in a `WHERE` (issue #187): the keyword
is an ordinary constant, so `path = 'src/utils.py' AND TRUE` still
pushes the path and leaves the `Filter` above the scan, and a truth
test on `path` offers the scan nothing.
"""

from __future__ import annotations

from historian.catalog import SCAN_FACTORIES, SCHEMAS
from historian.plan.explain import format_plan
from historian.plan.optimizer import optimize
from historian.plan.planner import plan
from historian.sql.binder import bind
from historian.sql.lexer import tokenize
from historian.sql.parser import parse

from pushdown.test_blame_pushdown import TINY_PATHS, _check, _run


def _explain(query: str, repo) -> str:
    tree = optimize(plan(bind(parse(tokenize(query)), catalog=SCHEMAS), repo, tables=SCAN_FACTORIES))
    return format_plan(tree)


def _has_filter(query: str, repo) -> bool:
    return any(line.strip().startswith("Filter") for line in _explain(query, repo).splitlines())


def test_path_and_true_pushes_the_path_and_keeps_the_filter(tiny_repo):
    query = "SELECT path FROM blame WHERE path = 'src/utils.py' AND TRUE"
    rows = _check(query, tiny_repo, blamed=["src/utils.py"], invocations=2, pushed=1)
    assert len(rows) == 2
    assert _has_filter(query, tiny_repo)


def test_path_and_a_truth_test_on_line_no_pushes_the_path(tiny_repo):
    query = "SELECT path FROM blame WHERE path = 'src/utils.py' AND line_no IS TRUE"
    rows = _check(query, tiny_repo, blamed=["src/utils.py"], invocations=2, pushed=1)
    assert len(rows) == 2
    assert _has_filter(query, tiny_repo)


def test_a_truth_test_on_path_offers_the_scan_nothing(tiny_repo):
    query = "SELECT path FROM blame WHERE path IS TRUE"
    rows = _check(query, tiny_repo, blamed=TINY_PATHS, invocations=3, pushed=0)
    assert rows == []
    assert _has_filter(query, tiny_repo)


def test_where_false_returns_no_row(tiny_repo):
    """`WHERE FALSE` is the constant 0 as a `WHERE` term: the Filter
    keeps no row. Whatever the scan does, the rows are SQLite's (none)."""
    for query in (
        "SELECT path FROM blame WHERE FALSE",
        "SELECT path FROM blame WHERE TRUE AND FALSE",
        "SELECT path FROM blame WHERE path = 'src/utils.py' AND FALSE",
    ):
        rows, _scan, _source = _run(query, tiny_repo)
        assert rows == []
