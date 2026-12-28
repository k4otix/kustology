# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Eddie Allan

"""Minimal-pair collision battery for ``semantic_hash``.

``QueryIR.semantic_hash`` is kustology's contract for "these two queries mean
the same thing", and consumers deduplicate detection rules on it. A
canonicalization rule that is too aggressive or not aggressive enough breaks
that contract in one of two ways:

* A **collision**: two queries with different meaning hash the same, so a rule
  library drops one of them as a duplicate. This is the dangerous direction.
  Nothing fails and nothing crashes, and the missing rule surfaces only when
  the threat it would have caught gets through.
* A **split**: two queries with the same meaning hash differently, so a rule
  library keeps both as distinct entries. That is wasteful, and it is the
  failure this feature exists to prevent.

A minimal pair (two queries differing in exactly one respect) localizes either
failure to the one thing that changed. ``T | where a == 1`` against
``T | where a == 2`` failing points at the literal-value path; a large
realistic query failing says nothing about which of its twenty features is at
fault.

``MUST_DIFFER`` holds pairs that mean different things, one potential
collision each. ``MUST_EQUAL`` holds pairs that mean the same thing under a
different spelling, one potential split each. Both parse each query and
compare ``QueryIR.semantic_hash`` directly, without schema binding: no pair
here needs one, and binding roughly doubles the cost of a case for no
discriminating power. ``test_semantic_hash_bind_invariance.py`` covers the
bind-state axis.

``KNOWN_COLLISIONS`` holds pairs that mean different things and hash alike
today, open gaps in the model rather than regressions. They cannot go in
``MUST_DIFFER``, which they would keep red, and filing a real collision in
``MUST_EQUAL``, whose contract is "same meaning", would make the paragraph
above false. Its assertion is equality, so closing a gap turns the list red. A
consumer works around the collisions kustology discloses, so one vanishing
from the disclosure is a defect even when the behavior improved. **The list is
empty**, so nothing needs disclosing as a known gap. It stays for the next
one; see the comment above it.

Two datetime pairs need a caveat about what they prove.
``literal_value_and_ticks`` UTC-normalizes datetime literals so
``semantic_hash`` does not depend on the host timezone, and
``naive-vs-zulu-datetime`` guards that in-process on every host, not only
under this repository's usual dev and CI timezone. The obvious channel,
``ticks``, is host-offset-dependent: an unnormalized ``Local`` literal's raw
ticks diverge from an ``Unspecified`` literal's only where the host's UTC
offset is nonzero, and coincide at offset zero. ``LiteralExpr.value`` (the
``.ToString("o")`` rendering) is hashed too and diverges everywhere, a UTC
host included, because .NET's round-trip format writes an ``Unspecified``
value with no offset marker (``...0000000``) and a ``Local`` one with an
explicit marker (``...0000000+00:00``, zero offset included). Reading
``raw.Ticks`` and ``raw.ToString("o")`` with no ``Kind`` branch moves the
digest under both ``TZ=UTC`` and ``TZ=Asia/Tokyo``, so the pair discriminates
in either regime.

``tz-offset-vs-zulu-same-instant`` reads like a second guard for the same
rule. It is a same-instant sanity pin worth keeping, and it cannot fail on any
host. Probing the raw .NET node ahead of this library's normalization shows
``datetime(2024-01-01T05:00:00Z)`` and ``datetime(2024-01-01T00:00:00-05:00)``
both parsing through ``DateTime.Parse`` to ``Kind=Local`` with raw ``.Ticks``
of ``638396640000000000``. That follows from how .NET parses any
explicit-offset literal: the text resolves to its UTC instant using the offset
written in it, then re-projects onto the host's current offset. Two spellings
of one instant resolve to one UTC instant, and re-projecting one instant
through one host offset has one answer, so any two explicit-offset spellings
collapse to identical raw ticks on every host. Both sides of such a pair also
carry an offset marker in ``value``, so the asymmetry that makes
``naive-vs-zulu-datetime`` discriminating is unavailable to a pair of two
``Local`` values.

``tests/ir/test_literals.py::test_datetime_literal_is_utc_and_tz_independent``
covers the cross-process case this file cannot reproduce: a real
``TZ=Asia/Tokyo`` subprocess re-parse of the shipped code. ``datetime-value``
is worth keeping even though both its literals are bare (``Unspecified``), and
both ``MUST_EQUAL`` datetime pairs pin that the two ``Kind`` branches produce
a matching, self-consistent representation.

The WS4 block at the end of each list is the regression net for a family of
lossy-lowering bugs: the builder reaches one fully populated node from several
different KQL constructs, so nothing looks stubbed even though the digest has
lost the distinction between those constructs. Each such collapse is a
collision, which no other test in the suite is shaped to see. A per-task test
asserts that a field holds the right value, which stays true if a later change
stops that field from reaching the digest; these pairs assert the consequence
instead. Where a field carries KQL's effective default (D8) the pairing is a
``MUST_EQUAL``, since a bare ``join`` really does mean ``kind=innerunique``,
and the ``MUST_DIFFER`` runs against the spelling that names a different
operator.

``T | where "y" =~ X`` against ``T | where X =~ "y"`` is absent from
``MUST_EQUAL``. ``canonical()`` sorts commutative operand lists
(``and``/``or``/set membership) and sorts no ``BinOp``'s ``left``/``right``
for any operator, so a written operand swap on ``=~`` hashes differently from
the equivalent query with the literal on the other side. That limitation is
known and logged. ``lt-vs-gt-swapped`` below exercises it (``a < b`` against
``b > a``, one predicate hashed apart) because the task brief names it as a
required ``MUST_DIFFER`` case. It pins current behavior and claims nothing
about whether the behavior is right.
"""

import pytest

from kustology import parse
from kustology.ir import walk


def _hash(query: str) -> str:
    return parse(query).to_ir().semantic_hash


# ---------------------------------------------------------------------------
# MUST_DIFFER: (case_id, query_a, query_b) -- different meaning, must hash
# apart. A failure here is a silent collision: two distinct detection rules
# would be deduplicated into one.
# ---------------------------------------------------------------------------

