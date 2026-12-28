# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Eddie Allan

"""Syntactic and semantic query analysis over Microsoft's ``KustoCode`` (Tier 1)."""

import hashlib
import warnings
from typing import Literal, get_args

from .._text import Utf16Offsets
from ..bridge import ColumnSymbol, FunctionSymbol, KustoFacts, TableSymbol
from ..reflection import syntax_kinds as _syntax_kinds
from ..spans import SourceRef, TextSpan, TimeExpr
from .schema_state import FunctionSchema, build_global_state  # re-exported
from .walker import (  # re-exported
    KustoWalker,
    iter_elements,
    node_name,
    node_text,
    node_to_dict,
)

__all__ = [
    "FunctionSchema",
    "KustoWalker",
    "build_global_state",
    "collect_nodes",
    "find_source_references",
    "find_table_references",
    "find_time_expressions",
    "get_operator_chain",
    "get_operator_stats",
    "get_referenced_columns",
    "get_referenced_functions",
    "get_structural_hash",
    "get_tables_semantic",
    "get_tables_syntactic",
    "get_time_range",
    "iter_elements",
    "node_name",
    "node_text",
    "node_to_dict",
    "replace_table",
]


def collect_nodes(syntax, predicate) -> list:
    """Walk the syntax tree; return every node where ``predicate(node)`` is truthy.

    The walker visits every node in source order, calling ``predicate`` once
    per node, so an analyzer needs no ``KustoWalker`` subclass of its own.

    Example:
        # every FilterOperator in the query, in source order
        filters = collect_nodes(syntax, lambda n: str(n.Kind) == "FilterOperator")

    """
    results = []

    class _Collector(KustoWalker):
        def pre_visit(self, node):
            if predicate(node):
                results.append(node)

    _Collector().visit(syntax)
    return results


# Functions a query uses to work with time whose return type does not say so.
# The return type is reflection's only signal: `format_datetime` and
# `format_timespan` return strings; `datetime_diff`, `datetime_part`,
# `dayofmonth`, `dayofyear`, `getyear`, `getmonth`, `hourofday`, `monthofyear`
# and `weekofyear` return numbers; `bin_auto` resolves its return type from the
# query's own `query_bin_auto_size` at the call site. Twelve entries below are
# invisible to `time_functions()` for that reason; the rest overlap it and are
# listed anyway, so this set reads as the intended list. No property on a
# FunctionSymbol says "temporal", so the curation is a hand-written, reviewable
# judgement about what a reader of a detection rule cares about.
_TEMPORAL_RELEVANT = frozenset({
    "ago", "now",
    "bin", "bin_at", "bin_auto", "floor",
    "startofday", "endofday", "startofweek", "endofweek",
    "startofmonth", "endofmonth", "startofyear", "endofyear",
    "datetime_add", "datetime_diff", "datetime_part",
    "datetime_local_to_utc", "datetime_utc_to_local",
    "dayofmonth", "dayofweek", "dayofyear",
    "getyear", "getmonth", "hourofday", "monthofyear", "weekofyear",
    "format_datetime", "format_timespan",
    "make_datetime", "make_timespan",
    "todatetime", "totimespan",
    "unixtime_seconds_todatetime", "unixtime_milliseconds_todatetime",
    "unixtime_microseconds_todatetime", "unixtime_nanoseconds_todatetime",
})

# The other half of the judgement: arithmetic functions reflection reports as
# temporal only because one overload returns a timespan. `time_functions()`
# answers "what can this return", and `abs(1h)` does return a timespan. The
# question both consumers here ask is "is this call about time", and for `abs`
# the answer is no in every usage. `floor` stays out of this set because
# `floor(TimeGenerated, 1h)` is a real bucketing idiom, so it is hand-listed
# above. Add a name here only when its temporal claim is purely an artifact of
# an overload; see ``reflection._safe_return_type_name``.
_NON_TEMPORAL_ARITHMETIC = frozenset({"abs"})

# See kustology.reflection.time_functions for the reflected source.
try:
    from ..reflection import time_functions as _time_functions

    _TIME_FUNCS = (_time_functions() | _TEMPORAL_RELEVANT) - _NON_TEMPORAL_ARITHMETIC
except Exception:  # pragma: no cover — defensive
    _TIME_FUNCS = _TEMPORAL_RELEVANT - _NON_TEMPORAL_ARITHMETIC

_STRUCTURAL_NOISE_KINDS = frozenset({"List", "SeparatedElement"})

# Every SyntaxKind that names a token — punctuation and identifiers. Keyword
# kinds stay out, since `JoinKeyword`, `EvaluateKeyword`, `AscKeyword` and the
# rest end in "Keyword", so they still contribute their kind to the hash, which
# makes `sort by a asc` differ from `desc` and `render timechart` from
# `barchart`. The set is derived once from the enum and closed, because
# substring-matching "Token" also catches ``TokenLiteralExpression`` (the value
# half of ``kind=inner``) and ``TokenName``, which are not tokens. See
# :func:`get_structural_hash`.
_TOKEN_KINDS = frozenset(k for k in _syntax_kinds() if k.endswith("Token"))


