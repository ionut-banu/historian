"""The first differential case set, against `blame` (issue #59, spec
§4). Every case runs the same query through SQLite (loaded from an
unfiltered `BlameScan`, per `conftest.py`'s step 1) and through
historian's own pipeline, and asserts the rows agree - except the
known-disagreement cases at the bottom, which assert what historian
does today because there is nothing to diff yet (see each section's
own comment).

`tiny_repo` is the default fixture for general `WHERE`/expression
semantics; `awkward_repo` is reserved for cases that specifically
exercise unicode, quoting, or binary content - not every case runs
against both, which would double the suite for no signal (grooming's
own conclusion, recorded on #59).

Query shapes deliberately absent - not skipped, not xfail - because
the grammar to write them does not parse yet at all (confirmed live
for each, per #59's Spec section): `ORDER BY`, `GROUP BY`, `HAVING`,
`LIMIT`, `OFFSET`, `DISTINCT`, `JOIN`, `CASE`, and any aggregate
(`count`/`sum`/`avg`/`min`/`max`). #60 and #61 add these.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterator, Sequence

import pytest

from historian.catalog import SCHEMAS
from historian.exec.expression import EvalError
from historian.exec.operators import Filter, Scan, ScanSource, child_of
from historian.plan.optimizer import optimize
from historian.plan.planner import ScanFactory, plan
from historian.schema import Row
from historian.sql.binder import BindError, bind
from historian.sql.lexer import LexError, tokenize
from historian.sql.parser import ParseError, parse
from historian.tables.blame import BLAME_SCHEMA, BlameScan

from differential.atof_gate import PINNED_VECTORS, skip_unless_atof_gate_open
from differential.conftest import (
    assert_rows_match,
    create_table_sql,
    load_unfiltered,
    run_historian,
    scan_all_rows,
)


def _assert_differential(repo, query: str) -> None:
    """Steps 1-5 end to end for one query against the real `blame`
    table: load SQLite unfiltered (steps 1-2), run the query through
    both engines (steps 3-4), and compare (step 5)."""
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    _, historian_rows = run_historian(query, repo)
    assert_rows_match(sqlite_rows, historian_rows)


# --- Harness unit tests -----------------------------------------------
#
# These prove the mechanism itself, per #59's own acceptance criteria,
# rather than any one query shape.


class _SpySource:
    """A minimal `ScanSource` recording every `.scan()` call it
    receives - used only to prove the loader (step 1) and the
    query-runner (step 4) are two independent call sites, each
    reaching `.scan()` exactly once, with nothing pushed. Shaped like
    `tests/test_planner.py`'s own `_FakeSource`, but against
    `BLAME_SCHEMA` so a query naming real `blame` columns binds."""

    schema = BLAME_SCHEMA

    def __init__(self, rows: Sequence[Row]) -> None:
        self._rows = rows
        self.scan_calls: list[Sequence[object]] = []

    def capabilities(self) -> set[str]:
        return set()

    def scan(self, pushed: Sequence[object] = ()) -> Iterator[Row]:
        self.scan_calls.append(pushed)
        yield from self._rows


def test_loader_and_query_runner_are_two_independent_call_sites(tmp_path):
    """The checkable half of #59's pushdown-separation criterion: a
    spy `ScanSource` run through both `scan_all_rows`/`load_unfiltered`
    (step 1) and `run_historian` (step 4) records exactly two `.scan()`
    calls - one from each - both with `pushed=()`. This is what stands
    in today for "pushdown disabled" vs "pushdown enabled": they are
    the same call only because M4's negotiation does not exist yet,
    and this test pins that they are the same call *by construction of
    two independent code paths*, not by coincidence of one shared
    call."""
    spy = _SpySource([("a.py", 1, "line", "hash", "Ana", "ana@x.com", "2020-01-01T00:00:00Z")])
    factory: ScanFactory = lambda repo: spy  # noqa: E731

    load_unfiltered(factory, tmp_path, BLAME_SCHEMA, "blame")
    run_historian("SELECT path FROM blame", tmp_path, tables={"blame": factory})

    assert spy.scan_calls == [(), ()]


def test_create_table_sql_uses_column_type_value_for_any_schema():
    """The `CREATE TABLE` criterion: generated from a `Schema` with one
    column of each `ColumnType`, not hardcoded to `BLAME_SCHEMA` -
    checked via `sqlite3` that the affinities actually match, not just
    that the DDL text looks right."""
    import sqlite3

    from historian.schema import Column, ColumnType, Schema

    schema = Schema(
        columns=(
            Column("t", ColumnType.TEXT),
            Column("i", ColumnType.INTEGER),
            Column("r", ColumnType.REAL),
        )
    )
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(create_table_sql("t1", schema))

        info = {row[1]: row[2] for row in conn.execute('PRAGMA table_info("t1")').fetchall()}
        assert info == {"t": "TEXT", "i": "INTEGER", "r": "REAL"}

        # A TEXT column keeps a numeric-looking string as TEXT - no
        # coercion surprise - and INTEGER/REAL keep their own types.
        conn.execute('INSERT INTO "t1" VALUES (?, ?, ?)', ("123", 1, 1.5))
        typeof_row = conn.execute('SELECT typeof(t), typeof(i), typeof(r) FROM "t1"').fetchone()
        assert typeof_row == ("text", "integer", "real")
    finally:
        conn.close()


def test_awkward_scan_round_trips_through_sqlite_load(awkward_repo):
    """Loading `BlameScan(awkward_repo).scan()` into the generated
    table and reading every row back round-trips exactly - the
    unicode path, the quoted-and-spaced path, and the binary file's
    blamed line included - compared directly against the original
    scan output, with no query involved yet."""
    original = scan_all_rows(BlameScan, awkward_repo)

    conn = load_unfiltered(BlameScan, awkward_repo, BLAME_SCHEMA, "blame")
    try:
        round_tripped = conn.execute('SELECT * FROM "blame" ORDER BY rowid').fetchall()
    finally:
        conn.close()

    assert round_tripped == original
    round_tripped_paths = {row[0] for row in round_tripped}
    assert "café.py" in round_tripped_paths
    assert 'a "quoted" name.txt' in round_tripped_paths
    assert "binary.bin" in round_tripped_paths


def test_type_strict_comparison_catches_bool_vs_int_mismatch():
    """The type-strictness criterion, load-bearing and checkable on
    its own: `[(True,)]` (historian's actual output shape for `SELECT
    1 = 1 FROM blame`) must be reported as a **mismatch** against
    `[(1,)]` (SQLite's actual answer for the same query) - not a match
    via Python's `True == 1`. A comparator using bare `==` passes this
    pair and is structurally blind to #48; this is the test that
    proves `assert_rows_match` is not that comparator."""
    with pytest.raises(AssertionError):
        assert_rows_match([(1,)], [(True,)])


def test_null_containing_rows_sort_and_compare_without_raising():
    """A second unit test: a `NULL`-containing row list sorts and
    compares without raising - Python's bare `sorted()` raises
    `TypeError` comparing `None` to an `int`, which `values.order_key`
    (routed through by `assert_rows_match`) does not."""
    assert_rows_match([(None, 1), (1, None)], [(1, None), (None, 1)])


def test_ordered_with_no_key_positions_and_no_tie_free_proof_raises():
    """Issue #80: the call QA got through on #61 -
    `assert_rows_match(ordered=True)` with neither `key_positions` nor
    `tie_free_proof` - must be impossible to write without hitting an
    error. No fixture is needed: this is a property of the harness
    itself, checked with fabricated rows whose length already agrees,
    so nothing but the missing-proof dispatch can be what raises."""
    with pytest.raises(ValueError):
        assert_rows_match([("a",)], [("a",)], ordered=True)


def test_tie_free_proof_with_unequal_totals_raises_before_comparing_rows():
    """`tie_free_proof=(3, 2)` claims 3 rows collapse into only 2
    distinct key tuples - i.e. a tie - so the harness must refuse to
    trust positional order at all, before ever comparing a single row,
    and its message must name both numbers so a failure is
    diagnosable without re-deriving them."""
    with pytest.raises(AssertionError) as excinfo:
        assert_rows_match(
            [("a",), ("b",), ("c",)],
            [("a",), ("b",), ("c",)],
            ordered=True,
            tie_free_proof=(3, 2),
        )
    message = str(excinfo.value)
    assert "3" in message
    assert "2" in message


def test_tie_free_proof_with_equal_totals_and_matching_order_passes():
    """A valid, tie-free proof (`total == distinct`) licenses the
    positional fallback comparison, which passes when the two engines'
    rows genuinely agree in order."""
    assert_rows_match(
        [("a",), ("b",), ("c",)],
        [("a",), ("b",), ("c",)],
        ordered=True,
        tie_free_proof=(3, 3),
    )


def test_tie_free_proof_with_equal_totals_but_reordered_rows_still_fails():
    """A tie-free proof only licenses a positional comparison - it
    does not relax it. Two row sequences that differ only in order
    must still fail, proving the fallback is still exact, not merely
    a length check in disguise."""
    with pytest.raises(AssertionError):
        assert_rows_match(
            [("a",), ("b",), ("c",)],
            [("c",), ("b",), ("a",)],
            ordered=True,
            tie_free_proof=(3, 3),
        )


# --- Harness unit tests: exact cell comparison (issue #110) -------------
#
# Spec §4, "Compare": two cells match only if they have the same Python
# type and, for REAL, the same `float.hex()` - so `0.0` and `-0.0` are
# different cells, as are two doubles one ULP apart. A NaN on either
# side is a failure of its own. No repository is involved in any of
# these: they are properties of `assert_rows_match` alone.

_ZERO_SIGN_MODES = [
    pytest.param({}, id="multiset"),
    pytest.param({"ordered": True, "key_positions": (0,)}, id="key-positions"),
    pytest.param({"ordered": True, "tie_free_proof": (1, 1)}, id="tie-free-proof"),
]


@pytest.mark.parametrize("mode", _ZERO_SIGN_MODES)
@pytest.mark.parametrize(
    "sqlite_rows,historian_rows",
    [
        pytest.param([(0.0,)], [(-0.0,)], id="pos-vs-neg"),
        pytest.param([(-0.0,)], [(0.0,)], id="neg-vs-pos"),
    ],
)
def test_exact_comparison_rejects_zero_of_the_other_sign(mode, sqlite_rows, historian_rows):
    with pytest.raises(AssertionError):
        assert_rows_match(sqlite_rows, historian_rows, **mode)


@pytest.mark.parametrize("mode", _ZERO_SIGN_MODES[:2])
def test_exact_comparison_rejects_zero_of_the_other_sign_beside_other_columns(mode):
    """The key column ties under `order_key`, so in `key_positions`
    mode the zero lands in one group and the exact rule has to catch it
    inside the group's multiset compare."""
    with pytest.raises(AssertionError):
        assert_rows_match([(1, 0.0)], [(1, -0.0)], **mode)


def test_same_signed_zero_multiset_in_different_order_passes():
    assert_rows_match([(0.0,), (-0.0,)], [(-0.0,), (0.0,)])


def test_same_signed_zero_multiset_in_different_order_passes_inside_a_tied_group():
    """`0.0` and `-0.0` tie under `ORDER BY`, so they form one group
    whose rows are compared as an exact multiset."""
    assert_rows_match(
        [(0.0, "a"), (-0.0, "b")],
        [(-0.0, "b"), (0.0, "a")],
        ordered=True,
        key_positions=(0,),
    )


def test_signed_zero_multisets_with_different_counts_fail():
    with pytest.raises(AssertionError):
        assert_rows_match([(0.0,), (-0.0,)], [(0.0,), (0.0,)])


@pytest.mark.parametrize(
    "sqlite_rows,historian_rows",
    [
        pytest.param([(1.0,)], [(1,)], id="real-vs-int"),
        pytest.param([(1,)], [(1.0,)], id="int-vs-real"),
        pytest.param([(0.3,)], [(0.1 + 0.2,)], id="one-ulp-apart"),
        pytest.param([(math.inf,)], [(-math.inf,)], id="inf-vs-neg-inf"),
        pytest.param([(None,)], [(0,)], id="null-vs-zero"),
        pytest.param([(0,)], [(None,)], id="zero-vs-null"),
    ],
)
def test_exact_comparison_rejects(sqlite_rows, historian_rows):
    with pytest.raises(AssertionError):
        assert_rows_match(sqlite_rows, historian_rows)


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([(1.0,)], id="real"),
        pytest.param([(None,)], id="null"),
        pytest.param([(math.inf,), (-math.inf,)], id="infinities"),
    ],
)
def test_exact_comparison_accepts_identical_cells(rows):
    assert_rows_match(rows, list(rows))


_NAN_MESSAGE = (
    "NaN cannot appear in a SQLite result; a NaN in historian's output is an "
    "engine bug, a NaN in SQLite's is impossible"
)


@pytest.mark.parametrize("mode", _ZERO_SIGN_MODES)
@pytest.mark.parametrize(
    "sqlite_rows,historian_rows",
    [
        pytest.param([(math.nan,)], [(math.nan,)], id="both"),
        pytest.param([(1.0,)], [(math.nan,)], id="historian"),
        pytest.param([(math.nan,)], [(1.0,)], id="sqlite"),
    ],
)
def test_nan_on_either_side_is_its_own_failure(mode, sqlite_rows, historian_rows):
    with pytest.raises(AssertionError) as excinfo:
        assert_rows_match(sqlite_rows, historian_rows, **mode)
    assert _NAN_MESSAGE in str(excinfo.value)


@pytest.mark.parametrize("position", [0, 1, 2, 3])
def test_nan_fails_wherever_its_row_would_sort(position):
    """The NaN check runs before any sort, so it neither raises
    `TypeError` nor depends on where a NaN would land among `None`,
    numbers and TEXT."""
    historian_rows = [(None,), (-0.0,), (2,), ("x",)]
    sqlite_rows = list(historian_rows)
    historian_rows[position] = (math.nan,)
    with pytest.raises(AssertionError) as excinfo:
        assert_rows_match(sqlite_rows, historian_rows)
    assert _NAN_MESSAGE in str(excinfo.value)


def test_mixed_column_sorts_and_compares_regardless_of_input_order():
    rows = [(None,), (3,), (0.0,), ("b",), (-0.0,), (0,), (1.5,), ("a",), (None,), (-0.0,), (0,)]
    for shift in range(len(rows)):
        rotated = rows[shift:] + rows[:shift]
        assert_rows_match(rows, list(reversed(rotated)))


def test_real_mismatch_message_shows_float_hex_of_both_cells():
    with pytest.raises(AssertionError) as excinfo:
        assert_rows_match([(0.3,)], [(0.1 + 0.2,)])
    message = str(excinfo.value)
    assert (0.3).hex() in message
    assert (0.1 + 0.2).hex() in message


# --- tiny_repo: WHERE, expressions, and the #47 affinity asymmetry ----


def test_bare_select_star(tiny_repo):
    _assert_differential(tiny_repo, "SELECT * FROM blame")


def test_explicit_column_list(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path, line_no, author_name FROM blame")


def test_where_eq(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no = 1")


def test_where_ne(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no <> 1")


def test_where_lt(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no < 2")


def test_where_le(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no <= 1")


def test_where_gt(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no > 1")


def test_where_ge(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no >= 2")


def test_where_and(tiny_repo):
    _assert_differential(
        tiny_repo, "SELECT path FROM blame WHERE line_no = 1 AND path = 'src/utils.py'"
    )


def test_where_three_term_and(tiny_repo):
    """Issue #121: a `WHERE` with three top-level `AND` terms is split
    into three conjunctive terms by `plan/optimizer.py`, each offered
    to `blame`, and the tree reassembled with the `Filter` holding all
    three - results must still match SQLite exactly. Since #122 `blame`
    accepts the `path` term and blames only `src/utils.py`; the other
    two are left to the `Filter`."""
    _assert_differential(
        tiny_repo,
        "SELECT path, line_no FROM blame "
        "WHERE path = 'src/utils.py' AND line_no >= 1 AND author_name != 'nobody'",
    )


# --- `path` pushdown (issue #122) --------------------------------------
#
# `blame` now accepts `path = 'lit'`, `path IN ('lit', ...)` and `path
# LIKE 'prefix%'` and blames fewer files for them. The SQLite side is
# still loaded from an unfiltered scan, so a pushdown that dropped a
# matching row shows up here as a mismatch. How much work was avoided
# is `tests/pushdown/test_blame_pushdown.py`'s concern, not this file's.


def test_where_pushed_path_eq_and_unpushed_line_no(tiny_repo):
    _assert_differential(
        tiny_repo,
        "SELECT path, line_no FROM blame WHERE path = 'src/utils.py' AND line_no >= 1",
    )


def test_where_pushed_like_prefix_folds_ascii_case(casefold_repo):
    _assert_differential(casefold_repo, "SELECT path, line FROM blame WHERE path LIKE 'SRC/%'")


def test_where_pushed_like_prefix_leaves_non_ascii_case_alone(casefold_repo):
    _assert_differential(casefold_repo, "SELECT path, line FROM blame WHERE path LIKE 'straße/%'")


def test_where_pushed_in_is_case_sensitive(casefold_repo):
    _assert_differential(
        casefold_repo, "SELECT path, line FROM blame WHERE path IN ('src/a.py', 'src/b.py', 'STRASSE/a.py')"
    )


def test_where_path_eq_integer_literal_uses_text_affinity(casefold_repo):
    _assert_differential(casefold_repo, "SELECT path, line FROM blame WHERE path = 5")


def test_where_or(tiny_repo):
    _assert_differential(
        tiny_repo, "SELECT path FROM blame WHERE line_no = 1 OR path = 'feature/thing.py'"
    )


def test_where_not(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE NOT (line_no = 1)")


def test_where_is_null(tiny_repo):
    # No blame row's author_email is ever NULL in this fixture, so
    # both engines agreeing on zero rows is itself the proof - a
    # predicate matching nothing is not an error (spec §1).
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE author_email IS NULL")


def test_where_is_not_null(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE author_email IS NOT NULL")


# --- IS / IS NOT over non-NULL, same-rank operands -----------------------
#
# QA's second-round FAIL on this issue (#59): `is_()` mutated to
# `return _rank(left) == _rank(right)` - dropping the actual value
# comparison and answering from storage-class rank alone - passes the
# entire 767-test suite, unit and differential layers both. It makes
# `IS` agree that any two same-rank values are equal: `'a' IS 'b'`
# becomes TRUE. The two cases directly above only ever compare against
# NULL, so neither puts two non-NULL operands in front of `is_()` at
# all - confirmed by grep, this is the actual gap, not a guess.
#
# The orchestrator scoped round 2 to this one mutation and named three
# others explicitly out of scope: the negated int64-minimum literal,
# IN's FALSE-starting accumulator, and cross-storage-class comparison
# direction. All three are already killed by tests/test_expression.py
# or tests/test_values.py - this is the one killed by nothing, unit or
# differential, until now.
#
# `tiny_repo`'s blame table has 3 rows: ('feature/thing.py', 1),
# ('src/utils.py', 1), ('src/utils.py', 2) - two distinct `path`
# values and two distinct `line_no` values, so `WHERE ... IS <literal>`
# naturally splits rows into matching and non-matching with no
# synthetic table needed. Under the mutant, every row in a same-rank
# comparison agrees regardless of its actual value: a matching case
# would undercount what the mutant reports (it sees all 3, not the
# smaller true count) and a non-matching case would overcount it (it
# sees all 3, not 0) - both directions covered below, for both TEXT
# and INTEGER rank, for both `IS` and `IS NOT`.


def test_where_is_matching_text(tiny_repo):
    """`sqlite3 :memory: "create table blame(path text, line_no
    integer); insert into blame values ('feature/thing.py',1),
    ('src/utils.py',1),('src/utils.py',2); select count(*) from blame
    where path IS 'src/utils.py';"` -> `2`. Under the mutant every row
    is same-rank (TEXT) as the literal, so all 3 would match instead
    of the 2 whose `path` actually equals it."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path IS 'src/utils.py'")


def test_where_is_non_matching_text(tiny_repo):
    """`sqlite3 :memory: "... where path IS 'no-such-file.py';"` ->
    `0`: no row's `path` is that literal, so `IS` is FALSE everywhere.
    The mutant, which only checks that both sides are TEXT, would say
    TRUE for all 3 rows - the starkest form of the bug, matching
    everything instead of nothing."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path IS 'no-such-file.py'")


def test_where_is_matching_integer(tiny_repo):
    """`sqlite3 :memory: "... where line_no IS 1;"` -> `2`. Same shape
    as the TEXT case above, over the INTEGER-ranked column instead -
    the mutant's rank check does not care which storage class it was
    fooled on."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no IS 1")


def test_where_is_non_matching_integer(tiny_repo):
    """`sqlite3 :memory: "... where line_no IS 999;"` -> `0`: no row's
    `line_no` is `999`. The mutant would match all 3 rows, since `999`
    and every `line_no` value share the INTEGER rank."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no IS 999")


def test_where_is_not_matching_text(tiny_repo):
    """`sqlite3 :memory: "... where path IS NOT 'src/utils.py';"` ->
    `1`: the one row whose `path` is `'feature/thing.py'`. `is_not` is
    `not is_()`, so the mutant - which says `is_` is TRUE for every
    same-rank pair - would say `is_not` is FALSE for every row here,
    matching 0 instead of 1."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path IS NOT 'src/utils.py'")


def test_where_is_not_non_matching_text(tiny_repo):
    """`sqlite3 :memory: "... where path IS NOT 'no-such-file.py';"`
    -> `3`: every row's `path` differs from that literal, so `IS NOT`
    holds everywhere. The mutant would say 0 - the complementary miss
    to the case directly above."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path IS NOT 'no-such-file.py'")


def test_where_is_not_matching_integer(tiny_repo):
    """`sqlite3 :memory: "... where line_no IS NOT 1;"` -> `1`: the
    one row whose `line_no` is `2`. Same INTEGER-rank shape as the
    TEXT `IS NOT` case above."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no IS NOT 1")


def test_where_is_not_non_matching_integer(tiny_repo):
    """`sqlite3 :memory: "... where line_no IS NOT 999;"` -> `3`:
    every row's `line_no` differs from `999`. The mutant would say 0."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no IS NOT 999")


def test_where_like(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path LIKE 'src/%'")


def test_where_like_single_char_wildcard(tiny_repo):
    """`_` matches exactly one character, distinct from `%`'s "any
    sequence including empty" - `sqlite3 :memory: "select
    'feature/thing.py' like 'feature/th_ng.py';"` -> `1`. The existing
    `%`-only case above cannot by itself tell `_` compiling to the
    right thing (`.`) apart from, say, a literal underscore - a bug
    isolated to `_`'s own translation would pass it silently."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path LIKE 'feature/th_ng.py'")


def test_where_like_single_char_wildcard_requires_exactly_one_char(tiny_repo):
    """The other half of the pair directly above, needed to rule out
    `_` compiling to `.*` (any sequence, zero included) rather than
    `.` (exactly one) - a bug the positive case above cannot see,
    since `.*` matches everywhere `.` does and then some. `path` is
    `'src/utils.py'`; the pattern below asks for a character between
    the final `s` and the `.` that is not actually there -
    `sqlite3 :memory: "select 'src/utils.py' like
    'src/utils_.py';"` -> `0`. `.` correctly requires and fails to
    find that character; `.*` would match zero characters there and
    wrongly report the row as `1`."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path LIKE 'src/utils_.py'")


def test_where_like_wildcards_match_a_literal_newline(tiny_repo):
    """`sqlite3 :memory: "select ('a' || char(10) || 'c') like 'a_c',
    ('a' || char(10) || 'c') like 'a%c';"` -> `1|1` - `LIKE` has no
    notion of "line", so `_`/`%` match a newline like any other
    character. The embedded newline below is a raw newline between
    the quotes, ordinary `STRING` token content per
    `sql/lexer.py::_read_string` - no escape syntax needed - so every
    row of `tiny_repo` matches this constant-`TRUE` predicate."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE ('a\nc') LIKE 'a_c'")


def test_where_not_between_with_satisfied_low_and_null_high_bound(tiny_repo):
    """`sqlite3 :memory: "create table blame(line_no integer); insert
    into blame values (1),(1),(2); select count(*) from blame where
    line_no NOT BETWEEN 1 AND NULL;"` -> `0`. `blame.line_no` is never
    NULL and always `>= 1`, so the low bound (`line_no >= 1`) is
    always TRUE and the high-bound literal `NULL` is what's under
    test: `TRUE AND (line_no <= NULL)` = `TRUE AND NULL` = `NULL`, and
    `NOT (NULL)` = `NULL` - dropped for every row, not kept. Also the
    first differential coverage of `NOT BETWEEN` at all."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no NOT BETWEEN 1 AND NULL")


def test_where_in(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no IN (1, 2)")


def test_where_between(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no BETWEEN 1 AND 2")


def test_cross_affinity_comparison(tiny_repo):
    """`line_no = '1'` against an `INTEGER` column: SQLite converts
    the TEXT literal to the column's declared affinity before
    comparing, so this matches the row where `line_no` is `1` -
    confirmed to already return it."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no = '1'")


def test_in_has_no_affinity_of_its_own(tiny_repo):
    """#47: the right-hand side of `IN` with a list has no affinity at
    all - `'1' IN (line_no)` does *not* coerce `line_no` the way `=`
    would, so it matches nothing."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE '1' IN (line_no)")


def test_between_bounds_keep_their_own_affinity(tiny_repo):
    """The other half of the #47 pair, same column, same literal:
    `BETWEEN`'s bounds are independent operands and keep their own
    affinity, so `'1' BETWEEN line_no AND line_no` *does* match -
    asymmetric with the `IN` case directly above on purpose."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE '1' BETWEEN line_no AND line_no")


def test_null_literal_in_select_list(tiny_repo):
    _assert_differential(tiny_repo, "SELECT NULL, path FROM blame")


def test_string_concatenation(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path || ':' || line_no FROM blame")


def test_arithmetic(tiny_repo):
    _assert_differential(tiny_repo, "SELECT line_no + 1 FROM blame")


# --- Three-valued logic through the engine ------------------------------
#
# QA's FAIL on this issue's first attempt (issue #59): `blame` has no
# nullable column across either fixture (confirmed live - zero NULLs in
# all 7 columns x 15 rows total), so no query over table data alone can
# produce a NULL comparison. Every case below routes a NULL through the
# pipeline via a literal instead - SQLite executes all of them happily,
# per the orchestrator's own list of what would close the gap. Each
# expected shape below is confirmed against `sqlite3` 3.51.0 (see the
# inline invocation in each docstring); `_assert_differential` then
# checks historian agrees, live, rather than pinning a literal value
# here.
#
# The specific mutation this section exists to kill: `_compare`
# (`values.py`) returning `0` instead of `None` when either operand's
# storage-class rank is NULL - turning "any comparison with NULL is
# NULL" into "NULL equals everything", spec §3's "classic bug". Every
# comparison operator (`eq`/`ne`/`lt`/`le`/`gt`/`ge`) routes through
# `_compare`, so a single row reaching any of them with a NULL operand
# is enough to expose it - confirmed by re-running the mutation below.


def test_where_eq_against_null_literal(tiny_repo):
    """`sqlite3 :memory: "create table blame(path text); insert into
    blame values ('a.py'); select count(*) from blame where path =
    NULL;"` -> `0`. A column compared to a NULL literal is never TRUE,
    so no row matches - not "matches every row" (the classic bug) and
    not "matches whichever rows equal NULL under Python's own `==`",
    which would raise before returning a count at all."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path = NULL")


def test_select_eq_against_null_literal(tiny_repo):
    """`sqlite3 :memory: "select 1 = NULL;"` -> empty (NULL), for every
    row regardless of `line_no`'s actual value. This is `SELECT`, not
    `WHERE`, so - unlike the case above - a wrong `TRUE` would not be
    filtered out; it would show up directly as `True` in the row
    instead of `None`."""
    _assert_differential(tiny_repo, "SELECT line_no = NULL FROM blame")


def test_null_literal_equals_null_literal(tiny_repo):
    """`sqlite3 :memory: "select (NULL = NULL) is NULL;"` -> `1`
    (TRUE): `NULL = NULL` is `NULL`, not `TRUE`. This is the exact
    shape of the mutation QA found - both operands NULL, not just
    one - and the case the general `path = NULL` test above does not
    by itself guarantee catches every way `_compare` could special-case
    "both sides NULL" differently from "one side NULL"."""
    _assert_differential(tiny_repo, "SELECT NULL = NULL FROM blame")


def test_where_in_with_null_element(tiny_repo):
    """`sqlite3 :memory: "create table blame(line_no integer); insert
    into blame values (1),(1),(2); select count(*) from blame where
    line_no IN (1, NULL);"` -> `2`: a NULL in the list only turns a
    non-match into NULL (excluded), it never turns every row TRUE. The
    two `line_no = 1` rows still match on their own merits."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no IN (1, NULL)")


def test_where_not_in_with_null_element(tiny_repo):
    """`sqlite3 :memory: "create table blame(line_no integer); insert
    into blame values (1),(1),(2); select count(*) from blame where
    line_no NOT IN (1, NULL);"` -> `0`: a NULL anywhere in a `NOT IN`
    list poisons every row, matching or not - `line_no = 1` rows get
    `NOT (TRUE)` = `FALSE`, and the `line_no = 2` row gets
    `NOT (NULL)` = `NULL`. Neither is kept."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no NOT IN (1, NULL)")


