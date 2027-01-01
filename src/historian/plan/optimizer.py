"""Pushdown negotiation: the optimizer stage of the pipeline
(`_docs/spec.md` §3 - "optimizer  operator tree, with predicates
pushed into scans"). Issue #121.

`optimize(tree)` takes the tree `plan()` built and performs spec §3's
"Pushdown negotiation", its four steps and nothing else:

1. Split the predicate of each negotiable `Filter` directly above the
   `Scan` - the `WHERE` `Filter`, then the `Filter` of `HAVING` terms
   that moved below the aggregate (#141, #194) - on top-level `AND`
   into conjunctive terms, left to right (`split_conjuncts`,
   `sql/walk.py`): one list, `WHERE` terms first, then the moved terms
   in `HAVING` order, which is the order SQLite runs them per row.
   `OR` is never split; `NOT (x AND y)` is one term too, since its
   `And` is not at the top. The `HAVING` `Filter` above the
   `Aggregate` is never offered.
2. Offer each term to the scan, in that order, by calling
   `source.accepts(term)` on the term with each foldable constant
   operand replaced by its text literal (`fold_constant_operands`,
   #199; the identical term when nothing folds) - unless `source.capabilities()` is empty,
   in which case nothing is offered at all, and unless a term before it
   can raise (#172): a scan that drops rows for a pushed term takes
   them away from every term before it, and SQLite runs those terms on
   every row first, so `ERR AND path LIKE 'zzz%'` must still raise. The
   terms offered are the longest prefix of the `WHERE` terms in which
   no non-constant term `can_raise` (`sql/walk.py`); a constant term
   never counts, the `ConstantGuard` decides it before any row.
3. Record the accepted terms (the folded copies), in offered order, on the `Scan`
   (`Scan.set_pushed`), which passes them to `source.scan(pushed=...)`.
4. Leave the `Filter` in place, unchanged, with every term still in
   it, unfolded. This module never builds, replaces or removes a `Filter`; the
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

from historian.exec.expression import evaluate
from historian.exec.operators import Filter, Operator, Predicate, Scan, child_of
from historian.schema import Schema
from historian.sql.ast import BinaryOp, Expr, In, Like, Literal, Operator as BinaryOperator
from historian.sql.walk import can_raise, children, is_constant_term, split_conjuncts, with_children

# `split_conjuncts` lives in `sql/walk.py` (#141), shared with the
# planner's `HAVING` split, and is re-exported here.
__all__ = ["optimize", "split_conjuncts"]


def _folded_operand(operand: Expr, schema: Schema) -> Literal | None:
    """The text literal *operand* folds to (#199), or `None` when it
    does not fold: it is already a literal, it has a column, a function
    call or a clock keyword in it, it can raise (it is never evaluated
    here), or it evaluates to anything but text - `NULL` and numbers are
    never folded, since `path = 5 + 1` matches a file named `6` through
    the column's affinity. *schema* is the scan's: a propagated column
    (`FixedColumnRef`) converts its constant by its column's affinity.
    Evaluation is the one evaluator, `exec/expression.py`; it cannot raise on an operand that passed the
    two checks, and if it does that is a bug to surface, not to catch.
    """
    if isinstance(operand, Literal):
        return None
    if not is_constant_term(operand) or can_raise(operand):
        return None
    value = evaluate(operand, (), schema)
    if type(value) is not str:
        return None
    return Literal(value=value, position=operand.position)


def fold_constant_operands(term: Predicate, schema: Schema) -> Predicate:
    """*term*, or a copy of it in which each foldable constant operand is
    replaced by its text literal (#199, spec §3 "Folding a constant
    operand to a literal"); the identical object when nothing folds.

    Only the three shapes a scan can use are looked into: `a = b` (both
    operands), `x IN (v, ...)` (all of the values, or none: one value
    that does not fold leaves the whole term unfolded), and `x LIKE p`
    with no `ESCAPE` (the pattern). `NOT IN`, `NOT LIKE`, `<>` and the
    rest are offered as they are. The caller passes a term that is not
    one that can raise, so no operand of it is evaluated unless it is
    column-free and cannot raise. A loop, no recursion.
    """
    if isinstance(term, BinaryOp):
        if term.op != BinaryOperator.EQ:
            return term
        left = _folded_operand(term.left, schema)
        right = _folded_operand(term.right, schema)
        if left is None and right is None:
            return term
        return with_children(term, (term.left if left is None else left, term.right if right is None else right))
    if isinstance(term, In):
        if term.negated or len(term.values) == 0:
            return term
        values: list[Expr] = []
        changed = False
        for value in term.values:
            if isinstance(value, Literal):
                values.append(value)
                continue
            folded = _folded_operand(value, schema)
            if folded is None:
                return term
            values.append(folded)
            changed = True
        if not changed:
            return term
        return with_children(term, (children(term)[0], *values))
    if isinstance(term, Like):
        if term.negated or term.escape is not None:
            return term
        pattern = _folded_operand(term.pattern, schema)
        if pattern is None:
            return term
        return with_children(term, (term.left, pattern))
    return term


def optimize(tree: Operator) -> Operator:
    """Negotiate pushdown for *tree*'s one `Scan`; return *tree*.

    Walks the operator chain down to its `Scan`. If the operator
    directly above that `Scan` is a run of negotiable `Filter`s - the
    `WHERE` filter and the moved-`HAVING` filter `plan()` puts there -
    and the scan declares at least one capability, each of their
    conjunctive terms is offered to the scan's source in order, and the
    accepted ones become the `Scan`'s pushed terms. Otherwise (neither
    filter, or a scan that can push nothing) the `Scan` is left
    pushing nothing.

    The terms offered are the longest prefix with no term that can
    raise (#172): the loop sets one flag at the first non-constant term
    for which `can_raise` is true, and offers that term and every later
    one to nobody, so `accepts()` is not called for them. A term that can
    raise is never offered, even to a scan that would accept it.

    A `Filter` anywhere else is never negotiated: `HAVING`, above
    `Aggregate`, ranges over aggregate output rows.
    """
    chain: list[Operator] = []
    node: Operator = tree
    while not isinstance(node, Scan):
        child = child_of(node)
        if child is None:
            raise AssertionError(f"plan/optimizer.py: {type(node).__name__} has no child and is not a Scan")
        chain.append(node)
        node = child
    scan = node

    # Negotiation always starts from nothing pushed, so running this
    # twice over one tree gives the same result as running it once.
    scan.set_pushed(())
    source = scan.source()
    if not source.capabilities():
        return tree

    # The negotiated `Filter`s are the run of negotiable ones directly
    # above the `Scan`: the `WHERE` `Filter`, then the `Filter` of the
    # `HAVING` terms that moved below the aggregate (#141, #194). The
    # terms are one list, `WHERE` terms first, then the moved terms in
    # `HAVING` order - the order SQLite runs them per row.
    filters: list[Filter] = []
    index = len(chain) - 1
    while index >= 0:
        above = chain[index]
        if not isinstance(above, Filter) or not above.negotiable():
            break
        filters.append(above)
        index -= 1

    accepted: list[Predicate] = []
    raiser_seen = False
    for negotiated in filters:
        for term in split_conjuncts(negotiated.predicate()):
            if not raiser_seen and not is_constant_term(term) and can_raise(term):
                raiser_seen = True
            if raiser_seen:
                continue
            offered = fold_constant_operands(term, scan.schema)
            if source.accepts(offered):
                accepted.append(offered)
    scan.set_pushed(accepted)
    return tree