def _is_token_kind(kind: str) -> bool:
    """Return True when ``kind`` names a token rather than a node.

    ``syntax_kinds()`` returns empty rather than raising when enum reflection
    fails. The suffix fallback keeps the hash's meaning stable; without it
    every token kind would silently fold into the hash.
    """
    if _TOKEN_KINDS:
        return kind in _TOKEN_KINDS
    return kind.endswith("Token")  # pragma: no cover — reflection failed


#: Where the binder found a function; see :func:`get_referenced_functions`.
FunctionOrigin = Literal["builtin", "schema", "local"]

_TIME_LITERAL_KINDS = frozenset({
    "DateTimeLiteralExpression", "TimespanLiteralExpression",
})


# The node kinds that stand in a source position, mapped to the ``kind`` of
# :class:`~kustology.spans.SourceRef` each one produces. A ``NameReference``
# there names a table; the other three are sources a query reads without
# naming one. All four parse into the same positions, so the walk below
# reaches them without a branch of its own.
_SOURCE_EXPR_KINDS = {
    "NameReference": "table",
    "FunctionCallExpression": "function",
    "ExternalDataExpression": "externaldata",
    "DataTableExpression": "datatable",
}

# The kinds that carry a name, and so can be shadowed by a ``let``, an ``as``
# alias, or a function parameter.
_NAMED_SOURCE_KINDS = frozenset({"table", "function"})

# The constructs whose body is a scope of its own for ``let`` and ``as`` names.
_BODY_KINDS = frozenset({"FunctionBody", "MacroExpandOperator"})


def _source_name(kind: str, node) -> str | None:
    """Return the name a source of this kind carries, or ``None`` if it has none.

    A ``FunctionCallExpression``'s own ``node_name`` is its whole source text,
    arguments included, so the callee comes from its ``Name`` child.
    """
    if kind == "table":
        return node_name(node)
    if kind == "function":
        return node_name(node.Name)
    return None


def _path_expression_source(node):
    """Yield the trailing source of a PathExpression.

    ``database("d").T`` and ``cluster("c").database("d").T`` name the table
    in the rightmost child, so extraction and replacement target ``T``
    alone, never the ``database(...)`` / ``cluster(...)`` calls. Those calls
    are the left child, so they are not reported as function sources either.
    """
    right = node.GetChild(2)
    if right is None:
        return
    yield from _unwrap_source_expr(right)


def _unwrap_source_expr(node):
    """Yield ``(kind, node)`` for every construct occupying a source position."""
    if node is None:
        return
    kind = str(node.Kind)
    source_kind = _SOURCE_EXPR_KINDS.get(kind)
    if source_kind is not None:
        yield source_kind, node
        return
    if kind == "ParenthesizedExpression" or kind in _STRUCTURAL_NOISE_KINDS:
        for i in range(node.ChildCount):
            yield from _unwrap_source_expr(node.GetChild(i))
        return
    if kind == "PipeExpression":
        # Leftmost child is the source feeding this sub-pipeline.
        yield from _unwrap_source_expr(node.GetChild(0))
        return
    if kind == "PathExpression":
        yield from _path_expression_source(node)
        return


def _is_function_callee(node) -> bool:
    """Return True when this NameReference is the callee of a FunctionCallExpression.

    Uses positional equality (TextStart/Width) because pythonnet returns fresh
    wrapper objects on each .NET property access, making `is` unreliable.
    """
    parent = node.Parent
    if parent is None or str(parent.Kind) != "FunctionCallExpression":
        return False
    callee = parent.GetChild(0)
    return (
        callee is not None
        and callee.TextStart == node.TextStart
        and callee.Width == node.Width
    )


def _is_wildcard_name(node) -> bool:
    """Return True when this NameReference spells a wildcard pattern (``T*``).

    ``union T*`` names a set of tables by pattern. The pattern cannot be looked
    up, and rewriting it would silently change which tables the query reads.
    Only the syntactic walk needs this test: a bound parse gets the binder's
    expansion, a ``GroupSymbol`` for two or more matches and the
    ``TableSymbol`` itself when exactly one table matches.
    """
    name = getattr(node, "Name", None)
    return name is not None and str(name.Kind) == "WildcardedName"


def _block_end(node) -> int:
    """Return where the function or ``macro-expand`` body holding ``node`` ends.

    Outside both, that is the end of the query.
    """
    while node.Parent is not None and str(node.Kind) not in _BODY_KINDS:
        node = node.Parent
    return node.End


