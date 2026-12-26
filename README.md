# historian

A SQL query engine over git history.

```sql
-- Who wrote the lines of this file that are still alive at HEAD?

SELECT path, author_name
FROM blame
WHERE path = 'AGENTS.md';
```

**Status: early.** Single-table queries over `blame` run today - see
the example above: `SELECT`, `WHERE`, `GROUP BY`, `HAVING`,
`ORDER BY`, `LIMIT`, `DISTINCT` and the five aggregates. Joins do not
exist yet, and `blame` is the only table. `_docs/spec.md` describes
the planned shape and `_docs/process.md` how the work is tracked.

## Why this exists

For queries over commit metadata, historian is not the best tool and
never will be. Dumping `git log` into SQLite is a few hundred lines and
gives faster, more correct answers.

It earns its existence on tables that cannot be materialised in
advance. Blame for one file at one revision costs a walk of that file's
history; blame for every file at every revision is combinatorial. It
can only be computed lazily, for exactly the paths a query's predicates
select — which requires an engine that decides what to compute rather
than a table that already holds the answer.

So `WHERE path LIKE 'src/auth/%'` does not filter four thousand blamed
files down to twelve. It blames twelve.

## Seeing the work

`--explain` prints the plan without running the query: the operator
tree, and what the optimizer pushed into the scan. It makes one
`git ls-tree` call to count paths and never blames a file.

```
$ historian --explain "SELECT path, count(*) FROM blame WHERE path LIKE 'src/%' GROUP BY path"
Project (path, count(*))
  Aggregate (group=[path], aggs=[count(*)])
    Filter (path LIKE 'src/%')
      BlameScan (pushed: path LIKE 'src/%' -> 1 of 2 paths)
```

`--stats` runs the query as usual and then prints, on stderr, the
work the scan actually did:

```
$ historian --stats "SELECT path, count(*) FROM blame WHERE path LIKE 'src/%' GROUP BY path"
path          column_2
src/utils.py  2
1 path blamed, 1 skipped
2 git invocations
0.01s
```

The last line is the only part of any output that varies between two
identical runs.

The path counts and timings in these two examples are an illustration
of a smaller repository; against a larger one the numbers are larger.

`--no-pushdown` runs the query with nothing pushed into the scan, so
it blames every path and returns the same rows. Combine it with
`--stats` to see what pushdown saves.

## How correctness is defined

By SQLite, not by opinion.

Every supported query runs through historian and through SQLite over
the same rows, and the results must be identical. SQLite is the
specification: "correct" means agreeing with the most heavily tested
SQL implementation in existence, including the parts that are easy to
get wrong — `NULL` comparison being neither true nor false, `sum` over
zero rows being `NULL` while `count(*)` is `0`, an integer sorting
before any string regardless of contents.

The differential harness in `tests/differential/` does this today: it
loads the same rows into Python's bundled `sqlite3` module, runs
hand-written queries through both engines, and asserts the results are
identical. A fuzzer that generates queries is not built yet.

## Scope

A deliberately small subset of SQL, over a git repository, read-only.

Supported: `SELECT`, `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY`,
`LIMIT`, `DISTINCT`, and five aggregates, over the `blame` table.

Not implemented yet: `INNER JOIN`, and the tables other than `blame`.

Not supported, and not planned: subqueries, CTEs, window functions,
`UNION`, outer joins, `INSERT` / `UPDATE` / `DELETE`, transactions.
historian is not a general database and does not write to your
repository.

## Documents

This README describes what exists. It is not the specification.

- [`_docs/spec.md`](_docs/spec.md) — what historian is, in full
- [`_docs/decisions.md`](_docs/decisions.md) — why, dated, append-only
- [`_docs/process.md`](_docs/process.md) — how the work is organised

## License

[MIT](LICENSE)
