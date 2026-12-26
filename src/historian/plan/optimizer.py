"""Pushdown negotiation: the optimizer stage of the pipeline
(`_docs/spec.md` §3 - "optimizer  operator tree, with predicates
pushed into scans"). Issue #121.

`optimize(tree)` takes the tree `plan()` built and performs spec §3's
"Pushdown negotiation", its four steps and nothing else:

1. Split the `WHERE` predicate - the `Filter` directly above the
   `Scan`, when it is negotiable - on top-level `AND` into conjunctive
   terms, left to right (`split_conjuncts`, `sql/walk.py`). `OR` is
   never split; `NOT (x AND y)` is one term too, since its `And` is not
   at the top. The `Filter` of `HAVING` terms that moved below the
   aggregate (#141) is marked not negotiable (`Filter.negotiable()`)
   and is never split or offered, even when there is no `WHERE` and it
   sits directly above the `Scan` (#141; offering them under the same
  rule is #194).
2. Offer each term to the scan, in that order, by calling
   `source.accepts(term)` - unless `source.capabilities()` is empty,
   in which case nothing is offered at all, and unless a term before it
   can raise (#172): a scan that drops rows for a pushed term takes
   them away from every term before it, and SQLite runs those terms on
   every row first, so `ERR AND path LIKE 'zzz%'` must still raise. The
   terms offered are the longest prefix of the `WHERE` terms in which
   no non-constant term `can_raise` (`sql/walk.py`); a constant term
   never counts, the `ConstantGuard` decides it before any row.
3. Record the accepted terms, in offered order, on the `Scan`
   (`Scan.set_pushed`), which passes them to `source.scan(pushed=...)`.
4. Leave the `Filter` in place, unchanged, with every term still in
   it. This module never builds, replaces or removes a `Filter`; the
   predicate object it reads is the one it leaves (spec §2,
   `_docs/decisions.md` 2026-08-24).

A term is the bound AST subexpression itself (`exec/operators.py`'s
`Predicate = Expr`), so a scan recognises what it can use with the
same explicit `isinstance` checks the evaluator uses, and pushed terms
carry `BoundColumnRef` offsets into the scan's own schema. The `WHERE`
read here is the one `plan()` built, after constant propagation
(#142): a term in which a column became a constant holds a
`FixedColumnRef` in its place and is offered as it is, so the terms
offered and pushed are the very objects the `Filter` evaluates.

The step is separate from `plan()` on purpose: `cli.py` calls it
between planning and execution, `--no-pushdown` (#43) is "do not call
it", and `--explain`/`--stats` (#42) read the outcome back from
`Scan.pushed()` and the scan's own records. It rewrites the one `Scan`
in place and returns the same root: there is still one operator tree
(spec §3, "One plan representation, not two"). Row order cannot
change - only what `Scan` hands its source does, and the `Filter`
above it is the same single in-order pass either way.

Plain Python: no git, no I/O. Explicit `isinstance` checks and loops,
no dispatch tables (AGENTS.md), so it ports to Rust as a `match`.
"""

from __future__ import annotations

from historian.exec.operators import Filter, Operator, Predicate, Scan, child_of
from historian.sql.walk import can_raise, is_constant_term, split_conjuncts

# `split_conjuncts` lives in `sql/walk.py` (#141), shared with the
# planner's `HAVING` split, and is re-exported here.
__all__ = ["optimize", "split_conjuncts"]


def optimize(tree: Operator) -> Operator:
    """Negotiate pushdown for *tree*'s one `Scan`; return *tree*.

    Walks the operator chain down to its `Scan`. If the operator
    directly above that `Scan` is a negotiable `Filter` - the `WHERE`
    filter `plan()` puts there - and the scan declares at least one
    capability, each of that filter's conjunctive terms is offered to
    the scan's source in order, and the accepted ones become the
    `Scan`'s pushed terms. Otherwise (no `WHERE`, a scan that can push
    nothing, or only the `Filter` of moved `HAVING` terms above the
    scan) the `Scan` is left pushing nothing.

    The terms offered are the longest prefix with no term that can
    raise (#172): the loop sets one flag at the first non-constant term
    for which `can_raise` is true, and offers that term and every later
    one to nobody, so `accepts()` is not called for them. A term that can
    raise is never offered, even to a scan that would accept it.

    A `Filter` anywhere else is never negotiated: `HAVING`, above
    `Aggregate`, ranges over aggregate output rows, and the moved
    `HAVING` terms (#141), above the `WHERE` `Filter` or marked not
    negotiable when directly above the `Scan`, are not offered
    (#194 will offer them under the same rule).
    """
    parent: Operator | None = None
    node: Operator = tree
    while not isinstance(node, Scan):
        child = child_of(node)
        if child is None:
            raise AssertionError(f"plan/optimizer.py: {type(node).__name__} has no child and is not a Scan")
        parent = node
        node = child
    scan = node

    # Negotiation always starts from nothing pushed, so running this
    # twice over one tree gives the same result as running it once.
    scan.set_pushed(())
    if not isinstance(parent, Filter) or not parent.negotiable():
        return tree
    source = scan.source()
    if not source.capabilities():
        return tree

    accepted: list[Predicate] = []
    raiser_seen = False
    for term in split_conjuncts(parent.predicate()):
        if not raiser_seen and not is_constant_term(term) and can_raise(term):
            raiser_seen = True
        if raiser_seen:
            continue
        if source.accepts(term):
            accepted.append(term)
    scan.set_pushed(accepted)
    return tree