def _collect_source_refs(syntax) -> list:
    """Return every ``(kind, name, node)`` in a source position.

    ``kind`` is one of :data:`_SOURCE_EXPR_KINDS`'s values and ``name`` is
    ``None`` for the kinds that carry no name. One entry per occurrence,
    deduplicated by source span and sorted by it, since several of the branches
    below see the same node.

    Four kinds of name occupy a table-source position without being a table,
    and each is excluded here:

    * a name bound by ``let``, from the end of that statement to the end of the
      function or ``macro-expand`` body holding it, or of the query;
    * a name bound by ``| as X``, from the ``as`` operator to the same end;
    * a table-typed parameter of a user-defined function, inside the body of
      the function that declares it;
    * a wildcard pattern such as ``union T*``.

    Every exclusion is positional, because a name is only an alias where it is
    in scope. ``union X, (T | as X)`` reads a real table ``X`` before the ``as``
    that rebinds the name. ``X | count; let X = T | take 1`` reads the table
    ``X`` before the ``let`` binds it, which Microsoft's binder confirms by
    resolving that occurrence to a ``TableSymbol``. In
    ``let f = (T:(a:long)){ let g = (U:(b:long)){ U | count }; union T, U }``
    the ``U`` of ``union T, U`` sits outside ``g``'s body, so it is the real
    table and only ``g``'s own ``U`` is the parameter.

    A ``let`` takes effect after its own statement because it cannot be
    recursive. In ``let T = T | join T on a; T | take 1`` both names on the
    right-hand side are the real table, and only the last ``T`` is the alias.

    A function call is filtered by the same three name-keyed rules, so a
    function the query itself declares is not a source: ``let f = (){ T |
    count }; f() | count`` reports ``T`` alone. The two anonymous kinds carry
    no name, so only the span dedup applies to them.
    """
    # (name, start, end) — where a ``let``, ``as`` or parameter name is in scope.
    scopes: list[tuple[str, int, int]] = []
    refs = []

    class Walker(KustoWalker):
        def pre_visit(self, node):
            kind = str(node.Kind)

            if kind == "LetStatement":
                refs.extend(_unwrap_source_expr(node.GetChild(3)))
                name_node = node.GetChild(1)
                if name_node is not None:
                    scopes.append((node_name(name_node), node.End, _block_end(node)))
                return

            if kind == "FunctionDeclaration":
                # ``Parameters`` and ``Body`` are this declaration's own.
                # Collecting from the whole node would scope a nested
                # declaration's parameters to the outer body, where that name
                # is not bound at all.
                params = getattr(node, "Parameters", None)
                body = getattr(node, "Body", None)
                if params is None or body is None:
                    return
                start = body.TextStart
                end = start + body.Width
                for param in collect_nodes(
                    params, lambda n: str(n.Kind) == "FunctionParameter"
                ):
                    name_and_type = getattr(param, "NameAndType", None)
                    if name_and_type is None:
                        continue
                    param_name = getattr(name_and_type, "Name", None)
                    if param_name is not None:
                        scopes.append((node_name(param_name), start, end))
                return

            if kind == "AsOperator":
                alias = getattr(node, "Name", None)
                if alias is not None:
                    scopes.append((node_name(alias), node.TextStart, _block_end(node)))
                return

            if kind in ("PipeExpression", "ExpressionStatement"):
                refs.extend(_unwrap_source_expr(node.GetChild(0)))
                return

            if kind in ("JoinOperator", "LookupOperator", "FacetOperator"):
                expr = getattr(node, "Expression", None)
                if expr is not None:
                    refs.extend(_unwrap_source_expr(expr))
                return

            if kind == "UnionOperator":
                for i in range(node.ChildCount):
                    refs.extend(_unwrap_source_expr(node.GetChild(i)))
                return

            if kind in ("FindOperator", "SearchOperator"):
                # `find in (T1, T2) …` / `search in (T1, T2) …`. Without this
                # branch they report no tables at all, and replace_table
                # returns the query unchanged with no error.
                in_clause = getattr(node, "InClause", None)
                if in_clause is not None:
                    for el in iter_elements(in_clause.Expressions):
                        refs.extend(_unwrap_source_expr(el))

    Walker().visit(syntax)

    def _is_local(name: str, start: int) -> bool:
        return any(
            name == bound and scope_start <= start < scope_end
            for bound, scope_start, scope_end in scopes
        )

    out = []
    seen = set()
    for source_kind, ref in refs:
        span = (ref.TextStart, ref.Width)
        if span in seen:
            continue
        name = _source_name(source_kind, ref)
        if source_kind in _NAMED_SOURCE_KINDS:
            # `_is_wildcard_name` reads `Name`, which only a NameReference carries.
            if source_kind == "table" and _is_wildcard_name(ref):
                continue
            if not name:
                continue
            if _is_local(name, span[0]):
                continue
        seen.add(span)
        out.append((source_kind, name, ref))
    out.sort(key=lambda ref: (ref[2].TextStart, ref[2].Width))
    return out