MUST_DIFFER = [
    ("literal-value", "T | where a == 1", "T | where a == 2"),
    ("column-name", "T | where a == 1", "T | where b == 1"),
    ("table-name", "T | where a == 1", "U | where a == 1"),
    ("gt-vs-ge", "T | where a > 1", "T | where a >= 1"),
    ("lt-vs-le", "T | where a < 1", "T | where a <= 1"),
    ("lt-vs-gt-swapped", "T | where a < b", "T | where b > a"),
    ("subtraction-order", "T | where a - b > 0", "T | where b - a > 0"),
    ("literal-subtraction-order", "T | where a - 2 > 0", "T | where 2 - a > 0"),
    ("has-vs-contains", 'T | where x has "a"', 'T | where x contains "a"'),
    ("has-vs-has-cs", 'T | where x has "a"', 'T | where x has_cs "a"'),
    ("contains-vs-contains-cs", 'T | where x contains "a"', 'T | where x contains_cs "a"'),
    ("startswith-vs-endswith", 'T | where x startswith "a"', 'T | where x endswith "a"'),
    ("startswith-vs-startswith-cs", 'T | where x startswith "a"', 'T | where x startswith_cs "a"'),
    ("endswith-vs-endswith-cs", 'T | where x endswith "a"', 'T | where x endswith_cs "a"'),
    ("hasprefix-vs-hassuffix", 'T | where x hasprefix "a"', 'T | where x hassuffix "a"'),
    ("has-negated", 'T | where x has "a"', 'T | where x !has "a"'),
    ("in-vs-not-in", 'T | where x in ("a")', 'T | where x !in ("a")'),
    ("in-vs-in-tilde", 'T | where x in ("a","b")', 'T | where x in~ ("a","b")'),
    ("has-any-vs-has-all", 'T | where x has_any ("a","b")', 'T | where x has_all ("a","b")'),
    ("between-polarity", "T | where a between (1 .. 5)", "T | where a !between (1 .. 5)"),
    ("between-bounds-order", "T | where a between (1 .. 5)", "T | where a between (5 .. 1)"),
    ("and-or-grouping", "T | where a and (b or c)", "T | where (a and b) or c"),
    ("not-scope", "T | where not(a and b)", "T | where not(a) and b"),
    ("arith-precedence", "T | project x = (a + b) * c", "T | project x = a + b * c"),
    ("project-column-order", "T | project a, b", "T | project b, a"),
    ("summarize-by-order", "T | summarize count() by a, b", "T | summarize count() by b, a"),
    ("operator-order", "T | where a == 1 | take 5", "T | take 5 | where a == 1"),
    ("take-count", "T | take 5", "T | take 6"),
    ("group-key", "T | summarize count() by a", "T | summarize count() by b"),
    ("agg-func", "T | summarize max(a)", "T | summarize min(a)"),
    ("join-side", "T | join U on $left.a == $right.b", "T | join U on $left.a == $left.b"),
    ("join-vs-lookup", "T | join U on a", "T | lookup U on a"),
    ("case-insensitive-eq-vs-eq", 'T | where x =~ "y"', 'T | where x == "y"'),
    ("neq-vs-not-match", 'T | where x != "y"', 'T | where x !~ "y"'),
    ("int-vs-real-literal", "T | where a == 1", "T | where a == 1.0"),
    ("int-vs-string-literal", "T | where a == 1", 'T | where a == "1"'),
    ("timespan-unit", "T | where d > ago(1h)", "T | where d > ago(1d)"),
    ("bool-literal", "T | where a == true", "T | where a == false"),
    ("eq-vs-neq", "T | where a == 1", "T | where a != 1"),
    ("extend-name", "T | extend z = 1", "T | extend y = 1"),
    ("project-column", "T | project a", "T | project b"),
    ("project-away-vs-keep", "T | project-away a", "T | project-keep a"),
    ("distinct-column", "T | distinct a", "T | distinct b"),
    ("case-branch-order", 'T | where case(a > 1, "x", "y") == "x"', 'T | where case(a > 1, "y", "x") == "x"'),
    ("print-value", "print x = 1", "print x = 2"),
    ("and-vs-or", "T | where a == 1 and b == 2", "T | where a == 1 or b == 2"),
    ("func-name", 'T | where hash_sha256(x) == "a"', 'T | where hash_md5(x) == "a"'),
    (
        "assert-schema-extra-column",
        "T | assert-schema (a:long)",
        "T | assert-schema (a:long, table:long)",
    ),
    ("assert-schema-column-type", "T | assert-schema (a:long)", "T | assert-schema (a:string)"),
    ("datetime-value", "T | where D == datetime(2024-01-01)", "T | where D == datetime(2024-01-02)"),
    (
        "tolower-mismatched-case-vs-case-insensitive-eq",
        'T | where tolower(x) == "Y"',
        'T | where x =~ "Y"',
    ),
    # `LetFunction`, whole. Every part of a `let`-declared function reaches
    # the digest: the signature (parameter count, declared types, defaults,
    # `view`) and the body, statements and tail alike.
    #
    # A parameter's *name* is not among them. It is a local label like a `let`
    # name, alpha-canonicalized to `$param<i>` by declaration position (see
    # `let-function-parameter-name` in MUST_EQUAL). That has to be paid for
    # here: once the name stops mattering, *which* parameter a reference reads
    # has to start mattering, and a rename firing on a name it was never given
    # has to be caught. The next two rows are those two guards.
    (
        "let-function-param-positional",
        "let S = (a:int, b:int) { A | where x > a }; S(1, 2)",
        "let S = (a:int, b:int) { A | where x > b }; S(1, 2)",
    ),
    # The call-site rename is map-gated: a call is rewritten only when a
    # *visible* `let` declared that name. Neither `f` nor `g` is one, both
    # naming a server-side function the query never declares, so they must
    # still split, while the `n` beside them renames identically on both sides.
    (
        "let-function-body-server-call",
        "let n = 5; let S = () { A | where x > f(n) }; S()",
        "let n = 5; let S = () { A | where x > g(n) }; S()",
    ),
    # The other half of the gate: a visible `let` of the call's name is *not*
    # enough, because KQL keeps values and functions in separate namespaces.
    # `let abs = 5; T | extend y = abs(x) + abs` binds a value called `abs`,
    # still calls the built-in `abs`, and Microsoft's binder resolves both
    # readings with no diagnostic. A name-only gate would rename the call to
    # the binding's `$let<i>` and merge two queries computing different things,
    # so only a `let` that bound a *function* (`rhs_function`) renames its call
    # sites. The cluster resolves a stored server-side function of that name
    # the same way, which no schema in this suite can show. KS211 ("does not
    # refer to any known function") fires only where no function of the name
    # exists at all, so it cannot serve as the signal.
    (
        "let-scalar-shadowing-a-builtin-call",
        "let abs = 5; T | extend y = abs(x)",
        "let sqrt = 5; T | extend y = sqrt(x)",
    ),
    (
        "let-function-parameter-count",
        "let S = (w:int) { A | where x > 1 }; S(5)",
        "let S = (w:int, y:int) { A | where x > 1 }; S(5, 1)",
    ),
    (
        "let-function-parameter-type",
        "let S = (w:int) { A | where x > w }; S(5)",
        "let S = (w:long) { A | where x > w }; S(5)",
    ),
    # Presence of a default, then its value: a parameter that may be omitted
    # is a different signature from one that may not, and two defaults are two
    # different functions for every call that omits the argument.
    (
        "let-function-parameter-default",
        "let S = (w:int) { A | where x > w }; S(5)",
        "let S = (w:int=3) { A | where x > w }; S(5)",
    ),
    (
        "let-function-default-value",
        "let S = (w:int=3) { A | where x > w }; S(5)",
        "let S = (w:int=4) { A | where x > w }; S(5)",
    ),
    # `view` decides whether a wildcard `union *` picks the function up, so
    # the two spellings return different rows from the same data.
    (
        "let-function-view-vs-plain",
        "let S = (w:int) { A | where x > w }; S(5)",
        "let S = view (w:int) { A | where x > w }; S(5)",
    ),
    (
        "let-function-body",
        "let S = (w:int) { A | where EventID == 4625 | summarize c=count() by Account | where c > w }; S(5)",
        "let S = (w:int) { A | where EventID == 4624 | summarize c=count() by Computer | where c > w }; S(5)",
    ),
    # The body's other half of the tail dispatch. A scalar body lands on
    # `body_expr` rather than `body_pipeline`, and a pair over a tabular body
    # alone would stay green if that field stopped being hashed.
    (
        "let-function-scalar-body",
        "let S = (w:int) { w + 1 }; T | extend y = S(1)",
        "let S = (w:int) { w + 2 }; T | extend y = S(1)",
    ),
    # Guards a `let` written inside the body staying scoped to `body_lets`
    # rather than reaching the digest through top-level `let_bindings`: the
    # route must not change the answer.
    (
        "let-function-body-nested-let-value",
        "let S = (w:int) { let z = 5; A | take z }; S(1)",
        "let S = (w:int) { let z = 9; A | take z }; S(1)",
    ),
    # -----------------------------------------------------------------------
    # WS4 -- one pair for each distinction the builder would lose by lowering
    # two constructs onto a single node, grouped by the task that models it.
    # -----------------------------------------------------------------------
    # 4.1 -- SortKey carries the ordering clause the parser wraps around the
    # expression. Direction and null placement decide the order rows come back
    # in, and three operators share that wrapper.
    ("sort-direction", "T | sort by a asc", "T | sort by a desc"),
    # `sort by a` defaults to `desc` (pinned below in MUST_EQUAL), so it must
    # still hash apart from the explicit `asc` spelling.
    ("sort-bare-vs-asc", "T | sort by a", "T | sort by a asc"),
    ("sort-nulls-placement", "T | sort by a nulls first", "T | sort by a nulls last"),
    # The nulls clause has a `None` default of its own, distinct from the
    # direction default above, so writing `nulls first` must reach the digest
    # relative to writing no nulls clause at all.
    ("sort-nulls-clause-vs-absent", "T | sort by a desc nulls first", "T | sort by a desc"),
    ("order-by-direction", "T | order by a asc", "T | order by a desc"),
    ("top-by-direction", "T | top 5 by a asc", "T | top 5 by a desc"),
    # The `top` analogue of `sort-bare-vs-asc` above: `top 5 by a` defaults to
    # `desc` too (`top-bare-is-desc` in MUST_EQUAL).
    ("top-bare-vs-asc", "T | top 5 by a", "T | top 5 by a asc"),
    ("sort-per-key-direction", "T | sort by a asc, b desc", "T | sort by a desc, b asc"),
    # 4.1 fix round -- ReorderKey. `project-reorder` is the third consumer of
    # the same wrapper, and its direction is optional, so unwritten is a third
    # distinct state alongside `asc` and `desc`.
    ("project-reorder-direction", "T | project-reorder a asc", "T | project-reorder a desc"),
    ("project-reorder-direction-vs-unwritten", "T | project-reorder a", "T | project-reorder a asc"),
    # 4.2 -- ForkBranch. `ForkOp.pipelines` carries each branch's body, so a
    # branch's contents, its name and its position are all in the digest.
    ("fork-branch-bodies", "T | fork (take 1) (count)", "T | fork (count) (where x == 1)"),
    ("fork-branch-name", "T | fork a=(count) (take 1)", "T | fork b=(count) (take 1)"),
    ("fork-branch-order", "T | fork (take 1) (count)", "T | fork (count) (take 1)"),
    # 4.3 -- source position. A datatable carries its schema and rows,
    # externaldata has its own source class, and a qualifier or a wildcard on
    # a table name is read.
    ("datatable-rows", "datatable(a:long)[1,2] | count", "datatable(a:long)[3,4] | count"),
    ("datatable-schema", "datatable(a:long)[1] | count", "datatable(b:long)[1] | count"),
    # The schema is a (name, type) list and the pair above varies only the
    # name, so it would stay green if the type half stopped being read.
    # `assert-schema` already treats the type as worth its own case.
    (
        "datatable-column-type",
        "datatable(a:long)[1] | count",
        "datatable(a:int)[1] | count",
    ),
    (
        "externaldata-uris",
        'externaldata(a:string)["https://x/1.csv"] | count',
        'externaldata(a:string)["https://x/2.csv"] | count',
    ),
    # `columns` is the same name-vs-type point as the datatable pair above.
    # One case covers both halves here because the reader is shared
    # (`read_row_schema`) and pinned per half there.
    (
        "externaldata-format",
        'externaldata(a:string)["https://x/1.csv"] with (format="csv") | count',
        'externaldata(a:string)["https://x/1.csv"] with (format="json") | count',
    ),
    (
        "externaldata-columns",
        'externaldata(a:string)["https://x/1.csv"] | count',
        'externaldata(b:string)["https://x/1.csv"] | count',
    ),
    # The corpus fixture `ExternalData_CsvFeed.kql` writes this modifier:
    # `ignoreFirstRecord` skips the CSV header, so the feed yields one fewer
    # row. A source node has no `raw_text`, so a with-clause entry the reader
    # skips survives nowhere.
    (
        "externaldata-ignore-first-record",
        (
            'externaldata(a:string)["https://x/1.csv"] '
            'with (format="csv", ignoreFirstRecord=true) | count'
        ),
        'externaldata(a:string)["https://x/1.csv"] with (format="csv") | count',
    ),
    ("database-qualifier", 'database("d1").T | count', 'database("d2").T | count'),
    (
        "cluster-qualifier",
        'cluster("c1").database("d").T | count',
        'cluster("c2").database("d").T | count',
    ),
    # `scope`: every step of the path from the first one that is not a
    # one-literal `cluster` or `database`. Each pair differs in one part of
    # what the query reads.
    ("table-scope-argument", "workspace('w1').T | count", "workspace('w2').T | count"),
    ("table-scope-name", "workspace('x').T | count", "app('x').T | count"),
    ("table-scope-vs-bare", "arg('').T | count", "T | count"),
    (
        "table-scope-beside-database",
        "workspace('w').database('d').T | count",
        "database('d').T | count",
    ),
    (
        "find-in-scope",
        "find in (workspace('w1').T) where a == 1",
        "find in (workspace('w2').T) where a == 1",
    ),
    ("search-in-scope", "search in (workspace('w1').T) 'x'", "search in (workspace('w2').T) 'x'"),
    ("scope-no-argument-vs-empty", "arg().T | count", "arg('').T | count"),
    ("scope-chained", "a('1').b('2').T | count", "a('1').b('3').T | count"),
    (
        "scope-second-argument",
        ("declare pattern P = (a:string, b:string)[c:string] "
        "{ ('x', 'y').['z'] = { T }; ('x', 'w').['z'] = { U }; }; P('x', 'y').['z']"),
        ("declare pattern P = (a:string, b:string)[c:string] "
        "{ ('x', 'y').['z'] = { T }; ('x', 'w').['z'] = { U }; }; P('x', 'w').['z']"),
    ),
    ("scope-variable-vs-literal", "workspace(w).T | count", "workspace('w').T | count"),
    # `database()` names the current database and skips a local `let`.
    ("database-no-argument", "database().T | count", "T | count"),
    ("database-variable-vs-literal", "database(d).T | count", "database('d').T | count"),
    ("database-extra-argument", "database('d', 'x').T | count", "database('d').T | count"),
    ("database-number-vs-string", "database(1).T | count", "database('1').T | count"),
    # A dynamic's ``LiteralValue`` is a string too.
    ("database-dynamic-vs-string", "database(dynamic(1)).T | count", "database('1').T | count"),
    (
        "database-repeated",
        "database('d1').database('d2').T | count",
        "database('d9').database('d2').T | count",
    ),
    ("call-database", "database('d1').F() | count", "database('d2').F() | count"),
    (
        "call-cluster",
        "cluster('c1').database('d').F() | count",
        "cluster('c2').database('d').F() | count",
    ),
    ("call-scope", "workspace('w1').F() | count", "workspace('w2').F() | count"),
    ("call-name", "database('d').F() | count", "database('d').G() | count"),
    ("call-argument", "database('d').F(1) | count", "database('d').F(2) | count"),
    # A name after a dot belongs to the thing before it, so a `let` or a
    # parameter that shares it must not rename it. Each pair gives the local
    # name and the dotted one the same two spellings.
    (
        "remote-call-named-like-a-let",
        "let F = () { T }; database('d').F() | count",
        "let G = () { T }; database('d').G() | count",
    ),
    (
        "current-database-call-named-like-a-let",
        "let F = () { T }; database().F() | count",
        "let G = () { T }; database().G() | count",
    ),
    (
        "remote-call-in-a-let-rhs",
        "let F = () { T }; let x = database('d').F(); x | count",
        "let G = () { T }; let x = database('d').G(); x | count",
    ),
    (
        "remote-table-in-a-let-rhs",
        "let T = 1; let x = workspace('w').T; x | count",
        "let U = 1; let x = workspace('w').U; x | count",
    ),
    (
        "property-named-like-a-let",
        "let a = 1; T | where d.a == 1",
        "let b = 1; T | where d.b == 1",
    ),
    (
        "remote-table-named-like-a-parameter",
        "let f = (w:string) { workspace('w').w | count }; f('a')",
        "let f = (p:string) { workspace('w').p | count }; f('a')",
    ),
    (
        "empty-database-named-like-a-parameter",
        "let f = (w:string) { database('').w | count }; f('a')",
        "let f = (p:string) { database('').p | count }; f('a')",
    ),
    (
        "remote-table-named-like-a-parameter-in-a-let",
        "let f = (w:string) { let x = workspace('w').w; x | count }; f('a')",
        "let f = (p:string) { let x = workspace('w').p; x | count }; f('a')",
    ),
    (
        "join-key-named-like-a-parameter",
        "let f = (a:string) { T | join (U) on $left.a == $right.k }; f('x')",
        "let f = (b:string) { T | join (U) on $left.b == $right.k }; f('x')",
    ),
    (
        "scan-step-column-named-like-a-parameter",
        "let f = (a:string) { T | scan declare (a:long, b:long) with (step s1: true => a = s1.a;) }; f('x')",
        "let f = (b:string) { T | scan declare (a:long, b:long) with (step s1: true => a = s1.b;) }; f('x')",
    ),
    (
        "chained-scope-named-like-a-let",
        "let b = () { U }; a('1').b('2').T | count",
        "let c = () { U }; a('1').c('2').T | count",
    ),
    (
        "scope-after-cluster-named-like-a-let",
        "let database = () { U }; cluster('c').database(d).T | count",
        "let workspace = () { U }; cluster('c').workspace(d).T | count",
    ),
    # Every step of a dotted path is part of what the source reads.
    ("dotted-table-name", "A.T | count", "B.T | count"),
    ("dotted-table-second-name", "A.B.T | count", "B.T | count"),
    ("dotted-call-qualifier", "A.F() | count", "B.F() | count"),
    ("dotted-call-name", "A.F() | count", "A.G() | count"),
    (
        "path-indexed-head",
        "let d = dynamic({}); print toscalar(d['x'].b)",
        "let d = dynamic({}); print toscalar(d['y'].b)",
    ),
    (
        "path-local-head",
        "let a = database('d'); let b = database('e'); a.T | count",
        "let a = database('d'); let b = database('e'); b.T | count",
    ),
    (
        "path-local-call-vs-remote-call",
        "let f = () { cluster('c') }; print toscalar(f().database('d').T)",
        "let f = () { cluster('c') }; print toscalar(database('d').f().T)",
    ),
    (
        "path-property-named-like-a-parameter",
        "let f = (a:dynamic, d:dynamic) { toscalar(d.a.x) }; print f(1, 2)",
        "let f = (b:dynamic, d:dynamic) { toscalar(d.b.x) }; print f(1, 2)",
    ),
    (
        "path-name-after-database-named-like-a-parameter",
        "let f = (a:dynamic) { database('d').a.T | count }; f(1)",
        "let f = (b:dynamic) { database('d').b.T | count }; f(1)",
    ),
    (
        "macro-expand-alias-hides-a-parameter",
        "let f = (X:dynamic, Y:dynamic) { macro-expand EG as X (T | where a in (X.T)) }; T",
        "let f = (Y:dynamic, X:dynamic) { macro-expand EG as X (T | where a in (Y.T)) }; T",
    ),
    (
        "macro-expand-alias-hides-a-parameter-in-a-let",
        "let f = (X:long, Y:long) { macro-expand EG as X (let y = X.T; y | count) }; T",
        "let f = (Y:long, X:long) { macro-expand EG as X (let y = Y.T; y | count) }; T",
    ),
    (
        "macro-expand-entity-parameter",
        "let f = (X:string, Y:string) { macro-expand entity_group [database(X)] as X (X.T) }; T",
        "let f = (Y:string, X:string) { macro-expand entity_group [database(X)] as X (X.T) }; T",
    ),
    # The bundled binder ignores aliases, so nothing shows which one is read.
    (
        "path-let-and-alias-share-a-name",
        "alias database A = database('d'); let A = database('e'); A.T | count",
        "alias database A = database('d'); let B = database('e'); B.T | count",
    ),
    (
        "alias-shares-the-first-or-second-let-name",
        "alias database A = database('e'); let A = database('d'); let B = database('f'); A.T | count",
        "alias database A = database('e'); let B = database('d'); let A = database('f'); A.T | count",
    ),
    (
        "path-parameter-and-alias-share-a-name",
        "alias database A = database('d'); let f = (A:long) { A.T | count }; f(1)",
        "alias database A = database('d'); let f = (B:long) { B.T | count }; f(1)",
    ),
    (
        "alias-named-like-a-canonical-let",
        "alias database ['$let0'] = database('e'); let x = 1; let ['$let0'] = 2; T | where a == x",
        "alias database ['$let0'] = database('e'); let x = 1; let ['$let0'] = 2; T | where a == ['$let0']",
    ),
    (
        "macro-expand-body-let-hides-an-outer-let",
        "let B = 1; macro-expand EG as X (let B = 2; T | where a == B)",
        "let A = 1; macro-expand EG as X (let B = 2; T | where a == A)",
    ),
    (
        "macro-expand-body-let-hides-a-parameter",
        "let f = (p:long) { macro-expand EG as X (let p = 2; T | where a == p) }; f(1)",
        "let f = (p:long) { macro-expand EG as X (let q = 2; T | where a == p) }; f(1)",
    ),
    (
        "macro-expand-body-let-before-or-after-its-use",
        "let b = 1; macro-expand EG as X (let b = 2; T | where a == b)",
        "let b = 1; macro-expand EG as X (T | where a == b; let b = 2)",
    ),
    (
        "macro-expand-body-alias-shares-an-outer-let-name",
        "let A = database('e'); macro-expand EG as X (alias database A = database('d'); A.T | count)",
        "let B = database('e'); macro-expand EG as X (alias database A = database('d'); B.T | count)",
    ),
    # `invoke` reads its function's path the way a source does.
    ("invoke-database", "T | invoke database('d1').F()", "T | invoke database('d2').F()"),
    ("invoke-qualified-name", "T | invoke database('d').F()", "T | invoke database('d').G()"),
    (
        "invoke-remote-function-named-like-a-let",
        "let F = (t:(*)) { t }; T | invoke workspace('w').F()",
        "let G = (t:(*)) { t }; T | invoke workspace('w').G()",
    ),
    (
        "invoke-database-function-named-like-a-let",
        "let F = (t:(*)) { t }; T | invoke database('d').F()",
        "let G = (t:(*)) { t }; T | invoke database('d').G()",
    ),
    (
        "invoke-remote-step-named-like-a-let",
        "let f = () { 1 }; T | invoke database('d').f().F()",
        "let g = () { 1 }; T | invoke database('d').g().F()",
    ),
    # `union T*` names every table matching the pattern; `union ['T*']` names
    # one table actually called `T*`.
    ("wildcard-vs-quoted-table", "union T* | count", "union ['T*'] | count"),
    # 4.4 -- operator parameters. Every modifier below changes the rows the
    # operator returns.
    ("mv-expand-to-typeof", "T | mv-expand a to typeof(string)", "T | mv-expand a to typeof(long)"),
    ("mv-expand-limit", "T | mv-expand a limit 10", "T | mv-expand a limit 20"),
    # `with_itemindex=i` vs bare belongs to `test_operator_params.py`'s
    # `test_mv_expand_modifiers_all_reach_the_hash`, which pairwise-checks it
    # among five mutually-distinct variants, a stronger guarantee than one
    # pair here.
    ("mv-expand-kind", "T | mv-expand kind=array a", "T | mv-expand kind=bag a"),
    (
        "mv-apply-to-typeof",
        "T | mv-apply x=d to typeof(long) on (summarize count())",
        "T | mv-apply x=d on (summarize count())",
    ),
    # The value-level companion. The pair above compares a written modifier
    # against an absent one; here both sides write a type.
    (
        "mv-apply-to-typeof-values",
        "T | mv-apply x=d to typeof(long) on (summarize count())",
        "T | mv-apply x=d to typeof(string) on (summarize count())",
    ),
    (
        "mv-apply-limit",
        "T | mv-apply x=d limit 3 on (summarize count())",
        "T | mv-apply x=d on (summarize count())",
    ),
    (
        "mv-apply-limit-values",
        "T | mv-apply x=d limit 3 on (summarize count())",
        "T | mv-apply x=d limit 5 on (summarize count())",
    ),
    # The modifier precedes the column name; the postfix spelling is a parse
    # error (see MvApplyOp), so the bare-vs-modifier pair is the only shape.
    (
        "mv-apply-with-itemindex",
        "T | mv-apply with_itemindex=i x=d on (summarize count())",
        "T | mv-apply x=d on (summarize count())",
    ),
    (
        "mv-apply-with-itemindex-values",
        "T | mv-apply with_itemindex=i x=d on (summarize count())",
        "T | mv-apply with_itemindex=j x=d on (summarize count())",
    ),
    (
        "parse-kv-with-properties",
        "T | parse-kv a as (b:string) with (pair_delimiter=',')",
        "T | parse-kv a as (b:string)",
    ),
    (
        "parse-kv-with-properties-values",
        "T | parse-kv a as (b:string) with (pair_delimiter=',')",
        "T | parse-kv a as (b:string) with (pair_delimiter=';')",
    ),
    ("getschema-kind", "T | getschema kind=csl", "T | getschema"),
    ("consume-decodeblocks", "T | consume decodeblocks=true", "T | consume"),
    ("parse-kind", "T | parse x with 'a' y", "T | parse kind=regex x with 'a' y"),
    ("parse-flags", "T | parse kind=regex flags='i' x with 'a' y", "T | parse kind=regex x with 'a' y"),
    ("parse-where-kind", "T | parse-where x with 'a' y", "T | parse-where kind=regex x with 'a' y"),
    # `parse-where` duplicates `ParseOp`'s fields on its own class and reads
    # them at its own call site, so each half of the duplication needs its own
    # pair.
    (
        "parse-where-flags",
        "T | parse-where kind=regex flags='i' x with 'a' y",
        "T | parse-where kind=regex x with 'a' y",
    ),
    ("union-kind", "union kind=inner A, B", "union kind=outer A, B"),
    ("union-withsource", "union withsource=S A, B", "union A, B"),
    ("union-isfuzzy", "union isfuzzy=true A, B", "union A, B"),
    ("search-scope-tables", "search in (A) 'x'", "search in (B) 'x'"),
    ("search-kind", "search kind=case_sensitive 'x'", "search 'x'"),
    (
        "make-series-default",
        (
            "T | make-series C=count() default=0 on d "
            "from datetime(2024-01-01) to datetime(2024-01-02) step 1h"
        ),
        (
            "T | make-series C=count() default=1 on d "
            "from datetime(2024-01-01) to datetime(2024-01-02) step 1h"
        ),
    ),
    (
        "make-series-in-range-window",
        "T | make-series C=count() on d in range(datetime(2024-01-01), datetime(2024-01-02), 1h)",
        "T | make-series C=count() on d in range(datetime(2024-01-01), datetime(2024-01-03), 1h)",
    ),
    ("render-with-properties", "T | render timechart with (title='a')", "T | render timechart with (title='b')"),
    # Guards `join`/`lookup`'s effective default: a bare join records
    # "innerunique", and "inner" is a different operator. See the MUST_EQUAL
    # half for the effective default each records.
    ("join-default-vs-inner", "T | join U on a", "T | join kind=inner U on a"),
    ("lookup-default-vs-inner", "T | lookup U on a", "T | lookup kind=inner U on a"),
    ("find-scope-tables", "find in (A) where x == 1", "find in (B) where x == 1"),
    ("find-withsource", "find withsource=S in (A) where x == 1", "find in (A) where x == 1"),
    # `FindOp.project` selects which columns come back.
    (
        "find-project",
        "find in (A) where x == 1 project a",
        "find in (A) where x == 1 project b",
    ),
    # Presence/absence of the project clause (the sibling row covers value-vs-value).
    ("find-project-presence", "find in (T) where a == 1 project a", "find in (T) where a == 1"),
    # TypedNameDecl: the declaration's Type child keeps a typed capture and an
    # untyped one apart.
    ("typed-capture-vs-untyped", "T | parse x with 'a' b:long", "T | parse x with 'a' b"),
    ("typed-capture-declared-type", "T | parse x with 'a' b:long", "T | parse x with 'a' b:string"),
    # 4.5 -- multi-statement queries. Every tabular statement reaches the
    # digest, so `T | count; U | count` does not hash as `T | count`.
    ("second-statement-table", "T | count; U | count", "T | count; V | count"),
    ("second-statement-dropped", "T | count; U | count", "T | count"),
    # `second-statement-table` only proves the later pipeline's *source name*
    # reaches the digest; this pins that a change inside its operators does
    # too, so `additional_pipelines` is not hashed by source name alone.
    ("second-statement-operator-param", "T | count; U | take 1", "T | count; U | take 2"),
    # 4.6 -- LetValueRef keeps a query-local constant and a real column of
    # that name apart.
    #
    # Both sides declare a binding, and only the *resolution* of `n` in the
    # predicate varies: on the left `n` is the name just bound, on the right
    # the binding is called `z` so `n` can only be a column of `T`. Holding the
    # binding count fixed is what makes the pair discriminating. Pairing
    # against a bare `T | where a > n` splits on the presence of the binding
    # alone and stays green under a use site lowered to `ColumnRef`.
    (
        "let-scalar-vs-column",
        "let n = 5; T | where a > n",
        "let z = 5; T | where a > n",
    ),
    # 4.7 -- typed nested pipelines. Typing `pipeline` keeps the subtree a
    # model across a reload, so the span-stripping walk reaches inside it and a
    # stored IR reproduces its own hash. These pairs pin that the nested query
    # is in the digest; the MUST_EQUAL half pins that its spans are not.
    ("toscalar-nested-table", "T | where a > toscalar(U | count)", "T | where a > toscalar(V | count)"),
    ("subquery-nested-table", "T | where x in ((U | project x))", "T | where x in ((V | project x))"),
    # 4.8 -- small fidelity gaps.
    ("compound-string-literal", "T | where x == 'a' 'b'", "T | where x == 'a'"),
    ("project-reorder-star", "T | project-reorder *, a", "T | project-reorder b, a"),
    # `isnull`/`isempty`/`isnotnull`/`isnotempty` pairwise-distinctness lives
    # in `test_ir_builder.py::test_all_four_null_tests_hash_distinctly`, which
    # is pairwise-complete over all four and a strict superset of any pair
    # here.
    # Guards `datatable(...)` in expression position building a real
    # `DataTableExpr`. Falling through to `UnknownExpr` hashes raw source text,
    # which discriminates on value too and would pass this pair for the wrong
    # reason. See test_no_battery_pair_discriminates_on_an_unmodelled_blob.
    (
        "expr-datatable-values",
        'T | where a in ((datatable(x:string)["v"]))',
        'T | where a in ((datatable(x:string)["w"]))',
    ),
    # `declared_schema` and `declared_schema_star` carry the .NET
    # `EvaluateSchemaClause` (`EvaluateOperator.Schema`), so a written schema,
    # a different written schema, and no clause at all are three digests.
    (
        "evaluate-schema-clause-columns",
        "T | evaluate bag_unpack(d) : (x:string)",
        "T | evaluate bag_unpack(d) : (y:long, z:datetime)",
    ),
    (
        "evaluate-schema-clause-vs-absent",
        "T | evaluate bag_unpack(d) : (x:string)",
        "T | evaluate bag_unpack(d)",
    ),
    # `: (*, x:string)` appends `x` to the plug-in's own columns instead of
    # replacing them, and `declared_schema_star` is what distinguishes it from
    # the non-star spelling with the same columns.
    (
        "evaluate-schema-star",
        "T | evaluate bag_unpack(d) : (*, x:string)",
        "T | evaluate bag_unpack(d) : (x:string)",
    ),
    # The five statement kinds, carried by `QueryIR.statements`. Nothing else
    # records that the statement was there, so without it two *different*
    # values of one statement hash alike.
    (
        "set-two-values",
        "set query_now=datetime(2020-01-01); T | take 1",
        "set query_now=datetime(2021-01-01); T | take 1",
    ),
    ("set-vs-absent", "set query_now=datetime(2020-01-01); T | take 1", "T | take 1"),
    (
        "query-parameters-two-defaults",
        "declare query_parameters(n:long = 5); T | take 1",
        "declare query_parameters(n:long = 9); T | take 1",
    ),
    # The discriminating pair for "a `declare query_parameters` name is never
    # alpha-canonicalized". Both sides also declare a `let` of that same name,
    # and that one renames to `$let0` identically on both sides, leaving the
    # parameter name as the only thing that can split them. Adding
    # `TypedNameDecl` to `_LET_NAME_MODELS` would merge two queries that accept
    # different requests. A pair without the `let` could not see that, since
    # nothing in it would rename at all.
    (
        "query-parameters-shadowed-by-let",
        "let p = 5; declare query_parameters(p:long = 1); T | take 1",
        "let q = 5; declare query_parameters(q:long = 1); T | take 1",
    ),
    (
        "alias-two-databases",
        "alias database D = cluster('c').database('d'); T | take 1",
        "alias database D = cluster('c').database('e'); T | take 1",
    ),
    (
        "pattern-two-bodies",
        'declare pattern P = (a:string) { ("x") = { T | take 1 }; }; T | take 1',
        'declare pattern P = (a:string) { ("x") = { U | take 9 }; }; T | take 1',
    ),
    # A forward declaration names the pattern and nothing else; the full
    # declaration also says what each arm does. `declared_only` is what keeps
    # them apart from an empty-bodied pattern.
    (
        "pattern-forward-vs-full",
        "declare pattern P; T | take 1",
        'declare pattern P = (a:string) { ("x") = { T | take 1 }; }; T | take 1',
    ),
    (
        "restrict-two-targets",
        'restrict access to (database("d")); T | take 1',
        'restrict access to (database("e")); T | take 1',
    ),
    # Guards a `let` inside a pattern body staying scoped to
    # `PatternMatch.body_lets` instead of reaching the digest through top-level
    # `let_bindings`. Same shape as `let-function-body-nested-let-value` above.
    (
        "pattern-nested-let-scoped",
        'declare pattern P = (a:string) { ("x") = { let z = 5; T | take z }; }; T | take 1',
        'declare pattern P = (a:string) { ("x") = { let z = 9; T | take z }; }; T | take 1',
    ),
    ("typeof-type-name", "T | extend y = f(typeof(string))", "T | extend y = f(typeof(long))"),
    # The position of `*` decides the output column order: bound against
    # T(x, y), typeof(*, a:long) returns x, y, a and typeof(a:long, *)
    # returns a, x, y.
    ("typeof-star-position", 'T | evaluate python(typeof(*, a:long), "c")', 'T | evaluate python(typeof(a:long, *), "c")'),
    # A repeated star needs every one of its positions: bound against T(x, y),
    # typeof(*, *, a:long) returns x, y, x, y, a, which differs from
    # typeof(a:long, *)'s a, x, y. Recording only the last star's position
    # would make the two byte-identical.
    ("typeof-repeated-star", 'T | evaluate python(typeof(*, *, a:long), "c")', 'T | evaluate python(typeof(a:long, *), "c")'),
    # --- Track E: scan ---
    (
        "scan-step-output",
        "T | scan with (step s output=last: a > 1 => ;)",
        "T | scan with (step s output=all: a > 1 => ;)",
    ),
    (
        "scan-step-optional",
        "T | scan with (step s optional: a > 1 => ;)",
        "T | scan with (step s: a > 1 => ;)",
    ),
    (
        "scan-qualifier-step",
        "T | scan declare(p:string='') with (step s1: a > 1 => p = s1.p; step s2: b > 1 => p = s1.p;)",
        "T | scan declare(p:string='') with (step s1: a > 1 => p = s1.p; step s2: b > 1 => p = s2.p;)",
    ),
    # --- Track E: top-nested ---
    (
        "top-nested-others",
        "T | top-nested 3 of a with others='O' by max(b)",
        "T | top-nested 3 of a by max(b)",
    ),
    (
        "top-nested-direction",
        "T | top-nested 3 of a by max(b) asc",
        "T | top-nested 3 of a by max(b) desc",
    ),
    (
        "top-nested-level-count",
        "T | top-nested 3 of a by max(b), top-nested 2 of c by count()",
        "T | top-nested 3 of a by max(b)",
    ),
    # --- Track E: graph-mark-components, graph-to-table, macro-expand ---
    # ``graph-mark-components``/``graph-to-table`` dispatch on their own
    # SyntaxKind regardless of what precedes them, so the bare pipe still
    # exercises the field each pair guards.
    (
        "graph-to-table-entity",
        "T | graph-to-table nodes",
        "T | graph-to-table edges",
    ),
    (
        "graph-mark-components-id",
        "T | graph-mark-components with_component_id=a",
        "T | graph-mark-components with_component_id=b",
    ),
    (
        "graph-mark-components-kind",
        "T | graph-mark-components kind=weak",
        "T | graph-mark-components kind=strong",
    ),
    (
        "macro-expand-entity-count",
        "macro-expand entity_group [cluster('c1').database('d1')] as X (X.T | count)",
        "macro-expand entity_group [cluster('c1').database('d1'), cluster('c2').database('d2')] as X (X.T | count)",
    ),
    (
        "graph-to-table-alias",
        "T | graph-to-table nodes as N",
        "T | graph-to-table nodes",
    ),
    (
        "graph-mark-components-kind-unwritten",
        "T | graph-mark-components kind=weak",
        "T | graph-mark-components",
    ),
    (
        "macro-expand-entity-group-spelling",
        "macro-expand EG as X (X.T | count)",
        "macro-expand entity_group [cluster('c1').database('d1')] as X (X.T | count)",
    ),
    (
        "graph-to-table-output-order",
        "T | graph-to-table nodes as N, edges as E",
        "T | graph-to-table edges as E, nodes as N",
    ),
    (
        "macro-expand-body-let-value",
        "macro-expand EG as X (let y = 1; X.T | where a > y)",
        "macro-expand EG as X (let y = 2; X.T | where a > y)",
    ),
    (
        "macro-expand-body-set-two-values",
        "macro-expand EG as X (set query_now=datetime(2020-01-01); X.T | count)",
        "macro-expand EG as X (set query_now=datetime(2021-01-01); X.T | count)",
    ),
    (
        "macro-expand-body-alias-two-databases",
        "macro-expand EG as X (alias database D = cluster('c').database('d'); X.T | count)",
        "macro-expand EG as X (alias database D = cluster('c').database('e'); X.T | count)",
    ),
    (
        "macro-expand-body-restrict-two-targets",
        'macro-expand EG as X (restrict access to (database("d")); X.T | count)',
        'macro-expand EG as X (restrict access to (database("e")); X.T | count)',
    ),
    (
        "macro-expand-body-pattern-two-bodies",
        'macro-expand EG as X (declare pattern P = (a:string) { ("x") = { T | take 1 }; }; X.T | count)',
        'macro-expand EG as X (declare pattern P = (a:string) { ("x") = { U | take 9 }; }; X.T | count)',
    ),
    (
        "macro-expand-body-query-parameters-two-defaults",
        "macro-expand EG as X (declare query_parameters(n:long = 5); X.T | count)",
        "macro-expand EG as X (declare query_parameters(n:long = 9); X.T | count)",
    ),
    # --- Track E: make-graph ---
    (
        "make-graph-direction",
        "T | make-graph a --> b",
        "T | make-graph a -- b",
    ),
    (
        "make-graph-node-table",
        "T | make-graph a --> b with N1 on k",
        "T | make-graph a --> b with N2 on k",
    ),
    (
        "make-graph-node-id-vs-table",
        "T | make-graph a --> b with_node_id=k",
        "T | make-graph a --> b with N on k",
    ),
    # --- Track E: graph-match and graph-shortest-paths ---
    (
        "graph-pattern-direction",
        "T | make-graph a --> b | graph-match (x)-[e]->(y) project x",
        "T | make-graph a --> b | graph-match (x)<-[e]-(y) project x",
    ),
    (
        "graph-pattern-hop-range",
        "T | make-graph a --> b | graph-match (x)-[e*1..3]->(y) project x",
        "T | make-graph a --> b | graph-match (x)-[e*1..4]->(y) project x",
    ),
    (
        "graph-pattern-qualifier",
        "T | make-graph a --> b | graph-match (x)-[e]->(y) project x.p",
        "T | make-graph a --> b | graph-match (x)-[e]->(y) project y.p",
    ),
    (
        "graph-match-cycles",
        "T | make-graph a --> b | graph-match cycles=none (x)-[e]->(y) project x",
        "T | make-graph a --> b | graph-match cycles=all (x)-[e]->(y) project x",
    ),
    (
        "graph-shortest-paths-output",
        "T | make-graph a --> b | graph-shortest-paths output=any (x)-[e*1..2]->(y) project x",
        "T | make-graph a --> b | graph-shortest-paths output=all (x)-[e*1..2]->(y) project x",
    ),
    (
        "graph-pattern-bracket-free-direction",
        "T | make-graph a --> b | graph-match (x)-->(y) project x",
        "T | make-graph a --> b | graph-match (x)<--(y) project x",
    ),
    (
        "graph-pattern-computed-hop-bound",
        "T | make-graph a --> b | graph-match (x)-[e*1..toint(3)]->(y) project x",
        "T | make-graph a --> b | graph-match (x)-[e*1..]->(y) project x",
    ),
    # --- Track E: a macro-expand body past its first tabular statement ---
    (
        "macro-expand-body-second-pipeline",
        "T | macro-expand EG as X (X.T | take 1; X.T | take 2)",
        "T | macro-expand EG as X (X.T | take 1; X.T | take 3)",
    ),
    (
        "macro-expand-body-let-after-the-tail",
        "T | macro-expand EG as X (X.T | take 1; let y = 1; X.T | take 2)",
        "T | macro-expand EG as X (X.T | take 1; let y = 2; X.T | take 2)",
    ),
]


