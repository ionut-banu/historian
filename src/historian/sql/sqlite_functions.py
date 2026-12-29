"""The table of SQLite's built-in functions (issue #183, spec §3
"Errors").

Every function name the pinned SQLite lists in `PRAGMA function_list`,
with the argument counts each accepts and what a call is: a scalar, an
aggregate, or a window-only function (one SQLite will not run without
`OVER`). `max` and `min` are both, by count: one argument is the
aggregate, two or more the scalar. The binder asks `classify(name,
count)` to tell an unknown name, a wrong argument count, an aggregate,
a window-only function and a scalar apart; whether historian
*implements* a function is the binder's own list, not this table's.

The rows are data copied from the oracle, not typed in and not computed
at import. `tests/differential/test_sqlite_functions.py` rebuilds them
from the live oracle and fails on any difference, and on a SQLite whose
version is not `SQLITE_VERSION`. To regenerate the block below, from the
repository root:

    uv run python -m tests.differential.sqlite_functions_probe --write

(without `--write` it prints the block). The probe runs each name with
0 to 9 arguments and with 50 and records what SQLite says; `narg` is
kept as the registered values for reference only, because `type` and
negative `narg`s of `PRAGMA function_list` do not say what is accepted
(`_docs/decisions.md`, 2026-12-29).

Names compare ASCII case-insensitively, as SQLite's do (`ascii_fold`'s
rule, applied here directly so the module imports nothing). `f(*)` is
`f()` to SQLite - `*` is no argument - so the caller passes 0 for it.

Standard library only and imports nothing from `historian`, like
`ascii.py`: the binder and `sql/walk.py` both import it. Plain tuples
and one lookup loop, no dispatch, so it ports to Rust as a table and a
function.
"""

from __future__ import annotations

from typing import NamedTuple

__all__ = [
    "AGGREGATE",
    "FUNCTIONS",
    "NO_SUCH_FUNCTION",
    "SCALAR",
    "SQLITE_VERSION",
    "WINDOW",
    "WRONG_COUNT",
    "CountForm",
    "FunctionRow",
    "classify",
]

#: What an accepted call is.
SCALAR = 0
AGGREGATE = 1
WINDOW = 2

#: What `classify` says besides the three kinds above.
NO_SUCH_FUNCTION = 3
WRONG_COUNT = 4


class CountForm(NamedTuple):
    """One run of accepted argument counts and what a call with one of
    them is: `min_args` to `max_args` inclusive, `max_args` -1 for "or
    more"."""

    min_args: int
    max_args: int
    kind: int


class FunctionRow(NamedTuple):
    """One function name, lower case as SQLite lists it: the `narg`
    values it is registered with, and the runs of counts it accepts."""

    name: str
    narg: tuple[int, ...]
    forms: tuple[CountForm, ...]


def _fold(name: str) -> str:
    """ASCII-only lower case: `ascii.ascii_fold`'s rule, restated so
    this module imports nothing."""
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in name)


# BEGIN GENERATED (uv run python -m tests.differential.sqlite_functions_probe --write)
SQLITE_VERSION = "3.50.4"