def _collect_table_refs(syntax) -> list:
    """Return every ``(name, NameReference node)`` in a table-source position.

    The table half of :func:`_collect_source_refs`, which documents the walk
    and the four exclusions.
    """
    return [
        (name, node)
        for kind, name, node in _collect_source_refs(syntax)
        if kind == "table"
    ]


def _collect_semantic_table_refs(syntax) -> list:
    """Return every (name, node) where node.ReferencedSymbol is a TableSymbol.

    Does NOT dedupe by name — callers that want a set should dedupe themselves.
    """
    refs = []
    for node in collect_nodes(syntax, lambda n: str(n.Kind) == "NameReference"):
        sym = node.ReferencedSymbol
        if sym is not None and isinstance(sym, TableSymbol):
            refs.append((sym.Name, node))
    return refs


def _merge_unresolved_table_refs(syntax) -> list:
    """Return semantic table refs plus the syntactic ones the binder left unresolved.

    A schema is usually partial, and the binder resolves only what it was told
    about. Returning its answer alone drops every unknown table silently, so
    ``replace_table`` rewrites nothing and reports nothing.

    A syntactic ref is added when the binder produced no symbol for that exact
    node (``ReferencedSymbol is None``) and no semantic ref already occupies
    its span. Both lists hold ``NameReference`` nodes, which cannot nest, so
    two refs either share a span exactly or do not overlap at all, leaving no
    partial overlap to arbitrate. The syntactic side is the filtered walk of
    :func:`_collect_table_refs`, so ``let`` and ``as`` aliases, function
    parameters and wildcard patterns stay out of the union.
    """
    merged = _collect_semantic_table_refs(syntax)
    covered = {(node.TextStart, node.Width) for _, node in merged}
    for name, node in _collect_table_refs(syntax):
        span = (node.TextStart, node.Width)
        if span in covered or node.ReferencedSymbol is not None:
            continue
        covered.add(span)
        merged.append((name, node))
    merged.sort(key=lambda ref: (ref[1].TextStart, ref[1].Width))
    return merged


def find_table_references(kusto_code, force_syntactic: bool = False) -> list:
    """Return ``[(name, node), ...]`` for every table reference.

    One entry per occurrence, in source order, in both modes. Use
    ``get_referenced_tables`` for a deduplicated set of names.

    On a bound parse the binder's own references are used, and the syntactic
    walk fills in the tables the supplied schema did not describe, which would
    otherwise vanish. Pass ``force_syntactic=True`` for the syntactic walk
    alone.
    """
    if not force_syntactic and kusto_code.HasSemantics:
        return _merge_unresolved_table_refs(kusto_code.Syntax)
    return _collect_table_refs(kusto_code.Syntax)


def find_source_references(kusto_code, force_syntactic: bool = False) -> list[SourceRef]:
    """Return a :class:`~kustology.spans.SourceRef` for everything the query reads.

    ``kind`` is ``"table"``, ``"function"``, ``"externaldata"``, or
    ``"datatable"``. ``name`` carries the table or function name; an
    ``externaldata`` or ``datatable`` literal has no name and carries ``None``.

    ``span`` covers the name for a table and the whole construct for the other
    three kinds. Where the binder expands a wildcard against a schema with
    exactly one matching table, ``name`` is the table it resolved and ``span``
    still holds the pattern, as :func:`replace_table` describes.

    One entry per occurrence, in source order. Use ``get_referenced_tables``
    for a deduplicated set of table names.

    Tables come from :func:`find_table_references` and inherit its bind state,
    so the node table in ``make-graph``'s ``with`` clause resolves on a bound
    parse only, and ``force_syntactic=True`` picks the syntactic walk for them.
    The other three kinds are syntactic on both paths.

    :func:`get_referenced_functions` answers a different question: every
    function the query calls anywhere, including a scalar call in a ``where``
    clause. A function reaches this list only where it stands as a source.
    """
    offsets = Utf16Offsets(str(kusto_code.Text))
    found = [
        ("table", name, node)
        for name, node in find_table_references(
            kusto_code, force_syntactic=force_syntactic
        )
    ]
    found += [ref for ref in _collect_source_refs(kusto_code.Syntax) if ref[0] != "table"]
    found.sort(key=lambda ref: (ref[2].TextStart, ref[2].Width))
    return [
        SourceRef(kind, name, TextSpan(*offsets.span_to_codepoints(node.TextStart, node.Width)))
        for kind, name, node in found
    ]


def get_tables_syntactic(kusto_code) -> set[str]:
    """Return tables found by the syntactic walk alone, ignoring the binder."""
    return {name for name, _ in _collect_table_refs(kusto_code.Syntax)}