@pytest.mark.parametrize("case_id,query_a,query_b", MUST_DIFFER, ids=[c[0] for c in MUST_DIFFER])
def test_must_differ(case_id, query_a, query_b):
    hash_a, hash_b = _hash(query_a), _hash(query_b)
    assert hash_a != hash_b, (
        f"{case_id}: {query_a!r} and {query_b!r} mean different things but "
        f"both hashed to {hash_a!r} -- a rule dedup on semantic_hash would "
        f"silently drop one of them"
    )


# ---------------------------------------------------------------------------
# MUST_EQUAL: (case_id, query_a, query_b) -- same meaning under a different
# spelling, must hash alike. A failure here is a silent split: two rules
# that mean the same thing would both survive dedup as if they didn't.
# ---------------------------------------------------------------------------

MUST_EQUAL = [
    # The first step of a path can be a local name; nothing after a dot is.
    (
        "path-head-rename-unpiped-call",
        "let a = database('d'); a.F()",
        "let b = database('d'); b.F()",
    ),
    (
        "path-head-rename",
        "let a = cluster('c'); a.database('d').T | count",
        "let b = cluster('c'); b.database('d').T | count",
    ),
    (
        "path-head-parameter-rename",
        "let f = (p:dynamic) { toscalar(p.a) }; print f(1)",
        "let f = (q:dynamic) { toscalar(q.a) }; print f(1)",
    ),
    (
        "path-head-call-rename",
        "let f = () { cluster('c') }; f().database('d').T | count",
        "let g = () { cluster('c') }; g().database('d').T | count",
    ),
    ("path-parentheses", "(database('d')).T | count", "database('d').T | count"),
    (
        "property-named-like-an-unrelated-let",
        "let a = 1; T | where d.a == 1",
        "let z = 1; T | where d.a == 1",
    ),
    (
        "macro-expand-alias-hides-a-let",
        "let X = 1; macro-expand EG as X (X.T | where a in (X.U))",
        "let Z = 1; macro-expand EG as X (X.T | where a in (X.U))",
    ),
    (
        "macro-expand-alias-hides-a-renamed-parameter",
        "let f = (X:long) { macro-expand EG as X (X.T | where a in (X.U)) }; T",
        "let f = (Z:long) { macro-expand EG as X (X.T | where a in (X.U)) }; T",
    ),
    (
        "macro-expand-body-parameter-rename",
        "let f = (X:long, p:long) { macro-expand EG as X (T | where a == p) }; T",
        "let f = (X:long, q:long) { macro-expand EG as X (T | where a == q) }; T",
    ),
    # A function and a scalar share the alias's name. Which operand is read
    # first must not decide whether `abs(x)` is the built-in.
    (
        "and-order-with-two-lets-named-like-an-alias",
        "alias database abs = database('d'); let abs = 5; T | where abs(x) == 2 and toscalar(macro-expand EG as X (let f = () { let abs = () { 1 }; T | where a == abs() }; f())) == 1",
        "alias database abs = database('d'); let abs = 5; T | where toscalar(macro-expand EG as X (let f = () { let abs = () { 1 }; T | where a == abs() }; f())) == 1 and abs(x) == 2",
    ),
    (
        "macro-expand-body-let-rename",
        "macro-expand EG as X (let b = 1; T | where a == b)",
        "macro-expand EG as X (let c = 1; T | where a == c)",
    ),
    # The body `let`'s own right-hand side still reads the parameter.
    (
        "macro-expand-body-let-that-hides-a-parameter-rename",
        "let f = (p:long) { macro-expand EG as X (let p = p; T | where a == p) }; f(1)",
        "let f = (p:long) { macro-expand EG as X (let q = p; T | where a == q) }; f(1)",
    ),
    (
        "macro-expand-entity-reads-the-outer-let",
        "let b = 1; macro-expand entity_group [database(b)] as X (let b = 3; T)",
        "let c = 1; macro-expand entity_group [database(c)] as X (let b = 3; T)",
    ),
    # The outer `let` is read again after the operator, where the body's ends.
    (
        "macro-expand-body-let-ends-with-the-operator",
        "let b = 1; macro-expand EG as X (let b = 2; T); T | where a == b",
        "let c = 1; macro-expand EG as X (let b = 2; T); T | where a == c",
    ),
    # The parameter is read again after the operator, where the alias has ended.
    (
        "macro-expand-alias-ends-with-the-operator",
        "let X = 1; let f = (X:long) { let y = toscalar(macro-expand EG as X (X.T | count)); T | where a == X }; T",
        "let X = 1; let f = (Z:long) { let y = toscalar(macro-expand EG as X (X.T | count)); T | where a == Z }; T",
    ),
    (
        "macro-expand-entity-parameter-rename",
        "let f = (X:string) { macro-expand entity_group [database(X)] as X (X.T) }; T",
        "let f = (Z:string) { macro-expand entity_group [database(Z)] as X (X.T) }; T",
    ),
    ("whitespace", "T | where a == 1", "T\n| where a==1"),
    ("trailing-comment", "T | where a == 1", "T | where a == 1 // note"),
    ("redundant-parens", "T | where a == 1", "T | where (a == 1)"),
    ("remote-call-quote-style", "database('d').F()", 'database("d").F()'),
    # A local name inside a qualified call, or before the dot, still renames.
    (
        "remote-call-argument-rename",
        "let y = 1; let x = database('d').F(y); x | count",
        "let z = 1; let x = database('d').F(z); x | count",
    ),
    (
        "remote-call-source-argument-rename",
        "let y = 1; database('d').F(y) | count",
        "let z = 1; database('d').F(z) | count",
    ),
    (
        "scope-head-rename",
        "let f = () { dynamic({'a': 1}) }; T | where x == toscalar(f().a)",
        "let g = () { dynamic({'a': 1}) }; T | where x == toscalar(g().a)",
    ),
    (
        "property-owner-rename",
        "let v = dynamic({'a': 1}); print v.a",
        "let u = dynamic({'a': 1}); print u.a",
    ),
    ("consecutive-filters", "T | where a == 1 | where b == 2", "T | where a == 1 and b == 2"),
    ("and-assoc-flatten", "T | where a and (b and c)", "T | where (a and b) and c"),
    ("or-assoc-flatten", "T | where a or (b or c)", "T | where (a or b) or c"),
    ("and-operand-order", "T | where a == 1 and b == 2", "T | where b == 2 and a == 1"),
    ("or-operand-order", "T | where (a == 1) or (b == 2)", "T | where (b == 2) or (a == 1)"),
    ("double-negation", "T | where not(not(a == 1))", "T | where a == 1"),
    ("tolower-matching-case-eq", 'T | where tolower(x) == "y"', 'T | where x =~ "y"'),
    ("tolower-matching-case-neq", 'T | where tolower(x) != "y"', 'T | where x !~ "y"'),
    ("quote-style", "T | where x == 'y'", 'T | where x == "y"'),
    ("timespan-1h-vs-60m", "T | where d > ago(1h)", "T | where d > ago(60m)"),
    # The in-process, host-independent guard for datetime UTC-normalization.
    # Without it the two sides' LiteralExpr.value strings diverge in the
    # offset-marker channel on every host (Unspecified renders no marker,
    # Local renders one even at offset zero), and not only in ticks, which
    # diverge only on a non-UTC-offset host. See the module docstring.
    ("naive-vs-zulu-datetime", "T | where d > datetime(2024-01-01)", "T | where d > datetime(2024-01-01T00:00:00Z)"),
    # Same-instant sanity pin, and not a guard for host-timezone
    # independence: both spellings parse to Kind=Local with identical raw
    # .Ticks ahead of this library's normalization, on any host, so this pair
    # cannot fail. See the module docstring for the proof and for the real
    # guard (test_literals.py::test_datetime_literal_is_utc_and_tz_independent).
    (
        "tz-offset-vs-zulu-same-instant",
        "T | where d > datetime(2024-01-01T05:00:00Z)",
        "T | where d > datetime(2024-01-01T00:00:00-05:00)",
    ),
    ("raw-string-vs-escaped", 'T | where x == @"a\\b"', 'T | where x == "a\\\\b"'),
    ("let-alias-rename", "let X = T | where a==1;\nX | take 1", "let Y = T | where a==1;\nY | take 1"),
    # -----------------------------------------------------------------------
    # WS4 -- the other half of the workstream. Recording a modifier the query
    # did not write splits one query's two spellings into two digests. Each
    # pair below pins a decision about an unwritten or duplicate spelling.
    # -----------------------------------------------------------------------
    # D8 -- a required field carrying KQL's *effective* default, so the bare
    # spelling and the explicit one are one query and one digest. The value is
    # the one KQL applies: "innerunique" for a bare join, "leftouter" for a
    # bare lookup, neither of them the "inner" a naive read would assume.
    ("sort-bare-is-desc", "T | sort by a", "T | sort by a desc"),
    ("top-bare-is-desc", "T | top 5 by a", "T | top 5 by a desc"),
    # The same default through the *other* branch of the same expression:
    # `sort by a nulls first` has an Ordering node with no direction keyword,
    # where a bare `sort by a` has no Ordering node at all. One `or "desc"`
    # serves both, so the two pairs above exercise only the missing-node path
    # and would stay green if the keyword-absent path stopped defaulting.
    ("sort-nulls-only-is-desc", "T | sort by a nulls first", "T | sort by a desc nulls first"),
    # `order by` is a bare alias of `sort by`, the identical operator under a
    # different keyword, so the two spellings are one digest whether the
    # direction is written or bare.
    ("order-by-is-sort-by", "T | order by a", "T | sort by a"),
    ("order-by-desc-is-sort-by-desc", "T | order by a asc", "T | sort by a asc"),
    ("mv-expand-bare-is-bag", "T | mv-expand a", "T | mv-expand kind=bag a"),
    ("parse-bare-is-simple", "T | parse x with 'a' y", "T | parse kind=simple x with 'a' y"),
    # `parse-where` is a separate operator class carrying its own copy of the
    # field, so its default is a second decision that happens to match.
    (
        "parse-where-bare-is-simple",
        "T | parse-where x with 'a' y",
        "T | parse-where kind=simple x with 'a' y",
    ),
    ("union-bare-is-outer", "union A, B", "union kind=outer A, B"),
    ("search-bare-is-default", "search 'x'", "search kind=default 'x'"),
    ("join-bare-is-innerunique", "T | join U on a", "T | join kind=innerunique U on a"),
    ("lookup-bare-is-leftouter", "T | lookup U on a", "T | lookup kind=leftouter U on a"),
    # Two spellings of one modifier fold onto one field: modeling
    # `bagexpansion=` separately from `kind=` would split these, which is
    # why there is no separate `bag_expansion` field alongside `kind`.
    ("mv-expand-bagexpansion-is-kind", "T | mv-expand bagexpansion=array a", "T | mv-expand kind=array a"),
    # Same shape on `render`: the legacy bare parameter and the `with (...)`
    # clause land in the same properties dict.
    ("render-with-clause-vs-bare-param", "T | render columnchart kind=stacked", "T | render columnchart with (kind=stacked)"),
    # `hints` is the one source-derived field excluded from the digest: a hint
    # asks the engine to execute the query differently and does not change the
    # rows it returns.
    ("join-hint-excluded", "T | join hint.strategy=shuffle U on a", "T | join U on a"),
    # Guards `FindOp.tables`, read with the no-argument `ToString()` overload:
    # under `IncludeTrivia.All` a comment written before a table name is part
    # of the name in the raw text, and reaches the digest through it.
    ("find-table-comment", "find in (// note\nT) where x == 1", "find in (T) where x == 1"),
    # A let-bound name is a local label: the hash renames every binding to its
    # declaration index. `LetValueRef` is what carries that rename to the use
    # site, which a `ColumnRef` there could not receive.
    ("let-scalar-name-rename", "let n = 5; T | where a > n", "let m = 5; T | where a > m"),
    # Typing `pipeline` is what lets the span-stripping walk reach inside a
    # nested query, so formatting within one stops reaching the digest.
    ("toscalar-nested-whitespace", "T | where a > toscalar(U | count)", "T | where a >  toscalar(U   | count)"),
    # Adjacent string literals are one literal in KQL, and the parser has
    # already concatenated them by the time LiteralValue is read.
    ("compound-string-is-concatenation", "T | where x == 'a' 'b'", "T | where x == 'ab'"),
    # Same shape as `toscalar-nested-whitespace` above for the sibling
    # expression-position construct: DataTableExpr's cells are visited
    # expressions, so formatting within the row does not reach the digest.
    (
        "expr-datatable-whitespace",
        'T | where a in ((datatable(x:string)["v"]))',
        'T | where a in ((datatable(x:string) [ "v" ]))',
    ),
    # `read_row_schema` reads the clause's columns as expressions, so
    # formatting within `evaluate`'s schema clause does not reach the digest.
    (
        "evaluate-schema-whitespace",
        "T | evaluate bag_unpack(d) : (x:string)",
        "T | evaluate bag_unpack(d) :  ( x : string )",
    ),
    # `named_param_name`/`named_param_value` strip trivia and serve every
    # named-parameter reader, so spacing inside `parse-kv`'s `with (...)`
    # clause does not reach the digest either.
    (
        "parse-kv-with-properties-whitespace",
        "T | parse-kv a as (b:string) with (pair_delimiter=',')",
        "T | parse-kv a as (b:string) with ( pair_delimiter = ',' )",
    ),
    # A `let` function's body is built out of the same nodes as any other
    # pipeline, so every canonicalization rule that holds for a top-level query
    # holds inside the braces too, with no special case for the body in
    # `transforms.py`. Formatting and comments first, then the signature.
    (
        "let-function-body-whitespace",
        "let S = (w:int) { A | where x > w }; S(5)",
        "let S = (w:int) {\nA\n|   where x>w\n}; S(5)",
    ),
    (
        "let-function-body-comment",
        "let S = (w:int) { A | where x > w }; S(5)",
        "let S = (w:int) { A | where x > w // note\n}; S(5)",
    ),
    (
        "let-function-param-whitespace",
        "let S = (w:int) { A | take 1 }; S(5)",
        "let S = ( w : int ) { A | take 1 }; S(5)",
    ),
    # A parameter name is a local label too. Declaration position renames it
    # to `$param<i>` at the declaration and at every body reference the builder
    # lowered under the parameter's shadow, so two alpha-equivalent signatures
    # are one query.
    (
        "let-function-parameter-name",
        "let S = (w:int) { A | where x > 1 }; S(5)",
        "let S = (z:int) { A | where x > 1 }; S(5)",
    ),
    # The same rename with the parameter read in the body, the half the row
    # above cannot see: renaming the declaration alone splits these two.
    (
        "let-function-param-used-in-body",
        "let S = (w:int) { A | where x > w }; S(5)",
        "let S = (z:int) { A | where x > z }; S(5)",
    ),
    # A tabular parameter is the same rename reaching a `TableRef` instead of
    # a `ColumnRef`, and the row that needs the derived-index strip:
    # `LetBinding.inner_tables` records the body's table names as plain
    # *strings* no rename can reach, so `["T"]` and `["U"]` split these two
    # whenever that index reaches the digest.
    (
        "let-function-tabular-param-rename",
        "let S = (T:(*)) { T | count }; S(A)",
        "let S = (U:(*)) { U | count }; S(A)",
    ),
    # The shadow edge, where the two renames meet: the body declares a `let`
    # of the parameter's own name. The declaration renames as a `let`
    # (`$let<i>`, through the body scope) and the reference renames as a
    # parameter (`$param<i>`, through the scope-local map), because the builder
    # commits that reference to the shadow reading and lowers it as a
    # `ColumnRef`. Two disjoint node classes, so their order does not matter.
    (
        "let-function-shadow-edge",
        "let S = (w:int) { let w = 5; A | where x > w }; S(1)",
        "let S = (z:int) { let z = 5; A | where x > z }; S(1)",
    ),
    # A call site names the binding it calls, so it is as much a local label
    # as the declaration is -- in source position...
    (
        "let-function-call-site-rename",
        "let f = () { T | count }; f()",
        "let g = () { T | count }; g()",
    ),
    # ...in expression position, which is a different IR class (`FuncCall`,
    # not `FuncCallSource`) reached by a different builder path...
    (
        "let-function-call-expr-rename",
        "let f = () { 1 }; T | extend y = f()",
        "let g = () { 1 }; T | extend y = g()",
    ),
    (
        "invoke-path-head-rename",
        "let f = () { database('d') }; T | invoke f().F()",
        "let g = () { database('d') }; T | invoke g().F()",
    ),
    # `invoke` calls the `let`, not the built-in `isnull`.
    (
        "invoke-let-named-like-a-built-in",
        "let isnull = (t:(*), x:long) { t | take x }; T | invoke isnull(1)",
        "let f = (t:(*), x:long) { t | take x }; T | invoke f(1)",
    ),
    (
        "let-function-named-like-a-time-function",
        "let ago = (x:long) { x }; T | extend y = ago(1)",
        "let f = (x:long) { x }; T | extend y = f(1)",
    ),
    # ...and through `invoke`, a third call site that builds the
    # expression-position class. One map-gated branch covers all three.
    (
        "let-function-invoke-rename",
        "let f = (X:(*)) { X | count }; U | invoke f()",
        "let g = (X:(*)) { X | count }; U | invoke g()",
    ),
    # `_sort_commutative` walks `model_fields`, so it reaches a function body
    # the same way it reaches `main_pipeline`.
    (
        "let-function-body-commutative",
        "let S = () { A | where a == 1 and b == 2 }; S()",
        "let S = () { A | where b == 2 and a == 1 }; S()",
    ),
    # The `let` rename is scope-ordered, and both directions of that matter.
    # An outer binding renames *through* the body, which reads it...
    (
        "let-function-outer-let-rename-through-body",
        "let n = 5; let S = () { A | where x > n }; S()",
        "let m = 5; let S = () { A | where x > m }; S()",
    ),
    # ...and a binding declared *inside* the body is a local label there, so
    # renaming it is no more a change than renaming a top-level one.
    (
        "let-function-inner-let-rename",
        "let S = () { let z = 5; A | take z }; S()",
        "let S = () { let y = 5; A | take y }; S()",
    ),
    # A `let` bound inside a function body and read through a time function:
    # the body declares the duration `d`/`e` and `ago(d)` reads it, so the row
    # pins that the body's scope reaches a reference nested in a call argument.
    #
    # `LetBinding.inner_time_exprs` aliases the same `FuncCall` objects that
    # live inside `rhs_function`, so a rename walk would reach each one twice
    # if `transforms._DERIVED_INDEX_FIELDS` did not clear the index first.
    (
        "let-function-body-time-alias-rename",
        "let S = () { let d = 1h; A | where t > ago(d) | take 1 }; S()",
        "let S = () { let e = 1h; A | where t > ago(e) | take 1 }; S()",
    ),
    # The statement kinds. Whitespace proves a statement is *structure* in the
    # digest: a node that kept its own source would split every one of these.
    ("set-whitespace", "set querytrace; T | take 1", "set   querytrace;\nT | take 1"),
    (
        "query-parameters-whitespace",
        "declare query_parameters(n:long = 5); T | take 1",
        "declare query_parameters(\n  n : long = 5\n); T | take 1",
    ),
    (
        "alias-whitespace",
        "alias database D = cluster('c').database('d'); T | take 1",
        "alias database D =\n    cluster('c').database('d');\nT | take 1",
    ),
    (
        "pattern-whitespace",
        'declare pattern P = (a:string) { ("x") = { T | take 1 }; }; T | take 1',
        'declare pattern P = (a:string)\n{\n  ("x") = {\n    T | take 1\n  };\n};\nT | take 1',
    ),
    (
        "restrict-whitespace",
        'restrict access to (database("d")) with (a=1); T | take 1',
        'restrict access to (\n  database("d")\n) with ( a = 1 );\nT | take 1',
    ),
    # A `let` inside a pattern body is a local label there, exactly as one
    # inside a function body is. `_canonicalize_let_names` opens a child scope
    # for a `PatternMatch` the same way it does for a `LetFunction`; without
    # that branch these two split.
    (
        "pattern-body-let-rename",
        'declare pattern P = (a:string) { ("x") = { let z = 5; T | take z }; }; T | take 1',
        'declare pattern P = (a:string) { ("x") = { let w = 5; T | take w }; }; T | take 1',
    ),
    # An outer binding renames *through* a pattern body that reads it, the
    # other direction of the same scope rule.
    (
        "pattern-body-outer-let-rename",
        'let n = 5; declare pattern P = (a:string) { ("x") = { T | take n }; }; T | take 1',
        'let m = 5; declare pattern P = (a:string) { ("x") = { T | take m }; }; T | take 1',
    ),
    # ...and through a statement that is not a pattern. `restrict access to
    # (V)` over a `let`-bound view reads the binding, so the rename has to
    # reach `QueryIR.statements` or these two split on a local label.
    # `restrict-two-targets` above is the other half: the target still matters.
    (
        "restrict-over-a-renamed-let",
        "let V = T | take 1; restrict access to (V); T | count",
        "let W = T | take 1; restrict access to (W); T | count",
    ),
    # typeof(...) in argument position is a structural node, so its interior
    # spacing is gone by the time the digest is computed.
    ("typeof-interior-spacing", "T | extend y = f(typeof(string))", "T | extend y = f(typeof( string ))"),
    # --- Track E: scan is structural ---
    # One whitespace pair stands for every operator the track models: each
    # reaches the digest as typed fields, so reflowing one is inert the way it
    # is for every other operator.
    (
        "scan-reflowed",
        "T | scan declare(n:long=0) with (step s: a > 1 => n = 1;)",
        "T | scan\n    declare(n:long=0)\n    with (\n        step s: a > 1 => n = 1;\n    )",
    ),
    # `LetBinding.inner_sources` copies a `FuncCallSource`'s name out of the
    # body beside it, and a plain string is past every rename. The call site
    # itself renames with the binding it names, so these two are one query only
    # while `transforms._DERIVED_INDEX_FIELDS` clears the index first.
    (
        "let-inner-sources-call-site-rename",
        "let g = () { T | count }; let S = () { g() | count }; S()",
        "let h = () { T | count }; let S = () { h() | count }; S()",
    ),
]