def test_where_between_with_null_bound(tiny_repo):
    """`sqlite3 :memory: "create table blame(line_no integer); insert
    into blame values (1),(1),(2); select count(*) from blame where
    line_no BETWEEN 1 AND NULL;"` -> `0`: `line_no >= 1` is TRUE for
    every row here, so each becomes `TRUE AND (line_no <= NULL)` =
    `TRUE AND NULL` = `NULL`, not `TRUE`."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no BETWEEN 1 AND NULL")


def test_where_or_with_null_and_true_operand(tiny_repo):
    """`sqlite3 :memory: "select (NULL OR 1);"` -> `1` (TRUE): `OR`
    short-circuits to TRUE even with a NULL operand present, unlike
    `AND`. `path = NULL` is NULL for every row here, so only the
    `line_no = 1` rows survive via their own `TRUE OR NULL` = `TRUE` -
    the same count as `test_where_in_with_null_element` above, reached
    through `OR` instead of `IN`, to pin that `OR`'s own NULL handling
    (not just `IN`'s) is correct."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE (path = NULL) OR (line_no = 1)")


def test_where_not_of_null_comparison(tiny_repo):
    """`sqlite3 :memory: "select (NOT (1 = NULL)) is NULL;"` -> `1`
    (TRUE): `NOT NULL` is `NULL`, not `TRUE` - so negating a
    NULL-valued comparison does not turn it into a match."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE NOT (path = NULL)")


def test_concatenation_with_null_operand(tiny_repo):
    """`sqlite3 :memory: "select ('a' || NULL) is NULL;"` -> `1`
    (TRUE): `||` propagates NULL from either side rather than treating
    it as an empty string, for every row regardless of `path`'s actual
    value."""
    _assert_differential(tiny_repo, "SELECT path || NULL FROM blame")


# --- Division: truncation toward zero, and division by zero ------------
#
# `blame.line_no` is the only non-TEXT column in phase 1 and the case
# set had no division anywhere, so `_truncating_int_div`
# (`exec/expression.py`) - which exists specifically because Python's
# `//` floors instead of truncating - was entirely unexercised. Same
# root cause as the NULL gap above: an operator historian implements
# but the hand-written cases never reached.


def test_division_truncates_toward_zero_negative_dividend(tiny_repo):
    """`sqlite3 :memory: "select -5/2;"` -> `-2`. Python's `-5 // 2` is
    `-3` (floors toward negative infinity); SQLite/C truncate toward
    zero instead."""
    _assert_differential(tiny_repo, "SELECT -5 / 2 FROM blame")


def test_division_truncates_toward_zero_negative_divisor(tiny_repo):
    """`sqlite3 :memory: "select 5/-2;"` -> `-2`, same rule with the
    sign on the other operand - Python's `5 // -2` is `-3`."""
    _assert_differential(tiny_repo, "SELECT 5 / -2 FROM blame")


def test_integer_division_by_zero_is_null(tiny_repo):
    """`sqlite3 :memory: "select (5/0) is NULL;"` -> `1` (TRUE):
    division by zero is NULL, not a `ZeroDivisionError` and not `0`."""
    _assert_differential(tiny_repo, "SELECT 5 / 0 FROM blame")


def test_float_division_by_zero_is_null(tiny_repo):
    """`sqlite3 :memory: "select (5.0/0) is NULL;"` -> `1` (TRUE): the
    same rule holds for a `REAL` operand, which raises
    `ZeroDivisionError` in raw Python rather than producing `inf`."""
    _assert_differential(tiny_repo, "SELECT 5.0 / 0 FROM blame")


# --- Modulo (%): C-style truncating remainder (issue #75) --------------
#
# Literal-only, the same pattern the Division section above uses:
# `blame.line_no` is always a small positive INTEGER, so it cannot by
# itself exercise negative operands, REAL operands, or the int64-range
# edge cases below - each case instead runs a fixed expression once per
# `blame` row and every row must agree independently. The GROUP BY case
# below, over the real `line_no` column, is the one exception - it is
# the shape grooming originally asked for (see
# `test_group_by_a_modulo_expression` above).


def test_modulo_sign_both_positive(tiny_repo):
    """`sqlite3: select 7 % 2;` -> 1."""
    _assert_differential(tiny_repo, "SELECT 7 % 2 FROM blame")


def test_modulo_sign_negative_dividend(tiny_repo):
    """`sqlite3: select -7 % 2;` -> -1 - sign follows the dividend, not
    Python's `%` (which would give `1`, the divisor's sign)."""
    _assert_differential(tiny_repo, "SELECT -7 % 2 FROM blame")


def test_modulo_sign_negative_divisor(tiny_repo):
    """`sqlite3: select 7 % -2;` -> 1."""
    _assert_differential(tiny_repo, "SELECT 7 % -2 FROM blame")


def test_modulo_sign_both_negative(tiny_repo):
    """`sqlite3: select -7 % -2;` -> -1."""
    _assert_differential(tiny_repo, "SELECT -7 % -2 FROM blame")


def test_modulo_real_operand_result_is_real(tiny_repo):
    """`sqlite3: select 7.5 % 2, typeof(7.5 % 2);` -> 1.0|real. The
    type-strict row comparison (`test_type_strict_comparison_catches_
    bool_vs_int_mismatch` above) is what makes this differential case
    also pin the storage class, not only the numeric value."""
    _assert_differential(tiny_repo, "SELECT 7.5 % 2 FROM blame")


def test_modulo_large_magnitude_real_operand_clamps_positive(tiny_repo):
    """`sqlite3: select 1e19 % 7;` -> 0.0 - `1e19` clamps to int64 max
    (`CAST(1e19 AS INTEGER)` = `9223372036854775807`) before the
    remainder is computed, rather than converting exactly. Spelled as a
    plain decimal (`10000000000000000000.0`), not `1e19` - scientific
    notation does not lex yet (issue #6, out of scope here); both
    spellings parse to the identical `float`, confirmed against
    `sqlite3` directly."""
    _assert_differential(tiny_repo, "SELECT 10000000000000000000.0 % 7 FROM blame")


def test_modulo_large_magnitude_real_operand_clamps_negative(tiny_repo):
    """`sqlite3: select -1e300 % 7;` -> -1.0 - clamps to int64 min.
    Spelled as a plain 300-digit decimal for the same reason as the
    positive case above - confirmed against `sqlite3` directly to
    evaluate identically to `-1e300 % 7`."""
    # "1" followed by 300 zeros, i.e. 1e300 spelled as a plain decimal
    # (see the docstring above for why): built rather than hand-typed
    # to keep the zero count visibly and provably exact.
    _assert_differential(
        tiny_repo, f"SELECT -1{'0' * 300}.0 % 7 FROM blame"
    )


def test_modulo_by_zero_is_null(tiny_repo):
    """`sqlite3: select (7 % 0) is NULL;` -> 1 (TRUE)."""
    _assert_differential(tiny_repo, "SELECT 7 % 0 FROM blame")


def test_modulo_by_a_value_that_truncates_to_zero_is_null(tiny_repo):
    """`sqlite3: select (7 % 0.5) is NULL;` -> 1 (TRUE): `0.5` truncates
    to the integer `0` before the zero-divisor check runs, so this is a
    zero-divisor case even though the literal written is not zero."""
    _assert_differential(tiny_repo, "SELECT 7 % 0.5 FROM blame")


def test_modulo_int64_min_by_negative_one_does_not_trap(tiny_repo):
    """`sqlite3: select -9223372036854775808 % -1,
    typeof(-9223372036854775808 % -1);` -> 0|integer - unlike `/`, this
    does not overflow to REAL, since `%`'s result magnitude can never
    exceed `abs(right)`."""
    _assert_differential(tiny_repo, "SELECT -9223372036854775808 % -1 FROM blame")


def test_modulo_text_operand_leading_prefix_coercion(tiny_repo):
    """`sqlite3: select '7.5abc' % 2, typeof('7.5abc' % 2);` ->
    1.0|real - the coerced prefix `7.5` has a decimal point, so the
    result is REAL even though the operand's own storage class is
    TEXT."""
    _assert_differential(tiny_repo, "SELECT '7.5abc' % 2 FROM blame")


def test_modulo_text_operand_sign_carries_through_coercion(tiny_repo):
    """`sqlite3: select '-7abc' % 2;` -> -1 - the sign carries through
    the leading-prefix coercion into the C-style remainder."""
    _assert_differential(tiny_repo, "SELECT '-7abc' % 2 FROM blame")


def test_modulo_null_left_operand(tiny_repo):
    """`sqlite3: select NULL % 2;` -> NULL."""
    _assert_differential(tiny_repo, "SELECT NULL % 2 FROM blame")


def test_modulo_null_right_operand(tiny_repo):
    """`sqlite3: select 2 % NULL;` -> NULL."""
    _assert_differential(tiny_repo, "SELECT 2 % NULL FROM blame")


def test_modulo_binds_tighter_than_addition(tiny_repo):
    """`sqlite3: select 2 + 7 % 3;` -> 3, only possible as `2 + (7 %
    3)`."""
    _assert_differential(tiny_repo, "SELECT 2 + 7 % 3 FROM blame")


def test_modulo_is_left_associative_with_multiplication(tiny_repo):
    """`sqlite3: select 7 % 3 * 2;` -> 2, only possible as `(7 % 3) *
    2`, left-associative within the shared multiplicative tier."""
    _assert_differential(tiny_repo, "SELECT 7 % 3 * 2 FROM blame")


def test_modulo_comparison_result_as_operand(tiny_repo):
    """`sqlite3: select (1=1) % 2;` -> 1 - the same `coerce_to_value`
    path issue #63 added for the other arithmetic operators."""
    _assert_differential(tiny_repo, "SELECT (1=1) % 2 FROM blame")


def test_modulo_in_where_position(tiny_repo):
    """`%` filtering rows, not just computing a select-list value."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no % 2 = 0")


def test_modulo_in_order_by_position(tiny_repo):
    """`%` as the `ORDER BY` sort key itself, selected at position 0 so
    `assert_rows_match`'s tie-tolerant comparison has a concrete
    position to check."""
    _order(
        tiny_repo,
        "SELECT line_no % 3 FROM blame ORDER BY line_no % 3",
        key_positions=(0,),
    )


# --- TEXT past int64 is REAL at conversion time (issue #105) -----------
#
# A TEXT operand whose (whitespace-trimmed) leading number is a plain
# digit run - no `.`, no exponent - is INTEGER only if it fits int64;
# otherwise `sqlite3` converts it to REAL *before* the operator runs.
# Before #105 historian kept the exact unbounded Python `int` and only
# bounded the result, so `'9223372036854775808' - 1` came back as the
# INTEGER `9223372036854775807`, and a digit run too large for a double
# crashed with `OverflowError`. Every expected value in the docstrings
# was confirmed with `tests/oracle.py` (the oracle), the
# literal reaching both engines as text in the query string.


@pytest.mark.parametrize(
    "query",
    [
        # (9.223372036854776e+18,) REAL - was the INTEGER 9223372036854775807
        "SELECT '9223372036854775808' - 1 FROM blame",
        # (-9.223372036854776e+18,) REAL - was the INTEGER int64 min
        "SELECT -'9223372036854775808' FROM blame",
        # (inf,) REAL - was an uncaught OverflowError
        "SELECT '" + "9" * 320 + "' + 0 FROM blame",
    ],
    ids=["minus_one", "unary_minus", "nines_320_plus_zero"],
)
def test_text_past_int64_converts_to_real_before_the_operator(tiny_repo, query):
    _assert_differential(tiny_repo, query)


@pytest.mark.parametrize(
    "query",
    [
        # (inf,) - over Python's 4300-digit int() limit, which raised
        # ValueError before #105
        "SELECT '" + "9" * 5000 + "' + 0 FROM blame",
        # (-inf,)
        "SELECT '-" + "9" * 5000 + "' + 0 FROM blame",
        # (9223372036854775807,) INTEGER - 5000 leading zeros
        "SELECT '" + "0" * 5000 + "9223372036854775807' + 0 FROM blame",
        # (9.223372036854776e+18,) REAL - 5000 leading zeros
        "SELECT '" + "0" * 5000 + "9223372036854775808' + 0 FROM blame",
    ],
    ids=["nines_5000", "negative_nines_5000", "zeros_5000_int64_max", "zeros_5000_past_int64_max"],
)
def test_text_digit_runs_longer_than_pythons_int_limit(tiny_repo, query):
    _assert_differential(tiny_repo, query)


@pytest.mark.parametrize(
    "query",
    [
        # (9223372036854775806,) INTEGER
        "SELECT '9223372036854775807' - 1 FROM blame",
        # (-9223372036854775808,) INTEGER
        "SELECT '-9223372036854775808' + 0 FROM blame",
        # (-9.223372036854776e+18,) REAL
        "SELECT '-9223372036854775809' + 0 FROM blame",
        # (9223372036854775807,) INTEGER
        "SELECT '+9223372036854775807' + 0 FROM blame",
        # (9.223372036854776e+18,) REAL
        "SELECT '+9223372036854775808' + 0 FROM blame",
        # (9223372036854775807,) INTEGER
        "SELECT '0009223372036854775807' + 0 FROM blame",
        # (9.223372036854776e+18,) REAL
        "SELECT '0009223372036854775808' + 0 FROM blame",
        # (9.223372036854776e+18,) REAL
        "SELECT '   9223372036854775808   ' + 0 FROM blame",
        # (9.223372036854776e+18,) REAL
        "SELECT '9223372036854775808' * 1 FROM blame",
        # (9.223372036854776e+18,) REAL
        "SELECT '9223372036854775808' / 1 FROM blame",
        # (9.223372036854776e+18,) REAL
        "SELECT -'-9223372036854775809' FROM blame",
        # (-9223372036854775807,) INTEGER
        "SELECT -'9223372036854775807' FROM blame",
    ],
)
def test_text_at_and_past_the_int64_boundary_regression_pins(tiny_repo, query):
    """Already agreed before #105; pinned because the fix touches the
    shared scanner every one of these goes through."""
    _assert_differential(tiny_repo, query)


@pytest.mark.parametrize(
    "query",
    [
        # (1.0,) REAL - the TEXT is REAL 2**63, clamped to int64 max
        # (9223372036854775807 % 3 == 1) before the remainder. Before
        # #105 historian gave the INTEGER 2 (2**63 % 3, unclamped).
        "SELECT '9223372036854775808' % 3 FROM blame",
        # (5.0,) REAL - was the INTEGER 5
        "SELECT 5 % '9223372036854775808' FROM blame",
        # (-1.0,) REAL - int64 min % 7 is -1; was the INTEGER -2
        "SELECT '-9223372036854775809' % 7 FROM blame",
        # (1,) INTEGER - in range, unchanged
        "SELECT '9223372036854775807' % 3 FROM blame",
    ],
)
def test_modulo_text_operand_past_int64_is_a_real_operand(tiny_repo, query):
    """`%` reaches TEXT through the same `arithmetic_operand` as `+ - *
    /`, so #105 changes it too: a digit run past int64 is now a REAL
    operand, truncated and clamped like any other REAL (issue #75).
    `%`'s own TEXT grammar (exponents, an infinite operand) is #106."""
    _assert_differential(tiny_repo, query)


# --- Text to REAL by SQLite's own algorithm (issue #134) -----------------
#
# SQLite 3.50.4's `sqlite3AtoF` is not correctly rounded; Python's
# `float(text)` is. historian now converts with `historian.atof.
# text_to_real`, a port of it, at every site text becomes a REAL: TEXT
# operands (`_scan_number`), `sum`/`avg` over TEXT, and the parser's
# decimal and past-int64 integer literals. Each REAL below differs from
# `float()`'s answer (by one ULP, or for the subnormal case by the
# whole value) and is compared by hex in `assert_rows_match`. The text
# reaches both engines as written in the query.
#
# Gated (`differential/atof_gate.py`): on a platform whose oracle
# converts the pinned vectors differently, these are skipped naming
# #176, not failed. They are collected everywhere.

_ATOF_MISMATCH_TEXTS = [text for text, _expected, float_hex in PINNED_VECTORS if float_hex is not None]


@pytest.mark.parametrize("text", _ATOF_MISMATCH_TEXTS, ids=[t[:32] for t in _ATOF_MISMATCH_TEXTS])
def test_text_times_one_converts_like_sqlite_not_like_float(tiny_repo, text):
    skip_unless_atof_gate_open()
    _assert_differential(tiny_repo, f"SELECT '{text}' * 1.0 FROM blame")


@pytest.mark.parametrize(
    "query",
    [
        # 0x1.05399454f5f45p+64 - float() gives ...f46p+64
        "SELECT 18823239210196293635 * 1.0 FROM blame",
        # 0x1.3b6c8d2e437a1p+87 - float() gives ...437a2p+87
        "SELECT 190662126541657448781964697 * 1.0 FROM blame",
        # 0x1.653ef8ff56532p+37 - float() gives ...56533p+37
        "SELECT 191794978794.7906036428205 * 1.0 FROM blame",
        # 0x1.5482f28793c41p-56 - float() gives ...93c42p-56
        "SELECT 0.000000000000000018459166118821173147 * 1.0 FROM blame",
    ],
    ids=["integer_literal_20_digits", "integer_literal_27_digits", "decimal_literal", "small_decimal_literal"],
)
def test_numeric_literals_convert_like_sqlite_not_like_float(tiny_repo, query):
    skip_unless_atof_gate_open()
    _assert_differential(tiny_repo, query)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT sum('18823239210196293635') FROM blame",
        "SELECT avg('191794978794.7906036428205') FROM blame",
        "SELECT avg('18823239210196293635') FROM blame",
    ],
    ids=["sum", "avg", "avg_distinguishing"],
)
def test_sum_and_avg_over_text_convert_like_sqlite(tiny_repo, query):
    """`tiny_repo` has 3 rows. #134 names `avg('191794978794.79...')`,
    but three copies of either conversion of that text average to the
    same double, so it agrees before the port too; `avg('1882...')`
    is added because it does not (oracle `avg` over the bound
    `float()` value differs from `avg` over the text)."""
    skip_unless_atof_gate_open()
    _assert_differential(tiny_repo, query)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT -18823239210196293635 * 1.0 FROM blame",
        "SELECT -'18823239210196293635' * 1.0 FROM blame",
    ],
    ids=["negated_literal", "negated_text"],
)
def test_sign_is_applied_after_the_conversion(tiny_repo, query):
    """-0x1.05399454f5f45p+64 on both sides: the magnitude is
    converted, then negated, so the sign cannot change the rounding."""
    skip_unless_atof_gate_open()
    _assert_differential(tiny_repo, query)


def test_sum_of_text_over_no_rows_is_null(tiny_repo):
    """No row reaches the conversion: `(None,)` on both sides."""
    skip_unless_atof_gate_open()
    query = "SELECT sum('18823239210196293635') FROM blame WHERE path = 'no-such-file'"
    _assert_differential(tiny_repo, query)
    assert run_historian(query, tiny_repo)[1] == [(None,)]


def test_text_times_one_over_no_rows_is_no_rows(tiny_repo):
    """No row reaches the conversion: zero rows on both sides."""
    skip_unless_atof_gate_open()
    query = "SELECT '18823239210196293635' * 1.0 FROM blame WHERE path = 'no-such-file'"
    _assert_differential(tiny_repo, query)
    assert run_historian(query, tiny_repo)[1] == []


@pytest.mark.parametrize("path", ["README.md", "src/utils.py"])
def test_conversion_in_where_stays_in_the_filter_with_and_without_pushdown(tiny_repo, path):
    """Only the `path` term can push down; the conversion is evaluated
    by the `Filter` above the scan, which is never removed. The rows
    match SQLite with pushdown on and off (`--no-pushdown` is `plan()`
    without `optimize()`, #43). `README.md` is #134's own case and is
    not in `tiny_repo`, so it is zero rows; `src/utils.py` is, so rows
    actually reach the conversion."""
    skip_unless_atof_gate_open()
    query = f"SELECT path FROM blame WHERE path = '{path}' AND '18823239210196293635' * 1.0 > 1.0"
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    bound = bind(parse(tokenize(query)), catalog=SCHEMAS)
    unoptimized = plan(bound, tiny_repo, tables={"blame": BlameScan})
    optimized = optimize(plan(bound, tiny_repo, tables={"blame": BlameScan}))
    assert_rows_match(sqlite_rows, list(unoptimized.rows()))
    assert_rows_match(sqlite_rows, list(optimized.rows()))
    filters = 0
    node = optimized
    while not isinstance(node, Scan):
        filters += isinstance(node, Filter)
        node = child_of(node)
    assert filters == 1
    assert len(node.pushed()) == 1


@pytest.mark.parametrize(
    "query",
    [
        # (9223372036854775807,) INTEGER - in-range text stays INTEGER
        "SELECT '9223372036854775807' + 0 FROM blame",
        # (9.223372036854776e+18,) REAL - past int64, REAL at conversion
        "SELECT '9223372036854775808' - 1 FROM blame",
        # (100000.0,) REAL
        "SELECT '1e5' + 0 FROM blame",
        # (5,) INTEGER - an exponent with no digits is not an exponent
        "SELECT '5e' + 0 FROM blame",
        # (1,) INTEGER - hex is not recognised in TEXT
        "SELECT '0x10' + 1 FROM blame",
    ],
)
def test_text_to_number_regression_pins_around_the_new_conversion(tiny_repo, query):
    """Not gated: none of these depends on how a long numeral rounds."""
    _assert_differential(tiny_repo, query)


# --- Modulo (%): digit-stop TEXT scan and infinite operands (#106) -----
#
# SQLite's `OP_Remainder` takes each operand's integer value from
# `sqlite3VdbeIntValue`, which for TEXT is `sqlite3Atoi64`: whitespace,
# sign, digits, stop at the first non-digit (never `.` or an
# exponent), clamped to int64. The REAL-vs-INTEGER class of the result
# still comes from the general conversion (`numericType`), so `'1e3' %
# 7` is REAL `1.0`, not `6.0`. A REAL operand - infinite included - is
# truncated and clamped (`doubleToInt64`), so `inf` is int64 max.
#
# Every query here is literal-only (no column reference, except the
# two `line_no` aggregate/WHERE pins), so each value reaches both
# engines as query text, parsed independently by each - `1e400` is
# reached through `'1e400'+0` since exponent literals are #6. Each case
# also pins the oracle's own answer (tests/oracle.py), REALs by `float.hex()`, so an oracle version drift (#117)
# shows up as a failure here rather than silently moving the target.


def _hex_or_value(value):
    return value.hex() if isinstance(value, float) else value


def _assert_differential_pinned(repo, query: str, expected) -> None:
    """`_assert_differential`, plus SQLite's own single-row answer
    pinned: type and value, a REAL compared by `float.hex()`."""
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    assert len(sqlite_rows) == 1
    (sqlite_value,) = sqlite_rows[0]
    assert type(sqlite_value) is type(expected)
    assert _hex_or_value(sqlite_value) == _hex_or_value(expected)
    _, historian_rows = run_historian(query, repo)
    assert_rows_match(sqlite_rows, historian_rows)


_NINES_320 = "9" * 320


@pytest.mark.parametrize(
    "query,expected",
    [
        # Newly fixed: historian used the full-number parse.
        ("SELECT '1e3' % 7 FROM blame LIMIT 1", 1.0),  # was 6.0
        ("SELECT 7 % '1e3' FROM blame LIMIT 1", 0.0),  # was 7.0
        ("SELECT 3.0 % '1e2' FROM blame LIMIT 1", 0.0),  # was 3.0
        ("SELECT '1e30' % 7 FROM blame LIMIT 1", 1.0),  # was 0.0
        ("SELECT '1.5e2' % 7 FROM blame LIMIT 1", 1.0),  # was 3.0
        ("SELECT 7 % '1.5e2' FROM blame LIMIT 1", 0.0),  # was 7.0
        ("SELECT '-1e2' % 7 FROM blame LIMIT 1", -1.0),  # was -2.0
        ("SELECT '2E1' % 7 FROM blame LIMIT 1", 2.0),  # was 6.0
        ("SELECT '1e2abc' % 7 FROM blame LIMIT 1", 1.0),  # was 2.0
        # Regression pin: both scans read 0 before the `.`.
        ("SELECT '.5' % 7 FROM blame LIMIT 1", 0.0),
    ],
)
def test_modulo_text_operand_with_an_exponent_stops_at_the_first_non_digit(
    tiny_repo, query, expected
):
    _assert_differential_pinned(tiny_repo, query, expected)


@pytest.mark.parametrize(
    "query,expected",
    [
        # Newly fixed: each raised OverflowError from math.trunc (exit 4).
        ("SELECT ('1e400'+0) % 3 FROM blame LIMIT 1", 1.0),
        ("SELECT 5 % ('1e400'+0) FROM blame LIMIT 1", 5.0),
        ("SELECT 5 % (-('1e400'+0)) FROM blame LIMIT 1", 5.0),
        ("SELECT '1e400' % 3 FROM blame LIMIT 1", 1.0),
        ("SELECT ('1e400'+0) % ('1e400'+0) FROM blame LIMIT 1", 0.0),
        pytest.param(
            f"SELECT '{_NINES_320}' % 3 FROM blame LIMIT 1", 1.0, id="320-nines"
        ),
        # Regression pins: squash_nan turns 0.0/0.0 into NULL first.
        ("SELECT (0.0/0.0) % 3 FROM blame LIMIT 1", None),
        ("SELECT 3 % (0.0/0.0) FROM blame LIMIT 1", None),
    ],
)
def test_modulo_infinite_operand_clamps_to_int64(tiny_repo, query, expected):
    _assert_differential_pinned(tiny_repo, query, expected)


@pytest.mark.parametrize(
    "query,expected",
    [
        # Divisor zero, INTEGER and REAL and TEXT.
        ("SELECT 7 % 0 FROM blame LIMIT 1", None),
        ("SELECT 7 % 0.0 FROM blame LIMIT 1", None),
        ("SELECT 7.5 % 0 FROM blame LIMIT 1", None),
        ("SELECT 7 % 0.5 FROM blame LIMIT 1", None),
        ("SELECT 3 % '0e5' FROM blame LIMIT 1", None),
        ("SELECT 3 % '0.0e5' FROM blame LIMIT 1", None),
        ("SELECT '5e0' % 0 FROM blame LIMIT 1", None),
        # Negative operands.
        ("SELECT -7 % 2 FROM blame LIMIT 1", -1),
        ("SELECT 7 % -2 FROM blame LIMIT 1", 1),
        ("SELECT -7 % -2 FROM blame LIMIT 1", -1),
        # REAL operands with fractions.
        ("SELECT 7.5 % 2 FROM blame LIMIT 1", 1.0),
        ("SELECT -7.5 % 2 FROM blame LIMIT 1", -1.0),
        # Finite int64 clamp boundaries.
        ("SELECT 9223372036854775807.0 % 3 FROM blame LIMIT 1", 1.0),
        ("SELECT 9223372036854775808.0 % 3 FROM blame LIMIT 1", 1.0),
        ("SELECT -99999999999999999999.0 % 7 FROM blame LIMIT 1", -1.0),
        ("SELECT -9223372036854775808 % -1 FROM blame LIMIT 1", 0),
        # #105's digit runs past int64 (the infinite one is above).
        ("SELECT '9223372036854775808' % 3 FROM blame LIMIT 1", 1.0),
        ("SELECT 5 % '9223372036854775808' FROM blame LIMIT 1", 5.0),
        ("SELECT '-9223372036854775809' % 7 FROM blame LIMIT 1", -1.0),
        ("SELECT '9223372036854775807' % 3 FROM blame LIMIT 1", 1),
        # NULL operands.
        ("SELECT NULL % 2 FROM blame LIMIT 1", None),
        ("SELECT 2 % NULL FROM blame LIMIT 1", None),
        ("SELECT NULL % NULL FROM blame LIMIT 1", None),
    ],
)
def test_modulo_regression_pins_around_the_106_fix(tiny_repo, query, expected):
    """Already agreed before #106; pinned because the fix rewires how
    `%` reads its operands."""
    _assert_differential_pinned(tiny_repo, query, expected)


@pytest.mark.parametrize(
    "query,expected",
    [
        # Regression pins over the bound `line_no` column (1, 1, 2).
        ("SELECT sum(line_no % 2) FROM blame", 2),
        ("SELECT count(*) FROM blame WHERE line_no % 2 = 1", 2),
        # Newly fixed: was 6.0 (2.0 three times).
        ("SELECT sum('1e2' % 7) FROM blame", 3.0),
        # Newly fixed: was 0 (2.0 never equals 1).
        ("SELECT count(*) FROM blame WHERE '1e2' % 7 = 1", 3),
        # Newly fixed: raised OverflowError inside Aggregate / Filter.
        ("SELECT sum(('1e400'+0) % 3) FROM blame", 3.0),
        ("SELECT count(*) FROM blame WHERE (('1e400'+0) % 3) = 1", 3),
    ],
)
def test_modulo_106_fix_threads_through_aggregate_and_filter(tiny_repo, query, expected):
    _assert_differential_pinned(tiny_repo, query, expected)


# --- Float-to-text: precision and shape must survive a `%.15g` change --
#
# `blame` has no REAL column and the case set had no float literal
# anywhere, so `_format_float` (`exec/expression.py`) - SQLite's
# `%.15g`-based `REAL -> TEXT` algorithm - was entirely unexercised.
# `historian`'s lexer has no exponent-literal syntax (`1e15` lexes as
# `1` followed by the identifier `e15`), so a large float is produced
# via arithmetic overflow instead, exactly the path
# `_int64_bounded` promotes to `float` on overflow
# (`_docs/decisions.md`, 2026-09-01).


def test_float_addition_renders_with_sqlite_precision(tiny_repo):
    """`sqlite3 :memory: "select (0.1+0.2)||'';"` -> `'0.3'`. Python's
    `str(0.1 + 0.2)` is `'0.30000000000000004'` - the same double, a
    different number of significant digits kept. `||` forces the
    REAL -> TEXT path; a bare `SELECT 0.1 + 0.2` would return a Python
    float either side and could match by coincidence of identical
    underlying doubles, never exercising `_format_float` at all."""
    _assert_differential(tiny_repo, "SELECT (0.1 + 0.2) || '' FROM blame")