def get_tables_semantic(kusto_code) -> set[str]:
    """Return tables resolved by the binder.

    Requires a bound ``KustoCode``. Strictly the binder's answer: a table the
    supplied schema does not describe is absent from this set.
    ``get_referenced_tables`` and :func:`find_table_references` add those back;
    prefer them unless you want to know what resolved.
    """
    if not kusto_code.HasSemantics:
        raise ValueError(
            "get_tables_semantic requires a bound KustoCode "
            "(use parse(text, schema=...))."
        )
    return {name for name, _ in _collect_semantic_table_refs(kusto_code.Syntax)}


def get_operator_stats(kusto_code) -> dict[str, int]:
    """Count nodes whose ``Kind`` contains ``"Operator"``, keyed by kind.

    Covers the whole tree, including nested pipelines, ``let`` bodies and join
    subqueries. :func:`get_operator_chain` follows only the main pipeline.
    """
    counts: dict[str, int] = {}
    for node in collect_nodes(kusto_code.Syntax, lambda n: "Operator" in str(n.Kind)):
        kind = str(node.Kind)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def get_operator_chain(kusto_code) -> list:
    """Flatten pipe expressions into a left-to-right list of operator nodes.

    The source the pipeline reads from is not an operator and is not in the
    list, so ``T | where a | take 1`` returns two nodes and a bare ``T``
    returns none. Every element is an operator, and ``len()`` is an operator
    count. Read the source from :func:`find_table_references`.

    The walk follows the top-level pipe chain only, so operators inside a
    ``let`` binding, a join's subquery or any other nested pipeline are not
    reported. Use :func:`get_operator_stats` for a count across the whole AST.
    """
    chain = []

    def walk(node):
        if node is None:
            return
        kind = str(node.Kind)
        if kind == "QueryBlock" or kind in _STRUCTURAL_NOISE_KINDS:
            for i in range(node.ChildCount):
                walk(node.GetChild(i))
        elif kind == "ExpressionStatement":
            walk(node.GetChild(0))
        elif kind == "PipeExpression":
            walk(node.GetChild(0))
            chain.append(node.GetChild(2))
        elif "Operator" in kind:
            chain.append(node)

    walk(kusto_code.Syntax)
    return chain


def _is_path_selector(node) -> bool:
    """Return True when this NameReference is the ``.member`` half of a PathExpression.

    ``tostring(InitiatedBy.user.userPrincipalName)`` references exactly one
    column, ``InitiatedBy``. Everything after a dot is a key inside that
    column's dynamic value; no table has a column named ``user`` or
    ``userPrincipalName``, and reporting them as columns sends a caller
    querying a schema for names that cannot exist.

    In ``$left.x`` / ``$right.x`` the selector is a real column of the joined
    table and the ``$``-prefixed half is the macro, so those selectors are
    kept.
    """
    parent = node.Parent
    if parent is None or str(parent.Kind) != "PathExpression":
        return False
    selector = getattr(parent, "Selector", None)
    if (
        selector is None
        or selector.TextStart != node.TextStart
        or selector.Width != node.Width
    ):
        return False
    base = getattr(parent, "Expression", None)
    if base is not None and str(base.Kind) == "NameReference":
        return node_name(base) not in ("$left", "$right")
    return True