@pytest.mark.parametrize("case_id,query_a,query_b", MUST_EQUAL, ids=[c[0] for c in MUST_EQUAL])
def test_must_equal(case_id, query_a, query_b):
    hash_a, hash_b = _hash(query_a), _hash(query_b)
    assert hash_a == hash_b, (
        f"{case_id}: {query_a!r} and {query_b!r} mean the same thing but "
        f"hashed apart ({hash_a!r} vs {hash_b!r}) -- a rule dedup on "
        f"semantic_hash would keep both as if they didn't"
    )


# ---------------------------------------------------------------------------
# KNOWN_COLLISIONS: (case_id, query_a, query_b) -- pairs that mean *different*
# things and hash alike anyway. These are the failure MUST_DIFFER exists to
# catch. They are filed here because a gap is an open boundary in the model
# rather than a regression, and a permanently red MUST_DIFFER entry would be
# deleted by the first person to run the suite. They are not in MUST_EQUAL
# either, whose contract is "same meaning, different spelling": filing a real
# collision there would make this module's own docstring false.
#
# **The list is empty**, so nothing is disclosed as a known gap. The list, the
# parametrization and the test stay, because the shape of the disclosure is
# what has value and the next gap needs somewhere to go. Pytest's "skipped:
# got empty parameter set" line is the standing signal that nothing is filed
# here.
#
# What qualifies a pair: the two queries mean different things, they hash
# alike *today*, and the reason is a construct the IR does not model. A
# canonicalization rule that over-merges is a bug instead, so it goes to
# MUST_DIFFER red and gets fixed. A pair filed here must also be disclosed
# everywhere the failure message below names, and mirrored as a row in
# `examples/semantic_hash_demo.py`'s KNOWN_MERGES, which the suite runs: that
# file prints the verdict for a reader and this one fails the build.
# ---------------------------------------------------------------------------