def test_large_float_renders_in_scientific_notation(tiny_repo):
    """`sqlite3 :memory: "select (9223372036854775807*10)||'';"` ->
    `'9.22337203685478e+19'`: 15 significant digits, and an exponent
    with the `.0` `_format_float` inserts before a bare `e` - not
    Python's `str()`, which keeps 17 digits and a different exponent
    spelling. `9223372036854775807 * 10` overflows `int64`
    (`9223372036854775807` is `int64`'s own max) and is promoted to
    `float` on both engines before `||` renders it."""
    _assert_differential(tiny_repo, "SELECT (9223372036854775807 * 10) || '' FROM blame")


# --- awkward_repo: unicode, quoting, binary content --------------------


def test_unicode_path(awkward_repo):
    _assert_differential(awkward_repo, "SELECT path, line FROM blame WHERE path = 'café.py'")


def test_quoted_and_spaced_path(awkward_repo):
    _assert_differential(
        awkward_repo, """SELECT path FROM blame WHERE path = 'a "quoted" name.txt'"""
    )


def test_binary_file_blamed_line(awkward_repo):
    _assert_differential(awkward_repo, "SELECT path, line FROM blame WHERE path = 'binary.bin'")


# --- #38/#48: SELECT 1 = 1 prints SQLite's 1, not Python's True --------
#
# The case demonstrating the oracle catches a genuine disagreement -
# and the reason the comparator above has to be strict-typed rather
# than bare `==`. Was `xfail(strict=True)` for #48; #38's
# `Project`-side `coerce_to_value` call (`exec/expression.py`,
# `exec/operators.py`) fixes it, so this is now a normal passing case
# - leaving the marker in place would fail the suite on XPASS.


def test_select_list_comparison_prints_python_bool_not_sqlite_int(tiny_repo):
    _assert_differential(tiny_repo, "SELECT 1 = 1 FROM blame")


# --- #38: every predicate-shaped node reaching a select-list position --
#
# One case per predicate-shaped node kind: a comparison is covered
# above; this covers IS/IS NOT, LIKE, IN, BETWEEN, AND/OR, and NOT.
# Each goes through the same `coerce_to_value` call, so `type(cell) is
# int` for every row, never `bool` - `assert_rows_match`'s strict-typed
# comparator is what actually checks that, against `sqlite3` directly.


def test_select_list_is_null_prints_sqlite_int(tiny_repo):
    _assert_differential(tiny_repo, "SELECT line_no IS NULL FROM blame")


def test_select_list_in_prints_sqlite_int(tiny_repo):
    _assert_differential(tiny_repo, "SELECT line_no IN (1, 2) FROM blame")


def test_select_list_like_prints_sqlite_int(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path LIKE 'a%' FROM blame")


def test_select_list_between_prints_sqlite_int(tiny_repo):
    _assert_differential(tiny_repo, "SELECT line_no BETWEEN 1 AND 3 FROM blame")


def test_select_list_and_prints_sqlite_int(tiny_repo):
    _assert_differential(tiny_repo, "SELECT line_no > 1 AND path = 'a.py' FROM blame")


def test_select_list_not_prints_sqlite_int(tiny_repo):
    _assert_differential(tiny_repo, "SELECT NOT (line_no = 1) FROM blame")


# --- #38: WHERE over a value-shaped predicate -------------------------
#
# `evaluate()` returns a plain `Value` for these, not a `Bool3` -
# `Filter`'s `coerce_to_bool3` call gives it SQLite's C-style
# truthiness (leading-prefix numeric coercion, `!= 0`) before
# `values.is_true` ever sees it, rather than raising `TypeError`.


def test_where_bare_numeric_column_uses_c_style_truthiness(tiny_repo):
    """`line_no` is 1-based and never `0` in any fixture row, so every
    row is kept - the point is no crash and the right predicate, not
    that anything gets filtered here (issue #38's own acceptance
    criterion for this case)."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no")


def test_where_bare_text_column_uses_leading_prefix_numeric_truthiness(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path")


def test_where_leading_digit_text_literal_is_falsy_not_merely_nonempty(tiny_repo):
    """Pins the leading-prefix numeric-coercion rule against the
    "nonempty string is truthy" alternative: confirmed against
    `sqlite3`, `create table t(s text); insert into t values('0abc');
    select 'kept' from t where s;` -> no rows. `'0abc'` is digit-
    leading but not purely numeric - the leading-prefix rule reads it
    as `0`, falsy, dropping every row; "nonempty string is truthy"
    would wrongly keep them all."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE '0abc'")


def test_where_computed_value_expression_uses_same_truthiness(tiny_repo):
    """Not a bare column - `line_no - line_no` is always `0`, so every
    row is dropped, confirming the coercion applies to a computed
    value-shaped expression too, not only a `BoundColumnRef`."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no - line_no")


def test_where_null_valued_expression_drops_rows_without_raising(tiny_repo):
    """`author_email` has no `blame` equivalent, so a `NULL`-valued
    value-shaped expression is built from a literal instead:
    `NULL + line_no` is `NULL` for every row (arithmetic propagates
    NULL), and a `NULL` predicate in value position drops the row
    without raising, exactly like any other `NULL` predicate."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE NULL + line_no")


# --- #38 round 2 (QA FAIL): a value-shaped operand nested inside AND/OR/NOT
#
# `coerce_to_bool3` was only ever called at Filter's and Project's own
# root call sites - every case directly above sits at exactly one of
# those two roots. A value-shaped operand *nested* under AND, OR or
# NOT - not the root itself - reached `values.and3`/`or3`/`not3` raw
# and raised `TypeError`, confirmed live: `historian "SELECT path FROM
# blame WHERE line_no - line_no AND path = 'AGENTS.md'"` raised
# `TypeError: not a Bool3: 0 of type int`. `tiny_repo`'s `blame` table
# has 3 rows - `('feature/thing.py', 1), ('src/utils.py', 1),
# ('src/utils.py', 2)` - `line_no` is never `0`, so `line_no - line_no`
# is always the falsy value `0` and `line_no` alone is always truthy.


def test_where_and_coerces_a_nested_value_shaped_left_operand(tiny_repo):
    """`sqlite3 :memory: "create table t(n integer, p text); insert
    into t values(1,'a'); select p from t where n-n and p='a';"` -> no
    rows: the falsy left operand drops every row regardless of the
    right operand. QA's own reproduction case for this issue."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no - line_no AND path = 'src/utils.py'")


def test_where_or_coerces_a_nested_value_shaped_operand(tiny_repo):
    """`line_no` alone is always truthy here, so every row survives
    regardless of the right operand. `sqlite3`: `select n or p='zzz'
    from t where true;`-shaped, confirmed via `select 3 or 0;` -> `1`.
    """
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE line_no OR path = 'zzz'")


def test_where_not_coerces_a_nested_value_shaped_operand(tiny_repo):
    """`NOT (line_no - line_no)` is `NOT (0)` - truthy - for every row.
    `sqlite3`: `select not(5-5);` -> `1`."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE NOT (line_no - line_no)")


def test_where_or_nested_leading_prefix_falsy_text_literal_discriminates_truthiness(tiny_repo):
    """`'0abc'` nested inside `OR`, not at the `WHERE` root: as a bare
    Python string it is truthy (nonempty), so this discriminates a
    real per-operand coercion from bare Python truthiness the same way
    `test_where_leading_digit_text_literal_is_falsy_not_merely_nonempty`
    does at the root - only here the falsy operand is the left side of
    an `OR`, so the result still depends on the right operand.
    `sqlite3`: `select '0abc' or 0;` -> `0`; confirmed the two
    `line_no = 1` rows still match on their own merits."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE '0abc' OR line_no = 1")


def test_select_list_and_coerces_a_nested_value_shaped_operand(tiny_repo):
    """The same hole, in select-list position: `(line_no - line_no)
    AND 1` - the left operand of `AND` is value-shaped and falsy for
    every row, so the whole expression is SQLite's `0` for every row.
    `sqlite3`: `select typeof((n-n) and 1), (n-n) and 1 from t;` ->
    `integer|0` for every row. This is also QA's own reproduction case
    for this issue, in the other root position."""
    _assert_differential(tiny_repo, "SELECT (line_no - line_no) AND 1 FROM blame")


# --- Aggregate (issue #60): count/sum/avg/min/max, whole table only ----
#
# `tables/blame.py` asserts every blame column is non-NULL before a row
# is ever emitted, and `CASE` does not exist yet (no AST node), so a
# real `blame`-backed expression is either NULL for every row (a bare
# NULL literal, tested below) or NULL for no row (any real column) -
# never a mix in the same column. That covers the "all inputs NULL"
# and "zero rows" edge cases below, but not "some NULLs, some real
# values in the same column" (`count(x)`'s and `sum`/`min`/`max`'s core
# NULL-skipping behaviour, or mixed-storage-class `min`/`max`
# ordering) - those are direct unit tests against the `Aggregate`
# operator with synthetic rows instead, in `tests/test_operators.py`'s
# own "Aggregate" section, not differential cases here, because this
# fixture genuinely cannot produce the shape needed.


def test_aggregate_count_star(tiny_repo):
    _assert_differential(tiny_repo, "SELECT count(*) FROM blame")


def test_aggregate_count_star_over_where_matching_some_rows(tiny_repo):
    _assert_differential(tiny_repo, "SELECT count(*) FROM blame WHERE path = 'src/utils.py'")


def test_aggregate_count_star_over_where_matching_zero_rows(tiny_repo):
    """`count(*)` over zero matching rows is `0`, not an empty result -
    an explicit acceptance criterion, distinct from the zero-rows-
    entirely case (`test_aggregate_sum_avg_min_max_over_where_matching_
    zero_rows` below), which needs every other aggregate to answer
    `NULL` for the very same empty input."""
    _assert_differential(tiny_repo, "SELECT count(*) FROM blame WHERE path = 'no-such-file.py'")


def test_aggregate_sum_avg_min_max_over_line_no(tiny_repo):
    """`sum`/`avg`/`min`/`max` over the whole table's `line_no` -
    real, non-NULL INTEGER data, matching some rows implicitly (every
    row, since there is no `WHERE`). historian has no `typeof()` (no
    scalar functions exist yet - spec §1), but `assert_rows_match`'s
    own strict `type(sqlite_cell) is type(historian_cell)` check
    already proves `sum(line_no)` stays a Python `int` here rather
    than being force-promoted to `float`, with no `typeof()` needed."""
    _assert_differential(
        tiny_repo, "SELECT sum(line_no), avg(line_no), min(line_no), max(line_no) FROM blame"
    )


def test_aggregate_sum_avg_min_max_over_where_matching_some_rows(tiny_repo):
    _assert_differential(
        tiny_repo,
        "SELECT sum(line_no), avg(line_no), min(line_no), max(line_no) "
        "FROM blame WHERE path = 'src/utils.py'",
    )


def test_aggregate_sum_avg_min_max_over_where_matching_zero_rows(tiny_repo):
    """The whole-table-with-zero-rows case (spec §3's named "classic
    mistake") still emits exactly one row: `count` is `0`, the other
    four are `NULL` - a different answer than `count(*)` alone gives
    for the same empty input, which is exactly why both cases are
    pinned separately."""
    _assert_differential(
        tiny_repo,
        "SELECT count(line_no), sum(line_no), avg(line_no), min(line_no), max(line_no) "
        "FROM blame WHERE path = 'no-such-file.py'",
    )


def test_aggregate_min_max_over_a_text_column(tiny_repo):
    """`min`/`max` over `path` (TEXT), not `line_no` - a separate case
    from the INTEGER cases above since `min`/`max`'s storage-class
    ordering rule only has one class to exercise there; a TEXT column
    exercises SQLite's bytewise text comparison instead."""
    _assert_differential(tiny_repo, "SELECT min(path), max(path) FROM blame")


def test_aggregate_count_star_vs_count_column_over_non_null_data(tiny_repo):
    """`count(*)` and `count(path)` agree over `blame`, since `path` is
    never NULL in real blame data - this fixture cannot by itself tell
    `count(*)` and `count(<col>)` apart (that needs the synthetic unit
    test in `tests/test_operators.py`), but it does confirm both
    compute the fixture's real row count correctly through the whole
    pipeline, planner split included."""
    _assert_differential(tiny_repo, "SELECT count(*), count(path) FROM blame")


def test_aggregate_of_null_literal_over_non_empty_result(tiny_repo):
    """A single non-empty group where every aggregated value is NULL
    (a bare `NULL` literal, not a real column - see the section's own
    note on why): `count(NULL)` is `0`, the other four are `NULL` -
    distinct from the zero-*rows* case above, since `blame` itself has
    rows here, they just all evaluate the argument to NULL."""
    _assert_differential(
        tiny_repo, "SELECT count(NULL), sum(NULL), avg(NULL), min(NULL), max(NULL) FROM blame"
    )


@pytest.mark.parametrize(
    "query",
    [
        # Integer totals of 0 are 0, not NULL: sum has seen values.
        "SELECT sum(line_no - line_no) FROM blame",
        # 1 and -1 (via DISTINCT over 1, 1, -1) total 0.
        "SELECT sum(DISTINCT line_no % 2 * 2 - 1) FROM blame",
        "SELECT path, sum(line_no - line_no) FROM blame GROUP BY path ORDER BY path",
        "SELECT path, sum(DISTINCT line_no % 2 * 2 - 1) FROM blame GROUP BY path ORDER BY path",
        # Only NULLs, whole-table, DISTINCT, and grouped: NULL, not 0.
        "SELECT sum(DISTINCT NULL) FROM blame",
        "SELECT path, sum(NULL) FROM blame GROUP BY path ORDER BY path",
        "SELECT path, sum(DISTINCT NULL) FROM blame GROUP BY path ORDER BY path",
    ],
)
def test_aggregate_sum_zero_total_versus_only_null(tiny_repo, query):
    """`sum` is `NULL` only when no non-NULL value was seen; a total of
    `0` is `0`. Whole-table and grouped (#157)."""
    _assert_differential(tiny_repo, query)


def test_aggregate_call_plus_literal(tiny_repo):
    """`count(*) + 1`: the planner's aggregate/scalar split handles an
    aggregate call embedded in a larger expression, not only a bare
    aggregate as the entire select-list item."""
    _assert_differential(tiny_repo, "SELECT count(*) + 1 FROM blame")


def test_two_aggregate_calls_in_one_expression(tiny_repo):
    """`count(*) + sum(line_no)`: the split handles more than one
    aggregate call in a single select-list expression."""
    _assert_differential(tiny_repo, "SELECT count(*) + sum(line_no) FROM blame")


def test_multiple_aggregate_calls_in_one_select_list(tiny_repo):
    """Several separate select-list items, each its own aggregate call
    - not one expression combining two, the case directly above -
    proving the split's flat, ordered call list lines back up with the
    right select-list item."""
    _assert_differential(tiny_repo, "SELECT count(*), sum(line_no), max(line_no) FROM blame")


def test_count_with_no_parens_content_equals_count_star(tiny_repo):
    """`count()` (no arguments at all, not even `*`) means the same
    thing as `count(*)` - confirmed against `sqlite3`."""
    _assert_differential(tiny_repo, "SELECT count() FROM blame")


# --- Aggregate sum/avg over TEXT (issue #88) ----------------------------
#
# `sum`/`avg` over a non-numeric TEXT column used to raise (`sum`:
# ValueError from `_sum_add`'s `float()` call; `avg`: TypeError from
# `float += str`) instead of coercing like `sqlite3` does. Every blame
# column but `line_no` is TEXT, and none of `path`, `line`, or
# `author_name` ever looks numeric in real blame data, so `sum`/`avg`
# over any of them is `0.0` against both engines.


def test_aggregate_sum_over_a_never_numeric_text_column_is_zero_real(tiny_repo):
    """`sum(path)` over the whole table is `(0.0,)` - confirmed against
    `sqlite3`: no `path` value in the tiny-repo fixture has a numeric
    leading prefix, so every row contributes `0`, and the result is
    REAL rather than the plain integer `0` because `path` is TEXT and
    never a clean whole-string integer."""
    _assert_differential(tiny_repo, "SELECT sum(path) FROM blame")


def test_aggregate_avg_over_a_never_numeric_text_column_is_zero_real(tiny_repo):
    """`avg(author_name)` over the whole table is `(0.0,)` - confirmed
    against `sqlite3`."""
    _assert_differential(tiny_repo, "SELECT avg(author_name) FROM blame")


def test_aggregate_sum_over_the_line_content_column_is_zero_real(tiny_repo):
    """`sum(line)` over the whole table is `(0.0,)` - confirmed against
    `sqlite3`. `line` is the blamed source line's own text content,
    never numeric-looking in the tiny-repo fixture."""
    _assert_differential(tiny_repo, "SELECT sum(line) FROM blame")


def test_aggregate_sum_of_a_text_literal_leading_prefix(tiny_repo):
    """`sum('3abc')` over the whole table is `(9.0,)` - a literal
    argument, not a column, still reaches the same `_Accumulator.step`
    path: `'3abc'` is not a clean whole-string integer, so its
    leading-prefix contribution (`3`) is added as a float for every
    row of the fixture, and the running total permanently flips to
    REAL. Cheap to add since it needs no new fixture data - the row
    count alone determines the answer."""
    _assert_differential(tiny_repo, "SELECT sum('3abc') FROM blame")


def test_aggregate_avg_of_a_text_literal_leading_prefix(tiny_repo):
    """`avg('3abc')` over the whole table is `(3.0,)` - confirmed
    against `sqlite3`, independent of row count, since every row
    contributes the identical leading-prefix value `3.0`. Unlike
    `avg(author_name)` above (which is `0.0` under both the correct
    leading-prefix scheme and a broken whole-string-affinity one, and
    so cannot tell the two apart), `'3abc'` disagrees between the two
    schemes - `0.0` under whole-string affinity (`'3abc'` is not a
    clean whole-string number) versus `3.0` under the correct
    leading-prefix coercion `arithmetic_operand` implements - so this
    case is the one that actually exercises `avg`'s own coercion
    choice, mirroring `test_aggregate_sum_of_a_text_literal_leading_
    prefix` above for `sum`."""
    _assert_differential(tiny_repo, "SELECT avg('3abc') FROM blame")


# --- Aggregate sum/avg KBN compensated summation (issue #91) -----------
#
# `sum(0.1)`/`avg(0.1)` on `tiny_repo` do not reproduce the original bug
# report (too few rows, or the wrong shape) - `awkward_repo` does,
# confirmed live during grooming: its `blame` table's `line_no` column
# is exactly `1,1,1,2,3,4,5,6,1,2,3,1` (12 rows), and `sum(0.1)` over 12
# rows of the literal `0.1` lands on a bit pattern naive float
# accumulation cannot reach. `sum(line_no * 0.1)` - the expression named
# in the original bug report - is deliberately absent: checked live
# during grooming, it does *not* diverge from naive on this fixture's
# specific `line_no` values, so it would pass under the pre-#91 code
# too and prove nothing.


def test_aggregate_sum_of_a_repeated_real_literal_diverges_from_naive(awkward_repo):
    """`sum(0.1)` over `awkward_repo`'s 12 rows reproduces the original
    bug report exactly: confirmed live, `sqlite3` gives
    `1.2000000000000002`, naive left-to-right float accumulation gives
    `1.2` - a different bit pattern historian returned on `main` before
    this issue."""
    _assert_differential(awkward_repo, "SELECT sum(0.1) FROM blame")


def test_aggregate_avg_of_a_repeated_real_literal_diverges_from_naive(awkward_repo):
    """`avg(0.1)` over the same 12 rows: `sqlite3` gives
    `0.10000000000000002`, naive gives `0.09999999999999999`."""
    _assert_differential(awkward_repo, "SELECT avg(0.1) FROM blame")


def test_aggregate_sum_of_line_no_plus_a_real_literal_diverges_from_naive(awkward_repo):
    """`sum(line_no + 0.1)`: `sqlite3` gives `31.2`
    (`0x1.f333333333333p+4`), naive gives `0x1.f333333333334p+4`."""
    _assert_differential(awkward_repo, "SELECT sum(line_no + 0.1) FROM blame")


def test_aggregate_sum_of_line_no_times_1_1_diverges_from_naive(awkward_repo):
    """`sum(line_no * 1.1)`: `sqlite3` gives `33.0`
    (`0x1.0800000000000p+5`), naive gives `0x1.0800000000001p+5`."""
    _assert_differential(awkward_repo, "SELECT sum(line_no * 1.1) FROM blame")


# --- Aggregate sum/avg squash an internally-produced NaN to NULL -------
# (issue #104)
#
# `+inf` and `-inf` cannot be written as a bare numeric literal today
# (issue #6, scientific-notation literals, is still v2 backlog) - each
# case below reaches `+inf`/`-inf` by putting a quoted `TEXT` literal
# such as `'1e400'` through arithmetic (`('1e400'+0)`), which both
# engines coerce/overflow to `inf` via their own text-to-double
# conversion. `awkward_repo`'s 12 `blame` rows (`line_no` 1,1,1,2,3,4,
# 5,6,1,2,3,1 across five paths) give `('1e400'+0) * (line_no % 2 * 2
# - 1)` an alternating sign per row, so summing it folds `+inf` and
# `-inf` together inside the KBN running total and must squash to
# `NULL` - except for the three single-line-file groups (one row each),
# where there is no cancellation and the group total is a genuine
# `+inf` that must NOT be squashed.


def test_aggregate_sum_of_alternating_infinities_is_null_not_nan(awkward_repo):
    """`sum(('1e400'+0) * (line_no % 2 * 2 - 1))` over all 12 rows folds
    `+inf` and `-inf` together inside the KBN accumulator, producing an
    internal `nan` that must squash to `NULL` - confirmed via oracle -
    rather than leaking a Python `nan` out of `finish()` as it did
    before this fix."""
    _assert_differential(
        awkward_repo, "SELECT sum(('1e400'+0) * (line_no % 2 * 2 - 1)) FROM blame"
    )


def test_aggregate_avg_of_alternating_infinities_is_null_not_nan(awkward_repo):
    """Same query as above with `avg` - also `NULL`, confirmed via
    oracle."""
    _assert_differential(
        awkward_repo, "SELECT avg(('1e400'+0) * (line_no % 2 * 2 - 1)) FROM blame"
    )


def test_aggregate_grouped_sum_of_alternating_infinities_mixes_null_and_inf(awkward_repo):
    """Grouped by `path`: three single-line-file groups (`'a "quoted"
    name.txt'`, `'binary.bin'`, `'phoenix.txt'`) have no cancellation
    and their group total is a genuine `+inf`, which must not be
    squashed; the two multi-line groups (`café.py`, `no_newline.txt`)
    have alternating-sign rows whose running KBN total goes `nan`
    internally and must come out `NULL`. Confirmed via oracle - exactly
    this five-row mix, in `path` order."""
    query = (
        "SELECT path, sum(('1e400'+0) * (line_no % 2 * 2 - 1)) "
        "FROM blame GROUP BY path ORDER BY path"
    )
    _assert_differential(awkward_repo, query)


def test_aggregate_grouped_avg_of_alternating_infinities_mixes_null_and_inf(awkward_repo):
    """Same grouping as above with `avg` - identical `NULL`/`inf`
    pattern per group, confirmed via oracle."""
    query = (
        "SELECT path, avg(('1e400'+0) * (line_no % 2 * 2 - 1)) "
        "FROM blame GROUP BY path ORDER BY path"
    )
    _assert_differential(awkward_repo, query)


def test_aggregate_sum_overflows_to_a_genuine_infinity_not_null(awkward_repo):
    """`sum(('1e308'+0) * 10)` over 12 rows: `1e308 * 10` overflows a
    double's finite range to `+inf` the same way SQLite's own
    arithmetic does - no cancellation, so this must stay `inf`, not be
    squashed to `NULL`. Confirmed via oracle; also a regression pin for
    the mutation gap this issue names: deleting the `_kbn_is_overflow`
    guard would flip this to a wrong finite value or an exception,
    which the NaN-cancellation cases above would not catch."""
    _assert_differential(awkward_repo, "SELECT sum(('1e308'+0) * 10) FROM blame")


def test_aggregate_avg_overflows_to_a_genuine_infinity_not_null(awkward_repo):
    """Same query as above with `avg` - also `inf`, confirmed via
    oracle."""
    _assert_differential(awkward_repo, "SELECT avg(('1e308'+0) * 10) FROM blame")


def test_aggregate_sum_avg_count_distinct_of_alternating_infinities(awkward_repo):
    """`DISTINCT` dedups on the raw evaluated value before arithmetic
    coercion (issue #88), so exactly two raw values (`+inf` and `-inf`)
    reach the accumulator; `count(DISTINCT ...)` counts both (`2`), and
    folding them together in `sum`/`avg(DISTINCT ...)` must squash to
    `NULL` exactly like the non-DISTINCT case. Confirmed via oracle:
    `(None, None, 2)`."""
    query = (
        "SELECT sum(DISTINCT ('1e400'+0) * (line_no % 2 * 2 - 1)), "
        "avg(DISTINCT ('1e400'+0) * (line_no % 2 * 2 - 1)), "
        "count(DISTINCT ('1e400'+0) * (line_no % 2 * 2 - 1)) FROM blame"
    )
    _assert_differential(awkward_repo, query)


# --- Aggregate sum/avg over TEXT past int64 (issue #105) ---------------
#
# `tiny_repo`'s `blame` has 3 rows, so a bare literal argument is summed
# or averaged 3 times - the same pattern `sum('3abc')` above uses. A
# TEXT literal whose whole string is integer-shaped but outside int64
# range is REAL at conversion time in `sqlite3`, so it is never fed to
# `sum`'s exact-int64 path. Every expected value was confirmed with
# `tests/oracle.py` (the oracle), the literal reaching
# both engines as text in the query string.

_NINES_320 = "9" * 320


def test_aggregate_sum_of_text_one_past_int64_max_is_real(tiny_repo):
    """`sum('9223372036854775808')` -> `2.7670116110564327e+19`
    (`0x1.8000000000000p+64`), REAL. Before #105 historian classified
    the TEXT as a clean integer and raised `EvalError: integer
    overflow`."""
    _assert_differential(tiny_repo, "SELECT sum('9223372036854775808') FROM blame")


def test_aggregate_sum_of_a_huge_digit_run_text_is_inf(tiny_repo):
    """`sum('999...9')` (320 nines) -> `inf`. Before #105 this raised
    a bare Python `OverflowError` (`float()` on a huge `int`)."""
    _assert_differential(tiny_repo, f"SELECT sum('{_NINES_320}') FROM blame")


def test_aggregate_avg_of_a_huge_digit_run_text_is_inf(tiny_repo):
    """`avg('999...9')` (320 nines) -> `inf`; same pre-#105 crash."""
    _assert_differential(tiny_repo, f"SELECT avg('{_NINES_320}') FROM blame")


def test_aggregate_sum_of_text_int64_max_still_raises_integer_overflow(tiny_repo):
    """`sum('9223372036854775807')` over 3 rows is a genuine int64
    overflow: `sqlite3` raises `OperationalError: integer overflow`,
    historian raises `EvalError`. Must keep raising after #105 - this
    is the case that tells a clean in-range TEXT integer from an
    out-of-range one."""
    import sqlite3

    query = "SELECT sum('9223372036854775807') FROM blame"
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    try:
        with pytest.raises(sqlite3.OperationalError, match="integer overflow"):
            conn.execute(query).fetchall()
    finally:
        conn.close()
    with pytest.raises(EvalError, match="integer overflow"):
        run_historian(query, tiny_repo)


def test_aggregate_min_max_of_text_past_int64_stay_text(tiny_repo):
    """`min`/`max` never convert TEXT to a number (issue #88), so
    `('9223372036854775808', '9223372036854775808')`, both TEXT."""
    _assert_differential(
        tiny_repo,
        "SELECT min('9223372036854775808'), max('9223372036854775808') FROM blame",
    )


# --- Aggregate (issue #60): BindError cases, asserted directly ---------
#
# Unlike the section above, these never reach SQLite at all - historian
# raises `BindError` before either engine would produce a row, the same
# style `test_where_unmatched_name_raises_bind_error` and the "Known
# disagreements" section below already use. `test_where_count_star_
# raises_bind_error` and `test_select_bare_column_with_aggregate_raises_
# bind_error` are genuine SQLite disagreements (deliberate narrowings,
# per `_docs/decisions.md`); the other three are cases where SQLite
# itself also rejects the query (as a `Parse error`), just not with a
# `BindError` historian's oracle comparison could diff against - there
# is nothing to diff either way, since both engines refuse to run it.


def test_where_count_star_raises_bind_error(tiny_repo):
    """`SELECT * FROM blame WHERE count(*) > 1` - confirmed `sqlite3`
    also rejects this ("misuse of aggregate function count()"), so this
    is not a disagreement about semantics - it is one of §3's Errors
    categories (unsupported grammar in this position), asserted
    directly rather than diffed."""
    with pytest.raises(
        BindError,
        match=r"misuse of aggregate function count\(\): aggregate calls are not allowed in WHERE",
    ):
        run_historian("SELECT * FROM blame WHERE count(*) > 1", tiny_repo)


def test_select_bare_column_with_aggregate_raises_bind_error(tiny_repo):
    """`SELECT path, count(*) FROM blame` (no `GROUP BY`) - the
    narrowing decision, `_docs/decisions.md` 2026-09-19: SQLite returns
    an arbitrary row's `path` here; historian raises `BindError`
    instead, deliberately, so there is nothing to diff a row result
    against."""
    with pytest.raises(
        BindError,
        match=r"column path must appear in an aggregate function since this query has no GROUP BY",
    ):
        run_historian("SELECT path, count(*) FROM blame", tiny_repo)


def test_sum_with_no_arguments_raises_bind_error(tiny_repo):
    """`SELECT sum() FROM blame` - confirmed a `Parse error` in
    `sqlite3` too (wrong arity), just not one either engine can
    diff a row result for."""
    with pytest.raises(BindError, match=r"wrong number of arguments to function sum\(\)"):
        run_historian("SELECT sum() FROM blame", tiny_repo)


def test_count_with_two_arguments_raises_bind_error(tiny_repo):
    """`SELECT count(path, line_no) FROM blame` - confirmed a `Parse
    error` in `sqlite3` too (wrong arity for `count`)."""
    with pytest.raises(BindError, match=r"wrong number of arguments to function count\(\)"):
        run_historian("SELECT count(path, line_no) FROM blame", tiny_repo)


def test_nonexistent_function_raises_bind_error(tiny_repo):
    """`SELECT nonexistent_fn(path) FROM blame` - confirmed a `Parse
    error` in `sqlite3` too (`no such function: nonexistent_fn`). This
    is #60's fix for #45's other half: the message is a real, specific
    `BindError`, not `exec/expression.py`'s old generic `EvalError`."""
    with pytest.raises(BindError, match=r"no such function: nonexistent_fn"):
        run_historian("SELECT nonexistent_fn(path) FROM blame", tiny_repo)


# --- Aggregate nesting and aliased-aggregate misuse (issue #102) -------
#
# Two shapes `sql/binder.py` used to let bind without error, both
# rejected by `sqlite3` at prepare time regardless of how many rows
# the query would otherwise touch: an aggregate call nested inside
# another aggregate call's arguments, and a select-list alias to an
# aggregate reached from somewhere other than a clause's own top-level
# reference to it (typically: as another aggregate call's argument).
# Before this fix, historian either crashed at runtime in
# `exec/expression.py` (when at least one row reached the nested call)
# or silently printed `0` rows at exit 0 (when none did) - both wrong,
# since `sqlite3` rejects the query unconditionally, before running
# anything. Every case below is confirmed against the oracle
# (`uv run python tests/oracle.py ...`); none of these ever reaches
# SQLite for a row result, so, like the section above, they are
# asserted directly rather than diffed.


def test_nested_aggregate_call_raises_bind_error(tiny_repo):
    """`SELECT count(count(*)) FROM t` -> `sqlite3`: "misuse of
    aggregate function count()". Before this fix, historian's select
    list bound the inner `count(*)` successfully as an ordinary
    aggregate call and only crashed later, in `exec/expression.py`,
    once a row actually reached it (`tiny_repo` has rows, so this one
    reproduced the crash, not the `BindError` this test now pins)."""
    with pytest.raises(
        BindError,
        match=r"misuse of aggregate function count\(\): aggregate function calls cannot be nested",
    ):
        run_historian("SELECT count(count(*)) FROM blame", tiny_repo)


def test_nested_aggregate_call_with_no_rows_reaching_it_raises_bind_error(tiny_repo):
    """The identical nesting, with a `WHERE` that lets zero rows
    through (`tiny_repo`'s `line_no` never exceeds a handful of small
    integers) - proves the rejection cannot be data-dependent. Before
    this fix, historian printed a `0` row at exit 0, because nothing
    ever reached the inner aggregate to crash on."""
    with pytest.raises(
        BindError,
        match=r"misuse of aggregate function count\(\): aggregate function calls cannot be nested",
    ):
        run_historian("SELECT count(count(*)) FROM blame WHERE line_no > 100000", tiny_repo)


def test_aggregate_alias_used_as_where_operand_raises_bind_error(tiny_repo):
    """`SELECT count(*) AS c FROM t WHERE line_no > 100 AND c > 1` ->
    `sqlite3`: "misuse of aggregate: count()" - the alias `c` resolves
    to an aggregate call, and `WHERE` never allows one, however it is
    reached. `line_no > 0` (rather than the issue's own `> 100`, tuned
    for a much larger repository) is the threshold that lets at least
    one of `tiny_repo`'s rows through here, reproducing the runtime
    crash this fix replaces with a `BindError`."""
    with pytest.raises(
        BindError,
        match=r"misuse of aggregate: aliased column c refers to an aggregate call, which is not allowed here",
    ):
        run_historian("SELECT count(*) AS c FROM blame WHERE line_no > 0 AND c > 1", tiny_repo)


def test_aggregate_alias_used_as_where_operand_with_no_rows_reaching_it_raises_bind_error(
    tiny_repo,
):
    """The identical alias-in-WHERE case, with a first conjunct that
    lets zero rows through - proves this rejection, too, cannot be
    data-dependent. Before this fix, historian printed a `0` row at
    exit 0."""
    with pytest.raises(
        BindError,
        match=r"misuse of aggregate: aliased column c refers to an aggregate call, which is not allowed here",
    ):
        run_historian(
            "SELECT count(*) AS c FROM blame WHERE line_no > 100000000 AND c > 1", tiny_repo
        )


def test_aggregate_alias_as_argument_to_another_aggregate_in_having_raises_bind_error(tiny_repo):
    """`SELECT count(*) AS c FROM t HAVING count(c) > 0` -> `sqlite3`:
    "misuse of aliased aggregate c". `c` is legal in `HAVING` used
    directly (see the regression guards below) but not as another
    aggregate call's own argument."""
    with pytest.raises(BindError, match=r"misuse of aliased aggregate c"):
        run_historian("SELECT count(*) AS c FROM blame HAVING count(c) > 0", tiny_repo)


def test_aggregate_alias_as_argument_to_another_aggregate_in_order_by_raises_bind_error(
    tiny_repo,
):
    """`SELECT count(*) AS c FROM t GROUP BY path ORDER BY count(c)` ->
    `sqlite3`: "misuse of aliased aggregate c" - the identical rule,
    in `ORDER BY`."""
    with pytest.raises(BindError, match=r"misuse of aliased aggregate c"):
        run_historian(
            "SELECT count(*) AS c FROM blame GROUP BY path ORDER BY count(c)", tiny_repo
        )


def test_aggregate_alias_nested_in_one_operand_of_a_having_predicate_raises_bind_error(tiny_repo):
    """`SELECT count(*) AS c FROM t GROUP BY path HAVING count(*) >
    count(c)` -> `sqlite3`: "misuse of aliased aggregate c" - the
    nesting is reached through one operand of a larger `HAVING`
    predicate, not the whole clause, and must still be caught."""
    with pytest.raises(BindError, match=r"misuse of aliased aggregate c"):
        run_historian(
            "SELECT count(*) AS c FROM blame GROUP BY path HAVING count(*) > count(c)", tiny_repo
        )


# Regression guards: each of these is legal SQL `sqlite3` accepts, and
# must keep working exactly as it did before this fix - a naive "reject
# any aggregate reached via alias" change could plausibly break any one
# of them.


def test_having_alias_to_aggregate_used_directly_still_works(tiny_repo):
    """`c` used directly in `HAVING`, not nested in another call - both
    engines accept this; must not regress."""
    _assert_differential(
        tiny_repo, "SELECT count(*) AS c FROM blame GROUP BY path HAVING c > 1 LIMIT 3"
    )


def test_order_by_alias_to_aggregate_used_directly_still_works(tiny_repo):
    """`c` used directly in `ORDER BY`, not nested in another call -
    both engines accept this; must not regress."""
    _assert_differential(
        tiny_repo, "SELECT path, count(*) AS c FROM blame GROUP BY path ORDER BY c DESC LIMIT 3"
    )


def test_select_list_alias_not_visible_to_other_select_items_stays_bind_error(tiny_repo):
    """`SELECT count(*) AS c, count(c) FROM blame` stays a `BindError`
    for the reason it already is one - "no such column: c" - confirmed
    against the oracle that `sqlite3` gives the identical error,
    because select-list aliases are invisible to each other
    (`_docs/decisions.md`'s #32 "finding 3"). A naive nested-aggregate
    fix could accidentally wire this path through the alias fallback
    instead; it must not."""
    with pytest.raises(BindError, match=r"no such column: c"):
        run_historian("SELECT count(*) AS c, count(c) FROM blame", tiny_repo)


def test_group_by_nested_aggregate_via_alias_still_raises_bind_error(tiny_repo):
    """`SELECT count(*) AS c FROM blame GROUP BY count(c)` stays a
    `BindError` - `GROUP BY`'s own pre-existing re-check
    (`sql/walk.py`'s `contains_aggregate` after binding a `GROUP BY` item) already
    rejects any aggregate in a `GROUP BY` key, nested-via-alias or not
    - out of scope for this issue, listed here only as a regression
    guard against this fix accidentally changing that outcome."""
    with pytest.raises(BindError, match=r"misuse of aliased aggregate c"):
        run_historian("SELECT count(*) AS c FROM blame GROUP BY count(c)", tiny_repo)


# --- GROUP BY / HAVING (issue #69) --------------------------------------
#
# `NULL`-valued group keys and mixed-storage-class key merging are
# unit-only (`tests/test_operators.py`'s own "Aggregate (issue #69)"
# section) - `tables/blame.py` asserts every column is non-NULL, and
# `CASE` does not exist, so no real blame-backed expression can be
# NULL for some rows and not others. Everything below is reachable
# through `fixtures.build.get_tiny_repo()` and real `blame` data.


def test_group_by_single_real_column(tiny_repo):
    _assert_differential(tiny_repo, "SELECT author_name, count(*) FROM blame GROUP BY author_name")


def test_group_by_a_second_differently_shaped_column(tiny_repo):
    _assert_differential(tiny_repo, "SELECT path, count(*) FROM blame GROUP BY path")


def test_group_by_two_columns_together(tiny_repo):
    _assert_differential(
        tiny_repo,
        "SELECT author_name, path, count(*) FROM blame GROUP BY author_name, path",
    )


def test_group_by_an_expression_not_a_bare_column(tiny_repo):
    """`GROUP BY` on an expression, not just a bare column - `line_no +
    1` covers the general "not a bare column" shape; the `%` operator
    (issue #75) gets its own dedicated case immediately below, which is
    the one grooming originally intended here."""
    _assert_differential(
        tiny_repo, "SELECT line_no + 1, count(*) FROM blame GROUP BY line_no + 1"
    )


def test_group_by_a_modulo_expression(tiny_repo):
    """The `line_no % 2` case grooming originally intended for the test
    above (issue #75), added alongside it rather than replacing it -
    `%` needed the lexer/parser/evaluator work this issue does before
    it could parse at all."""
    _assert_differential(
        tiny_repo, "SELECT line_no % 2, count(*) FROM blame GROUP BY line_no % 2"
    )


def test_group_by_ordinal_matches_the_named_column_form(tiny_repo):
    _assert_differential(tiny_repo, "SELECT author_name, count(*) FROM blame GROUP BY 1")


def test_group_by_ordinal_pointing_at_a_non_aggregate_expression(tiny_repo):
    """Ordinal resolution is positional, not name-based - `GROUP BY 1`
    here groups by the first select-list item's own expression
    (`line_no + 1`), the non-aggregate-expression analogue of the
    bare-column ordinal case above."""
    _assert_differential(
        tiny_repo, "SELECT line_no + 1, count(*) FROM blame GROUP BY 1"
    )


def test_having_filters_a_grouped_result_true(tiny_repo):
    _assert_differential(
        tiny_repo,
        "SELECT author_name, count(*) FROM blame GROUP BY author_name HAVING count(*) > 1",
    )


def test_having_filters_a_grouped_result_to_zero_rows(tiny_repo):
    _assert_differential(
        tiny_repo,
        "SELECT author_name, count(*) FROM blame GROUP BY author_name HAVING count(*) > 1000000",
    )


def test_having_references_a_select_list_alias(tiny_repo):
    """The direct analogue of #32's confirmed `sqlite3` transcript for
    this issue."""
    _assert_differential(
        tiny_repo,
        "SELECT author_name, count(*) AS c FROM blame GROUP BY author_name HAVING c > 1",
    )


def test_having_references_an_aggregate_not_in_the_select_list(tiny_repo):
    """`HAVING`'s own aggregate/scalar split is not limited to
    aggregates the select list already introduced."""
    _assert_differential(
        tiny_repo, "SELECT author_name FROM blame GROUP BY author_name HAVING sum(line_no) > 0"
    )


def test_group_by_after_where_matching_zero_rows_is_zero_groups(tiny_repo):
    """A different answer than the ungrouped `WHERE`-matches-nothing
    case (#60: one row, `count(*) = 0`) - grouping zero input rows
    produces zero groups, not one row with a zero count."""
    _assert_differential(
        tiny_repo,
        "SELECT count(*) FROM blame WHERE path = 'no-such-file.py' GROUP BY author_name",
    )



# --- GROUP BY / HAVING: aggregate results and computed keys carry no
# affinity (issue #99) -------------------------------------------------
#
# Every case runs against the existing `awkward_repo` (12 blame rows,
# `line_no` 1..6). An aggregate result or a computed `GROUP BY` key can
# exceed one digit (`sum(line_no)` over `café.py` is 21, `line_no + 10`
# is 11..16) even though no raw `line_no` does - that is what lets text
# order and numeric order disagree here without touching any fixture.
# The bare-column case needed one-, two- and three-digit `line_no`
# values, which no fixture had: it is covered over `numeric_repo` by
# the "Bare `line_no` compares, sorts and aggregates as a number (issue
# #109)" section at the end of this file. Every expected value was
# confirmed against the oracle before the fix landed.


def test_having_sum_compares_numerically_against_an_integer_literal(awkward_repo):
    """Oracle: `('café.py', 21)` and `('no_newline.txt', 6)`. Before
    #99, `sum`'s declared `TEXT` placeholder made this `'21' > '3'`,
    false, dropping `café.py`."""
    query = "SELECT path, sum(line_no) FROM blame GROUP BY path HAVING sum(line_no) > 3 ORDER BY path"
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [("café.py", 21), ("no_newline.txt", 6)]


def test_having_sum_with_no_group_by_is_one_whole_table_group(awkward_repo):
    """Oracle: `(12,)`. Before #99 historian returned zero rows."""
    query = "SELECT count(*) FROM blame HAVING sum(line_no) > 9"
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(12,)]