def get_referenced_columns(kusto_code, force_syntactic: bool = False) -> set[str]:
    """Return the set of column names referenced in the query.

    Semantic mode keeps only NameReferences whose ReferencedSymbol is a
    ColumnSymbol, so function names and aliases drop out.

    Syntactic mode reconstructs the same answer from position. A name is a
    column unless it occupies one of the positions that are not: a function
    callee, a wildcard pattern, a ``let`` or ``| as`` alias, a ``$``-prefixed
    macro, the selector half of a path into a dynamic value, or a source span
    :func:`find_table_references` already reported as a table. That last test
    is by ``(TextStart, Width)``. Matching on the name drops a genuine column
    spelled like some table in the same query, so
    ``T | where T2 > 1 | join (T2) on a`` would lose ``T2`` from both places at
    once.

    The two modes differ on a column the query creates and never reads back.
    Syntactic mode reports the ``a`` of ``T | extend a = x + y``, because a
    ``SimpleNamedExpression``'s name declaration is a column. Semantic mode
    does not, because the binder attaches a ``ColumnSymbol`` to references and
    there is no reference here. Where the query reads the alias back the two
    agree.
    """
    if not force_syntactic and kusto_code.HasSemantics:
        cols = set()
        for node in collect_nodes(
            kusto_code.Syntax, lambda n: str(n.Kind) == "NameReference"
        ):
            sym = node.ReferencedSymbol
            if sym is not None and isinstance(sym, ColumnSymbol):
                cols.add(sym.Name)
        return cols

    table_spans = {
        (node.TextStart, node.Width)
        for _, node in _collect_table_refs(kusto_code.Syntax)
    }
    let_vars = set()
    as_aliases = set()

    class AliasCollector(KustoWalker):
        def pre_visit(self, node):
            kind = str(node.Kind)
            if kind == "LetStatement":
                name_node = node.GetChild(1)
                if name_node is not None:
                    let_vars.add(node_name(name_node))
            elif kind == "AsOperator":
                # `| as X` is visible for the rest of the query and is not a
                # table span, so nothing else here would exclude it.
                alias = getattr(node, "Name", None)
                if alias is not None:
                    as_aliases.add(node_name(alias))

    AliasCollector().visit(kusto_code.Syntax)

    cols = set()

    class ColumnExtractor(KustoWalker):
        def pre_visit(self, node):
            kind = str(node.Kind)
            if kind == "NameReference":
                if _is_function_callee(node):
                    return
                # A `union T*` pattern is not a column, and wildcards never
                # land in `table_spans`, so the span test cannot exclude it.
                if _is_wildcard_name(node):
                    return
                if (node.TextStart, node.Width) in table_spans:
                    return
                if _is_path_selector(node):
                    return
            elif kind == "NameDeclaration":
                # `extend actor = ...` and `summarize n = count()` create a
                # column. A named parameter's `kind=`, a `let` name and an
                # `| as` alias share this node kind; only a
                # `SimpleNamedExpression` names a projected column.
                parent = node.Parent
                if parent is None or str(parent.Kind) != "SimpleNamedExpression":
                    return
            else:
                return
            name = node_name(node)
            if not name or name in let_vars or name in as_aliases:
                return
            # `$left` / `$right` and other `$`-prefixed names are KQL macros.
            if name.startswith("$"):
                return
            cols.add(name)

    ColumnExtractor().visit(kusto_code.Syntax)
    return cols


def _function_origin(kusto_code, symbol) -> str:
    """Return where the binder found ``symbol``, as a ``FunctionOrigin``."""
    if kusto_code.Globals.IsBuiltInFunction(symbol):
        return "builtin"
    if kusto_code.Globals.IsDatabaseFunction(symbol):
        return "schema"
    return "local"


def get_referenced_functions(
    kusto_code,
    force_syntactic: bool = False,
    *,
    origin: FunctionOrigin | None = None,
) -> set[str]:
    """Return the set of function names called in the query.

    Semantic mode reads ``ReferencedSymbol`` and keeps only ``FunctionSymbol``
    references, so user-defined and let-bound functions resolve to their
    declared names and built-ins to their canonical ones. Syntactic mode falls
    back to ``NameReference`` nodes in a function-callee position. It is fast,
    needs no schema, and cannot distinguish a built-in from a let-bound
    callable of the same name.

    ``origin`` keeps only the functions the binder found in one place:
    ``"schema"`` for one the schema declares, ``"local"`` for one the query
    defines with ``let``, and ``"builtin"`` for one of Microsoft's. The binder
    decides for each reference, so one name can have two origins in a query.
    ``ValueError`` is raised where nothing was bound to ask.

    Semantic mode leaves out a name the binder could not resolve, such as
    ``NoSuch()`` or ``workspace("w").F()``. Read ``diagnostics`` for those.
    """
    if origin is not None:
        if origin not in get_args(FunctionOrigin):
            raise ValueError(
                f"origin must be one of {get_args(FunctionOrigin)}; got {origin!r}."
            )
        if force_syntactic or not kusto_code.HasSemantics:
            raise ValueError(
                "origin requires a bound parse: use parse(text, schema=...) without "
                "force_syntactic. A parse given a schema is still unbound if "
                "Microsoft's analyzer failed; see its diagnostics."
            )
    syntax = kusto_code.Syntax

    if not force_syntactic and kusto_code.HasSemantics:
        funcs = set()
        for node in collect_nodes(
            syntax, lambda n: str(n.Kind) == "NameReference"
        ):
            sym = node.ReferencedSymbol
            if sym is None or not isinstance(sym, FunctionSymbol):
                continue
            if origin is None or _function_origin(kusto_code, sym) == origin:
                funcs.add(sym.Name)
        return funcs

    return {
        node_name(node)
        for node in collect_nodes(
            syntax,
            lambda n: str(n.Kind) == "NameReference" and _is_function_callee(n),
        )
    }


def _is_plugin_callee(node) -> bool:
    """Return True when this NameReference names the plug-in of an ``evaluate``.

    ``evaluate bag_unpack(d)`` parses as a plain ``FunctionCallExpression``
    directly under the ``EvaluateOperator``, so the plug-in name is an ordinary
    identifier with nothing in the tree to mark it. The grandparent's kind
    distinguishes it.
    """
    parent = node.Parent
    if parent is None or str(parent.Kind) != "FunctionCallExpression":
        return False
    if not _is_function_callee(node):
        return False
    grandparent = parent.Parent
    return grandparent is not None and str(grandparent.Kind) == "EvaluateOperator"