KNOWN_COLLISIONS: list[tuple[str, str, str]] = []


@pytest.mark.parametrize(
    "case_id,query_a,query_b", KNOWN_COLLISIONS, ids=[c[0] for c in KNOWN_COLLISIONS]
)
def test_known_collision(case_id, query_a, query_b):
    hash_a, hash_b = _hash(query_a), _hash(query_b)
    assert hash_a == hash_b, (
        f"{case_id}: {query_a!r} and {query_b!r} are a documented collision "
        f"and no longer collide ({hash_a!r} vs {hash_b!r}). If the gap was "
        f"closed on purpose, move this pair to MUST_DIFFER and update "
        f"everything that still discloses it -- not a fixed list, so find "
        f"them: compute_semantic_hash's docstring, the docstring of the IR "
        f"node that drops the construct, README (its `semantic_hash` section, "
        f"plus any boundary section that describes the construct), the "
        f"CHANGELOG entry that filed it, and the matching KNOWN_MERGES row "
        f"in examples/semantic_hash_demo.py, which is failing beside this."
    )


def test_no_battery_pair_discriminates_on_an_unmodelled_blob():
    """Every query in this file must build IR that carries no source text.

    A ``MUST_DIFFER`` pair proves nothing if the builder did not model either
    side. ``raw_text`` is in the digest payload for every node below the root,
    with only ``QueryIR``'s own copy excluded, so two queries differing in
    *any* text hash apart the moment one of them reaches a node that records
    its own source. A discriminator written against such a shape passes for a
    reason unrelated to the field it claims to guard, and would keep passing
    if that field were deleted. The risk is concrete: an operator that lowers
    to ``UnknownExpr`` carries ``raw_text``, so its direction pair would pass
    green through the exact regression it is meant to catch. Asserting the
    whole battery is text-free is cheaper than reasoning about it pair by
    pair.

    The check covers more than the ``Unknown*`` classes by construction: the
    carrier set is derived from ``model_fields`` at run time, so a node is
    covered from the moment it gains a ``raw_text`` field. Nobody has to
    name it here.
    """
    offenders: dict[str, list[str]] = {}
    for query in sorted({q for _, a, b in MUST_DIFFER + MUST_EQUAL + KNOWN_COLLISIONS for q in (a, b)}):
        ir = parse(query).to_ir()
        carriers = sorted(
            f"{type(n).__name__}({n.raw_text!r})" for n in walk(ir)
            if n is not ir and "raw_text" in type(n).model_fields and n.raw_text
        )
        if carriers:
            offenders[query] = carriers
    assert not offenders, (
        "these queries did not lower cleanly -- their nodes carry source "
        f"text into the digest: {offenders}"
    )