def test_having_computed_group_key_compares_numerically_less_than(awkward_repo):
    """Oracle: zero rows - `11..16 < 9` is false for all six groups.
    Before #99 the computed key was declared `TEXT`, `9` became `'9'`,
    and every group passed as `'11' < '9'`."""
    query = "SELECT count(*) FROM blame GROUP BY line_no + 10 HAVING line_no + 10 < 9"
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == []


def test_having_computed_group_key_compares_numerically_greater_than(awkward_repo):
    """The positive variant of the case above: oracle keeps all six
    groups (`11..16 > 9`). Under the old `TEXT` placeholder, `'11' >
    '9'` was false and this returned nothing."""
    query = (
        "SELECT line_no + 10, count(*) FROM blame GROUP BY line_no + 10 "
        "HAVING line_no + 10 > 9"
    )
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(11, 5), (12, 2), (13, 2), (14, 1), (15, 1), (16, 1)]


def test_count_result_is_not_coerced_against_a_text_literal(awkward_repo):
    """Oracle: `(0,)`. Before #99 `count`'s declared `INTEGER` gave it
    numeric affinity, `'12'` became `12`, and this returned `(1,)`."""
    query = "SELECT count(*) = '12' FROM blame"
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(0,)]


def test_avg_min_max_results_are_not_coerced_against_text_literals(awkward_repo):
    """Oracle: `(0, 0, 0)`. Before #99 `avg`'s declared `REAL` coerced
    `'2.5'` to a number and `min`/`max`'s `TEXT` placeholder coerced
    the computed `1`/`6` to text, giving `(1, 1, 1)`."""
    query = "SELECT avg(line_no) = '2.5', min(line_no) = '1', max(line_no) = '6' FROM blame"
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(0, 0, 0)]


def test_grouped_sum_result_against_a_text_literal_uses_storage_class_order(awkward_repo):
    """Oracle: five `0`s - with no affinity on either side, an integer
    is always less than any text value, so `sum(line_no) > '3'` is
    false for every group, including `café.py`'s 21."""
    query = "SELECT sum(line_no) > '3' FROM blame GROUP BY path"
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(0,)] * 5


def test_bare_column_group_key_keeps_its_source_affinity_in_having(awkward_repo):
    """Regression guard: a bare-column key is still `line_no`, still
    `INTEGER`, so `'3'` is converted to `3` - oracle `(3, 2)`, the same
    answer before and after #99."""
    query = "SELECT line_no, count(*) FROM blame GROUP BY line_no HAVING line_no = '3'"
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(3, 2)]


# --- LIKE ... ESCAPE joins the shape-equal/split walks (issue #101) ----
#
# `escape` was missing from `sql/walk.py`'s `expr_shape_equal` (then in `sql/binder.py`),
# `plan/planner.py`'s own copy of it, and `plan/planner.py`'s
# `_split_expr` - three of the six hand-written expression walks that
# #51 should have given an `escape` branch alongside `left`/`pattern`.
# The two BindError cases this bug also causes (a `LIKE ... ESCAPE`
# select-list/HAVING expression that no longer shape-matches its
# GROUP BY key once `escape` is compared) are asserted directly in
# `tests/test_binder.py` instead of here - the fixed behavior there is
# a `BindError`, not a row SQLite would return (see that file's own
# comment on why: SQLite's answer is a non-deterministic arbitrary-row
# read historian deliberately refuses to reproduce).


def test_like_escape_identical_on_both_sides_of_group_by_still_groups(awkward_repo):
    """Regression guard, as a differential case too: the identical
    `LIKE ... ESCAPE` expression (same escape operand in the select
    list and the GROUP BY key) still shape-matches and groups
    normally - oracle `(0, 12)`, one whole-table group since no path
    in `awkward_repo` matches the escaped, now-literal `%` pattern."""
    query = (
        "SELECT path LIKE 'c%' ESCAPE 'c', count(*) FROM blame "
        "GROUP BY path LIKE 'c%' ESCAPE 'c'"
    )
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(0, 12)]


def test_split_expr_like_escape_column_matching_group_key_with_aggregate(awkward_repo):
    """`_split_expr`'s `Like` branch must rewrite `escape` recursively
    like `left`/`pattern` - here `line_no` (the GROUP BY key) doubles
    as the escape operand, so it must resolve against `Aggregate`'s
    group-key output column rather than stay a raw pre-aggregation row
    offset. Oracle-confirmed (the oracle, matching this project's
    resolved module version)."""
    query = (
        "SELECT line_no, count(*), 'x%' LIKE ('x' || line_no || '%') ESCAPE line_no "
        "FROM blame GROUP BY line_no"
    )
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(1, 5, 1), (2, 2, 1), (3, 2, 1), (4, 1, 1), (5, 1, 1), (6, 1, 1)]


def test_split_expr_like_escape_column_matching_group_key_without_aggregate(awkward_repo):
    """The same case with no `count(*)` in the select list at all -
    before this fix, `escape` stayed an unrewritten raw row offset and
    `exec/expression.py`'s `evaluate()` read it against `Aggregate`'s
    output row shape, tripping an uncaught `IndexError` (CLI exit code
    4)."""
    query = (
        "SELECT line_no, 'x%' LIKE ('x' || line_no || '%') ESCAPE line_no "
        "FROM blame GROUP BY line_no"
    )
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (6, 1)]


def test_split_expr_like_escape_aggregate_call_is_routed_to_aggregate(awkward_repo):
    """An aggregate call as the `ESCAPE` operand is legal SQLite and
    must be split into its own `Aggregate` slot like any other
    aggregate call - before this fix, `_split_expr`'s `Like` branch
    left it as a raw `FunctionCall` and `exec/expression.py` rejected
    it with `EvalError`."""
    query = (
        "SELECT count(*), 'x%' LIKE 'x%' ESCAPE count(*) FROM blame GROUP BY line_no"
    )
    _assert_differential(awkward_repo, query)
    _, rows = run_historian(query, awkward_repo)
    assert list(rows) == [(5, 1), (2, 1), (2, 1), (1, 1), (1, 1), (1, 1)]


# --- GROUP BY / HAVING (issue #69): BindError cases, asserted directly -


def test_group_by_ordinal_pointing_at_an_aggregate_raises_bind_error(tiny_repo):
    """Orchestrator's correction: confirmed against `sqlite3 3.51.0`
    that an ordinal resolving to an aggregate call is rejected
    identically to the direct and aliased forms below, not "ludicrous
    but legal"."""
    with pytest.raises(
        BindError,
        match=r"aggregate functions are not allowed in the GROUP BY clause",
    ):
        run_historian("SELECT path, count(*) FROM blame GROUP BY 2", tiny_repo)


def test_group_by_direct_aggregate_call_raises_bind_error(tiny_repo):
    with pytest.raises(
        BindError,
        match=r"aggregate functions are not allowed in the GROUP BY clause",
    ):
        run_historian("SELECT path FROM blame GROUP BY count(*)", tiny_repo)


def test_group_by_aggregate_via_alias_raises_bind_error(tiny_repo):
    """The alias must resolve (issue #108): without alias fallback this
    would still be a `BindError`, but "no such column: c"."""
    with pytest.raises(
        BindError, match=r"aggregate functions are not allowed in the GROUP BY clause"
    ):
        run_historian("SELECT count(*) AS c FROM blame GROUP BY c", tiny_repo)


def test_group_by_plain_alias_of_a_column(tiny_repo):
    """`GROUP BY p` resolves through the select-list alias to `path`
    (issue #108) - the ordinary alias form, which no other case runs."""
    _assert_differential(tiny_repo, "SELECT path AS p, count(*) FROM blame GROUP BY p")


def test_group_by_ordinal_out_of_range_raises_bind_error(tiny_repo):
    with pytest.raises(
        BindError,
        match=r"1st GROUP BY term out of range - should be between 1 and 1",
    ):
        run_historian("SELECT path FROM blame GROUP BY 2", tiny_repo)


def test_group_by_ordinal_zero_raises_bind_error(tiny_repo):
    with pytest.raises(
        BindError,
        match=r"1st GROUP BY term out of range - should be between 1 and 1",
    ):
        run_historian("SELECT path FROM blame GROUP BY 0", tiny_repo)


def test_grouped_select_item_not_a_key_or_aggregate_raises_bind_error(tiny_repo):
    """Extends #60's narrowing to the grouped case: `path` is neither
    the `GROUP BY` key (`author_name`) nor an aggregate call."""
    with pytest.raises(
        BindError,
        match=r"column path must appear in the GROUP BY clause or be used in an aggregate function",
    ):
        run_historian(
            "SELECT path, author_name, count(*) FROM blame GROUP BY author_name", tiny_repo
        )


def test_having_with_no_group_by_and_no_aggregate_anywhere_raises_bind_error(tiny_repo):
    """Confirmed against `sqlite3 3.51.0`: `select path from t having
    path = 'x'` -> "HAVING clause on a non-aggregate query". Neither
    `GROUP BY` nor an aggregate call anywhere (select list or HAVING
    itself) is present here."""
    with pytest.raises(
        BindError,
        match=r"HAVING requires an aggregate query - add GROUP BY or an aggregate function to the select list",
    ):
        run_historian("SELECT path FROM blame HAVING path = 'src/utils.py'", tiny_repo)


def test_having_aggregate_only_in_having_itself_still_raises_bind_error(tiny_repo):
    """Confirmed against `sqlite3`: an aggregate call written in
    HAVING itself does not by itself make the query aggregate -
    `select path from t having count(*) > 1` still raises "HAVING
    clause on a non-aggregate query"."""
    with pytest.raises(
        BindError,
        match=r"HAVING requires an aggregate query - add GROUP BY or an aggregate function to the select list",
    ):
        run_historian("SELECT path FROM blame HAVING count(*) > 1", tiny_repo)


def test_having_legal_with_aggregate_only_in_the_select_list(tiny_repo):
    """Confirmed against `sqlite3`: `select count(*) from t having 1`
    succeeds - the select list's own aggregate is enough, even though
    HAVING's own predicate has no aggregate call in it at all."""
    _assert_differential(tiny_repo, "SELECT count(*) FROM blame HAVING 1")


def test_having_bare_column_with_no_group_by_raises_bind_error(tiny_repo):
    """Orchestrator correction: `select count(*) from t having
    path = 'x'` returns a row in `sqlite3` (evaluating `path` against
    an arbitrary row) - historian raises `BindError` instead, the
    same "grouped but not a key" narrowing #69's own decisions.md
    entry already gives for the select list, extended to HAVING."""
    with pytest.raises(
        BindError,
        match=r"column path must appear in the GROUP BY clause or be used in an aggregate function",
    ):
        run_historian("SELECT count(*) FROM blame HAVING path = 'src/utils.py'", tiny_repo)


def test_having_bare_column_not_a_group_key_raises_bind_error(tiny_repo):
    """`select a, count(*) from t group by a having path = 'z'`
    returns a row in `sqlite3`; historian raises `BindError` - `path`
    is neither the `GROUP BY` key (`line_no`) nor inside an aggregate
    call."""
    with pytest.raises(
        BindError,
        match=r"column path must appear in the GROUP BY clause or be used in an aggregate function",
    ):
        run_historian(
            "SELECT line_no, count(*) FROM blame GROUP BY line_no "
            "HAVING path = 'src/utils.py'",
            tiny_repo,
        )


def test_having_expression_matching_an_expression_group_key(tiny_repo):
    """`GROUP BY line_no + 1 HAVING line_no + 1 > 2` - an expression
    key matched by shape, confirmed legal against `sqlite3` before
    implementing."""
    _assert_differential(
        tiny_repo,
        "SELECT line_no + 1, count(*) FROM blame GROUP BY line_no + 1 HAVING line_no + 1 > 2",
    )


def test_having_bare_column_matching_a_group_key(tiny_repo):
    _assert_differential(
        tiny_repo, "SELECT path, count(*) FROM blame GROUP BY path HAVING path = 'src/utils.py'"
    )


# --- GROUP BY / HAVING alias-vs-real-column resolution (issue #69 round 2) -
#
# QA's round-1 FAIL: the issue's own body commits twice to a
# discriminating alias-vs-column test for GROUP BY/HAVING resolution,
# mirroring #32's `test_where_real_column_wins_over_alias_of_a_different_
# column`, and none existed. Both call sites bind with
# `alias_first=False` (column-first) today, matching `sqlite3`'s own
# `GROUP BY`/`HAVING` resolution rule. Flipping either call site to
# `alias_first=True` makes the query below succeed silently instead of
# raising - that is exactly what makes these tests discriminating: a
# query that is *illegal* under the correct (column-first) reading and
# *legal but silently wrong* under the buggy (alias-first) one.


def test_group_by_real_column_wins_over_alias_of_a_different_column(tiny_repo):
    """`author_name AS path` aliases a *different* column to `path`'s
    own name. Column-first (correct): `GROUP BY path` resolves to the
    real `path` column, so the select list's `author_name` is neither
    the group key nor an aggregate - `BindError`, the same shape as
    #32's `WHERE` finding. Alias-first (the bug QA found uncaught):
    `GROUP BY path` would instead resolve through the select-list
    alias to `author_name`, which then trivially matches its own
    select-list item, and the query would succeed silently, grouping
    by `author_name` while claiming to group by `path`. Confirmed live
    against the real code before this test was written: the unmutated
    branch raises `BindError`, and flipping
    `_bind_group_by_item`'s `alias_first` to `True` makes it return
    rows instead - the discriminating direction this test pins."""
    with pytest.raises(
        BindError,
        match=r"column author_name must appear in the GROUP BY clause or be used in an aggregate function",
    ):
        run_historian(
            "SELECT author_name AS path, count(*) FROM blame GROUP BY path", tiny_repo
        )


def test_having_real_column_wins_over_alias_of_a_different_column(tiny_repo):
    """`line_no AS path` aliases the integer `line_no` column to
    `path`'s own name, with `GROUP BY line_no` (the real column,
    unaliased) as the sole key. Column-first (correct): `HAVING path`
    resolves to the real, TEXT `path` column, which is neither the
    group key (`line_no`) nor inside an aggregate call - `BindError`
    via the same "bare column not a group key" narrowing pinned
    elsewhere in this file, just now reached through a name that is
    *also* a select-list alias, which #32's alias fallback could pull
    the wrong way. Alias-first (the bug QA found uncaught): `HAVING
    path` would instead resolve through the select-list alias to
    `line_no`, which matches the group key by shape and binds legally
    - a real behavior difference, not just an error-message
    difference. Confirmed live against the real code: the unmutated
    branch raises `BindError`, and flipping the HAVING call site's
    `alias_first` to `True` makes it bind instead."""
    with pytest.raises(
        BindError,
        match=r"column path must appear in the GROUP BY clause or be used in an aggregate function",
    ):
        run_historian(
            "SELECT line_no AS path, count(*) FROM blame GROUP BY line_no "
            "HAVING path = 'src/utils.py'",
            tiny_repo,
        )


# --- ORDER BY (issue #61) ------------------------------------------------
#
# `assert_rows_match`'s `ordered=True` mode (`tests/differential/
# conftest.py`) needs the ORDER BY key's output position(s) whenever the
# key is selected, or `None` plus a tie-free-by-construction proof when
# it is not - see that function's own docstring for the design. `_order`
# below is this file's equivalent of `_assert_differential`, scoped to
# `ordered=True` queries.
#
# `awkward_repo` is the fixture of choice here, not `tiny_repo`: it has
# two authors and a path (`café.py`) blamed across six lines, so
# `ORDER BY path` has a genuine, multi-row tie to exercise the
# tie-tolerant comparison - `tiny_repo`'s three rows share no repeated
# value on any real column. NULL ordering and mixed-storage-class
# ordering (also named in this issue's conformance list) are *not*
# reachable here: `tables/blame.py` asserts every blame column is
# non-NULL before a row is ever emitted (same constraint `test_operators.
# py`'s own `Aggregate` section documents), so no real `blame` column can
# ever be NULL for some rows and a real value for others, or mix
# storage classes within one column - `line_no` is always INTEGER,
# every text column always TEXT. Those two shapes are covered at the
# unit level instead: `tests/test_operators.py`'s `Sort` section
# (`test_sort_nulls_first_ascending`, `test_sort_nulls_last_descending`,
# `test_sort_mixed_storage_class_numeric_then_text`) and `tests/
# test_planner.py`'s `test_plan_order_by_multi_key_end_to_end`, which
# runs `values.py`'s own multi-key NULL example through the real
# parser/binder/planner/`Sort`, exactly as that module's docstring
# describes doing.