def get_structural_hash(kusto_code) -> str:
    """Return a SHA256 over the AST shape, a "same query modulo the data" fingerprint.

    The hash is blind to literal values, so ``x == 1`` and ``x == 5`` hash
    alike. It is blind to identifiers — table, column and ordinary function
    names — so ``Alpha | where beta == 1`` matches ``Gamma | where delta == 1``
    and ``tolower(x)`` matches ``toupper(x)``. Whitespace and comments are
    invisible too. It is not a logical-equivalence hash: parenthesization and
    other cosmetic rewrites change it.

    It is sensitive to the keyword value of every named parameter and to the
    plug-in an ``evaluate`` names: ``join kind=inner`` against
    ``kind=leftanti``, ``union kind=inner`` against ``kind=outer``,
    ``evaluate bag_unpack(d)`` against ``evaluate pivot(d)``. Those values
    select the operator's semantics, so folding them together would claim two
    genuinely different queries are one shape.

    A named parameter whose value is an ordinary literal stays invisible:
    ``union isfuzzy=true`` hashes as ``isfuzzy=false`` does, and
    ``parse flags='i'`` as ``flags='m'``. Blindness to literals is the property
    this hash exists for. Only the enumerated-keyword values (a
    ``TokenLiteralExpression``) are kept.
    """
    parts = []

    class HashWalker(KustoWalker):
        def pre_visit(self, node):
            kind = str(node.Kind)
            if kind in _STRUCTURAL_NOISE_KINDS:
                return
            if _is_token_kind(kind):
                return
            if kind == "TokenLiteralExpression":
                # `kind=inner` / `hint.strategy=shuffle`: the value is one of a
                # closed set of keywords, not data.
                parts.append(f"{kind}:{node_text(node)}")
                return
            if kind == "NameReference" and _is_plugin_callee(node):
                parts.append(f"{kind}:{node_name(node)}")
                return
            parts.append(kind)

    HashWalker().visit(kusto_code.Syntax)
    return hashlib.sha256("".join(parts).encode()).hexdigest()


def find_time_expressions(kusto_code) -> list[TimeExpr]:
    """Return one :class:`~kustology.spans.TimeExpr` per time-related expression.

    ``start`` and ``length`` are code-point offsets into the query text, so
    ``query[start:start + length]`` is the reported ``text``.

    The list holds, in source order, time-function calls (``ago``, ``now``,
    ``bin``, ...) plus standalone datetime and timespan literals that are not
    already inside a matched call.

    One entry per construct. A matched call nested inside another matched call
    is reported at the outer one only, so ``startofday(now())`` is a single
    expression whose span covers the whole of it. A temporal call inside a
    non-temporal one has nothing matched around it and is still reported, so
    ``tostring(now())`` yields ``now()``.

    Treat the result as a discovery aid. It is syntactic: it includes bare
    ``now()``, bare ``1h`` operands and the operands of ``!between``, with no
    indication of which bound a given expression is or whether it constrains
    the query's time column at all. Resolving an effective time window also
    needs let-resolution, awareness of which column is temporal, and negation
    handling; build that on the tier-2 IR.

    The match is on the callee's name, so a function that is temporal in its
    usual usage is reported in all of them. ``floor`` is hand-listed because
    ``floor(TimeGenerated, 1h)`` buckets time exactly as ``bin`` does, which
    over-reports numeric ``floor(x, 1)`` as well. ``abs`` is subtracted:
    reflection lists it as returning a timespan because of the
    ``abs(timespan)`` overload, and no usage of it is about time.
    """
    fn_ranges: list[tuple[int, int]] = []  # (start, end) of matched time-function calls
    out = []

    def _within_function(start: int, end: int) -> bool:
        return any(fs <= start and end <= fe for fs, fe in fn_ranges)

    class FnPass(KustoWalker):
        def pre_visit(self, node):
            if str(node.Kind) != "FunctionCallExpression":
                return
            callee = node.GetChild(0)
            if callee is None:
                return
            if node_name(callee) not in _TIME_FUNCS:
                return
            start = node.TextStart
            end = start + node.Width
            # `startofday(now())` is one expression. The walk is pre-order, so
            # an enclosing match is already recorded when the argument is
            # reached; reporting both gives the caller two overlapping spans
            # for one construct. A suppressed range is a subset of the one that
            # suppressed it, so the literal pass below stays correct without it.
            if _within_function(start, end):
                return
            fn_ranges.append((start, end))
            out.append((node_text(node), start, node.Width))

    FnPass().visit(kusto_code.Syntax)

    class LiteralPass(KustoWalker):
        def pre_visit(self, node):
            if str(node.Kind) not in _TIME_LITERAL_KINDS:
                return
            start = node.TextStart
            end = start + node.Width
            if _within_function(start, end):
                return
            out.append((node_text(node), start, node.Width))

    LiteralPass().visit(kusto_code.Syntax)

    seen = set()
    deduped = []
    for entry in out:
        key = (entry[1], entry[2])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(entry)
    deduped.sort(key=lambda t: t[1])
    # Translated last: the dedup, the nesting test and the sort compare .NET
    # offsets against each other, where the unit cancels out and the two unit
    # systems are monotonic. Only the value handed back indexes a Python ``str``.
    offsets = Utf16Offsets(str(kusto_code.Text))
    return [
        TimeExpr(text, *offsets.span_to_codepoints(start, width))
        for text, start, width in deduped
    ]


