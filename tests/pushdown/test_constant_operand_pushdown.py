"""Work-done tests for folding a constant operand to a text literal
before a term is offered to the scan (issue #199, spec §3 "Folding a
constant operand to a literal").

`path = 'src/' || 'utils.py'` is not a column against a text literal, so
before #199 the scan rejected it and blamed every path. The optimizer now
offers a copy of the term with each foldable operand replaced by its text
literal; the `Filter` keeps the term as bound. Every case asserts on the
scan's own record (`BlameScan.blamed_paths`, `git_invocations`) and on
the `--explain` text, and, through `_check`, that the rows are SQLite's.

Counts over `tiny` (paths `feature/thing.py`, `src/utils.py`) were
measured on `main` (da09067) before the change: every shape here blamed
2 of 2 paths in 3 git invocations; the literal form
`path = 'src/utils.py'` blames 1 in 2.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from historian import cli
from historian.catalog import SCHEMAS
from historian.exec.expression import EvalError
from historian.exec.operators import Filter, Scan, child_of
from historian.plan.explain import format_expr
from historian.plan.optimizer import optimize
from historian.plan.planner import plan
from historian.sql.binder import BindError, bind
from historian.sql.lexer import tokenize
from historian.sql.parser import parse
from historian.tables.blame import BlameScan

from fixtures.build import _commit, _hash_blob, _init_repo, _run_git

from .test_blame_pushdown import TINY_PATHS, _check, _run

SRC = ["src/utils.py"]
ESCAPE_MESSAGE = "ESCAPE expression must be a single character"


def _count(where: str) -> str:
    return f"SELECT count(*) FROM blame WHERE {where}"


# --- The folded shapes blame what the literal form blames ---------------------


@pytest.mark.parametrize(
    "where",
    [
        "path = 'src/' || 'utils.py'",
        "'src/' || 'utils.py' = path",
        "path IN ('src/' || 'utils.py')",
        "path LIKE 'src/' || '%'",
        "path = ('src/' || 'utils') || '.py'",
        "path = 'src/' || 'utils.py' || ''",
    ],
)
def test_a_folded_operand_blames_what_the_literal_form_blames(tiny_repo, where):
    rows = _check(_count(where), tiny_repo, blamed=SRC, invocations=2, pushed=1)
    assert rows == [(2,)]


def test_the_literal_form_is_the_reference(tiny_repo):
    _check(_count("path = 'src/utils.py'"), tiny_repo, blamed=SRC, invocations=2, pushed=1)


def test_an_in_list_of_folded_operands_blames_in_the_lists_own_order(tiny_repo):
    rows = _check(
        _count("path IN ('src/' || 'utils.py', 'feature/' || 'thing.py')"),
        tiny_repo,
        blamed=["src/utils.py", "feature/thing.py"],
        invocations=3,
        pushed=1,
    )
    assert rows == [(3,)]


def test_a_literal_next_to_a_folded_element_still_folds(tiny_repo):
    _check(
        _count("path IN ('feature/thing.py', 'src/' || 'utils.py')"),
        tiny_repo,
        blamed=["feature/thing.py", "src/utils.py"],
        invocations=3,
        pushed=1,
    )


# --- The two AND shapes #179 regressed ----------------------------------------


def test_like_and_folded_equality_blames_one_path_and_pushes_only_the_equality(tiny_repo):
    query = _count("path LIKE 'src/%' AND path = 'src/' || 'utils.py'")
    _check(query, tiny_repo, blamed=SRC, invocations=2, pushed=1)
    _rows, scan_op, _source = _run(query, tiny_repo)
    (pushed,) = scan_op.pushed()
    assert format_expr(pushed) == "path = 'src/utils.py'"


def test_in_and_folded_equality_blames_one_path(tiny_repo):
    _check(
        _count("path IN ('src/utils.py') AND path = 'src/' || 'utils.py'"),
        tiny_repo,
        blamed=SRC,
        invocations=2,
        pushed=1,
    )


# --- A raiser is never folded, and nothing after it is offered ------------------


def _raises(query: str, repo: Path, *, blamed: list[str], invocations: int, pushed: int) -> None:
    built: list[BlameScan] = []

    def factory(r: Path) -> BlameScan:
        built.append(BlameScan(r))
        return built[-1]

    tree = optimize(plan(bind(parse(tokenize(query)), catalog=SCHEMAS), repo, tables={"blame": factory}))
    with pytest.raises(EvalError, match=ESCAPE_MESSAGE):
        list(tree.rows())
    node = tree
    while not isinstance(node, Scan):
        node = child_of(node)
    assert built[0].blamed_paths == blamed
    assert built[0].git_invocations == invocations
    assert len(node.pushed()) == pushed


def test_a_raising_operand_is_not_folded_and_raises(tiny_repo):
    _raises(
        _count("path = ('a' LIKE 'a' ESCAPE 'ab') || ''"),
        tiny_repo,
        blamed=["feature/thing.py"],
        invocations=2,
        pushed=0,
    )


def test_a_constant_term_with_a_raising_operand_is_not_evaluated_while_planning(tiny_repo):
    # A constant term never counts as a raiser (the `ConstantGuard` decides it before any
    # row), so only the operand-level `can_raise` test keeps `optimize()` from evaluating it.
    _raises(
        _count("'ab' = ('a' LIKE 'a' ESCAPE 'ab') || ''"),
        tiny_repo,
        blamed=[],
        invocations=0,
        pushed=0,
    )


def test_a_raiser_first_withholds_a_foldable_term_after_it(tiny_repo):
    _raises(
        _count("(author_name LIKE 'a' ESCAPE author_name) AND path = 'a' || 'b'"),
        tiny_repo,
        blamed=["feature/thing.py"],
        invocations=2,
        pushed=0,
    )


def test_a_foldable_term_before_a_raiser_is_offered_and_the_raiser_still_raises(tiny_repo):
    _raises(
        _count("path = 'src/' || 'utils.py' AND (author_name LIKE 'a' ESCAPE author_name)"),
        tiny_repo,
        blamed=SRC,
        invocations=2,
        pushed=1,
    )


def test_a_foldable_term_before_a_raiser_that_never_runs_returns_zero(tiny_repo):
    # `path = 'ab'` is false on every row, so the raiser never runs - SQLite too.
    # (`ESCAPE author_name` is a raiser the planner cannot make constant: a
    # `path = ...` term would fix `path` inside a `path LIKE ... ESCAPE 'ab'`
    # and the `ConstantGuard` would raise before any row.)
    rows = _check(
        _count("path = 'a' || 'b' AND (author_name LIKE 'a' ESCAPE author_name)"),
        tiny_repo,
        blamed=[],
        invocations=1,
        pushed=1,
    )
    assert rows == [(0,)]


# --- NULL and numbers are not folded, to text either --------------------------------


@pytest.fixture(scope="module")
def numbered_repo(tmp_path_factory) -> Path:
    return build_numbered_repo(tmp_path_factory.mktemp("numbered"))


NUMBERED_PATHS = ["10", "6", "Ana", "Src/Utils.py", "src/utils.py"]  # ls-tree (bytewise) order


def build_numbered_repo(dest: Path) -> Path:
    """A repository tracking files named `6`, `10`, `Ana`, `src/utils.py`
    and `Src/Utils.py`, one line each, all by author `Ana`."""
    _init_repo(dest, branch="main")
    for index, path in enumerate(["6", "10", "Ana", "src/utils.py", "Src/Utils.py"]):
        blob = _hash_blob(dest, f"content of {path}\n".encode())
        _run_git(dest, ["update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"])
    _commit(dest, "Add files", author=("Ana", "ana@example.com"), timestamp="1700000000 +0000")
    return dest


@pytest.mark.parametrize(
    ("where", "count"),
    [
        ("path = 5 + 1", 1),  # TEXT affinity: matches the file named 6
        ("path IN ('src/utils.py', 5 + 1)", 2),
        ("path = 6.0 - 0", 0),  # '6.0'
        ("path = NULL + 1", 0),
        ("path = 1 || 0", 1),  # '10'
        ("path = '1' || 0", 1),
    ],
)
def test_a_number_or_null_is_not_folded_and_the_scan_is_offered_nothing(numbered_repo, where, count):
    blamed = NUMBERED_PATHS if "||" not in where else ["10"]
    pushed = 0 if "||" not in where else 1
    rows = _check(
        _count(where),
        numbered_repo,
        blamed=blamed,
        invocations=len(blamed) + 1,
        pushed=pushed,
    )
    assert rows == [(count,)]


# --- A propagated column folds only as its value ----------------------------------


def test_a_propagated_text_column_folds_to_its_value(numbered_repo):
    query = _count("author_name = 'Ana' AND path = author_name")
    rows = _check(query, numbered_repo, blamed=["Ana"], invocations=2, pushed=1)
    assert rows == [(1,)]
    _rows, scan_op, _source = _run(query, numbered_repo)
    assert [format_expr(term) for term in scan_op.pushed()] == ["path = 'Ana'"]


def test_a_propagated_number_folds_through_its_text_concatenation(numbered_repo):
    query = _count("line_no = 1 AND path = line_no || '0'")
    rows = _check(query, numbered_repo, blamed=["10"], invocations=2, pushed=1)
    assert rows == [(1,)]
    _rows, scan_op, _source = _run(query, numbered_repo)
    assert [format_expr(term) for term in scan_op.pushed()] == ["path = '10'"]


def test_a_propagated_number_is_not_folded(numbered_repo):
    _check(
        _count("line_no = 1 AND path = line_no"),
        numbered_repo,
        blamed=NUMBERED_PATHS,
        invocations=6,
        pushed=0,
    )


# --- No fold: a column, a clock keyword; the unaccepted shapes ---------------------


@pytest.mark.parametrize("where", ["path = path || ''", "path = line_no"])
def test_a_non_constant_operand_is_not_folded(tiny_repo, where):
    _check(_count(where), tiny_repo, blamed=TINY_PATHS, invocations=3, pushed=0)


@pytest.mark.parametrize(("where", "word"), [("path = lower('A')", "lower"), ("path = CURRENT_DATE", "CURRENT_DATE")])
def test_a_function_or_a_clock_keyword_is_still_rejected_when_bound(tiny_repo, where, word):
    with pytest.raises(BindError, match=word):
        _run(_count(where), tiny_repo)


@pytest.mark.parametrize(
    "where",
    [
        "path <> 'a' || 'b'",
        "path NOT IN ('a' || 'b')",
        "path NOT LIKE 'a' || '%'",
        "path LIKE 'a' || '%' ESCAPE '!'",
        "path IN ('src/' || 'utils.py', 5 + 1)",
        "path IN ('src/' || 'utils.py', path)",
    ],
)
def test_a_shape_the_scan_cannot_use_is_offered_unchanged_and_everything_is_blamed(tiny_repo, where):
    _check(_count(where), tiny_repo, blamed=TINY_PATHS, invocations=3, pushed=0)


# --- Nothing matches --------------------------------------------------------------------


def test_nothing_matches_blames_nothing_and_aggregates_to_zero(tiny_repo):
    rows = _check(_count("path = 'no/' || 'such'"), tiny_repo, blamed=[], invocations=1, pushed=1)
    assert rows == [(0,)]


def test_nothing_matches_returns_no_rows_for_a_plain_select(tiny_repo):
    rows = _check(
        "SELECT path FROM blame WHERE path = 'no/' || 'such'", tiny_repo, blamed=[], invocations=1, pushed=1
    )
    assert rows == []


# --- The plan: the Filter keeps the original ---------------------------------------------


def test_the_filter_keeps_the_term_as_bound_and_the_scan_holds_the_copy(tiny_repo):
    bound = bind(parse(tokenize(_count("path = 'src/' || 'utils.py'"))), catalog=SCHEMAS)
    tree = optimize(plan(bound, tiny_repo, tables={"blame": BlameScan}))
    node = tree
    flt = None
    while not isinstance(node, Scan):
        if isinstance(node, Filter):
            flt = node
        node = child_of(node)
    assert flt is not None
    assert flt.predicate() is bound.where
    assert format_expr(flt.predicate()) == "path = 'src/' || 'utils.py'"
    (pushed,) = node.pushed()
    assert pushed is not bound.where
    assert format_expr(pushed) == "path = 'src/utils.py'"


def test_explain_shows_the_term_as_bound_and_the_scan_with_the_folded_literal(tiny_repo, capsys):
    ret = cli.main(["-C", str(tiny_repo), "--explain", _count("path = 'src/' || 'utils.py'")])
    out = capsys.readouterr().out
    assert ret == 0
    assert "Filter (path = 'src/' || 'utils.py')\n" in out
    assert "BlameScan (pushed: path = 'src/utils.py' -> 1 of 2 paths)" in out


def test_explain_without_pushdown_is_unchanged(tiny_repo, capsys):
    ret = cli.main(["-C", str(tiny_repo), "--explain", "--no-pushdown", _count("path = 'src/' || 'utils.py'")])
    out = capsys.readouterr().out
    assert ret == 0
    assert out == (
        "Project (count(*))\n"
        "  Aggregate (group=[], aggs=[count(*)])\n"
        "    Filter (path = 'src/' || 'utils.py')\n"
        "      BlameScan (pushed: none -> 2 of 2 paths)\n"
    )