def _order(repo, query: str, key_positions, *, tie_free_proof: tuple[int, int] | None = None) -> None:
    """Steps 1-5 for one `ORDER BY` query, `ordered=True`. Mirrors
    `_assert_differential` above; separate rather than adding an
    `ordered=`/`key_positions=` parameter to it, since every one of
    that function's existing callers is unordered and would otherwise
    carry two always-default arguments for no benefit.

    `tie_free_proof` (issue #80) passes straight through to
    `assert_rows_match` - only the `key_positions=None` callers need
    it, and it defaults to `None` like `assert_rows_match`'s own
    parameter does."""
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    _, historian_rows = run_historian(query, repo)
    assert_rows_match(
        sqlite_rows,
        historian_rows,
        ordered=True,
        key_positions=key_positions,
        tie_free_proof=tie_free_proof,
    )


def test_order_by_ascending_single_key_with_genuine_ties(awkward_repo):
    """`café.py` is blamed across six lines, so `path` ties six ways -
    the tie-tolerant comparison's central case."""
    _order(awkward_repo, "SELECT path FROM blame ORDER BY path", key_positions=(0,))


def test_order_by_descending_single_key_with_genuine_ties(awkward_repo):
    _order(awkward_repo, "SELECT path FROM blame ORDER BY path DESC", key_positions=(0,))


def test_order_by_multiple_keys_independent_directions(awkward_repo):
    """`ORDER BY path ASC, line_no DESC` - the `values.py` worked
    example's shape, run against real data end to end rather than
    fabricated rows."""
    _order(
        awkward_repo,
        "SELECT path, line_no FROM blame ORDER BY path ASC, line_no DESC",
        key_positions=(0, 1),
    )


def test_order_by_alias_wins_over_real_column_of_the_same_name(awkward_repo):
    """The central risk this issue names, run differentially rather
    than only structurally: `line_no AS path` aliases the INTEGER
    `line_no` column to `path`'s own name. Alias-first (correct):
    `ORDER BY path` sorts by `line_no`'s numeric order. Column-first
    (the bug): it would sort by the real, TEXT `path` column's
    alphabetical order instead - a genuinely different row sequence
    over `awkward_repo`'s data, which is what makes this differential
    case discriminating rather than coincidental (`tests/test_binder.
    py`'s structural version of this same test pins the same risk at
    the binder level alone)."""
    _order(
        awkward_repo,
        "SELECT line_no AS path, path AS real_path FROM blame ORDER BY path",
        key_positions=(0,),
    )


def test_order_by_ordinal_matches_a_plain_column(awkward_repo):
    _order(awkward_repo, "SELECT path, line_no FROM blame ORDER BY 2", key_positions=(1,))


def test_order_by_ordinal_pointing_at_a_count_star_aggregate(awkward_repo):
    """Legal in `ORDER BY`, unlike `GROUP BY`'s own ordinal - confirmed
    against sqlite3 during this issue's grooming."""
    _order(
        awkward_repo,
        "SELECT author_name, count(*) FROM blame GROUP BY author_name ORDER BY 2 DESC",
        key_positions=(1,),
    )


def test_order_by_ordinal_pointing_at_a_sum_aggregate(awkward_repo):
    """The second shape this issue's grooming verified against
    sqlite3 alongside `count(*)`: an ordinal pointing at `sum(...)`."""
    _order(
        awkward_repo,
        "SELECT author_name, sum(line_no) FROM blame GROUP BY author_name ORDER BY 2 DESC",
        key_positions=(1,),
    )


# --- Ordinal detection: arbitrary unary nesting (orchestrator correction) --
#
# `_ordinal_value` (`sql/binder.py`) now unwraps any nesting of unary
# `+`/`-` down to an integer literal in both GROUP BY and ORDER BY,
# not just a bare literal or one level of unary - confirmed against
# sqlite3 3.51.0 (see `_docs/decisions.md` for the full evidence).


def test_order_by_bare_positive_ordinal_matches_named_column(awkward_repo):
    _order(awkward_repo, "SELECT path FROM blame ORDER BY +1", key_positions=(0,))


def test_order_by_double_negative_ordinal_matches_named_column(awkward_repo):
    """`ORDER BY -(-1)` - confirmed against sqlite3: ordinal 1, sorts
    by `author_name` exactly as `ORDER BY author_name`/`ORDER BY 1`
    would. Retargeted from `path` (issue #80): `awkward_repo`'s scan
    order is already alphabetical by `path`, so an `ORDER BY path`
    case can't tell a genuine sort from an unsorted scan-order pass-
    through and catches nothing if the double-unary ordinal parsing
    regresses. `author_name` is discriminating instead - its scan
    order and its sorted order actually differ, per
    `test_order_by_constant_expression_leaves_rows_in_scan_order`'s
    own `constant_ordered != actually_sorted` proof against this same
    fixture and column."""
    _order(awkward_repo, "SELECT author_name FROM blame ORDER BY -(-1)", key_positions=(0,))


def test_order_by_double_positive_ordinal_matches_named_column(awkward_repo):
    """`ORDER BY +(+1)`. Retargeted from `path` for the same reason as
    `test_order_by_double_negative_ordinal_matches_named_column`
    above: `awkward_repo`'s scan order is already alphabetical by
    `path`, so that case can't catch a regression in double-unary
    ordinal parsing. `author_name`'s scan order and sorted order
    differ, per `test_order_by_constant_expression_leaves_rows_in_scan_order`'s
    own `constant_ordered != actually_sorted` proof."""
    _order(awkward_repo, "SELECT author_name FROM blame ORDER BY +(+1)", key_positions=(0,))


def test_group_by_bare_positive_ordinal_matches_named_column(awkward_repo):
    _assert_differential(awkward_repo, "SELECT path, count(*) FROM blame GROUP BY +1")


def test_group_by_double_negative_ordinal_matches_named_column(awkward_repo):
    _assert_differential(awkward_repo, "SELECT path, count(*) FROM blame GROUP BY -(-1)")


def test_group_by_double_positive_ordinal_matches_named_column(awkward_repo):
    _assert_differential(awkward_repo, "SELECT path, count(*) FROM blame GROUP BY +(+1)")


def test_order_by_constant_expression_leaves_rows_in_scan_order(awkward_repo):
    """`ORDER BY 1+0` is a constant expression, not an ordinal -
    confirmed against sqlite3 directly (`_docs/decisions.md`): the
    result comes back in the same order as no `ORDER BY` at all, not
    resorted. `author_name` is the discriminating column - `awkward_
    repo`'s natural (path-ordered) scan interleaves the two authors
    (Zoë's lines, then Sam's two `café.py` lines, then more of Zoë's,
    then Sam's `phoenix.txt` line last), which is neither alphabetical
    order (`Sam` before `Zoë`) nor its reverse, so a query that
    actually sorted by `author_name` would visibly differ from this
    one - checked below, not merely asserted, so this test cannot pass
    by coincidence.

    A direct (non-oracle) comparison against historian's own unsorted
    query, not a differential one against sqlite3: neither engine's
    own contract defines a tie order for a key that ties on every row
    (a constant sorts every row into a single group), so encoding
    sqlite3's specific choice here as a permanent oracle assertion
    would pin an implementation accident rather than a semantic
    guarantee - `assert_rows_match`'s own tie-tolerant mode exists
    precisely to avoid exactly that trap. sqlite3 was still confirmed
    live to behave identically before writing this (`_docs/
    decisions.md`), so the property is real, just checked the
    direct way.
    """
    _, unsorted = run_historian("SELECT author_name FROM blame", awkward_repo)
    _, constant_ordered = run_historian(
        "SELECT author_name FROM blame ORDER BY 1+0", awkward_repo
    )
    _, actually_sorted = run_historian(
        "SELECT author_name FROM blame ORDER BY author_name", awkward_repo
    )

    assert constant_ordered == unsorted
    assert constant_ordered != actually_sorted


def test_order_by_a_group_by_key(awkward_repo):
    _order(
        awkward_repo,
        "SELECT author_name, count(*) FROM blame GROUP BY author_name ORDER BY author_name DESC",
        key_positions=(0,),
    )


def test_order_by_aggregate_not_in_the_select_list(awkward_repo):
    """`select k from g group by k order by count(*) desc` - the
    aggregate is the sort key but is never selected, so the harness
    cannot see ties on it (`assert_rows_match`'s `key_positions=None`
    mode). The case must be tie-free by construction, proven here on
    the SQLite side over the same FROM/GROUP BY as the query under
    test: `author_name`'s groups must have distinct `count(*)` values,
    checked by computing `(total_rows, distinct_key_tuples)` from that
    real query and handing it to `assert_rows_match` as
    `tie_free_proof` (issue #80) - the harness itself now asserts they
    match, loudly, before trusting a positional comparison, rather
    than this test asserting it separately and then discarding the
    result."""
    conn = load_unfiltered(BlameScan, awkward_repo, BLAME_SCHEMA, "blame")
    try:
        counts = [
            row[0]
            for row in conn.execute(
                "SELECT count(*) FROM blame GROUP BY author_name"
            ).fetchall()
        ]
    finally:
        conn.close()
    _order(
        awkward_repo,
        "SELECT author_name FROM blame GROUP BY author_name ORDER BY count(*) DESC",
        key_positions=None,
        tie_free_proof=(len(counts), len(set(counts))),
    )


def test_order_by_same_query_twice_gives_identical_order(awkward_repo):
    """The historian-side determinism criterion (`AGENTS.md`, spec
    §3's "Determinism and row order"): the same repository and query
    produce the same row order every time, including the relative
    order among rows that tie on every key - a direct (non-oracle)
    check, run against `path`, the same genuinely non-unique key
    `test_order_by_ascending_single_key_with_genuine_ties` uses."""
    _, first = run_historian("SELECT path, line_no FROM blame ORDER BY path", awkward_repo)
    _, second = run_historian("SELECT path, line_no FROM blame ORDER BY path", awkward_repo)
    assert first == second


# --- ORDER BY (issue #61): BindError cases, asserted directly ----------
#
# sqlite3 accepts every shape below - see this issue's own grooming for
# the confirmed sqlite3 output. historian rejects them: out-of-range
# ordinals are errors in both engines, but the aggregate-query narrowing
# is a deliberate historian-only divergence, matching #69's own
# GROUP BY/HAVING narrowing precedent - see `_docs/decisions.md`.


def test_order_by_ordinal_zero_raises_bind_error(tiny_repo):
    with pytest.raises(
        BindError,
        match=r"1st ORDER BY term out of range - should be between 1 and 1",
    ):
        run_historian("SELECT path FROM blame ORDER BY 0", tiny_repo)


def test_order_by_negative_ordinal_raises_bind_error(tiny_repo):
    with pytest.raises(
        BindError,
        match=r"1st ORDER BY term out of range - should be between 1 and 1",
    ):
        run_historian("SELECT path FROM blame ORDER BY -1", tiny_repo)


def test_order_by_ordinal_past_the_end_raises_bind_error(tiny_repo):
    with pytest.raises(
        BindError,
        match=r"1st ORDER BY term out of range - should be between 1 and 2",
    ):
        run_historian("SELECT path, line_no FROM blame ORDER BY 3", tiny_repo)


def test_order_by_bare_ungrouped_column_in_an_aggregate_query_raises_bind_error(tiny_repo):
    """Legal in sqlite3 (sorts by an arbitrary row's value per group) -
    historian's own narrowing, extending #69's GROUP BY/HAVING
    precedent to ORDER BY."""
    with pytest.raises(
        BindError,
        match=r"column line_no must appear in the GROUP BY clause or be used in an aggregate function",
    ):
        run_historian(
            "SELECT author_name, count(*) FROM blame GROUP BY author_name ORDER BY line_no",
            tiny_repo,
        )


def test_order_by_aggregate_call_illegal_without_group_by_or_select_aggregate(tiny_repo):
    """Legal in `HAVING`, illegal in `ORDER BY` unless the query
    already aggregates - confirmed against sqlite3: "misuse of
    aggregate: count()"."""
    with pytest.raises(
        BindError,
        match=r"misuse of aggregate function count\(\): aggregate calls are not allowed in ORDER BY",
    ):
        run_historian("SELECT path FROM blame ORDER BY count(*)", tiny_repo)


def test_group_by_constant_expression_still_raises_bind_error(tiny_repo):
    """`GROUP BY 1+0` must stay a `BindError` even after widening
    ordinal detection - legal in sqlite3 (one group, an arbitrary
    row's `path` per SQLite's own unspecified per-group choice), but
    `1+0` is a constant expression, not an ordinal, so `path` in the
    select list is neither the (nonexistent) group key nor an
    aggregate - the intended narrowing this fix must not disturb."""
    with pytest.raises(
        BindError,
        match=r"column path must appear in the GROUP BY clause or be used in an aggregate function",
    ):
        run_historian("SELECT path, count(*) FROM blame GROUP BY 1+0", tiny_repo)


# --- LIMIT / OFFSET (issue #77) -------------------------------------------
#
# The oracle problem (issue #77's own design, see its own grooming
# comment and `_docs/decisions.md`): without `ORDER BY`, "the first n
# rows" is engine-defined on both sides - SQLite promises no row order
# at all, and historian's own order for a `LIMIT`-free query is merely
# deterministic, not the same sequence SQLite happens to produce. Row
# **count** is still comparable (`_assert_row_count_only`, below); row
# **content** is checked the non-oracle way instead - a Python slice
# of historian's own unlimited result for the same query
# (`test_limit_offset_self_consistency_*`, later in this section).
#
# With `ORDER BY`, `assert_rows_match(ordered=True, key_positions=...)`
# is reused exactly as #61 left it, but only once the cut is proven
# boundary-tie-free: the row immediately before the cut and the row
# immediately after it must not share an `ORDER BY` key tuple, checked
# here against the unfiltered SQLite side, from a query - never
# hard-coded - so a fixture change that later introduces a tie fails
# loudly as a broken proof rather than as a false historian bug
# (`_order_with_limit`, below).


def _assert_row_count_only(repo, query: str) -> None:
    """Row-count-only comparison (issue #77's own design) for a
    `LIMIT`/`OFFSET` query with no `ORDER BY`: SQLite and historian
    must return the same *number* of rows, even though which rows
    those are is engine-defined on both sides - see this section's own
    comment."""
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    _, historian_rows = run_historian(query, repo)
    assert len(sqlite_rows) == len(historian_rows), (
        f"row count mismatch for {query!r}: "
        f"sqlite produced {len(sqlite_rows)}, historian produced {len(historian_rows)}\n"
        f"sqlite:    {sqlite_rows!r}\n"
        f"historian: {historian_rows!r}"
    )


def _order_with_limit(
    repo,
    base_query: str,
    key_positions,
    limit: int,
    offset: int = 0,
    limit_sql: str | None = None,
) -> None:
    """`LIMIT`/`OFFSET` combined with `ORDER BY`: reuses
    `assert_rows_match(ordered=True, key_positions=...)` exactly as
    #61 left it, provided the cut is boundary-tie-free - proved here
    against the unfiltered SQLite side, from *base_query* (the same
    `ORDER BY`, no `LIMIT`), never hard-coded. `limit`/`offset` are the
    plain integers the boundary proof is computed against; `limit_sql`
    lets the rendered query spell the same value a different way
    (`-(-2)`, say) without changing what the proof checks."""
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        all_rows = conn.execute(base_query).fetchall()
        for cut in (offset, offset + limit):
            if 0 < cut < len(all_rows):
                before = tuple(all_rows[cut - 1][pos] for pos in key_positions)
                after = tuple(all_rows[cut][pos] for pos in key_positions)
                assert before != after, (
                    f"fixture is no longer boundary-tie-free at cut {cut} for "
                    f"{base_query!r} - this differential case needs new data "
                    f"or different key_positions: {before!r} == {after!r}"
                )
        limit_clause = limit_sql if limit_sql is not None else str(limit)
        query = f"{base_query} LIMIT {limit_clause}"
        if offset:
            query += f" OFFSET {offset}"
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    _, historian_rows = run_historian(query, repo)
    assert_rows_match(sqlite_rows, historian_rows, ordered=True, key_positions=key_positions)


def test_limit_alone_no_order_by_row_count_only(tiny_repo):
    _assert_row_count_only(tiny_repo, "SELECT path FROM blame LIMIT 2")


def test_limit_offset_alone_no_order_by_row_count_only(tiny_repo):
    _assert_row_count_only(tiny_repo, "SELECT path FROM blame LIMIT 1 OFFSET 1")


def test_limit_zero_row_count_only(tiny_repo):
    _assert_row_count_only(tiny_repo, "SELECT path FROM blame LIMIT 0")


def test_negative_limit_gives_no_truncation_row_count_only(tiny_repo):
    """Confirmed against sqlite3: a negative `LIMIT` means "no limit" -
    every row, not zero."""
    _assert_row_count_only(tiny_repo, "SELECT path FROM blame LIMIT -1")


def test_negative_offset_clamped_to_zero_row_count_only(tiny_repo):
    """Confirmed against sqlite3: `LIMIT 2 OFFSET -1` behaves exactly
    like `LIMIT 2 OFFSET 0`."""
    _assert_row_count_only(tiny_repo, "SELECT path FROM blame LIMIT 2 OFFSET -1")


def test_offset_past_the_end_row_count_only(tiny_repo):
    _assert_row_count_only(tiny_repo, "SELECT path FROM blame LIMIT 5 OFFSET 100")


def test_limit_with_order_by_unique_composite_key(awkward_repo):
    """`(path, line_no)` uniquely identifies every blame row (no two
    rows share both), so `ORDER BY path, line_no` is tie-free at every
    possible cut by construction - the "single key, unique" conformance
    case, run against `awkward_repo` where `path` alone genuinely ties
    (`café.py`, six ways)."""
    _order_with_limit(
        awkward_repo,
        "SELECT path, line_no FROM blame ORDER BY path, line_no",
        key_positions=(0, 1),
        limit=3,
    )


def test_limit_offset_with_order_by_boundary_tie_free(awkward_repo):
    """The `LIMIT`+`OFFSET`+`ORDER BY` conformance case: boundary-tie-
    free at both the front cut (`OFFSET`) and the back cut
    (`OFFSET + LIMIT`), proved by `_order_with_limit` against the same
    unique composite key."""
    _order_with_limit(
        awkward_repo,
        "SELECT path, line_no FROM blame ORDER BY path, line_no",
        key_positions=(0, 1),
        limit=4,
        offset=3,
    )


def test_limit_with_group_by_having_order_by_end_to_end(awkward_repo):
    """`LIMIT` combined with `GROUP BY` + `HAVING` + `ORDER BY`
    together, through the full tree (`Scan -> Aggregate -> Filter
    (HAVING) -> Sort -> Project -> Limit`). `awkward_repo` has exactly
    two authors, so `author_name` is itself a tie-free key across the
    whole (unlimited) grouped result - checked by `_order_with_limit`,
    not assumed."""
    _order_with_limit(
        awkward_repo,
        "SELECT author_name, count(*) FROM blame GROUP BY author_name "
        "HAVING count(*) > 0 ORDER BY author_name",
        key_positions=(0,),
        limit=1,
    )


def test_limit_unary_paren_nested_literal_with_order_by(tiny_repo):
    """`LIMIT -(-2)` - the same arbitrary unary/paren nesting
    `_ordinal_value` already handles for `GROUP BY`/`ORDER BY`,
    reused unchanged for `LIMIT`/`OFFSET` (issue #77's own design).
    sqlite3 accepts `-(-2)` too (plain arithmetic, confirmed during
    this issue's grooming), so this remains a genuine differential
    case, not a historian-only shape."""
    _order_with_limit(
        tiny_repo,
        "SELECT path, line_no FROM blame ORDER BY path, line_no",
        key_positions=(0, 1),
        limit=2,
        limit_sql="-(-2)",
    )


# --- LIMIT / OFFSET (issue #77): BindError cases, asserted directly ------
#
# `<n>` narrows to a literal integer (arbitrarily unary/paren-wrapped),
# reusing `_ordinal_value` - a deliberate syntactic narrowing of what
# sqlite3 itself accepts here (see `_docs/decisions.md`). Each rejected
# shape below is legal SQL in sqlite3 (confirmed during this issue's
# grooming) but a `BindError` in historian.


def test_limit_rejects_arithmetic_expression_bind_error(tiny_repo):
    """`LIMIT 1+1` - legal in sqlite3 (2 rows), a `BindError` here."""
    with pytest.raises(
        BindError,
        match=r"LIMIT must be a literal integer, optionally wrapped in unary \+/- and parentheses",
    ):
        run_historian("SELECT path FROM blame LIMIT 1+1", tiny_repo)


def test_limit_rejects_column_reference_bind_error(tiny_repo):
    """`LIMIT line_no` - "no such column" in sqlite3 too, for a
    different reason (LIMIT has zero visible columns there); historian
    rejects every non-ordinal shape uniformly instead."""
    with pytest.raises(BindError, match=r"no such column: line_no"):
        run_historian("SELECT path FROM blame LIMIT line_no", tiny_repo)


def test_limit_rejects_text_literal_bind_error(tiny_repo):
    """`LIMIT '2'` - legal in sqlite3 (numeric-affinity TEXT coercion,
    2 rows), deliberately not adopted here - see `_docs/decisions.md`.
    A genuine, intentional divergence from sqlite3, not a bug."""
    with pytest.raises(
        BindError,
        match=r"LIMIT must be a literal integer, optionally wrapped in unary \+/- and parentheses",
    ):
        run_historian("SELECT path FROM blame LIMIT '2'", tiny_repo)


# --- LIMIT / OFFSET (issue #77): the comma form is out of scope ----------


def test_limit_comma_form_is_rejected_not_silently_reordered(tiny_repo):
    """`LIMIT m, n` is a v2 non-goal (issue #77's own grooming) -
    confirmed against sqlite3 that it means `LIMIT n OFFSET m`, the
    *reverse* argument order from the `OFFSET` spelling, which is
    exactly the footgun this issue declines to build. historian raises
    `ParseError`, naming the comma form, rather than silently accepting
    it with either argument order."""
    with pytest.raises(ParseError) as exc_info:
        run_historian("SELECT path FROM blame LIMIT 3, 2", tiny_repo)
    message = str(exc_info.value)
    assert "LIMIT" in message
    assert "OFFSET" in message


# --- LIMIT / OFFSET (issue #77): non-oracle self-consistency and ---------
# determinism checks
#
# No cross-engine oracle is needed for either: historian's own row
# order is already deterministic (`Scan`/`Filter`/`Aggregate`/`Sort`
# never reorder except `Sort`'s own deliberate reordering), so
# `LIMIT n [OFFSET m]`'s result must equal a plain Python slice of the
# same query's unlimited result, and running the same query twice must
# give identical rows.


def test_limit_offset_self_consistency_no_order_by(tiny_repo):
    """No `ORDER BY`: `LIMIT n OFFSET m`'s result equals `[m:m+n]` of
    the same, unlimited query's own result - `tiny_repo` has 3 rows, so
    `LIMIT 2 OFFSET 1` reaches into the tail without running past it."""
    _, unlimited = run_historian("SELECT path, line_no FROM blame", tiny_repo)
    _, limited = run_historian("SELECT path, line_no FROM blame LIMIT 2 OFFSET 1", tiny_repo)
    assert limited == unlimited[1:3]


def test_limit_offset_self_consistency_with_order_by(awkward_repo):
    """`ORDER BY` present: the same slice property holds over the
    already-sorted result - `Limit` sits above `Sort`/`Project` and
    must not disturb the order `Sort` already fixed."""
    _, unlimited = run_historian(
        "SELECT path, line_no FROM blame ORDER BY path, line_no", awkward_repo
    )
    _, limited = run_historian(
        "SELECT path, line_no FROM blame ORDER BY path, line_no LIMIT 3 OFFSET 2", awkward_repo
    )
    assert limited == unlimited[2:5]


def test_limit_offset_same_query_twice_gives_identical_rows(tiny_repo):
    """The historian-side determinism criterion (`AGENTS.md`, spec
    §3's "Determinism and row order"), mirroring #61's own
    `test_order_by_same_query_twice_gives_identical_order` for this
    clause: the same repository and query produce the same rows, in
    the same order, every time."""
    _, first = run_historian("SELECT path, line_no FROM blame LIMIT 2 OFFSET 1", tiny_repo)
    _, second = run_historian("SELECT path, line_no FROM blame LIMIT 2 OFFSET 1", tiny_repo)
    assert first == second


# --- DISTINCT (issue #78) --------------------------------------------------
#
# `SELECT DISTINCT` (spec §3's `Distinct` operator, sitting directly
# above `Project`, per #77's own reserved slot). Every case below runs
# against real `blame` data - `awkward_repo`'s known row counts (see
# its own docstring/`tests/fixtures/build.py`) are what make several
# of these shapes reachable with real data at all, rather than needing
# a synthetic catalog.


def test_distinct_single_column_no_order_by(tiny_repo):
    """`tiny`'s blame table has 3 rows but only 2 distinct `path`
    values (`src/utils.py` appears twice, for its two lines) - the
    sorted-multiset comparison `_assert_differential` already uses
    catches a `Distinct` that fails to remove the real duplicate, with
    no harness change needed for this shape."""
    _assert_differential(tiny_repo, "SELECT DISTINCT path FROM blame")