def get_time_range(kusto_code) -> list[TimeExpr]:
    """Return :func:`find_time_expressions`'s result under this deprecated name.

    The name promises a resolved range but returns a discovery list, which
    leads callers to use it as a lookback extractor and get wrong answers.
    """
    warnings.warn(
        "get_time_range() is deprecated; use find_time_expressions(). It "
        "returns a source-ordered discovery list of time expressions — "
        "including bare now(), bare operands and !between operands — not a "
        "resolved time range.",
        DeprecationWarning,
        stacklevel=2,
    )
    return find_time_expressions(kusto_code)


def _quote_table_name(new_name: str) -> str:
    """Return ``new_name`` in a form that parses as one table name.

    Microsoft's own ``KustoFacts.BracketNameIfNecessary`` decides, because
    "needs quoting" is a property of the grammar. A hand-rolled
    ``re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*")`` test passes every KQL keyword
    through bare, which is the silent failure the quoting exists to prevent:
    ``replace_table("A", "project")`` emits ``project | count``, a query that
    validates with zero diagnostics and reads no table at all. Such a test also
    escapes wrongly, so a name containing a newline produces a broken literal.

    The helper returns the name unchanged when it is usable bare (``Z_9``),
    ``['name']`` when it is not, and the double-quoted form (``["o'brien"]``)
    when the name contains an apostrophe.
    """
    return str(KustoFacts.BracketNameIfNecessary(new_name))


def replace_table(kusto_code, old_name: str, new_name: str, force_syntactic: bool = False) -> str:
    """Rename every reference to ``old_name`` to ``new_name``; return the new text.

    ``new_name`` is emitted verbatim when it is a bare identifier and in KQL's
    bracketed form, ``['my-new-table']``, when it is not. A hyphenated or
    spaced table name is legal in Kusto and illegal as a bare identifier, so
    pasting one in raw produces a query that parses as arithmetic and reads no
    table at all. Both names must be non-empty strings; an empty one raises
    ``ValueError`` instead of deleting the table name from the query.

    Rewrites the spans ``find_table_references`` reports, minus wildcard
    patterns. On a bound parse that includes tables the supplied schema does
    not describe: the binder cannot resolve them, and they are still in the
    query and still have to be retargeted. Names that only look like tables
    (``let`` and ``as`` aliases, function parameters) are left alone, and so is
    a shadowed alias, while the binding's own right-hand side is rewritten.

    A wildcard is never rewritten, in either mode. The binder expands
    ``union T*`` against a schema with exactly one match straight to that
    ``TableSymbol``, so ``replace_table("T1", "Z")`` would otherwise rewrite
    the span holding the text ``T*`` and emit ``union Z``: a name the caller
    never wrote over a pattern they did, silently narrowing which tables the
    query reads as soon as a second ``T…`` table exists. The reference is still
    reported, and ``get_referenced_tables`` says ``{'T1'}``; it cannot be
    retargeted this way.
    """
    for label, value in (("old_name", old_name), ("new_name", new_name)):
        if not isinstance(value, str):
            raise TypeError(
                f"replace_table {label} must be a str; got {type(value).__name__}."
            )
        if not value:
            raise ValueError(f"replace_table {label} must be a non-empty table name.")

    replacement = _quote_table_name(new_name)
    refs = find_table_references(kusto_code, force_syntactic=force_syntactic)
    seen = set()
    replacements = []
    for name, node in refs:
        if name != old_name or _is_wildcard_name(node):
            continue
        key = (node.TextStart, node.Width)
        if key in seen:
            continue
        seen.add(key)
        replacements.append(key)

    text = kusto_code.Text
    offsets = Utf16Offsets(str(text))
    for start, length in sorted(replacements, key=lambda t: t[0], reverse=True):
        # ``TextStart``/``Width`` count UTF-16 code units; ``text`` is a Python
        # ``str``, indexed by code point. Splicing at the untranslated offset
        # cuts the wrong characters once the query holds an astral character.
        start, length = offsets.span_to_codepoints(start, length)
        text = text[:start] + replacement + text[start + length:]
    return text