FUNCTIONS: tuple[FunctionRow, ...] = (
    FunctionRow("->", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("->>", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("abs", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("acos", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("acosh", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("asin", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("asinh", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("atan", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("atan2", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("atanh", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("avg", (1,), (CountForm(1, 1, AGGREGATE),)),
    FunctionRow("bm25", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("ceil", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("ceiling", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("changes", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("char", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("coalesce", (-4,), (CountForm(2, -1, SCALAR),)),
    FunctionRow("concat", (-3,), (CountForm(1, -1, SCALAR),)),
    FunctionRow("concat_ws", (-4,), (CountForm(2, -1, SCALAR),)),
    FunctionRow("cos", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("cosh", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("count", (0, 1), (CountForm(0, 1, AGGREGATE),)),
    FunctionRow("cume_dist", (0,), (CountForm(0, 0, WINDOW),)),
    FunctionRow("current_date", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("current_time", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("current_timestamp", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("date", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("datetime", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("degrees", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("dense_rank", (0,), (CountForm(0, 0, WINDOW),)),
    FunctionRow("exp", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("first_value", (1,), (CountForm(1, 1, WINDOW),)),
    FunctionRow("floor", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("format", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("fts3_tokenizer", (1, 2), (CountForm(1, 1, SCALAR), CountForm(2, 2, SCALAR))),
    FunctionRow("fts5", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("fts5_get_locale", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("fts5_insttoken", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("fts5_locale", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("fts5_source_id", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("geopoly_area", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("geopoly_bbox", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("geopoly_blob", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("geopoly_ccw", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("geopoly_contains_point", (3,), (CountForm(3, 3, SCALAR),)),
    FunctionRow("geopoly_debug", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("geopoly_group_bbox", (1,), (CountForm(1, 1, AGGREGATE),)),
    FunctionRow("geopoly_json", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("geopoly_overlap", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("geopoly_regular", (4,), (CountForm(4, 4, SCALAR),)),
    FunctionRow("geopoly_svg", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("geopoly_within", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("geopoly_xform", (7,), (CountForm(7, 7, SCALAR),)),
    FunctionRow("glob", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("group_concat", (1, 2), (CountForm(1, 2, AGGREGATE),)),
    FunctionRow("hex", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("highlight", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("if", (-4,), (CountForm(2, -1, SCALAR),)),
    FunctionRow("ifnull", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("iif", (-4,), (CountForm(2, -1, SCALAR),)),
    FunctionRow("instr", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("json", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("json_array", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("json_array_length", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("json_error_position", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("json_extract", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("json_group_array", (1,), (CountForm(1, 1, AGGREGATE),)),
    FunctionRow("json_group_object", (2,), (CountForm(2, 2, AGGREGATE),)),
    FunctionRow("json_insert", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("json_object", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("json_patch", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("json_pretty", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("json_quote", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("json_remove", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("json_replace", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("json_set", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("json_type", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("json_valid", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("jsonb", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("jsonb_array", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("jsonb_extract", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("jsonb_group_array", (1,), (CountForm(1, 1, AGGREGATE),)),
    FunctionRow("jsonb_group_object", (2,), (CountForm(2, 2, AGGREGATE),)),
    FunctionRow("jsonb_insert", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("jsonb_object", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("jsonb_patch", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("jsonb_remove", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("jsonb_replace", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("jsonb_set", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("julianday", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("lag", (1, 2, 3), (CountForm(1, 3, WINDOW),)),
    FunctionRow("last_insert_rowid", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("last_value", (1,), (CountForm(1, 1, WINDOW),)),
    FunctionRow("lead", (1, 2, 3), (CountForm(1, 3, WINDOW),)),
    FunctionRow("length", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("like", (2, 3), (CountForm(2, 3, SCALAR),)),
    FunctionRow("likelihood", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("likely", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("ln", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("load_extension", (1, 2), (CountForm(1, 1, SCALAR), CountForm(2, 2, SCALAR))),
    FunctionRow("log", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("log10", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("log2", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("lower", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("ltrim", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("match", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("matchinfo", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("max", (-3, 1), (CountForm(1, 1, AGGREGATE), CountForm(2, -1, SCALAR))),
    FunctionRow("min", (-3, 1), (CountForm(1, 1, AGGREGATE), CountForm(2, -1, SCALAR))),
    FunctionRow("mod", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("nth_value", (2,), (CountForm(2, 2, WINDOW),)),
    FunctionRow("ntile", (1,), (CountForm(1, 1, WINDOW),)),
    FunctionRow("nullif", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("octet_length", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("offsets", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("optimize", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("percent_rank", (0,), (CountForm(0, 0, WINDOW),)),
    FunctionRow("pi", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("pow", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("power", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("printf", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("quote", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("radians", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("random", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("randomblob", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("rank", (0,), (CountForm(0, 0, WINDOW),)),
    FunctionRow("replace", (3,), (CountForm(3, 3, SCALAR),)),
    FunctionRow("round", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("row_number", (0,), (CountForm(0, 0, WINDOW),)),
    FunctionRow("rtreecheck", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("rtreedepth", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("rtreenode", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("rtrim", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("sign", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("sin", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("sinh", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("snippet", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("sqlite_compileoption_get", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("sqlite_compileoption_used", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("sqlite_log", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("sqlite_source_id", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("sqlite_version", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("sqrt", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("strftime", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("string_agg", (2,), (CountForm(2, 2, AGGREGATE),)),
    FunctionRow("substr", (2, 3), (CountForm(2, 3, SCALAR),)),
    FunctionRow("substring", (2, 3), (CountForm(2, 3, SCALAR),)),
    FunctionRow("subtype", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("sum", (1,), (CountForm(1, 1, AGGREGATE),)),
    FunctionRow("tan", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("tanh", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("time", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("timediff", (2,), (CountForm(2, 2, SCALAR),)),
    FunctionRow("total", (1,), (CountForm(1, 1, AGGREGATE),)),
    FunctionRow("total_changes", (0,), (CountForm(0, 0, SCALAR),)),
    FunctionRow("trim", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("trunc", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("typeof", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("unhex", (1, 2), (CountForm(1, 2, SCALAR),)),
    FunctionRow("unicode", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("unistr", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("unistr_quote", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("unixepoch", (-1,), (CountForm(0, -1, SCALAR),)),
    FunctionRow("unlikely", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("upper", (1,), (CountForm(1, 1, SCALAR),)),
    FunctionRow("zeroblob", (1,), (CountForm(1, 1, SCALAR),)),
)
# END GENERATED


def classify(name: str, count: int) -> int:
    """What the call `name(<count arguments>)` is to SQLite: `SCALAR`,
    `AGGREGATE` or `WINDOW` when the name is known and *count* is one it
    accepts, `WRONG_COUNT` when the name is known and it is not, else
    `NO_SUCH_FUNCTION`. `*` is count 0."""
    folded = _fold(name)
    for row in FUNCTIONS:
        if row.name != folded:
            continue
        for form in row.forms:
            if count >= form.min_args and (form.max_args < 0 or count <= form.max_args):
                return form.kind
        return WRONG_COUNT
    return NO_SUCH_FUNCTION