def test_distinct_two_columns_order_by_first_with_genuine_ties(awkward_repo):
    """`(path, line_no)` already uniquely identifies every blame row
    (no two rows share both), so `DISTINCT` removes nothing here - but
    it still exercises the real `Distinct` operator, and `café.py`'s
    six lines (`tests/fixtures/build.py`) give a genuine tie on `path`
    (the sole `ORDER BY` key) once `line_no` differs between them,
    exactly the tie-tolerant exact-order comparison shape."""
    query = "SELECT DISTINCT path, line_no FROM blame ORDER BY path"
    conn = load_unfiltered(BlameScan, awkward_repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    _, historian_rows = run_historian(query, awkward_repo)
    assert_rows_match(sqlite_rows, historian_rows, ordered=True, key_positions=(0,))


def test_distinct_order_by_limit(awkward_repo):
    """`DISTINCT` applies before `LIMIT`/`OFFSET` (tree placement,
    `plan/planner.py`) - `awkward_repo` has exactly 5 distinct `path`
    values, each appearing exactly once once deduplicated, so the
    result is tie-free *by construction* once `DISTINCT` has run and
    needs none of `LIMIT`/`OFFSET`'s own boundary-tie proof (#77's own
    conformance case) to use the exact-order comparison safely."""
    query = "SELECT DISTINCT path FROM blame ORDER BY path LIMIT 2"
    conn = load_unfiltered(BlameScan, awkward_repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    _, historian_rows = run_historian(query, awkward_repo)
    assert_rows_match(sqlite_rows, historian_rows, ordered=True, key_positions=(0,))


def test_distinct_star_with_path_prefix_predicate(awkward_repo):
    """`SELECT DISTINCT *` needs no special-casing beyond `Project`'s
    existing `Star` expansion, which already runs before `Distinct`
    ever sees a row - `WHERE path LIKE 'c%'` matches only `café.py`'s
    six already-distinct rows here, so this also proves `DISTINCT`
    combines correctly with a pushdown-shaped `WHERE` predicate."""
    _assert_differential(awkward_repo, "SELECT DISTINCT * FROM blame WHERE path LIKE 'c%'")


def test_distinct_zero_matching_rows(tiny_repo):
    """A predicate matching zero rows is not an error: `SELECT
    DISTINCT` returns zero rows, exactly like plain `SELECT`."""
    _assert_differential(tiny_repo, "SELECT DISTINCT path FROM blame WHERE 1 = 2")


def test_distinct_collapses_group_by_aggregate_collisions(awkward_repo):
    """`GROUP BY path` on `awkward_repo` gives five groups with counts
    1, 1, 6, 3, 1 (`a "quoted" name.txt`, `binary.bin`, `café.py`,
    `no_newline.txt`, `phoenix.txt` - `tests/fixtures/build.py`'s own
    known row counts) - three of those five groups share the count
    `1`, so `SELECT DISTINCT count(*) ... GROUP BY path` genuinely
    collapses five rows to three distinct values (`1`, `3`, `6`) -
    reachable with real data, no synthetic catalog needed for this
    issue's own "GROUP BY collision" acceptance criterion."""
    _assert_differential(awkward_repo, "SELECT DISTINCT count(*) FROM blame GROUP BY path")


# --- Aggregate DISTINCT (issue #84) --------------------------------------
#
# `count`/`sum`/`avg`/`min`/`max(DISTINCT <expr>)`: dedup happens
# entirely inside `Aggregate`'s own `_Accumulator`, by SQL equality via
# `values.order_key` - see `tests/test_operators.py`'s own "Aggregate
# DISTINCT" section for the unit-only cases (NULL exclusion, mixed
# storage classes, order-dependent representative typing, int64
# overflow) that real `blame` data cannot produce. Everything below
# uses `awkward_repo`, whose known row shape (`tests/fixtures/
# build.py`) gives genuine duplicates to dedup: two authors (`Sam Lee`,
# `Zoë Müller`), and `line_no` restarts at 1 for every file, so it
# repeats across paths - `min`/`max` are pinned identical to their
# plain forms in the same query as `sum`/`avg`, since removing a
# duplicate can never change which value is most extreme.


def test_aggregate_distinct_count_over_a_text_column(awkward_repo):
    """`count(DISTINCT author_name)`: `awkward_repo` has exactly two
    author identities (confirmed live, `2`), against `count(author_
    name)`'s own much larger row count - the whole-table, no-`GROUP
    BY` case."""
    _assert_differential(awkward_repo, "SELECT count(DISTINCT author_name) FROM blame")


def test_aggregate_distinct_sum_avg_min_max_over_line_no(awkward_repo):
    """`line_no` restarts at `1` for every file `awkward_repo` blames,
    so it genuinely repeats across paths (confirmed live: plain
    `sum(line_no)=30`, `avg=2.5`; `DISTINCT` collapses those repeats to
    `sum=21`, `avg=3.5` - a real, measurable difference - while
    `min`/`max` stay `1`/`6` either way, confirming no accumulator
    change for those two even with real duplicate data)."""
    _assert_differential(
        awkward_repo,
        "SELECT sum(DISTINCT line_no), avg(DISTINCT line_no), "
        "min(DISTINCT line_no), max(DISTINCT line_no) FROM blame",
    )


def test_aggregate_distinct_min_max_equal_their_plain_forms(awkward_repo):
    """The Conformance section's own explicit pin, independent of the
    combined query above: `min`/`max(DISTINCT line_no)` equal plain
    `min`/`max(line_no)` in the same select list, over real data with
    genuine repeats."""
    _assert_differential(
        awkward_repo,
        "SELECT min(line_no), max(line_no), min(DISTINCT line_no), max(DISTINCT line_no) FROM blame",
    )


def test_aggregate_distinct_over_a_computed_expression(awkward_repo):
    """`DISTINCT` dedups the expression's own computed result, not a
    bare column - confirmed live, `count(DISTINCT line_no % 3)` over
    `awkward_repo` is `3` (residues `0`, `1`, `2` all occur)."""
    _assert_differential(awkward_repo, "SELECT count(DISTINCT line_no % 3) FROM blame")


def test_aggregate_distinct_grouped_with_having(awkward_repo):
    """`count(DISTINCT line_no)` per author, filtered by `HAVING` on
    that same `DISTINCT` aggregate: confirmed live, `Sam Lee` has `3`
    distinct `line_no` values and `Zoë Müller` has `4` - `HAVING
    count(DISTINCT line_no) > 3` genuinely excludes `Sam Lee`, keeping
    only `Zoë Müller`."""
    _assert_differential(
        awkward_repo,
        "SELECT author_name, count(DISTINCT line_no) FROM blame "
        "GROUP BY author_name HAVING count(DISTINCT line_no) > 3",
    )


def test_aggregate_distinct_combined_with_select_distinct(awkward_repo):
    """Both `DISTINCT` mechanisms in one query: `GROUP BY path` on
    `awkward_repo` gives five groups whose own `count(DISTINCT
    line_no)` is `1, 1, 6, 3, 1` (confirmed live - the three
    single-line files share `1`), so the outer `SELECT DISTINCT`
    genuinely collapses five rows to three distinct values (`1`, `3`,
    `6`) - real fixture data produces a genuine collision for this
    combination too, no synthetic catalog needed, mirroring
    `test_distinct_collapses_group_by_aggregate_collisions` above but
    with an inner `DISTINCT` aggregate instead of a plain `count(*)`."""
    _assert_differential(
        awkward_repo, "SELECT DISTINCT count(DISTINCT line_no) FROM blame GROUP BY path"
    )


def test_distinct_order_by_aggregate_matching_select_list_aggregate_case_insensitive(
    awkward_repo,
):
    """Issue #103 round 2 (QA FAIL, comment #5869548584): function names
    are ASCII-case-insensitive in SQLite - `COUNT(*)` in the select list
    and `count(*)` in `ORDER BY` name the same aggregate, so the sort
    key *is* fully determined by the output row and this must stay
    legal, unlike the unselected-aggregate cases below. Before this fix,
    `sql/walk.py`'s `expr_shape_equal` `FunctionCall` branch compared raw, un-folded
    names, so `strict_function_calls=True` wrongly raised `BindError`
    here even though the aggregate is selected."""
    _assert_differential(
        awkward_repo,
        "SELECT DISTINCT author_name, COUNT(*) FROM blame GROUP BY author_name, path "
        "ORDER BY count(*) DESC",
    )


# --- DISTINCT (issue #78): BindError cases, asserted directly ------------
#
# `sql/binder.py`'s own DISTINCT/ORDER BY narrowing (`_docs/
# decisions.md`): once `SELECT DISTINCT` is present, every bare column
# an `ORDER BY` key touches must match a select-list item by shape, or
# it is a `BindError` - justified by oracle reliability (sqlite3's own
# answer for the excluded case has no documented, reproducible rule),
# not historian's own determinism.


def test_distinct_order_by_column_not_in_select_list_raises_bind_error(tiny_repo):
    """`line_no` is never selected - legal, engine-defined-but-real SQL
    in sqlite3, a deliberate `BindError` here."""
    with pytest.raises(
        BindError,
        match=r"column line_no must appear in the select list to be used in ORDER BY together with SELECT DISTINCT",
    ):
        run_historian("SELECT DISTINCT path FROM blame ORDER BY line_no", tiny_repo)


def test_distinct_order_by_ordinal_is_legal(tiny_repo):
    """An ordinal already points at a select-list item verbatim, by
    construction - no `BindError`, unlike the bare-column case above.
    Compared in order against SQLite (issue #108). `DESC`, because
    `tiny_repo`'s natural DISTINCT order already is the ascending
    order, so an ascending case would pass with the `Sort` removed."""
    _order(tiny_repo, "SELECT DISTINCT path, line_no FROM blame ORDER BY 2 DESC", key_positions=(1,))


def test_distinct_order_by_expression_built_from_selected_column_is_legal(tiny_repo):
    """`line_no + 1` is built purely from the selected `line_no` column
    - legal, the same "built purely from" allowance the GROUP BY
    narrowing already gives its own keys. Compared in order against
    SQLite (issue #108); `DESC` for the same reason as the ordinal
    case above."""
    _order(tiny_repo, "SELECT DISTINCT line_no FROM blame ORDER BY line_no + 1 DESC", key_positions=(0,))


def test_distinct_order_by_unselected_aggregate_raises_bind_error(awkward_repo):
    """Issue #103, the exact gap the M3 milestone review found (diff
    `6517c67..53a9f0d`): `count(*)` is never selected, so this is a
    `BindError` here - confirmed live against the oracle (loading
    `awkward_repo`'s own unfiltered blame rows through the oracle)
    that SQLite itself does *not* reject this query, returning `Sam
    Lee` then `Zoë Müller` - the opposite order from what historian
    printed before this fix (`Zoë Müller` then `Sam Lee`, exit 0, no
    error). This is #78's own already-decided divergence
    (`_docs/decisions.md`, 2026-09-25): an ORDER BY key SQLite's answer
    for has no documented, reproducible rule behind it is rejected
    outright rather than guessed at."""
    with pytest.raises(
        BindError,
        match=r"aggregate count\(\.\.\.\) must appear in the select list to be used in ORDER BY together with SELECT DISTINCT",
    ):
        run_historian(
            "SELECT DISTINCT author_name FROM blame GROUP BY author_name, path "
            "ORDER BY count(*) DESC",
            awkward_repo,
        )


def test_distinct_order_by_unselected_aggregate_raises_bind_error_even_with_always_false_where(
    awkward_repo,
):
    """The check is bind-time and data-independent, the same discipline
    #102 established for nested-aggregate rejection: it fires before
    any row is read, whether or not a row would ever reach the
    aggregate - unlike the silent zero-row exit 0 this raised before
    the fix."""
    with pytest.raises(
        BindError,
        match=r"aggregate count\(\.\.\.\) must appear in the select list to be used in ORDER BY together with SELECT DISTINCT",
    ):
        run_historian(
            "SELECT DISTINCT author_name FROM blame WHERE line_no > 100000 "
            "GROUP BY author_name, path ORDER BY count(*) DESC",
            awkward_repo,
        )


def test_distinct_order_by_unselected_aggregate_nested_in_expression_raises_bind_error(
    awkward_repo,
):
    """The same shape with the unselected aggregate nested inside a
    larger expression - confirmed against the oracle that sqlite3
    likewise does not reject `count(*) + 0` and gives the same `Sam
    Lee`, `Zoë Müller` order historian's own fix must refuse to guess
    at."""
    with pytest.raises(
        BindError,
        match=r"aggregate count\(\.\.\.\) must appear in the select list to be used in ORDER BY together with SELECT DISTINCT",
    ):
        run_historian(
            "SELECT DISTINCT author_name FROM blame GROUP BY author_name, path "
            "ORDER BY count(*) + 0 DESC",
            awkward_repo,
        )


# --- DISTINCT ORDER BY: an aggregate's own DISTINCT flag (issue #131) ----
#
# `count(path)` and `count(DISTINCT path)` are different aggregates, so
# selecting one and ordering by the other is #78's unselected-aggregate
# `BindError`. `numeric_repo` is the fixture for the legal controls:
# per author, `count(path)` is Ana 45, Bo 90 and `count(DISTINCT path)`
# is Ana 3, Bo 1, so the two keys order the authors oppositely - a
# control that sorted by the wrong one of the two would fail. Checked
# with the oracle over the fixture's unfiltered rows: SQLite itself
# accepts the rejected query and orders by the unselected key (Ana,
# Bo), the opposite of what historian printed before this fix (Bo,
# Ana, sorted by the selected `COUNT(path)`).


def test_distinct_order_by_count_distinct_with_only_plain_count_selected_raises_bind_error(numeric_repo):
    with pytest.raises(
        BindError,
        match=r"aggregate count\(\.\.\.\) must appear in the select list to be used in ORDER BY together with SELECT DISTINCT",
    ):
        run_historian(
            "SELECT DISTINCT author_name, COUNT(path) FROM blame GROUP BY author_name, path "
            "ORDER BY count(DISTINCT path) DESC",
            numeric_repo,
        )


def test_distinct_order_by_plain_count_matching_selected_count_is_legal(numeric_repo):
    """Flags both clear. Bo (90) before Ana (45); the scan's group order
    is Ana first, so removing the `Sort` fails this."""
    _order(
        numeric_repo,
        "SELECT DISTINCT author_name, COUNT(path) FROM blame GROUP BY author_name "
        "ORDER BY count(path) DESC",
        key_positions=(1,),
    )


def test_distinct_order_by_count_distinct_matching_selected_count_distinct_is_legal(numeric_repo):
    """Flags both set, name case folded (#103). Ascending, not `DESC`:
    `DESC` gives Ana (3) then Bo (1), which is already the unsorted
    group order, so it would pass with the `Sort` removed. Ascending
    gives Bo then Ana."""
    _order(
        numeric_repo,
        "SELECT DISTINCT author_name, COUNT(DISTINCT path) FROM blame GROUP BY author_name "
        "ORDER BY count(DISTINCT path)",
        key_positions=(1,),
    )


@pytest.mark.parametrize("order_by", ["c DESC", "2 DESC"])
def test_distinct_order_by_plain_count_by_alias_or_ordinal_is_legal(numeric_repo, order_by):
    _order(
        numeric_repo,
        f"SELECT DISTINCT author_name, COUNT(path) AS c FROM blame GROUP BY author_name ORDER BY {order_by}",
        key_positions=(1,),
    )


# --- Known disagreements that raise before producing rows --------------
#
# #25, #32 and #51 are open design questions ("whether it should stay
# this way"), not confirmed bugs - unlike #48 there is no result to
# diff, since historian raises before either side produces a row. Each
# test below asserts what historian does today; it is not xfail, and
# is exactly what has to change when each issue is decided.


def test_bare_alias_without_as_is_a_parse_error(tiny_repo):
    """#25: SQLite accepts a column alias with `AS` omitted -
    confirmed: `sqlite3 :memory: "create table blame(path text);
    insert into blame values ('a.py'),('b.py'); select path p from
    blame;"` -> `a.py` / `b.py`. historian's grammar makes `AS`
    mandatory (spec §1) and rejects the bare form with a
    `ParseError`. This is a settled decision, not an open question -
    see `_docs/decisions.md`, 2026-09-18, for the full reasoning."""
    with pytest.raises(ParseError):
        run_historian("SELECT path p FROM blame", tiny_repo)


def test_missing_comma_between_two_columns_is_a_parse_error(tiny_repo):
    """#25: the concrete typo mandatory-`AS` exists to catch. Confirmed
    `sqlite3 :memory: "create table t(a integer, b integer); insert
    into t values(1,99); select a b from t;"` -> a single row, `99`,
    under the header `b` - SQLite does not error on a dropped comma
    between two real column names; it silently reinterprets `a b` as
    `a AS b` and column `a`'s value (`1`) is never reported at all.
    historian's mandatory `AS` turns that same input into a
    `ParseError` instead of a silent wrong answer - see
    `_docs/decisions.md`, 2026-09-18."""
    with pytest.raises(ParseError):
        run_historian("SELECT path line_no FROM blame", tiny_repo)


def test_where_resolves_a_select_list_alias(tiny_repo):
    """#32: SQLite lets `WHERE` reference a select-list alias as a
    fallback when no real column claims the name - confirmed:
    `sqlite3 :memory: "create table blame(path text); insert into
    blame values('a.py'); select path as p from blame where p =
    'a.py';"` -> `a.py`. `p` names no real `blame` column, so it falls
    back to the alias, and `WHERE p = 'src/utils.py'` returns exactly
    the rows for that path - this replaces the previous version of
    this test, which pinned the opposite (`BindError`) as a deliberate,
    documented gap; #32 closes it."""
    _assert_differential(tiny_repo, "SELECT path AS p FROM blame WHERE p = 'src/utils.py'")


def test_where_real_column_wins_over_alias_of_a_different_column(tiny_repo):
    """#32 finding 1: a real column always wins over a same-named
    alias of a *different* column - confirmed: `sqlite3 :memory:
    "create table t(a integer, b integer); insert into t
    values(1,10),(2,20); select b as a from t where a = 1;"` -> `10`,
    not empty (which is what it would be if `a` resolved to the alias,
    testing `b = 1`). Reproduced against `blame`: `commit_hash` is
    aliased to `path`'s name, and `WHERE path = ...` must still resolve
    to the real `path` column, not the alias - a wrong-direction
    resolution would test `commit_hash = 'src/utils.py'`, which never
    matches, and silently return zero rows instead of the real matches."""
    _assert_differential(
        tiny_repo, "SELECT commit_hash AS path FROM blame WHERE path = 'src/utils.py'"
    )


# --- Alias naming an aggregate, with a real column of the same name (#165) -
#
# `count(*) AS path` names an aggregate and `path` is a real `blame`
# column. Measured on the oracle: WHERE, GROUP BY and HAVING
# resolve `path` to the column; ORDER BY resolves it to the alias.
# `tiny_repo`'s `blame` has `feature/thing.py` (1 row) and
# `src/utils.py` (2 rows). Each test pins SQLite's own answer as well as
# comparing historian to it, so two engines both returning nothing
# cannot pass where rows are expected.


def _assert_differential_expecting(repo, query: str, expected, *, ordered: bool = False) -> None:
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    if ordered:
        assert sqlite_rows == expected
    else:
        assert sorted(sqlite_rows) == sorted(expected)
    _, historian_rows = run_historian(query, repo)
    if ordered:
        assert_rows_match(sqlite_rows, historian_rows, ordered=True, key_positions=(0,))
    else:
        assert_rows_match(sqlite_rows, historian_rows)


def test_where_real_column_wins_over_alias_of_count_star_matching(tiny_repo):
    """#165, oracle: `SELECT count(*) AS path FROM blame WHERE path =
    'feature/thing.py'` returns `[(1,)]` - the count of the one
    matching row, the column having won."""
    _assert_differential_expecting(
        tiny_repo,
        "SELECT count(*) AS path FROM blame WHERE path = 'feature/thing.py'",
        [(1,)],
    )


def test_where_real_column_wins_over_alias_of_count_star_matching_nothing(tiny_repo):
    """#165, oracle: `SELECT count(*) AS path FROM blame WHERE path =
    'nosuch'` returns `[(0,)]` - one row holding 0, not zero rows."""
    _assert_differential_expecting(
        tiny_repo, "SELECT count(*) AS path FROM blame WHERE path = 'nosuch'", [(0,)]
    )


def test_where_real_column_wins_over_alias_of_sum(tiny_repo):
    """#165, oracle: `SELECT sum(line_no) AS path FROM blame WHERE path
    = 'src/utils.py'` returns `[(3,)]` (line_no 1 + 2)."""
    _assert_differential_expecting(
        tiny_repo,
        "SELECT sum(line_no) AS path FROM blame WHERE path = 'src/utils.py'",
        [(3,)],
    )


def test_where_real_column_wins_over_alias_spelled_in_another_case(tiny_repo):
    """#165, oracle: `SELECT count(*) AS PATH FROM blame WHERE path =
    'src/utils.py'` returns `[(2,)]`."""
    _assert_differential_expecting(
        tiny_repo, "SELECT count(*) AS PATH FROM blame WHERE path = 'src/utils.py'", [(2,)]
    )


def test_group_by_real_column_wins_over_alias_of_count_star(tiny_repo):
    """#165, oracle: `SELECT count(*) AS path FROM blame GROUP BY path`
    returns the two group counts `1` and `2` - one row per path, no
    `aggregate functions are not allowed in the GROUP BY clause`."""
    _assert_differential_expecting(
        tiny_repo, "SELECT count(*) AS path FROM blame GROUP BY path", [(1,), (2,)]
    )


def test_group_by_qualified_real_column_with_alias_of_count_star(tiny_repo):
    """#165, oracle: `SELECT count(*) AS path FROM blame GROUP BY
    blame.path` returns `1` and `2`, as the unqualified form does - a
    qualified name never reaches the alias."""
    _assert_differential_expecting(
        tiny_repo, "SELECT count(*) AS path FROM blame GROUP BY blame.path", [(1,), (2,)]
    )


def test_having_real_column_wins_over_alias_of_count_star_matching(tiny_repo):
    """#165, oracle: `SELECT count(*) AS path FROM blame GROUP BY path
    HAVING path = 'feature/thing.py'` returns `[(1,)]` - the one group
    whose path matches."""
    _assert_differential_expecting(
        tiny_repo,
        "SELECT count(*) AS path FROM blame GROUP BY path HAVING path = 'feature/thing.py'",
        [(1,)],
    )


def test_having_real_column_wins_over_alias_of_count_star_matching_nothing(tiny_repo):
    """#165, oracle: the same with `HAVING path = 'nosuch'` returns no
    rows at all (a grouped query, so zero groups is zero rows)."""
    _assert_differential_expecting(
        tiny_repo,
        "SELECT count(*) AS path FROM blame GROUP BY path HAVING path = 'nosuch'",
        [],
    )


def test_order_by_alias_of_aggregate_wins_over_real_column(tiny_repo):
    """#165, oracle: `SELECT -count(*) AS path FROM blame GROUP BY path
    ORDER BY path` returns `[(-2,), (-1,)]` - sorted by the aggregate,
    where sorting by the path text would give `[(-1,), (-2,)]`. `-count(*)`
    because plain `count(*)`'s order (1, 2) equals the path order here."""
    _assert_differential_expecting(
        tiny_repo,
        "SELECT -count(*) AS path FROM blame GROUP BY path ORDER BY path",
        [(-2,), (-1,)],
        ordered=True,
    )


def test_order_by_alias_of_aggregate_wins_over_real_column_descending(tiny_repo):
    """#165, oracle: the same with `ORDER BY path DESC` returns
    `[(-1,), (-2,)]`."""
    _assert_differential_expecting(
        tiny_repo,
        "SELECT -count(*) AS path FROM blame GROUP BY path ORDER BY path DESC",
        [(-1,), (-2,)],
        ordered=True,
    )


def test_alias_of_count_star_named_path_in_where_group_by_having_and_order_by(tiny_repo):
    """#165, oracle: `SELECT count(*) AS path FROM blame WHERE path =
    'src/utils.py' GROUP BY path HAVING path = 'src/utils.py' ORDER BY
    path` returns `[(2,)]` - the column in WHERE, GROUP BY and HAVING,
    the alias in ORDER BY, all in one query."""
    _assert_differential_expecting(
        tiny_repo,
        "SELECT count(*) AS path FROM blame WHERE path = 'src/utils.py' "
        "GROUP BY path HAVING path = 'src/utils.py' ORDER BY path",
        [(2,)],
        ordered=True,
    )


def test_where_unmatched_name_raises_bind_error(tiny_repo):
    """The regression guard for the "safe direction" #9 pinned: a name
    matching neither a real column nor any select-list alias still
    raises `BindError`, now that the alias fallback exists alongside
    real-column resolution - confirmed `sqlite3` also rejects it
    (`no such column: ghost`), so there is nothing to diff a row
    result against; both engines error before producing any rows."""
    with pytest.raises(BindError, match=r"no such column: ghost"):
        run_historian("SELECT path AS p FROM blame WHERE ghost = 1", tiny_repo)


def test_where_duplicate_alias_resolves_to_first_occurrence(tiny_repo):
    """#32 finding 4: two select-list items sharing an alias resolve to
    the *first* occurrence - confirmed: `sqlite3 :memory: "create table
    t(a integer, b integer, c integer); insert into t values(1,60,5);
    select b as x, c as x from t where x > 50;"` returns the row
    (`b`=60 satisfies `x > 50`), not empty (which `c`=5 would give).
    Reproduced against `blame`: `path` and `author_email` both aliased
    `x`; `WHERE x = 'src/utils.py'` must resolve to the first, `path`,
    not the second, `author_email` (which never equals a path string,
    so a last-wins bug would silently return zero rows)."""
    _assert_differential(
        tiny_repo,
        "SELECT path AS x, author_email AS x FROM blame WHERE x = 'src/utils.py'",
    )


def test_where_select_list_still_cannot_see_its_own_alias(tiny_repo):
    """#32 finding 3: adding the `WHERE` fallback must not make an
    alias visible to *other select-list items* - confirmed unchanged:
    `sqlite3 :memory: "create table t(a integer); select a as x, x + 1
    from t;"` -> `no such column: x`. Reproduced against `blame`: the
    second select-list item referencing the first item's alias still
    raises `BindError`, the same as before this issue."""
    with pytest.raises(BindError, match=r"no such column: x"):
        run_historian("SELECT path AS x, x FROM blame", tiny_repo)


# --- LIKE ... ESCAPE (issue #51) ----------------------------------------
#
# Replaces test_like_escape_is_a_parse_error above: ESCAPE is now
# implemented, so there is no longer a single query to pin as a parse
# error - see _docs/decisions.md, 2026-09-25, for the full grooming
# and implementation record, and tests/test_expression.py's own
# "LIKE ... ESCAPE" section for the sqlite3-verified value behind each
# case below (every value here was independently re-confirmed against
# sqlite3 3.51.0 during this issue's own work).


def test_where_like_escape_matches_a_real_path_column(tiny_repo):
    """A path-shaped case, not just a literal-vs-literal comparison -
    `src/utils.py` is a real post-rename path in `tiny_repo` at HEAD.
    The `ESCAPE` clause has nothing to escape here; this proves the
    clause parses, binds (nothing to bind - see the decisions.md entry
    on why `Like.escape` itself is never bound), and evaluates
    end-to-end against a real column, not just against a bare string
    literal select-list item."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE path LIKE 'src/utils.py' ESCAPE '!'")


def test_where_not_like_escape_excludes_a_real_path_column(tiny_repo):
    """The complement of the case above, `NOT LIKE ... ESCAPE` against
    a real column."""
    _assert_differential(
        tiny_repo, "SELECT path FROM blame WHERE path NOT LIKE 'src/utils.py' ESCAPE '!'"
    )


def test_like_escape_basic_percent_escaping(tiny_repo):
    """sqlite3: `select '10%' like '10!%' escape '!';` -> 1 (a literal
    `%`, not a wildcard)."""
    _assert_differential(tiny_repo, "SELECT '10%' LIKE '10!%' ESCAPE '!' FROM blame")


def test_like_escape_basic_underscore_escaping(tiny_repo):
    """sqlite3: `select 'a_b' like 'a!_b' escape '!';` -> 1 (a literal
    `_`, not the single-character wildcard)."""
    _assert_differential(tiny_repo, "SELECT 'a_b' LIKE 'a!_b' ESCAPE '!' FROM blame")


def test_like_escape_escaping_the_escape_character_itself(tiny_repo):
    """sqlite3: `select 'a!b' like 'a!!b' escape '!';` -> 1 - pattern
    `a!!b` with escape `!` means literal `a`, literal `!`, literal
    `b`."""
    _assert_differential(tiny_repo, "SELECT 'a!b' LIKE 'a!!b' ESCAPE '!' FROM blame")


def test_like_escape_at_end_of_pattern_is_unsatisfiable(tiny_repo):
    """sqlite3: `select 'a!' like 'a!' escape '!';` -> 0, even though
    the two strings are byte-identical - a trailing escape character
    with nothing after it makes the pattern impossible to match, not a
    literal `!` and not an error."""
    _assert_differential(tiny_repo, "SELECT 'a!' LIKE 'a!' ESCAPE '!' FROM blame")


def test_like_escape_before_an_ordinary_character_is_a_no_op(tiny_repo):
    """sqlite3: `select 'ab' like 'a!b' escape '!';` -> 1 - escaping a
    character that needed no escaping is a no-op, matching it
    literally."""
    _assert_differential(tiny_repo, "SELECT 'ab' LIKE 'a!b' ESCAPE '!' FROM blame")


@pytest.mark.parametrize(
    "text,pattern,escape",
    [
        # Escape-character recognition is case-sensitive / exact
        # codepoint, independent of LIKE's own ASCII fold of the
        # matched text - all four probes confirmed live against
        # sqlite3: 0, 1, 0, 0 respectively.
        ("a%b", "axb", "X"),  # lowercase x != uppercase escape X -> 0
        ("aXb", "axb", "X"),  # pattern's x stays ordinary, ASCII-folds -> 1
        ("a%b", "aXb", "x"),  # uppercase X != lowercase escape x -> 0
        ("a%b", "ax%b", "X"),  # x not recognised as X; % stays a wildcard -> 0
    ],
)
def test_like_escape_recognition_is_case_sensitive_not_ascii_folded(
    tiny_repo, text, pattern, escape
):
    _assert_differential(
        tiny_repo, f"SELECT '{text}' LIKE '{pattern}' ESCAPE '{escape}' FROM blame"
    )


def test_not_like_escape_composes_with_negation(tiny_repo):
    """sqlite3: `select '10x' not like '10!%' escape '!';` -> 1."""
    _assert_differential(tiny_repo, "SELECT '10x' NOT LIKE '10!%' ESCAPE '!' FROM blame")


def test_like_escape_null_escape_operand_is_null(tiny_repo):
    """sqlite3: `select typeof('10%' LIKE '10!%' ESCAPE NULL);` ->
    `null`, no error - the NULL check on the escape operand comes
    before the single-character length check."""
    _assert_differential(tiny_repo, "SELECT '10%' LIKE '10!%' ESCAPE NULL FROM blame")


def test_like_escape_operand_is_an_arbitrary_expression(tiny_repo):
    """#63's coercion applies to the escape operand exactly as it
    already does for left/pattern: `ESCAPE (1=1)` reads as the text
    `'1'`. sqlite3: `select '10%' LIKE '10!%' ESCAPE (1=1);` -> 0 and
    `select '10%' LIKE '101%' ESCAPE (1=1);` -> 0 - neither is a parse
    error, both run to a real (FALSE) answer, confirming the escape
    operand is not restricted to a `STRING` literal token."""
    _assert_differential(tiny_repo, "SELECT '10%' LIKE '10!%' ESCAPE (1=1) FROM blame")
    _assert_differential(tiny_repo, "SELECT '10%' LIKE '101%' ESCAPE (1=1) FROM blame")


@pytest.mark.parametrize("bad_escape", ["", "!!"])
def test_like_escape_invalid_length_raises_eval_error(tiny_repo, bad_escape):
    """sqlite3's own wording, reused verbatim: `ESCAPE expression must
    be a single character` - identical for both an empty and a 2+
    character escape. The check is a runtime EvalError, only reachable
    once the query is actually evaluated - it never raises during
    tokenize/parse/bind, which `run_historian` exercises unconditionally
    before the row generator (that this raises at all proves it is
    reached at evaluation, not parse/bind, time)."""
    with pytest.raises(EvalError) as excinfo:
        run_historian(f"SELECT path FROM blame WHERE path LIKE 'a' ESCAPE '{bad_escape}'", tiny_repo)
    assert "ESCAPE expression must be a single character" in str(excinfo.value)


def test_like_escape_non_ascii_multibyte_single_codepoint_escape(tiny_repo):
    """"Single character" is Unicode code points, not UTF-8 bytes -
    sqlite3: `select length('😀');` -> 1 although `😀` is 4 bytes.
    Confirmed both directions: `select '10😀%' LIKE '10😀é%' ESCAPE
    '😀';` -> 0 and `select '10%' LIKE '10😀%' ESCAPE '😀';` -> 1."""
    _assert_differential(tiny_repo, "SELECT '10😀%' LIKE '10😀é%' ESCAPE '😀' FROM blame")
    _assert_differential(tiny_repo, "SELECT '10%' LIKE '10😀%' ESCAPE '😀' FROM blame")


# --- LIKE ... ESCAPE with a column-reference operand (issue #51 follow-up) -
#
# The original grooming claimed `Like.escape` needed no binder change
# ("bound the same generic way every other Expr field already is").
# False: `sql/binder.py`'s `Like` branch never mentioned `escape`, so a
# column-reference escape stayed unbound all the way to `evaluate()`.
# Coordinator repro on this branch, before the binder fix:
#
#     SELECT count(*) FROM blame WHERE 'a' LIKE 'a' ESCAPE author_name
#         sqlite3:   Error: ESCAPE expression must be a single character
#         historian: AssertionError: exec/expression.py: unhandled
#                     expression node type ColumnRef
#
# i.e. new, legal syntax that parsed cleanly and then crashed with an
# internal assertion instead of a structured error - the CLI backstop
# reports that as "a bug in historian, exit 4", not a query error.
# `tests/test_binder.py`'s own "LIKE ... ESCAPE: escape is bound like
# left/pattern" section pins the binder fix directly (confirmed there,
# via `git stash`, that those tests fail with exactly this shape before
# the fix and pass after); this test re-runs the coordinator's own
# repro shape through the real end-to-end pipeline `run_historian`
# uses, proving the *symptom* changed from an unstructured
# `AssertionError` to the correct, sqlite3-matching `EvalError`.


def test_like_escape_column_operand_reruns_the_coordinators_repro(tiny_repo):
    """No author name in `tiny_repo` is exactly one character (`Ana
    Petrova`, `Bo Lindqvist`), so `ESCAPE author_name` always raises
    `EvalError` here - confirmed against sqlite3 with the equivalent
    shape (`create table blame(path text, author_name text); insert
    into blame values ('src/utils.py','Ana Petrova'), ('feature/
    thing.py','Bo Lindqvist'); select count(*) from blame where 'a'
    like 'a' escape author_name;` raises the identical "ESCAPE
    expression must be a single character"). Before the binder fix this
    raised `AssertionError` instead - a real historian bug, not a
    result to match against SQLite - so this specifically asserts
    `EvalError`, not merely "raises something"."""
    with pytest.raises(EvalError) as excinfo:
        run_historian("SELECT count(*) FROM blame WHERE 'a' LIKE 'a' ESCAPE author_name", tiny_repo)
    assert "ESCAPE expression must be a single character" in str(excinfo.value)


# --- LIKE ... ESCAPE and AND/OR short-circuit (issue #51, widened by --
# --- the orchestrator's correction on this issue) -----------------------
#
# SQLite evaluates AND/OR left to right and stops early; ESCAPE is the
# first expression that can raise at runtime, so this becomes visible
# for the first time here. Confirmed live with the toy table the
# orchestrator's own correction used; re-confirmed below with real
# `blame` rows.
#
# One real-data subtlety, found and verified live while writing these
# cases, that the toy-table example does not surface: the left and
# right operand below must be **different columns**. SQLite has a
# genuinely separate optimization - constant propagation - that
# rewrites `col = 'const' AND col LIKE ...` (the *same* TEXT-affinity
# column compared to a literal on both sides) by substituting the
# constant into the LIKE before the AND's short-circuit even gets a
# chance to apply, so it raises regardless of operand order once `col`
# has a declared TEXT affinity (confirmed live: `create table t(p
# text); insert into t values('a'),('b'),('c'); select p from t where p
# = 'zzz' and p like 'a' escape 'ab';` raises, where the exact same
# query against an *undeclared*-affinity `create table t(p)` does not -
# affinity is what gates the optimization). `blame.path` is a real
# TEXT column, so a same-column version of this case would be testing
# SQLite's constant-propagation optimizer, not AND/OR short-circuit,
# and would be a false negative for historian (which implements no such
# optimizer and is not asked to). Using `author_name` on the left and
# `path` on the right - two unrelated columns - sidesteps that
# optimization entirely (confirmed live against a `blame`-shaped table)
# and isolates the thing this issue actually changed: per-row
# left-to-right AND/OR evaluation order, not query-plan rewriting. This
# is exactly the same category of "known difference, not replicated" as
# the constant-folding entry in `_docs/decisions.md`'s 2026-09-25 entry
# - it is recorded there, not repeated per test.


def test_and_short_circuits_real_columns_false_left_no_error(tiny_repo):
    """`author_name = '<nonexistent>'` is FALSE for every row, so the
    ESCAPE-poisoned right operand of AND (on the unrelated `path`
    column) never runs for any row and the query returns 0 rows with
    no error - matching sqlite3. Confirmed live against a
    `blame`-shaped table with these two columns."""
    _assert_differential(
        tiny_repo,
        "SELECT path FROM blame WHERE author_name = 'no-such-author' AND path LIKE 'a' ESCAPE 'ab'",
    )


def test_and_does_not_short_circuit_real_columns_true_left_raises(tiny_repo):
    """`author_name = 'Ana Petrova'` is TRUE for at least one real row
    in `tiny_repo` (a real author in this fixture), so AND does not
    short-circuit for that row and the invalid-length ESCAPE on `path`
    raises - matching sqlite3's own `where p = 'zzz' and p like 'a'
    escape 'ab'` -> 0 rows vs `where p like 'a' escape 'ab' and p =
    'zzz'` -> Error shape, but with a left operand genuinely TRUE for
    some rows rather than always FALSE."""
    with pytest.raises(EvalError):
        run_historian(
            "SELECT path FROM blame WHERE author_name = 'Ana Petrova' AND path LIKE 'a' ESCAPE 'ab'",
            tiny_repo,
        )


def test_and_left_operand_being_the_poison_always_raises_regardless_of_data(tiny_repo):
    """The ESCAPE-poisoned expression on the *left* of AND is evaluated
    first, unconditionally, for every row - it always raises, whatever
    the row's data happens to be."""
    with pytest.raises(EvalError):
        run_historian(
            "SELECT path FROM blame WHERE path LIKE 'a' ESCAPE 'ab' AND author_name = 'Ana Petrova'",
            tiny_repo,
        )


def test_or_short_circuits_real_columns_true_left_no_error(tiny_repo):
    """`author_name = author_name` is TRUE for every row (a self-
    comparison, not a constant - so SQLite's constant-propagation
    optimizer above does not apply to it), so OR short-circuits for
    every row and the ESCAPE-poisoned right operand (`path`) never
    runs. Confirmed live against a `blame`-shaped table."""
    _assert_differential(
        tiny_repo,
        "SELECT path FROM blame WHERE author_name = author_name OR path LIKE 'a' ESCAPE 'ab'",
    )


def test_or_does_not_short_circuit_real_columns_false_left_raises(tiny_repo):
    """`author_name <> author_name` is FALSE for every row, so OR does
    not short-circuit and the ESCAPE-poisoned `path` operand raises for
    every row."""
    with pytest.raises(EvalError):
        run_historian(
            "SELECT path FROM blame WHERE author_name <> author_name OR path LIKE 'a' ESCAPE 'ab'",
            tiny_repo,
        )


# --- Fixed by this issue: a digit run glued to an identifier (#22) -----
#
# `sql/lexer.py`'s `tokenize` now raises `LexError` for a completed
# digit run immediately followed, with no separator, by a character
# that would otherwise start an identifier - before #25's bare-alias
# `ParseError` ever gets a chance to fire, since `cli.py` calls
# `tokenize` then `parse` in sequence and `parse()` is never reached
# once `tokenize` raises. Each case below is `sqlite3 :memory:`
# "unrecognized token" - see `tests/test_lexer.py` for the full
# character-class rule and its lexer-level regression guards.


def test_digit_glued_to_ascii_identifier_is_a_lex_error(tiny_repo):
    """sqlite3: select 3abc;  -> Error: unrecognized token: "3abc".
    Confirms the fix, not #25: `LexError`, never `ParseError` - `3abc`
    never reaches the parser at all."""
    with pytest.raises(LexError):
        run_historian("SELECT 3abc FROM blame", tiny_repo)


def test_digit_glued_to_non_ascii_symbol_is_a_lex_error(tiny_repo):
    """sqlite3: select 1²;  -> Error: unrecognized token: "1²"."""
    with pytest.raises(LexError):
        run_historian("SELECT 1² FROM blame", tiny_repo)


def test_digit_glued_to_non_ascii_word_is_a_lex_error(tiny_repo):
    """sqlite3: select 3café;  -> Error: unrecognized token: "3café" -
    the trigger is the ASCII 'c' right after the digit run; the
    non-ASCII 'é' later in the same run doesn't need to be the first
    character to matter."""
    with pytest.raises(LexError):
        run_historian("SELECT 3café FROM blame", tiny_repo)


def test_digit_glued_directly_to_a_non_ascii_letter_is_a_lex_error(tiny_repo):
    """sqlite3: select 3é;  -> Error: unrecognized token: "3é" - the
    non-ASCII letter itself directly glued, not buried mid-identifier."""
    with pytest.raises(LexError):
        run_historian("SELECT 3é FROM blame", tiny_repo)


def test_digit_glued_to_a_spacing_accent_mark_is_a_lex_error(tiny_repo):
    """sqlite3: select 3´;  -> Error: unrecognized token: "3´" (U+00B4,
    spacing acute accent, directly glued)."""
    with pytest.raises(LexError):
        run_historian("SELECT 3´ FROM blame", tiny_repo)


def test_leading_zero_digit_run_glued_to_a_letter_is_a_lex_error(tiny_repo):
    """sqlite3: select 0y;  -> Error: unrecognized token: "0y" - a lone
    leading-zero digit run glued to an ordinary letter, not a hex or
    exponent marker."""
    with pytest.raises(LexError):
        run_historian("SELECT 0y FROM blame", tiny_repo)


def test_digit_run_glued_to_a_where_keyword_spelling_is_a_lex_error(tiny_repo):
    """sqlite3: select 3from;  -> Error: unrecognized token: "3from" -
    a digit run glued to a keyword-shaped identifier behaves the same
    as an ordinary one: keyword classification happens after the
    identifier text is scanned, and the glue check sits earlier, at the
    number/identifier boundary, so it never has to special-case
    keywords."""
    with pytest.raises(LexError):
        run_historian("SELECT 3from FROM blame", tiny_repo)


def test_digit_run_glued_to_a_select_keyword_spelling_is_a_lex_error(tiny_repo):
    """sqlite3: select 1select;  -> Error: unrecognized token:
    "1select" - same reasoning as `3from`, a different keyword and a
    different `TokenType`."""
    with pytest.raises(LexError):
        run_historian("SELECT 1select FROM blame", tiny_repo)


# --- Regression guards: deferred glue shapes stay unchanged (#22) ------
#
# `e`/`E`/`x`/`X` (scientific notation and hex markers - issue #6) and
# `_` (SQLite 3.46+'s digit-group separator - issue #70) are excluded
# from the rule above, so these three still lex as two tokens - a
# completed number followed by a separate identifier - and still hit
# #25's bare-alias `ParseError`, exactly as before this issue. A naive
# version of the fix (reject any digit run followed by any identifier-
# start character, no exceptions) would have turned each of these into
# a `LexError` instead; these guards prove it didn't overreach.


def test_scientific_notation_glue_still_hits_the_bare_alias_parse_error(tiny_repo):
    """sqlite3: select 3e2;  -> 300.0, a valid REAL historian does not
    implement (#6) - unaffected by this issue either way. `3e2` still
    lexes as INTEGER '3' + IDENTIFIER 'e2', so the query still fails at
    #25's parser branch, not at the lexer."""
    with pytest.raises(ParseError):
        run_historian("SELECT 3e2 FROM blame", tiny_repo)


def test_hex_glue_still_hits_the_bare_alias_parse_error(tiny_repo):
    """sqlite3: select 0x1f;  -> 31, a valid hex integer historian does
    not implement (#6). `0x1f` still lexes as INTEGER '0' + IDENTIFIER
    'x1f', unaffected by this issue."""
    with pytest.raises(ParseError):
        run_historian("SELECT 0x1f FROM blame", tiny_repo)


def test_digit_group_separator_glue_still_hits_the_bare_alias_parse_error(tiny_repo):
    """sqlite3: select 3_1;  -> 31, SQLite 3.46+'s digit-group
    separator - not implemented, and not tracked anywhere before this
    issue's grooming surfaced it (#70). `3_1` still lexes as INTEGER
    '3' + IDENTIFIER '_1'; excluding `_` from this issue's rule is what
    keeps it that way. The naive version of the fix (reject any digit
    run followed by any identifier-start character) would have turned
    this into a `LexError` instead - a regression against SQLite, not
    an improvement."""
    with pytest.raises(ParseError):
        run_historian("SELECT 3_1 FROM blame", tiny_repo)


# --- Issue #63: Bool3 -> Value reverse coercion at a nested operand site -
#
# #38 fixed the two root boundaries (a select-list root, a WHERE/HAVING
# predicate root). This is one recursion level deeper: a predicate-shaped
# result (a comparison, IS, LIKE, IN, BETWEEN) reaching a *nested* Value-
# requiring operand - a comparison operand, ||'s two sides, LIKE's two
# sides, IN's left operand and each list element, BETWEEN's operand/low/
# high, and arithmetic/unary-minus's operand. Every shape below used to
# raise a bare TypeError; each is now confirmed to match sqlite3 exactly,
# per this issue's own grooming audit and its sqlite3 3.51.0 transcript.


def test_comparison_nested_predicate_operand_eq(tiny_repo):
    """sqlite3: `select (1=1) = 1;` -> 1."""
    _assert_differential(tiny_repo, "SELECT (1=1) = 1 FROM blame")


def test_comparison_nested_predicate_operand_ne(tiny_repo):
    """sqlite3: `select (1=1) <> 1;` -> 0."""
    _assert_differential(tiny_repo, "SELECT (1=1) <> 1 FROM blame")


def test_is_nested_predicate_operand_left_side(tiny_repo):
    """sqlite3: `select (1=1) is 1;` -> 1."""
    _assert_differential(tiny_repo, "SELECT (1=1) IS 1 FROM blame")


def test_is_nested_predicate_operand_right_side(tiny_repo):
    """sqlite3: `select 1 is (1=1);` -> 1."""
    _assert_differential(tiny_repo, "SELECT 1 IS (1=1) FROM blame")


def test_concat_nested_predicate_operand(tiny_repo):
    """sqlite3: `select (1=1) || 'x';` -> '1x'."""
    _assert_differential(tiny_repo, "SELECT (1=1) || 'x' FROM blame")


def test_like_nested_predicate_operand_pattern_side_discriminating(tiny_repo):
    """sqlite3 (`t(n,p)` with `p='1'`): `select p from t where p like
    (1=1);` matches only the row whose TEXT is exactly `'1'` - proving
    the coercion produces SQLite's own `'1'` text spelling of TRUE, not
    a `str(bool)` bug (`str(True)` = `'True'`, which would match
    nothing here and hide the bug). Literal-only, so it does not depend
    on `tiny`'s own `path` values - it runs once per `blame` row and
    every row must agree independently."""
    _assert_differential(tiny_repo, "SELECT '1' LIKE (1=1) FROM blame")


def test_like_nested_predicate_operand_pattern_side_discriminating_false_branch(tiny_repo):
    """sqlite3: `select '0' like (1=2);` -> 1 - the `(1=2)` sibling of
    the discriminating case above."""
    _assert_differential(tiny_repo, "SELECT '0' LIKE (1=2) FROM blame")


def test_like_nested_predicate_operand_discriminates_against_str_bool(tiny_repo):
    """sqlite3: `select 'True' like (1=1);` -> 0 - a `str(bool)` bug
    (`str(True)` = `'True'`) would make this `1`; SQLite's own `'1'`
    text spelling of TRUE does not match the text `'True'`."""
    _assert_differential(tiny_repo, "SELECT 'True' LIKE (1=1) FROM blame")


def test_like_nested_predicate_operand_left_side(tiny_repo):
    """sqlite3: `select (1=1) like '1';` -> 1 - the left side of LIKE,
    not just the pattern side."""
    _assert_differential(tiny_repo, "SELECT (1=1) LIKE '1' FROM blame")


def test_in_nested_predicate_operand_left_side(tiny_repo):
    """sqlite3: `select (1=1) in (1,2);` -> 1."""
    _assert_differential(tiny_repo, "SELECT (1=1) IN (1, 2) FROM blame")


def test_in_nested_predicate_operand_list_element(tiny_repo):
    """sqlite3 (`n` INTEGER, `n=1`): `select n in (1=1, 2);` -> 1."""
    _assert_differential(tiny_repo, "SELECT line_no IN (1=1, 2) FROM blame")


def test_between_nested_predicate_operand_itself(tiny_repo):
    """sqlite3: `select (1=1) between 0 and 2;` -> 1."""
    _assert_differential(tiny_repo, "SELECT (1=1) BETWEEN 0 AND 2 FROM blame")


def test_between_nested_predicate_low_bound(tiny_repo):
    """sqlite3 (`n` INTEGER): `select n between (1=1) and 5;` matches
    the low bound coerced to 1."""
    _assert_differential(tiny_repo, "SELECT line_no BETWEEN (1=1) AND 5 FROM blame")


def test_between_nested_predicate_high_bound(tiny_repo):
    """sqlite3 (`n` INTEGER): `select n between 1 and (1=1);` matches
    the high bound coerced to 1."""
    _assert_differential(tiny_repo, "SELECT line_no BETWEEN 1 AND (1=1) FROM blame")


def test_where_position_nested_predicate_operand(tiny_repo):
    """The same reverse-coercion shape proven from a `WHERE` position,
    not only the select list."""
    _assert_differential(tiny_repo, "SELECT path FROM blame WHERE (line_no = 1) = 1")


def test_having_position_nested_predicate_operand(tiny_repo):
    """`HAVING` is planned as a `Filter`, same as `WHERE` - shares the
    identical `evaluate()` path and the identical gap, per this issue's
    own audit. `line_no` is both the `GROUP BY` key and the operand of
    the nested comparison, so the query binds cleanly."""
    _assert_differential(
        tiny_repo,
        "SELECT line_no, count(*) FROM blame GROUP BY line_no HAVING (line_no = 1) = 1",
    )


def test_comparison_of_a_null_predicate_result_stays_null(tiny_repo):
    """sqlite3: `select (1=NULL) = 1;` -> NULL. Not a defect - `Bool3`
    `NULL` and `Value` `NULL` are already the identical Python `None`
    on both sides of this boundary - but pinned here explicitly as a
    regression guard rather than left to accident, per this issue's own
    acceptance criteria."""
    _assert_differential(tiny_repo, "SELECT (1=NULL) = 1 FROM blame")


def test_arithmetic_on_a_nested_predicate_operand(tiny_repo):
    """sqlite3: `select (1=1)+10, typeof((1=1)+10);` -> 11|integer.
    Correct by explicit `coerce_to_value()` at the arithmetic call site
    now, not merely by Python's `bool` subclassing `int` - see
    `tests/test_expression.py` for the unit-level mutation check that
    actually discriminates the two implementations."""
    _assert_differential(tiny_repo, "SELECT (1=1)+10 FROM blame")


def test_unary_minus_on_a_nested_predicate_operand(tiny_repo):
    """sqlite3: `select -(1=1);` -> -1."""
    _assert_differential(tiny_repo, "SELECT -(1=1) FROM blame")


# --- A leading run of `(` closing at different points (issue #100) --------
#
# `sql/parser.py`'s LPAREN branch used to require a whole leading run
# of `(` to close as an immediate run of `)`, which broke on exactly
# the shape this section covers: an outer `(` that wraps more than one
# already-parenthesised inner term. Every case here runs the wrapped
# and unwrapped forms of the same predicate through `_assert_differential`
# - proving each independently agrees with SQLite - and, since `(expr)`
# produces no AST node of its own either before or after this fix, also
# asserts the two forms bind to the *identical* predicate (`position`
# aside): with no distinct AST, there is nothing for `plan()` or a
# future pushdown split to tell apart, so identical bound predicates is
# the strongest form "pushes down (or falls back to Filter) exactly as
# the unwrapped form does" can take today - `exec/operators.py`'s `Scan`
# always calls `source.scan(pushed=())` unconditionally (M4's
# negotiation, spec §6 items 13-14, does not exist yet - see
# `plan/planner.py`'s own module docstring), so "pushdown enabled" and
# "pushdown disabled" are the same call for both forms regardless, the
# same reasoning `conftest.py`'s
# `test_loader_and_query_runner_are_two_independent_call_sites` already
# relies on.
#
# Real paths from `tiny_repo`'s own blame rows (see `test_where_or`
# above for `feature/thing.py`/`src/utils.py`, and this file's own
# WHERE section for `line_no`) - not the illustrative `README.md`/
# `AGENTS.md` names from issue #100's own grooming, which do not exist
# in this fixture.


def _bound_where(query: str) -> object:
    """Parse, tokenize and bind *query*, returning its `WHERE`
    expression - asserted present, exactly like this file's own
    `_where` convention in `tests/test_parser.py` would, but against
    the real catalog (`historian.catalog.SCHEMAS`), matching
    `differential/conftest.py`'s own `run_historian`."""
    bound = bind(parse(tokenize(query)), catalog=SCHEMAS)
    assert bound.where is not None
    return bound.where


def _strip_positions(node: object) -> object:
    """*node* (any `sql/ast.py`/`sql/binder.py` frozen-dataclass Expr
    tree) with every `position` field replaced by `None`, recursing
    into nested dataclasses and tuples of them.

    Two independently-parsed occurrences of "the same" expression
    never carry equal `position`s - the wrapped and unwrapped forms of
    a predicate start at different offsets in their own query strings,
    even where every other field agrees - so comparing the raw bound
    trees for equality would always fail on `position` alone and prove
    nothing. This is generic over any node shape in the hierarchy
    rather than hardcoded to `Or`/`BinaryOp`, since it has no reason to
    know which nodes this issue's cases happen to produce.
    """
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        changes = {
            field.name: (
                None if field.name == "position" else _strip_positions(getattr(node, field.name))
            )
            for field in dataclasses.fields(node)
        }
        return dataclasses.replace(node, **changes)  # type: ignore[type-var]
    if isinstance(node, tuple):
        return tuple(_strip_positions(item) for item in node)
    return node


def _assert_wrapping_parens_are_transparent(wrapped: str, unwrapped: str) -> None:
    """The predicates *wrapped* and *unwrapped* bind to the identical
    expression tree, ignoring position - i.e. the extra parens really
    did produce no AST node of their own."""
    assert _strip_positions(_bound_where(wrapped)) == _strip_positions(_bound_where(unwrapped))


def test_where_or_wrapped_in_extra_parens_matches_unwrapped(tiny_repo):
    """`SELECT count(*) FROM blame WHERE ((path = 'feature/thing.py')
    OR (path = 'src/utils.py'))` - today (before this fix): `error:
    expected ')', found 'OR'`. All 3 of `tiny_repo`'s rows match, since
    `feature/thing.py` and `src/utils.py` are its only two paths."""
    wrapped = (
        "SELECT count(*) FROM blame WHERE "
        "((path = 'feature/thing.py') OR (path = 'src/utils.py'))"
    )
    unwrapped = (
        "SELECT count(*) FROM blame WHERE "
        "(path = 'feature/thing.py') OR (path = 'src/utils.py')"
    )
    _assert_differential(tiny_repo, wrapped)
    _assert_differential(tiny_repo, unwrapped)
    _assert_wrapping_parens_are_transparent(wrapped, unwrapped)


def test_where_single_comparison_wrapped_in_extra_parens_matches_unwrapped(tiny_repo):
    """`SELECT count(*) FROM blame WHERE ((line_no) > 1)` - today:
    `error: expected ')', found '>'`. Matches exactly one of
    `tiny_repo`'s 3 rows (`src/utils.py`, line 2)."""
    wrapped = "SELECT count(*) FROM blame WHERE ((line_no) > 1)"
    unwrapped = "SELECT count(*) FROM blame WHERE line_no > 1"
    _assert_differential(tiny_repo, wrapped)
    _assert_differential(tiny_repo, unwrapped)
    _assert_wrapping_parens_are_transparent(wrapped, unwrapped)


def test_having_wrapped_in_extra_parens_matches_unwrapped(tiny_repo):
    """`SELECT count(*) FROM blame HAVING ((count(*)) > 1)` - today:
    `error: expected ')', found '>'`. `tiny_repo` has 3 rows in total,
    so the whole-table count is 3 and the `HAVING` passes."""
    wrapped = "SELECT count(*) FROM blame HAVING ((count(*)) > 1)"
    unwrapped = "SELECT count(*) FROM blame HAVING count(*) > 1"
    _assert_differential(tiny_repo, wrapped)
    _assert_differential(tiny_repo, unwrapped)


def test_where_or_wrapped_in_extra_parens_matching_nothing_returns_zero_count(tiny_repo):
    """`SELECT count(*) FROM blame WHERE ((path = 'no-such-file'))` ->
    `0` (oracle-confirmed via `uv run python tests/oracle.py "CREATE
    TABLE blame(path TEXT)" "SELECT count(*) FROM blame WHERE
    ((path = 'zzz-no-such-file'))"` -> `0`) - the aggregate over zero
    matching rows, not an error and not an empty result set."""
    _assert_differential(
        tiny_repo, "SELECT count(*) FROM blame WHERE ((path = 'no-such-file'))"
    )


# --- Known disagreements deliberately not included here ----------------
#
# #24 (rejecting §1's non-goals by name - CTEs, window functions, and
# the rest of the permanently-out-of-scope grammar) is not included
# anywhere in this file, or this directory. SQLite executes that
# grammar; historian must always reject it. This suite's job is
# proving agreement on supported grammar, and there is never supposed
# to be agreement here - #24 belongs with the parser's or CLI's own
# unit tests, not a SQLite-agreement harness.


# --- Expression depth (issue #107) ---------------------------------------
#
# SQLite accepts an expression tree up to height 1000
# (`SQLITE_MAX_EXPR_DEPTH`) and rejects a taller one at prepare time with
# "Expression tree is too large (maximum depth 1000)". Historian now
# rejects the same trees at parse time (`sql/parser.py`'s
# `_expr_height`) and evaluates every tree at or under the limit - which
# before #107 crashed with `RecursionError` from about 330 terms up,
# reported as "could not read repository", exit 3. Each accepted case
# diffs rows against SQLite; each rejected case asserts both engines
# refuse the query with SQLite's own message (the "both raise"
# convention `test_aggregate_sum_of_text_int64_max_still_raises_integer_
# overflow` uses). The boundaries themselves are read from the oracle
# in `tests/test_parser.py`'s `test_expression_height_boundary_matches_
# sqlite`. Left-nested `BETWEEN`/`IN` chains stay out until #137.

_DEPTH_MESSAGE = "Expression tree is too large (maximum depth 1000)"


def _chain(n: int, term: str = "1", op: str = "+") -> str:
    return f" {op} ".join([term] * n)


def _assert_both_reject_depth(repo, query: str) -> None:
    import sqlite3

    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        with pytest.raises(sqlite3.OperationalError) as sqlite_exc:
            conn.execute(query).fetchall()
    finally:
        conn.close()
    assert str(sqlite_exc.value) == _DEPTH_MESSAGE
    with pytest.raises(ParseError) as historian_exc:
        run_historian(query, repo)
    assert str(historian_exc.value) == _DEPTH_MESSAGE


_UTILS = "path = 'src/utils.py'"
_NO_FILE = "path = 'zzz-no-such-file'"

_DEEP_ACCEPTED = [
    ("select-plus-600", f"SELECT {_chain(600)} FROM blame"),
    ("select-plus-999", f"SELECT {_chain(999)} FROM blame"),
    ("select-plus-1000", f"SELECT {_chain(1000)} FROM blame"),
    ("select-plus-columns-1000", f"SELECT {_chain(1000, 'line_no')} FROM blame"),
    ("select-concat-1000", f"SELECT {_chain(1000, chr(39) + 'a' + chr(39), '||')} FROM blame"),
    ("select-eq-1000", f"SELECT {_chain(1000, 'line_no', '=')} FROM blame"),
    ("select-lt-1000", f"SELECT {_chain(1000, 'line_no', '<')} FROM blame"),
    ("select-and-1000", f"SELECT {_chain(1000, 'line_no', 'AND')} FROM blame"),
    ("select-or-1000", f"SELECT {_chain(1000, 'line_no', 'OR')} FROM blame"),
    ("select-like-1000", f"SELECT {_chain(1000, 'path', 'LIKE')} FROM blame"),
    ("select-is-not-null-999", f"SELECT line_no{' IS NOT NULL' * 999} FROM blame"),
    ("select-in-one-998", f"SELECT line_no{' IN (1)' * 998} FROM blame"),
    ("select-unary-minus-terms-999", f"SELECT {_chain(999, '-line_no')} FROM blame"),
    ("select-product-terms-999", f"SELECT {_chain(999, 'line_no * 2')} FROM blame"),
    ("select-qualified-terms-999", f"SELECT {_chain(999, 'blame.line_no')} FROM blame"),
    ("where-and-999", f"SELECT path, line_no FROM blame WHERE {_chain(999, _UTILS, 'AND')}"),
    ("where-or-999", f"SELECT path, line_no FROM blame WHERE {_chain(998, _NO_FILE, 'OR')} OR {_UTILS}"),
    ("where-plus-999", f"SELECT path, line_no FROM blame WHERE {_chain(999, 'line_no')} > 2"),
    ("having-999", f"SELECT line_no, count(*) FROM blame GROUP BY line_no HAVING {_chain(999, 'line_no')} > 1"),
    ("group-by-1000", f"SELECT count(*) FROM blame GROUP BY {_chain(1000, 'line_no')}"),
    ("group-by-key-selected-1000", f"SELECT {_chain(1000, 'line_no')}, count(*) FROM blame GROUP BY {_chain(1000, 'line_no')}"),
    ("distinct-1000", f"SELECT DISTINCT {_chain(1000, 'line_no')} FROM blame"),
    ("aggregate-argument-999", f"SELECT max({_chain(999, 'line_no')}), sum({_chain(999, 'line_no')}) FROM blame"),
    ("count-distinct-argument-999", f"SELECT count(DISTINCT {_chain(999, 'line_no')}) FROM blame"),
    ("aggregate-terms-1000", f"SELECT {_chain(1000, 'count(*)')} FROM blame"),
    ("in-list-item-column-chain-999", f"SELECT 2 IN ({_chain(999, 'line_no')}) FROM blame"),
    ("in-list-item-constant-chain-998", f"SELECT line_no IN ({_chain(998)}) FROM blame"),
    ("chain-is-null-999", f"SELECT ({_chain(999, 'line_no')}) IS NULL FROM blame"),
    ("chain-in-one-999", f"SELECT ({_chain(999, 'line_no')}) IN (999) FROM blame"),
    ("chain-between-999", f"SELECT ({_chain(999, 'line_no')}) BETWEEN 999 AND 1998 FROM blame"),
    ("chain-like-999", f"SELECT ({_chain(999, 'line_no')}) LIKE '99%' FROM blame"),
    ("between-high-bound-1000", f"SELECT line_no BETWEEN 0 AND ({_chain(1000)}) FROM blame"),
    ("chain-and-zero-1000", f"SELECT ({_chain(1000, 'line_no')}) AND 0 FROM blame"),
    ("empty-in-chain-3000", f"SELECT line_no{' IN ()' * 3000} FROM blame"),
    ("where-alias-of-chain-999", f"SELECT {_chain(999, 'line_no')} AS c FROM blame WHERE c + {_chain(998, 'line_no')} > 0"),
    ("zero-rows-where-and-999", f"SELECT 1 FROM blame WHERE {_chain(999, _NO_FILE, 'AND')}"),
    ("empty-group-aggregate-999", f"SELECT count(*), max({_chain(999, 'line_no')}) FROM blame WHERE {_NO_FILE}"),
    ("plus-chain-with-null-999", f"SELECT {_chain(500)} + NULL + {_chain(498)} FROM blame"),
    ("and-chain-with-null-999", f"SELECT {_chain(500, '1', 'AND')} AND NULL AND {_chain(498, '1', 'AND')} FROM blame"),
    ("and-chain-with-zero-999", f"SELECT {_chain(500, '1', 'AND')} AND 0 AND {_chain(498, '1', 'AND')} FROM blame"),
]


@pytest.mark.parametrize("query", [pytest.param(q, id=name) for name, q in _DEEP_ACCEPTED])
def test_deep_expression_matches_sqlite(tiny_repo, query):
    _assert_differential(tiny_repo, query)


_DEEP_ORDERED = [
    ("order-by-1000", f"SELECT line_no, path FROM blame ORDER BY {_chain(1000, 'line_no')}"),
    ("order-by-alias-1000", f"SELECT line_no, {_chain(1000, 'line_no')} AS c FROM blame ORDER BY c"),
]


@pytest.mark.parametrize("query", [pytest.param(q, id=name) for name, q in _DEEP_ORDERED])
def test_deep_order_by_matches_sqlite(tiny_repo, query):
    _order(tiny_repo, query, key_positions=(0,))


_DEEP_REJECTED = [
    ("select-plus-1001", f"SELECT {_chain(1001)} FROM blame"),
    ("where-and-1000", f"SELECT path FROM blame WHERE {_chain(1000, _UTILS, 'AND')}"),
    ("where-or-1000", f"SELECT path FROM blame WHERE {_chain(999, _NO_FILE, 'OR')} OR {_UTILS}"),
    ("having-1000", f"SELECT line_no FROM blame GROUP BY line_no HAVING {_chain(1000, 'line_no')} > 1"),
    ("group-by-1001", f"SELECT count(*) FROM blame GROUP BY {_chain(1001, 'line_no')}"),
    ("order-by-1001", f"SELECT line_no FROM blame ORDER BY {_chain(1001, 'line_no')}"),
    ("order-by-alias-1001", f"SELECT {_chain(1001, 'line_no')} AS c FROM blame ORDER BY c"),
    ("distinct-1001", f"SELECT DISTINCT {_chain(1001, 'line_no')} FROM blame"),
    ("aggregate-argument-1000", f"SELECT max({_chain(1000, 'line_no')}) FROM blame"),
    ("abs-argument-1000", f"SELECT abs({_chain(1000)}) FROM blame"),
    ("select-in-one-999", f"SELECT line_no{' IN (1)' * 999} FROM blame"),
    ("select-is-not-null-1000", f"SELECT line_no{' IS NOT NULL' * 1000} FROM blame"),
    ("chain-is-null-1000", f"SELECT ({_chain(1000, 'line_no')}) IS NULL FROM blame"),
    ("in-list-item-constant-chain-999", f"SELECT line_no IN ({_chain(999)}) FROM blame"),
    ("between-high-bound-1001", f"SELECT line_no BETWEEN 0 AND ({_chain(1001)}) FROM blame"),
    ("where-20000-terms", f"SELECT path FROM blame WHERE {_chain(20_000, _UTILS, 'AND')}"),
    ("select-concat-1001", f"SELECT {_chain(1001, chr(39) + 'a' + chr(39), '||')} FROM blame"),
    ("select-and-1001", f"SELECT {_chain(1001, 'line_no', 'AND')} FROM blame"),
    ("where-plus-1000", f"SELECT path FROM blame WHERE {_chain(1000, 'line_no')} > 2"),
    ("select-product-terms-1000", f"SELECT {_chain(1000, 'line_no * 2')} FROM blame"),
    ("chain-in-one-1000", f"SELECT ({_chain(1000, 'line_no')}) IN (999) FROM blame"),
    ("chain-between-1000", f"SELECT ({_chain(1000, 'line_no')}) BETWEEN 999 AND 1998 FROM blame"),
    ("chain-like-1000", f"SELECT ({_chain(1000, 'line_no')}) LIKE '99%' FROM blame"),
]


@pytest.mark.parametrize("query", [pytest.param(q, id=name) for name, q in _DEEP_REJECTED])
def test_too_deep_expression_is_rejected_by_both(tiny_repo, query):
    _assert_both_reject_depth(tiny_repo, query)


def test_abs_of_a_999_term_chain_is_within_the_limit(tiny_repo):
    """The accepted half of the `abs(` boundary pair: SQLite answers it,
    and historian gets past the height check and fails at binding, since
    no scalar function is implemented (#183: as an unsupported built-in,
    not `no such function`) - not with the depth error."""
    query = f"SELECT abs({_chain(999)}) FROM blame"
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    try:
        assert conn.execute(query).fetchall() == [(999,)] * 3
    finally:
        conn.close()
    with pytest.raises(BindError, match=r"^abs\(\) is a SQLite built-in function that historian does not implement"):
        run_historian(query, tiny_repo)


def _deep_pushdown_run(query: str, repo):
    """Run *query* through the whole pipeline with a `blame` factory
    that keeps its `BlameScan`; return (rows, the tree, the scan)."""
    from historian.exec.operators import Filter, Scan, child_of
    from historian.plan.optimizer import optimize
    from historian.plan.planner import plan

    built: list[BlameScan] = []

    def factory(r):
        source = BlameScan(r)
        built.append(source)
        return source

    tree = optimize(plan(bind(parse(tokenize(query)), catalog=SCHEMAS), repo, tables={"blame": factory}))
    rows = list(tree.rows())
    node = tree
    while not isinstance(node, Scan):
        parent = node
        node = child_of(node)
    assert isinstance(parent, Filter), "the Filter above the Scan is never removed"
    return rows, node, built[0]


@pytest.mark.parametrize("pushable_first", [True, False], ids=["pushable-first", "pushable-last"])
def test_deep_where_chain_pushes_the_path_term_and_keeps_the_filter(tiny_repo, pushable_first):
    """A 999-term `WHERE` chain with one pushable `path = ...` term,
    first or last: the planner splits it and the optimizer negotiates
    999 terms without `RecursionError`, exactly one term is pushed, only
    that path is blamed, the `Filter` stays, and the rows equal both
    SQLite's and those of the same chain with the path term made
    unpushable (`path || '' = ...`)."""
    rest = _chain(998, "line_no > 0", "AND")
    if pushable_first:
        query = f"SELECT path, line_no FROM blame WHERE {_UTILS} AND {rest}"
    else:
        query = f"SELECT path, line_no FROM blame WHERE {rest} AND {_UTILS}"
    unpushable = f"SELECT path, line_no FROM blame WHERE {rest} AND path || '' = 'src/utils.py'"

    rows, scan_op, source = _deep_pushdown_run(query, tiny_repo)
    assert len(scan_op.pushed()) == 1
    assert source.blamed_paths == ["src/utils.py"]

    reference_rows, reference_scan, reference_source = _deep_pushdown_run(unpushable, tiny_repo)
    assert len(reference_scan.pushed()) == 0
    assert reference_source.blamed_paths == ["feature/thing.py", "src/utils.py"]

    assert rows
    assert_rows_match(reference_rows, rows)
    _assert_differential(tiny_repo, query)
    _assert_differential(tiny_repo, unpushable)


# --- Unary minus and the sign of zero (issue #110) ----------------------
#
# SQLite negates a computed value as `0 - x`, so `-(line_no * 0.0)` is
# `+0.0`, and folds only a REAL literal directly under `-` (through any
# parentheses, which are not a node) to a negative literal, so `-(0.0)`
# is `-0.0`. Historian used to flip the sign bit for every REAL, and the
# harness's old `==` comparison could not see the difference. Every
# REAL below was checked with `tests/oracle.py` (the oracle)
# by `float.hex()`; the pinned cases fail loudly if the oracle drifts
# (#117).
#
# On `awkward`, `line_no` runs 1,1,1,1,1,2,2,3,3,4,5,6, so `(line_no-3)
# * 0.0` is seven `-0.0` and five `+0.0` - the mixed-sign column the
# harness's exact multiset tie-break has to line up.


def _assert_differential_pinned_rows(repo, query: str, expected_rows) -> None:
    """`_assert_differential`, plus SQLite's own full answer pinned in
    order, each cell by type and a REAL by `float.hex()`."""
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    assert [tuple(type(cell) for cell in row) for row in sqlite_rows] == [
        tuple(type(cell) for cell in row) for row in expected_rows
    ]
    assert [tuple(_hex_or_value(cell) for cell in row) for row in sqlite_rows] == [
        tuple(_hex_or_value(cell) for cell in row) for row in expected_rows
    ]
    _, historian_rows = run_historian(query, repo)
    assert_rows_match(sqlite_rows, historian_rows)


def test_negated_computed_zero_is_positive_zero_on_every_row(awkward_repo):
    """The reviewer's case: every one of `awkward`'s 12 rows is
    `0x0.0p+0` in SQLite; historian gave `-0x0.0p+0`."""
    _assert_differential_pinned_rows(
        awkward_repo, "SELECT -(line_no * 0.0) FROM blame", [(0.0,)] * 12
    )


@pytest.mark.parametrize(
    "expr,expected",
    [
        # Computed or text-derived REAL: `0 - x`, so `+0.0`.
        ("-(0.0 * 1)", 0.0),
        ("-(0.0 / 1)", 0.0),
        ("-(0.0 % 5)", 0.0),
        ("-(1 - 1.0)", 0.0),
        ("-(-0.0 + 0)", 0.0),
        # Unary plus does not stop the literal fold on the pinned oracle:
        # `-(+0.0)` is `-0.0`. The earlier expectation (`0.0`, "unary plus
        # is its own node") was a SQLite 3.45.1 artefact (#117).
        ("-(+0.0)", -0.0),
        ("-'0.0'", 0.0),
        ("-'0.0abc'", 0.0),
        ("-'1e-400'", 0.0),
        ("-'-0.0'", 0.0),
        ("-(-0.0)", 0.0),
        ("-(-(-0.0))", 0.0),
        # A REAL literal directly under `-`: folded, so `-0.0`.
        ("-(0.0)", -0.0),
        ("-((0.0))", -0.0),
        ("-0.0", -0.0),
        # Non-zero and infinite values: `0 - x` is exactly `-x`.
        ("-(1.5 * 1)", -1.5),
        ("-('1e400' + 0)", -math.inf),
        ("-(-('1e400' + 0))", math.inf),
        # TEXT that scans to INTEGER stays INTEGER.
        ("-'0'", 0),
        ("-(0)", 0),
    ],
)
def test_unary_minus_zero_sign(tiny_repo, expr, expected):
    _assert_differential_pinned(tiny_repo, f"SELECT {expr} FROM blame LIMIT 1", expected)


@pytest.mark.parametrize(
    "expr",
    ["-(line_no * 0.0)", "-(0.0)", "-'0.0'", "-(+0.0)", "-0.0"],
)
def test_unary_minus_zero_sign_on_every_row(awkward_repo, expr):
    _assert_differential(awkward_repo, f"SELECT line_no, {expr} FROM blame")


def test_mixed_sign_zero_column(awkward_repo):
    _assert_differential_pinned_rows(
        awkward_repo,
        "SELECT (line_no-3)*0.0 FROM blame ORDER BY line_no, path",
        [(-0.0,)] * 7 + [(0.0,)] * 5,
    )
    _assert_differential(awkward_repo, "SELECT (line_no-3)*0.0 FROM blame")


def test_mixed_sign_zero_column_order_by(awkward_repo):
    """`0.0` and `-0.0` tie under `ORDER BY`, so all 12 rows form one
    group, compared as an exact multiset."""
    query = "SELECT (line_no-3)*0.0 FROM blame ORDER BY (line_no-3)*0.0"
    conn = load_unfiltered(BlameScan, awkward_repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    _, historian_rows = run_historian(query, awkward_repo)
    assert len(sqlite_rows) == 12
    assert_rows_match(sqlite_rows, historian_rows, ordered=True, key_positions=(0,))


@pytest.mark.parametrize(
    "query,expected_rows",
    [
        # DISTINCT keeps the first of the equal zeros it meets; both
        # engines scan line 1 (a `-0.0`) first.
        ("SELECT DISTINCT (line_no-3)*0.0 FROM blame", [(-0.0,)]),
        ("SELECT min((line_no-3)*0.0), max((line_no-3)*0.0) FROM blame", [(-0.0, -0.0)]),
        ("SELECT count(DISTINCT (line_no-3)*0.0) FROM blame", [(1,)]),
        ("SELECT sum((line_no-3)*0.0) FROM blame", [(0.0,)]),
        ("SELECT -(line_no * 0.0) FROM blame WHERE line_no < 0", []),
        ("SELECT sum(-(line_no * 0.0)) FROM blame WHERE line_no < 0", [(None,)]),
    ],
)
def test_mixed_sign_zero_aggregates_and_distinct(awkward_repo, query, expected_rows):
    _assert_differential_pinned_rows(awkward_repo, query, expected_rows)


def test_mixed_sign_zero_where_equals_zero(awkward_repo):
    """`-0.0 = 0` is true, so every row passes; the selected zeros keep
    their own signs."""
    _assert_differential(
        awkward_repo, "SELECT line_no, (line_no-3)*0.0 FROM blame WHERE (line_no-3)*0.0 = 0"
    )


@pytest.mark.parametrize(
    "where",
    ["line_no = 2", "path = 'src/utils.py'"],
)
def test_negated_computed_zero_under_a_pushable_predicate(tiny_repo, where):
    """The negated zero is in the SELECT list and never itself pushed;
    the rows still match the unfiltered SQLite load."""
    query = f"SELECT -(line_no * 0.0) FROM blame WHERE {where}"
    conn = load_unfiltered(BlameScan, tiny_repo, BLAME_SCHEMA, "blame")
    try:
        assert conn.execute(query).fetchall()
    finally:
        conn.close()
    _assert_differential(tiny_repo, query)


# --- Bare `line_no` compares, sorts and aggregates as a number (issue
# #109) -----------------------------------------------------------------
#
# `tiny`'s largest `line_no` is 2 and `awkward`'s is 6, so on those
# fixtures every comparison of a bare `line_no` agrees whether it is
# done as a number or as text. `numeric_repo` (tests/fixtures/build.py)
# has 135 blame rows: `long.txt` lines 1-120 (10-99 by Bo, the rest by
# Ana), `mid.txt` 1-12 and `short.txt` 1-3 (both Ana's), so one-, two-
# and three-digit values sit side by side and text order disagrees with
# numeric order on every query below.
#
# Each case pins SQLite's own answer outright as well as diffing
# historian against it, so a case cannot pass by both sides being
# wrong the same way. Every expected value was confirmed with
# `uv run python tests/oracle.py` over the real `blame` rows (the oracle);
# the comment on each case names the text-order answer
# it rules out where that differs.


def _assert_numeric_case(repo, query: str, expected_rows, *, key_positions=None) -> None:
    """`_assert_differential` (or `_order` when *key_positions* is
    given, for a query with `ORDER BY`), plus SQLite's full answer
    pinned - as a sorted multiset when unordered, in order when
    ordered - with each cell's Python type checked too."""
    conn = load_unfiltered(BlameScan, repo, BLAME_SCHEMA, "blame")
    try:
        sqlite_rows = conn.execute(query).fetchall()
    finally:
        conn.close()
    if key_positions is None:
        got, want = sorted(sqlite_rows, key=repr), sorted(expected_rows, key=repr)
    else:
        got, want = list(sqlite_rows), list(expected_rows)
    assert [tuple(type(c) for c in row) for row in got] == [tuple(type(c) for c in row) for row in want]
    assert got == want
    _, historian_rows = run_historian(query, repo)
    if key_positions is None:
        assert_rows_match(sqlite_rows, historian_rows)
    else:
        assert_rows_match(sqlite_rows, historian_rows, ordered=True, key_positions=key_positions)


@pytest.mark.parametrize(
    "query,expected_rows",
    [
        # Text order: 10 rows ('9' and '9x').
        ("SELECT count(*) FROM blame WHERE line_no > 9", [(114,)]),
        # INTEGER column affinity converts the text literal to 9.
        ("SELECT count(*) FROM blame WHERE line_no > '9'", [(114,)]),
        # Text order: only '1' sorts below '10', so 3 rows.
        ("SELECT count(*) FROM blame WHERE line_no < 10", [(21,)]),
        ("SELECT path, count(*) FROM blame WHERE line_no >= 10 GROUP BY path", [("long.txt", 111), ("mid.txt", 3)]),
        # Text order: nothing is both >= '9' and <= '11', so 0.
        ("SELECT count(*) FROM blame WHERE line_no BETWEEN 9 AND 11", [(6,)]),
        ("SELECT count(*) FROM blame WHERE line_no IN (10, 11)", [(4,)]),
        # Text order: max '99', min '1'.
        ("SELECT max(line_no), min(line_no) FROM blame", [(120, 1)]),
        # The shape #99 found, over a bare column: as text, '12' and '3'
        # are both above '100' too, so all three paths come back.
        ("SELECT path, max(line_no) FROM blame GROUP BY path HAVING max(line_no) > 100", [("long.txt", 120)]),
    ],
)
def test_numeric_bare_line_no_compares_and_aggregates_as_a_number(numeric_repo, query, expected_rows):
    _assert_numeric_case(numeric_repo, query, expected_rows)


# Nothing matches: four different answers to "no rows got through",
# each its own case. A scalar aggregate over zero rows is still one row.


def test_numeric_no_rows_count_is_one_zero_row(numeric_repo):
    _assert_numeric_case(numeric_repo, "SELECT count(*) FROM blame WHERE line_no > 120", [(0,)])


def test_numeric_no_rows_max_is_one_null_row(numeric_repo):
    _assert_numeric_case(numeric_repo, "SELECT max(line_no) FROM blame WHERE line_no > 120", [(None,)])


def test_numeric_no_rows_plain_select_is_empty(numeric_repo):
    _assert_numeric_case(numeric_repo, "SELECT path FROM blame WHERE line_no > 120", [])


def test_numeric_no_rows_grouped_aggregate_is_empty(numeric_repo):
    _assert_numeric_case(numeric_repo, "SELECT path, count(*) FROM blame WHERE line_no > 120 GROUP BY path", [])


def test_numeric_order_by_line_no_desc_limit(numeric_repo):
    """Text order: '99', '98', '97'."""
    _assert_numeric_case(
        numeric_repo,
        "SELECT line_no FROM blame ORDER BY line_no DESC LIMIT 3",
        [(120,), (119,), (118,)],
        key_positions=(0,),
    )


def test_numeric_order_by_line_no_ascending_within_one_file(numeric_repo):
    """Text order puts 10, 11, 12 before 2."""
    _assert_numeric_case(
        numeric_repo,
        "SELECT line_no FROM blame WHERE path = 'mid.txt' ORDER BY line_no",
        [(n,) for n in range(1, 13)],
        key_positions=(0,),
    )


def test_numeric_order_by_max_per_path_desc(numeric_repo):
    """Sorting the maxima as text gives `short.txt` ('3') first; taking
    the maxima as text ('99', '9', '3') keeps this order, which is why
    the per-author case below exists too."""
    _assert_numeric_case(
        numeric_repo,
        "SELECT path, max(line_no) FROM blame GROUP BY path ORDER BY max(line_no) DESC",
        [("long.txt", 120), ("mid.txt", 12), ("short.txt", 3)],
        key_positions=(1,),
    )


def test_numeric_order_by_max_per_author_desc(numeric_repo):
    """Text order flips them: sorted as text, Bo's 99 is above Ana's
    120; taken as text, Ana's max is '9' and Bo's '99'."""
    _assert_numeric_case(
        numeric_repo,
        "SELECT author_name, max(line_no) FROM blame GROUP BY author_name ORDER BY max(line_no) DESC",
        [("Ana", 120), ("Bo", 99)],
        key_positions=(1,),
    )


def test_numeric_pushed_path_beside_a_filtered_line_no(numeric_repo):
    """`path` pushes down to `long.txt`; `line_no > 99` stays in the
    Filter. How much was blamed is tests/pushdown's concern."""
    _assert_numeric_case(
        numeric_repo, "SELECT count(*) FROM blame WHERE path = 'long.txt' AND line_no > 99", [(21,)]
    )


def test_numeric_or_of_path_and_line_no_cannot_push_down(numeric_repo):
    """12 rows from `mid.txt` plus 21 from `long.txt`."""
    _assert_numeric_case(
        numeric_repo, "SELECT count(*) FROM blame WHERE path = 'mid.txt' OR line_no > 99", [(33,)]
    )


# --- Grouping keys over mixed INTEGER/REAL values (issue #113) ----------
#
# `GROUP BY`, `SELECT DISTINCT` and `count/sum/avg(DISTINCT x)` key on
# `values.group_key`. `blame` has no column mixing storage classes and
# historian has no `CASE` or `CAST`, so these expressions use integer
# overflow to make the *same number* come out as an INTEGER on some
# rows and a REAL on others (SQLite turns an overflowing `int * int`
# into a REAL, and so does historian):
#
# - `_MIXED_INT_FIRST` is `2**62` on every row: an INTEGER on line 1,
#   a REAL (`2**63` overflowed, minus `2**62`) on every later line.
# - `_MIXED_REAL_FIRST` is `1` on every row: a REAL on lines 1-5, an
#   INTEGER only on line 6 - so the first value seen is a REAL.
# - `_INT64_MAX_SPLIT` is `2**63 - 1` (INTEGER) on line 1 and
#   `float(2**63 - 1)` - which is `2**63.0`, not equal - on later lines.
# - `_SHIFTED` merges line 1's INTEGER `1` with line 2's REAL `1.0`,
#   and leaves every later line its own REAL group.
#
# Each expected answer is SQLite's own, pinned by type and `float.hex()`
# (`_assert_differential_pinned_rows`); multi-group rows are in SQLite's
# output order, and historian's are compared as a multiset.
# Text-vs-number in *one* column cannot be built without `CASE`/`CAST`;
# `line_no || ''` beside `line_no` covers numeric-looking TEXT as its
# own key column, and `tests/test_operators.py` covers `[1, '1']` in
# one column.

_MIXED_INT_FIRST = "line_no * 4611686018427387904 - (line_no - 1) * 4611686018427387904"
_MIXED_REAL_FIRST = "(7 - line_no) * 4611686018427387904 / 4611686018427387904 - (6 - line_no)"
_INT64_MAX_SPLIT = "line_no * 9223372036854775807 / line_no"
_SHIFTED = "line_no * 4611686018427387904 / 4611686018427387904 - (line_no > 1)"


@pytest.mark.parametrize(
    "query,expected_rows",
    [
        (f"SELECT DISTINCT {_MIXED_INT_FIRST} FROM blame", [(4611686018427387904,)]),
        (f"SELECT {_MIXED_INT_FIRST} AS k, count(*) FROM blame GROUP BY k", [(4611686018427387904, 12)]),
        (f"SELECT DISTINCT {_MIXED_REAL_FIRST} FROM blame", [(1.0,)]),
        (f"SELECT {_MIXED_REAL_FIRST} AS k, count(*) FROM blame GROUP BY k", [(1.0, 12)]),
        (
            f"SELECT count(DISTINCT {_MIXED_REAL_FIRST}), sum(DISTINCT {_MIXED_REAL_FIRST}), "
            f"avg(DISTINCT {_MIXED_REAL_FIRST}) FROM blame",
            [(1, 1.0, 1.0)],
        ),
        (
            f"SELECT DISTINCT {_INT64_MAX_SPLIT} FROM blame",
            [(9223372036854775807,), (9.223372036854776e18,)],
        ),
        (
            f"SELECT {_INT64_MAX_SPLIT} AS k, count(*) FROM blame GROUP BY k",
            [(9223372036854775807, 5), (9.223372036854776e18, 7)],
        ),
        (
            f"SELECT count(DISTINCT {_MIXED_INT_FIRST}), count(DISTINCT {_INT64_MAX_SPLIT}), "
            f"sum(DISTINCT {_MIXED_INT_FIRST}), sum(DISTINCT {_INT64_MAX_SPLIT}), "
            f"avg(DISTINCT {_INT64_MAX_SPLIT}) FROM blame",
            [(1, 2, 4611686018427387904, 1.8446744073709552e19, 9.223372036854776e18)],
        ),
        (
            f"SELECT {_SHIFTED} AS k, count(*) FROM blame GROUP BY k",
            [(1, 7), (2.0, 2), (3.0, 1), (4.0, 1), (5.0, 1)],
        ),
        (f"SELECT count(DISTINCT {_SHIFTED}), sum(DISTINCT {_SHIFTED}) FROM blame", [(5, 15.0)]),
        (
            "SELECT line_no || '' AS t, line_no, count(*) FROM blame GROUP BY t, line_no",
            [("1", 1, 5), ("2", 2, 2), ("3", 3, 2), ("4", 4, 1), ("5", 5, 1), ("6", 6, 1)],
        ),
        (
            "SELECT count(DISTINCT line_no || ''), count(DISTINCT line_no), "
            "count(DISTINCT line_no * 1.0) FROM blame",
            [(6, 6, 6)],
        ),
    ],
)
def test_group_key_over_mixed_integer_and_real(awkward_repo, query, expected_rows):
    _assert_differential_pinned_rows(awkward_repo, query, expected_rows)


def test_group_key_mixed_int_first_on_tiny(tiny_repo):
    _assert_differential_pinned_rows(
        tiny_repo,
        f"SELECT {_MIXED_INT_FIRST} AS k, count(*) FROM blame GROUP BY k",
        [(4611686018427387904, 3)],
    )


# --- Issue #136: numeric-text whitespace includes \v -------------------
#
# SQLite skips exactly space, \t, \n, \v, \f, \r before (and, for
# whole-string affinity conversion, after) a number; `\x1c`-`\x1f`,
# `\x85`, `\xa0` and Unicode spaces are not skipped. Quoted literals
# only: historian has no bound parameters. The Python `\v` escape in
# the SQL string is a real vertical tab inside the quoted literal.


@pytest.mark.parametrize(
    "query",
    [
        "SELECT '\v12' + 0 FROM blame",
        "SELECT '\v12' % 5 FROM blame",
        "SELECT -'\v12' FROM blame",
        "SELECT sum('\v12'), avg('12\v') FROM blame",
        "SELECT '\v12\v' + 0, '12\v' + 0, '\v' + 0, '\v-\v5' + 0 FROM blame",
        "SELECT '\v1e2\v' + 0, '\v+7' + 0, '\v.5' + 0, '\v0x10' + 0, '1\v2' + 0 FROM blame",
        "SELECT '\x1c12' + 0, '\xa012' + 0, '\x851' % 5 FROM blame",
        "SELECT line_no FROM blame WHERE '\v1'",
        "SELECT line_no FROM blame WHERE '\x1c1'",
    ],
)
def test_numeric_text_whitespace_in_arithmetic(tiny_repo, query):
    _assert_differential(tiny_repo, query)


@pytest.mark.parametrize(
    "where,expected",
    [
        ("line_no = '\v2'", [(2,)]),
        ("line_no = '2\v'", [(2,)]),
        ("line_no = '\v2\v'", [(2,)]),
        ("line_no < '\v2\v'", [(1,), (1,)]),
        ("line_no IN ('\v2')", [(2,)]),
        ("line_no BETWEEN '\v2' AND '\v4'", [(2,)]),
        ("'\v2' = line_no", [(2,)]),
        ("'2\v' = line_no", [(2,)]),
        ("line_no = '\x1c2'", []),
        ("line_no = '2\x1c'", []),
        ("line_no = '\xa02'", []),
    ],
)
def test_numeric_text_whitespace_in_column_affinity(tiny_repo, where, expected):
    """`line_no` is INTEGER (`tiny_repo` holds line numbers 1, 1, 2),
    so the text operand converts only if the whole string, minus the
    six whitespace characters, is a number. SQLite's own answer is
    pinned, so an empty result cannot pass by accident; the `\\x1c`
    and `\\xa0` controls match no row in either engine."""
    _assert_differential_pinned_rows(
        tiny_repo, f"SELECT line_no FROM blame WHERE {where}", expected
    )
