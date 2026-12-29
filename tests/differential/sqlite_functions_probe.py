"""Rebuild the table of SQLite's built-in functions from the live oracle
(issue #183).

`historian.sql.sqlite_functions.FUNCTIONS` is data, not code: it is what
this module measures. Two consumers:

- `tests/differential/test_sqlite_functions.py` calls `probe_functions`
  and fails on any difference with the committed table.
- The command below rewrites the committed table. Nobody edits a row by
  hand.

    uv run python -m tests.differential.sqlite_functions_probe --write

(`--write` replaces the block between the `BEGIN GENERATED` and `END
GENERATED` markers of `src/historian/sql/sqlite_functions.py`; without
it the block is printed.) Run it from the repository root, with the
pinned Python (`uv run`), and commit the result with the new
`SQLITE_VERSION` it prints.

How a row is measured. `PRAGMA function_list` gives the names and the
`narg` each is registered with, but not what is accepted: `type` is `w`
for every aggregate and for the eleven window-only functions alike, and
the negative `narg`s do not say how many arguments are accepted. So
each name is run with 0 to 9 arguments and with `PROBE_LARGE`, in the
`WHERE` of a plain query over a table, `SELECT a FROM t WHERE "n"(a,
...)`, where SQLite says one of: `wrong number of arguments` (not
accepted), `misuse of aggregate function` (an aggregate),
`misuse of window function` (a window-only function), or nothing (a
scalar). The arity is checked before the misuse, so the answer tells the
count from the kind. A run of counts with one kind is one `CountForm`;
a run that reaches 9 and is still accepted at `PROBE_LARGE` has no upper
bound. `likelihood`'s extra prepare-time error (a constant second
argument, #204) says the count was accepted: a scalar.

`*` is not probed: SQLite passes `f(*)` with no arguments at all, and
`test_sqlite_functions.py` checks `"n"(*)` answers as `"n"()` for every
name.

`load_extension` and `fts3_tokenizer` are not run (they need
authorisation); their rows come from the registered `narg`.
"""

from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

from historian.sql.sqlite_functions import AGGREGATE, SCALAR, WINDOW, CountForm, FunctionRow

#: Argument counts probed one by one, and the count that tells "n or
#: more" from a fixed upper bound.
PROBE_COUNTS = tuple(range(10))
PROBE_LARGE = 50

#: Names the probe cannot run: calling them is refused by the
#: authorizer, not answered.
NOT_PROBED = ("load_extension", "fts3_tokenizer")

NOT_ACCEPTED = -1

MODULE_PATH = Path(__file__).resolve().parents[2] / "src" / "historian" / "sql" / "sqlite_functions.py"
BEGIN = "# BEGIN GENERATED"
END = "# END GENERATED"


def probe_call(conn: sqlite3.Connection, name: str, arguments: str) -> int:
    """The kind of the call `"name"(<arguments>)` in the `WHERE` of a
    plain query, or `NOT_ACCEPTED` for an argument list it does not
    accept."""
    try:
        conn.execute(f'SELECT a FROM t WHERE "{name}"({arguments})').fetchall()
    except sqlite3.Error as error:
        message = str(error)
        if message.startswith("wrong number of arguments"):
            return NOT_ACCEPTED
        if message.startswith("misuse of aggregate function"):
            return AGGREGATE
        if message.startswith("misuse of window function"):
            return WINDOW
        if message.startswith("second argument to likelihood()"):
            return SCALAR
        raise AssertionError(f"unclassified oracle answer for {name}({arguments}): {message}") from error
    return SCALAR


def _forms_from_probes(name: str, kinds: list[int], large: int) -> tuple[CountForm, ...]:
    """Turn the kind at each of `PROBE_COUNTS` (and at `PROBE_LARGE`)
    into runs of counts with one kind."""
    forms: list[CountForm] = []
    start = 0
    while start < len(kinds):
        kind = kinds[start]
        end = start
        while end + 1 < len(kinds) and kinds[end + 1] == kind:
            end += 1
        if kind != NOT_ACCEPTED:
            at_end = end == len(kinds) - 1
            if at_end and large != kind:
                raise AssertionError(f"{name}: accepted up to {end} arguments, not {PROBE_LARGE}")
            forms.append(CountForm(start, -1 if at_end else end, kind))
        elif end == len(kinds) - 1 and large != NOT_ACCEPTED:
            raise AssertionError(f"{name}: not accepted at {end} arguments, accepted at {PROBE_LARGE}")
        start = end + 1
    return tuple(forms)


def _registered_forms(narg: tuple[int, ...]) -> tuple[CountForm, ...]:
    return tuple(CountForm(n, n, SCALAR) for n in narg if n >= 0)


def probe_functions(conn: sqlite3.Connection | None = None) -> tuple[tuple[FunctionRow, ...], str]:
    """The table as the live oracle gives it, sorted by name, and the
    oracle's `sqlite_version()`."""
    if conn is None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t(a)")
    narg_of: dict[str, set[int]] = {}
    for name, narg in conn.execute("SELECT name, narg FROM pragma_function_list"):
        narg_of.setdefault(name, set()).add(narg)
    rows: list[FunctionRow] = []
    for name in sorted(narg_of):
        narg = tuple(sorted(narg_of[name]))
        if name in NOT_PROBED:
            rows.append(FunctionRow(name, narg, _registered_forms(narg)))
            continue
        kinds = [probe_call(conn, name, ", ".join(["a"] * count)) for count in PROBE_COUNTS]
        large = probe_call(conn, name, ", ".join(["a"] * PROBE_LARGE))
        rows.append(FunctionRow(name, narg, _forms_from_probes(name, kinds, large)))
    version = conn.execute("SELECT sqlite_version()").fetchone()[0]
    return tuple(rows), version


_KIND_NAMES = {SCALAR: "SCALAR", AGGREGATE: "AGGREGATE", WINDOW: "WINDOW"}


def render(rows: tuple[FunctionRow, ...], version: str) -> str:
    """The generated block, markers included."""
    lines = [
        f"{BEGIN} (uv run python -m tests.differential.sqlite_functions_probe --write)",
        f'SQLITE_VERSION = "{version}"',
        "",
        "FUNCTIONS: tuple[FunctionRow, ...] = (",
    ]
    for row in rows:
        forms = ", ".join(f"CountForm({f.min_args}, {f.max_args}, {_KIND_NAMES[f.kind]})" for f in row.forms)
        forms = forms + "," if len(row.forms) == 1 else forms
        narg = ", ".join(str(n) for n in row.narg)
        narg = narg + "," if len(row.narg) == 1 else narg
        lines.append(f'    FunctionRow("{row.name}", ({narg}), ({forms})),')
    lines.append(")")
    lines.append(END)
    return "\n".join(lines)


def write(block: str) -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    pattern = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.DOTALL)
    assert pattern.search(source), "no generated block in sqlite_functions.py"
    MODULE_PATH.write_text(pattern.sub(lambda _match: block, source, count=1), encoding="utf-8")


def main(argv: list[str]) -> int:
    rows, version = probe_functions()
    block = render(rows, version)
    if "--write" in argv:
        write(block)
    else:
        print(block)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
