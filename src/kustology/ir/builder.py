# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Eddie Allan

"""Build a :class:`QueryIR` from Microsoft's parsed KustoCode.

Two entry points: :meth:`IRBuilder.build` (string in, IR out, parses+binds)
and :meth:`IRBuilder.build_from_code` (use when the caller already has a
``KustoCode``, for example via :meth:`kustology.KustoQuery.to_ir`).

The handled-SyntaxKind sets are exposed as :attr:`HANDLED_OPERATOR_KINDS`,
:attr:`HANDLED_EXPR_KINDS` and :attr:`HANDLED_STATEMENT_KINDS` for the
coverage audit script.
"""

from __future__ import annotations

import logging
from typing import Any, ClassVar, Literal

from .._text import Utf16Offsets
from ..bridge import (  # re-export-friendly; also triggers CLR init
    GlobalState,
    KustoCode,
    ensure_invariant_culture,
)

# The diagnostic codes live in one module: a second spelling of "KS204" is the
# drift a DLL refresh turns into a silent behavior split. The two sets are
# different sizes; ``services`` documents why.
from ..services import _UNKNOWN_NAME_CODES, _analyze_guarded

# The walker helpers live in Tier 1 so consumers walking the .NET tree can
# reach them without the [ir] extra; the private aliases keep call sites terse.
from ..utils.walker import iter_elements as _iter_elements
from ..utils.walker import node_text as _node_text
from ._builder_helpers import (
    ARITHMETIC_OPS,
    COLUMN_NAMED_AGGREGATES,
    PERCENTILE_AGGREGATES,
    extract_hints,
    extract_named_param,
    is_table_symbol,
    is_wildcarded_name,
    literal_kind_for,
    literal_value_and_ticks,
    map_semantic_info,
    named_param_name,
    named_param_value,
    path_heads,
    path_table_name,
    percentile_token,
    qualifier_argument,
    read_external_data,
    read_named_params,
    read_row_schema,
    read_to_typeof,
    retarget_spans_to_codepoints,
    table_symbol_columns,
    to_span,
    visit_name,
)
from .expr import (
    And,
    AnyExpr,
    Between,
    BinOp,
    BracketedExpr,
    CaseExpr,
    ColumnRef,
    CompoundNamedExpr,
    DataTableExpr,
    ElementExpr,
    Exists,
    ExternalDataExpr,
    FuncCall,
    GraphElementRef,
    LetValueRef,
    LiteralExpr,
    NamedExpr,
    Not,
    Or,
    PathExpr,
    QualifierName,
    RegexMatch,
    SetMembership,
    StarExpr,
    SubqueryExpr,
    ToScalarExpr,
    TypedNameDecl,
    TypeOfExpr,
    UnaryOp,
    UnknownExpr,
)
from .query import (
    AliasStmt,
    AnyStatement,
    AsOp,
    AssertSchemaOp,
    Assignment,
    ConsumeOp,
    CountOp,
    DataTableSource,
    Diagnostic,
    DistinctOp,
    EvaluateOp,
    ExecuteAndCacheOp,
    ExtendOp,
    ExternalDataSource,
    FacetOp,
    FilterOp,
    FindOp,
    ForkBranch,
    ForkOp,
    FuncCallSource,
    GetSchemaOp,
    GraphMarkComponentsOp,
    GraphMatchOp,
    GraphPattern,
    GraphPatternEdge,
    GraphPatternNode,
    GraphShortestPathsOp,
    GraphToTableOp,
    GraphToTableOutput,
    GraphWhereEdgesOp,
    GraphWhereNodesOp,
    ImplicitSource,
    InvokeOp,
    JoinOp,
    LetBinding,
    LetFunction,
    LetFunctionParameter,
    LetRef,
    LookupOp,
    MacroExpandOp,
    MakeGraphNodes,
    MakeGraphOp,
    MakeSeriesAggregate,
    MakeSeriesOp,
    MvApplyOp,
    MvExpandColumn,
    MvExpandOp,
    Operator,
    ParseKvOp,
    ParseOp,
    ParseWhereOp,
    PartitionOp,
    PatternMatch,
    PatternStmt,
    Pipeline,
    PrintOp,
    ProjectAwayOp,
    ProjectByNamesOp,
    ProjectKeepOp,
    ProjectOp,
    ProjectRenameOp,
    ProjectReorderOp,
    QueryIR,
    QueryParametersStmt,
    RangeOp,
    RenderOp,
    ReorderKey,
    RestrictStmt,
    SampleDistinctOp,
    SampleOp,
    ScanOp,
    ScanStep,
    SearchOp,
    SerializeOp,
    SetOptionStmt,
    SortKey,
    SortOp,
    SummarizeOp,
    TableRef,
    TabularSchema,
    TakeOp,
    TopHittersOp,
    TopNestedLevel,
    TopNestedOp,
    TopOp,
    UnionOp,
    UnknownOp,
    UnknownSource,
)
from .spans import Span

logger = logging.getLogger(__name__)

# Bridge import above already triggered AddReference("Kusto.Language").
#
# ``IncludeTrivia`` sets how much surrounding trivia a node's ``ToString()``
# renders. The no-argument overload is ``All``, which prepends the node's
# leading trivia: the newline, indentation and ``// comment`` sitting between
# the previous token and this one. ``Minimal`` renders the node's own source,
# no leading trivia, interior comments folded to a line break.
from Kusto.Language.Syntax import (
    AliasStatement,
    ExpressionStatement,
    FunctionDeclaration,
    IncludeTrivia,
    LetStatement,
    MacroExpandOperator,
    PatternStatement,
    QueryParametersStatement,
    RestrictStatement,
    SetOptionStatement,
)


def _is_time_func_name(name: str) -> bool:
    """Return True when ``name`` is a known KQL time function.

    Reflects ``Kusto.Language.Functions``, then subtracts
    ``_NON_TEMPORAL_ARITHMETIC``, the same subtraction ``utils.analysis``
    applies to ``_TIME_FUNCS``. Sharing it keeps this field and
    ``find_time_expressions()`` from drifting: ``time_functions()`` classifies
    by return type, so ``abs`` qualifies on ``abs(timespan)`` alone and would
    otherwise set ``FuncCall.is_time_func`` on ``abs(x)`` over a numeric
    column.

    Falls back to a substring check (``time``/``ago``/``now``) when reflection
    is unavailable.
    """
    try:
        from ..reflection import time_functions
        from ..utils.analysis import _NON_TEMPORAL_ARITHMETIC
        return name in time_functions() and name not in _NON_TEMPORAL_ARITHMETIC
    except Exception:  # pragma: no cover — defensive
        lower = name.lower()
        return "time" in lower or "ago" in lower or "now" in lower


# Non-operator .NET node kinds that put an expression in tabular position.
# ``_is_tabular_rhs`` matches every other tabular right-hand side by the
# ``…Operator`` suffix, the .NET class hierarchy's own marker for a query
# operator; query operators appear only in tabular position.
_TABULAR_RHS_KINDS = frozenset({
    "PipeExpression",         # let A = T | where …
    "MaterializeExpression",  # let A = materialize(T | where …)
    "DataTableExpression",    # let A = datatable(a:int)[1, 2]
    "ExternalDataExpression", # let A = externaldata(a:string)["https://x"]
})


# The four KQL null/empty tests and the polarity each carries. The set is
# closed and small; a "starts with ``isnot``" name test would claim any future
# ``isnotXxx`` function as a null test.
_NULL_TEST_POLARITY: dict[str, Literal["inclusion", "exclusion"]] = {
    "isnotnull": "inclusion",
    "isnotempty": "inclusion",
    "isnull": "exclusion",
    "isempty": "exclusion",
}


# ``ARITHMETIC_OPS`` lives in ``_builder_helpers`` because the binder reads it
# too. Case sensitivity and polarity are categories of comparison, so a
# ``BinOp`` over an arithmetic operator records ``None`` for both.


def _is_case_sensitive_op(op: str) -> bool | None:
    """Return whether a KQL binary operator compares case-sensitively.

    ``None`` means the question does not apply: an arithmetic operator
    compares no text, so ``a + 1`` has no answer to report.

    The operator's suffix drives the answer, which covers the negated string
    operators (``!has``, ``!contains``, ``!startswith``, ``!endswith``,
    ``!hasprefix``, ``!hassuffix``) and any operator a DLL refresh brings. An
    allow-list of member names gives a wrong answer for every spelling it
    misses.

    KQL's rule, in the order it has to be applied:

    * arithmetic -> ``None``, the question does not apply
    * ``_cs`` suffix -> sensitive (``has_cs``, ``!contains_cs``)
    * ``~`` suffix -> insensitive (``=~``, ``!~``)
    * ``:`` -> insensitive. ``search Col:'x'`` is Microsoft's documented
      shorthand for ``Col has 'x'``, a term match, and term matches fold
      case. It matches none of the stems below, so without its own arm it
      falls through to the comparison default and reports the two equivalent
      spellings as comparing differently.
    * string operators -> insensitive by default, negation included
    * everything else, that is the comparisons -> sensitive
    """
    if op in ARITHMETIC_OPS:
        return None
    if op.endswith("_cs"):
        return True
    if op.endswith("~"):
        return False
    if op == ":":
        return False
    return not op.lstrip("!").startswith(_CASE_INSENSITIVE_OP_STEMS)


# Stems of the KQL string operators, which fold case unless suffixed ``_cs``.
# Matched as a prefix after stripping a leading ``!`` so negated and future
# suffixed forms are covered without listing each one.
_CASE_INSENSITIVE_OP_STEMS = (
    "has", "contains", "startswith", "endswith", "matches",
)


def _as_bool(value: str | None) -> bool:
    """Read a boolean named parameter (``isfuzzy=true``) as a Python bool.

    ``extract_named_param`` renders a boolean literal in .NET's spelling,
    ``"True"`` / ``"False"``. KQL's own lowercase spelling and the ``1`` /
    ``0`` form the grammar admits are accepted too. Anything else, an
    unwritten parameter included, is ``False``, the operator's behavior when
    the flag is absent.
    """
    return value is not None and value.strip().lower() in ("true", "1")


def _is_tabular_rhs(expr: Any) -> bool:
    """Return True when ``expr`` stands in tabular position.

    Two positions ask this and must answer it the same way: a ``let``
    right-hand side (``let A = T | where …``) and the tail expression of a
    function body (``let f = () { T | where … }``). The grammar puts the same
    expression in both, so one predicate serves both and they cannot drift.

    Covers the operator-rooted forms (``union``/``range``/``search``/``print``/
    ``find``, plus any operator Microsoft adds later), the four non-operator
    tabular kinds, a bare ``NameReference`` the binder resolved to a table,
    and a function call whose declared return is a closed table. Both of the
    last two read a binder-resolved symbol (``ReferencedSymbol`` and
    ``ResultType`` respectively), which is why the predicate takes the node
    itself. Unbound, nothing proves ``OtherTable`` or ``imProcessCreate(...)``
    is tabular, and the builder does not guess one into existence. A ``let``
    whose use site proves the call tabular is rewritten afterwards by
    :func:`_infer_tabular_lets`; this predicate reads the right-hand side
    alone. See the bind-state divergence documented on
    :func:`~kustology.ir.transforms.compute_semantic_hash`.

    ``ExternalDataExpression`` is one of the four.
    :class:`~kustology.ir.query.ExternalDataSource` gives ``_visit_pipeline``
    a source class to build around, so ``let X = externaldata(...)`` lands on
    ``rhs_pipeline`` like every other tabular binding. That makes
    ``rhs_pipeline is not None`` a reliable test for a tabular binding.
    """
    net_kind = str(type(expr).__name__)
    if net_kind.endswith("Operator") or net_kind in _TABULAR_RHS_KINDS:
        return True
    if net_kind == "NameReference":
        return is_table_symbol(getattr(expr, "ReferencedSymbol", None))
    if net_kind == "FunctionCallExpression":
        return is_table_symbol(getattr(expr, "ResultType", None))
    return False


def _collect_inner_tables(node: Any) -> list[str]:
    """Collect a let binding's distinct table names, in first-seen order.

    ``node`` is whichever of the binding's ``rhs_pipeline`` / ``rhs_function``
    is populated. The walk is ``find_all``-based, so it accepts any model and
    reaches a function's body as it reaches a pipeline's operators.

    ``TableRef`` only. A hop to an earlier binding is a ``LetRef``; use
    ``find_all(node, LetRef)`` for the aliases.
    """
    from .query import TableRef
    from .walk import find_all

    seen: list[str] = []
    for ref in find_all(node, TableRef):
        if ref.name not in seen:
            seen.append(ref.name)
    return seen


def _collect_inner_sources(node: Any) -> list[tuple[str, str | None]]:
    """Collect a let binding's non-table sources, in first-seen order.

    ``node`` is read as in :func:`_collect_inner_tables`. Entries are
    ``("function", name)``, ``("externaldata", None)`` and
    ``("datatable", None)``, the same kind vocabulary
    :class:`~kustology.spans.SourceRef` uses. Tables stay on ``inner_tables``.
    """
    from .query import DataTableSource, ExternalDataSource, FuncCallSource
    from .walk import walk

    seen: list[tuple[str, str | None]] = []
    for src in walk(node):
        entry: tuple[str, str | None]
        if isinstance(src, FuncCallSource):
            entry = ("function", src.name)
        elif isinstance(src, ExternalDataSource):
            entry = ("externaldata", None)
        elif isinstance(src, DataTableSource):
            entry = ("datatable", None)
        else:
            continue
        if entry not in seen:
            seen.append(entry)
    return seen


def _collect_inner_time_exprs(node: Any) -> list[Any]:
    """Collect a let binding's time-function calls, in walk order.

    ``node`` is read as in :func:`_collect_inner_tables`. Time literals are
    already reachable through ``rhs_pipeline`` / ``rhs_function``; this
    surfaces the calls (``ago``, ``now``, ``bin``, ...) a lookback analyzer
    needs without re-walking the tree.
    """
    from .expr import FuncCall
    from .walk import find_all

    return [fc for fc in find_all(node, FuncCall) if fc.is_time_func]


def _infer_tabular_lets(bindings: list[LetBinding], roots: list[Pipeline]) -> None:
    """Rewrite a bare ``let x = f(...)`` that a later tabular use proves tabular.

    Unbound, nothing in ``let pce = imProcessCreate(...); pce | where ...``
    says the call returns a table, so the binding lands on ``rhs_expr`` while
    the same query bound against a ``FunctionSchema`` lands on
    ``rhs_pipeline``. The use site settles it: a ``LetRef`` in source position
    of a pipeline that goes on to pipe into an operator, or that sits nested
    inside one, can only name something tabular -- and that pipeline can be
    the query's own top-level pipeline, or a later binding's own right-hand
    side, as in the two-step idiom ``let pce = f(...); let recent = pce |
    where ...; recent | count``, where ``recent``'s own pipeline proves
    ``pce``.

    A top-level bare use (``let s = f(); s``) proves nothing -- that query
    returns whatever the call returns -- so it is left alone.

    ``roots`` are the pipelines a top-level use can stand in: the query's own
    ``main_pipeline`` and ``additional_pipelines``, or a function body's
    ``body_pipeline``. Every other pipeline reached from them, or from a
    binding's own ``rhs_pipeline`` / ``rhs_function.body_pipeline``, is
    nested. Every one of those pipelines already exists before this pass
    rewrites anything -- the only field it ever sets is a fresh
    ``FuncCallSource`` pipeline with no ``LetRef`` source, so nothing this
    pass writes can itself supply a proof -- which is why one pass over the
    full set suffices.
    """
    from .walk import find_all

    search_roots: list[Pipeline] = list(roots)
    for binding in bindings:
        if binding.rhs_pipeline is not None:
            search_roots.append(binding.rhs_pipeline)
        if (
            binding.rhs_function is not None
            and binding.rhs_function.body_pipeline is not None
        ):
            search_roots.append(binding.rhs_function.body_pipeline)

    proved: set[str] = set()
    for root in search_roots:
        for pipeline in find_all(root, Pipeline):
            source = pipeline.source
            if not isinstance(source, LetRef):
                continue
            # Identity, not equality: two structurally identical pipelines
            # compare equal under pydantic, so ``in`` would read a nested
            # pipeline as the top-level one it happens to match. The identity
            # check is against the original ``roots``, not ``search_roots``:
            # a binding's own ``rhs_pipeline`` is never one of the query's
            # top-level pipelines, so it is always "nested" for this test,
            # the same way a ``join (a)`` operand's pipeline is.
            if pipeline.operators or not any(pipeline is r for r in roots):
                proved.add(source.name)
    if not proved:
        return

    for binding in bindings:
        fc = binding.rhs_expr
        if binding.name not in proved or not isinstance(fc, FuncCall):
            continue
        # ``result_schema`` stays unset: this pass runs on an unbound parse,
        # where there is no declared return to read columns from.
        binding.rhs_pipeline = Pipeline(
            source=FuncCallSource(name=fc.name, args=fc.args, span=fc.span),
            operators=[],
        )
        binding.rhs_expr = None
        # Where a rewritten binding's index fields are recomputed. An index
        # field derived from the right-hand side belongs in this block.
        binding.inner_tables = _collect_inner_tables(binding.rhs_pipeline)
        binding.inner_sources = _collect_inner_sources(binding.rhs_pipeline)
        binding.inner_time_exprs = _collect_inner_time_exprs(binding.rhs_pipeline)


class IRBuilder:
    """Build a :class:`QueryIR` from a Microsoft Kusto syntax tree.

    Dispatch tables are explicit (sets, not method-ref dicts) so the audit
    script can read them statically without instantiating the builder.
    """

    HANDLED_OPERATOR_KINDS = frozenset({
        "FilterOperator", "ExtendOperator", "SummarizeOperator", "JoinOperator",
        "LookupOperator", "PartitionByOperator", "PartitionOperator", "ProjectOperator",
        "ProjectAwayOperator", "ProjectKeepOperator", "ProjectReorderOperator",
        "ProjectRenameOperator", "ProjectByNamesOperator", "DistinctOperator",
        "TakeOperator", "SampleOperator", "SortOperator", "TopOperator",
        "TopHittersOperator", "SearchOperator", "UnionOperator",
        "MakeSeriesOperator", "MvExpandOperator", "MvApplyOperator",
        "ParseOperator", "ParseWhereOperator", "AsOperator", "RangeOperator",
        "RenderOperator", "EvaluateOperator",
        "CountOperator", "PrintOperator",
        "FacetOperator", "GetSchemaOperator", "InvokeOperator", "FindOperator",
        "ForkOperator", "ScanOperator", "SerializeOperator", "ConsumeOperator",
        "AssertSchemaOperator", "ExecuteAndCacheOperator", "ParseKvOperator",
        "SampleDistinctOperator", "TopNestedOperator", "MakeGraphOperator",
        "MacroExpandOperator", "GraphMatchOperator",
        "GraphMarkComponentsOperator", "GraphShortestPathsOperator",
        "GraphToTableOperator", "GraphWhereEdgesOperator",
        "GraphWhereNodesOperator",
    })

    HANDLED_EXPR_KINDS = frozenset({
        "ParenthesizedExpression", "NameReference", "NameDeclaration",
        "NameAndTypeDeclaration", "TypedColumnReference",
        "PathExpression", "ElementExpression",
        "SimpleNamedExpression", "CompoundNamedExpression", "BracketedExpression",
        "PrefixUnaryExpression", "StarExpression", "LiteralExpression",
        "CompoundStringLiteralExpression",
        "DynamicExpression",
        "BinaryExpression",
        "OrderedExpression",
        # OrderedExpression is an ordering key, handled by the sort and
        # reorder key readers instead of ``_visit_expr``; lowering it to its
        # inner expression drops ``asc``/``desc`` and ``nulls first``/``last``.
        # It stays listed because the kind is modeled, and dropping it would
        # make the coverage audit report a handled shape as unhandled.
        #
        # Four owners, found by parsing each construct and walking to the
        # nearest ``*Operator`` ancestor of every ``OrderedExpression``:
        #
        #   SortOperator (``sort by`` / ``order by``)  -> ``_visit_sort_key``
        #   TopOperator (``top N by``)                 -> ``_visit_sort_key``
        #   ProjectReorderOperator                     -> ``_visit_reorder_key``
        #   TopNestedOperator (``top-nested … by x asc``)
        #       -> ``_visit_top_nested``, which unwraps the OrderedExpression
        #          itself: the wrapper appears only when the level wrote a
        #          direction, so the aggregate reaches ``_visit_assignment``
        #          either way.
        #
        # A fifth owner needs its own case, or that shape lands on
        # ``UnknownExpr`` while this list claims coverage -- the way a missing
        # ``ProjectReorderOperator`` arm loses the column identity a bare
        # ``project-reorder x`` keeps.
        "InExpression", "HasAnyExpression", "HasAllExpression",
        "BetweenExpression", "FunctionCallExpression", "MaterializeExpression",
        "TypeOfLiteralExpression",
        # MaterializeExpression is handled by ``_visit_pipeline``: the
        # grammar admits ``materialize`` only as a ``let`` right-hand side,
        # where ``_TABULAR_RHS_KINDS`` routes it to a nested ``Pipeline``. It
        # stays listed because the kind is modeled; dropping it would make the
        # coverage audit report a handled shape as unhandled.
        "ToScalarExpression", "PipeExpression", "ExternalDataExpression",
        "DataTableExpression",
        # DataTableExpression is handled in both positions: source position
        # via ``_visit_pipeline`` (its own or a ``let`` right-hand side's) and
        # expression position via ``_visit_expr``, the value set of a
        # membership test -- `in ((datatable(x:string)["v", "w"]))`. Covering
        # only the source position lets the expression-position shape parse
        # clean and fall through to ``UnknownExpr``, a miss the audit cannot
        # see. Both branches share ``_read_datatable`` so the two readings
        # cannot drift.
        "MakeSeriesExpression",
        "ForkExpression",
        # ForkExpression joins the same two: handled, but by the
        # ``ForkOperator`` branch of ``_visit_operator``, which reads its
        # ``NameEquals`` into ``ForkBranch.name`` and its ``Expression`` into
        # a nested ``Pipeline``.
    })

    # The statement kinds that are neither ``let`` nor a tabular expression,
    # built by ``_visit_statements`` into ``QueryIR.statements``: five
    # statement classes plus the satellite nodes each reader descends into.
    # Listing a satellite claims its contents reach the IR, so
    # ``OptionValueClause`` (the ``=value`` of ``set``) belongs; the ``set``
    # keyword does not.
    #
    # Every entry names a real class in ``Kusto.Language.Syntax``, the
    # contract ``HANDLED_OPERATOR_KINDS`` and ``HANDLED_EXPR_KINDS`` keep and
    # ``test_schema_tags.py`` enforces over all three. Keyword SyntaxKinds
    # (``QueryParametersKeyword``, ``SetKeyword``, ``DeclareKeyword``, and the
    # 270-odd others) are token kinds with no node class behind them, so all
    # of them stay in the audit's ``unhandled`` set; claiming a handful and
    # not the rest would make the set mean two things at once.
    #
    # ``FunctionParameter`` / ``DefaultValueDeclaration`` /
    # ``PrimitiveTypeExpression`` are absent too: ``LetFunction`` reads all
    # three, and the kind the audit tracks for that shape is
    # ``NameAndTypeDeclaration``, which ``HANDLED_EXPR_KINDS`` carries.
    HANDLED_STATEMENT_KINDS = frozenset({
        "SetOptionStatement", "OptionValueClause",
        "QueryParametersStatement",
        "PatternStatement", "PatternDeclaration", "PatternMatch",
        "PatternPathParameter", "PatternPathValue",
        "AliasStatement",
        "RestrictStatement", "RestrictStatementWithClause",
    })

    def __init__(self, global_state: GlobalState | None = None):
        """Bind against ``global_state``, or ``GlobalState.Default`` if none is given."""
        self.global_state = global_state or GlobalState.Default
        # Names bound by ``let`` statements already visited in this build.
        # Reset per build so a reused builder cannot leak names between
        # queries. See ``_visit_pipeline``'s source-position branch.
        self._let_names: set[str] = set()
        # Names bound by the parameters of the function declaration being
        # visited, empty everywhere else. A parameter shadows a same-named
        # ``let`` for the length of the body, so the reading sites check this
        # set as well as ``_let_names``. :meth:`_visit_function_declaration`
        # saves and restores both.
        self._param_names: set[str] = set()
        # Names the enclosing operator declared as a scope: a ``scan`` step
        # name, a graph pattern element name. Empty everywhere else. A
        # ``PathExpression`` whose left name is in this set is a qualified
        # column reference, not a table read or a dynamic access. Every
        # visitor that fills it restores it in a ``finally``, the way
        # ``_visit_function_body`` restores ``_param_names``.
        self._qualifier_names: set[str] = set()
        # The graph pattern element names alone, a subset of
        # ``_qualifier_names``. A bare name in this set is the element itself
        # and builds a ``GraphElementRef``; a bare ``scan`` step name stays a
        # ``ColumnRef``, so the two scopes are read separately here even
        # though they share the qualified path above.
        self._element_names: set[str] = set()

    # -- entry points ----------------------------------------------------

    def build(self, query: str, *, semantic_hash: bool = False) -> QueryIR:
        """Parse and bind ``query``, then build its IR.

        Use :meth:`build_from_code` when the caller already has a
        ``KustoCode``.

        Binding happens against ``self.global_state``, which defaults to
        ``GlobalState.Default``: Kusto's own vocabulary and no deployment's
        data. Everything built in resolves there, which is where a schemaless
        build's literal and built-in types come from. The **database** is
        empty: no tables, user functions, external tables,
        materialized views, entity groups or stored query results, and no
        cluster list. Every name that has to come from a database is
        unresolvable, so those diagnostics describe how the IR was built
        rather than what the caller wrote, and the unknown-name family is
        filtered out (:data:`_UNKNOWN_NAME_CODES`). To keep those rows with a
        real ``global_state``, call :meth:`build_from_code` directly.

        If Microsoft's analyzer crashes on the query the build still returns
        an IR, taken from the unanalyzed parse, with one kustology ``Error``
        diagnostic naming the .NET exception. See
        :func:`kustology.services._analyze_guarded` for why that fallback is
        harmless for ``semantic_hash`` and what it costs everywhere else.

        ``semantic_hash`` behaves as in :meth:`build_from_code`.

        Raises ``ValueError`` when ``query`` parses to anything but a
        ``QueryBlock``. A control command roots in a ``CommandBlock``, whose
        arguments are not query positions.
        """
        code, failure = _analyze_guarded(
            lambda: KustoCode.ParseAndAnalyze(query, self.global_state),
            lambda: KustoCode.Parse(query),
        )
        ir = self.build_from_code(
            code, ignore_unknown_tables=True, semantic_hash=semantic_hash,
        )
        if failure is not None:
            # No span: the failure is a fault in the analyzer, not a region of
            # the query. ``diagnostics`` is not in the hash payload, so
            # appending after the build does not stale ``semantic_hash``.
            ir.diagnostics.append(Diagnostic(
                message=failure["message"],
                severity=failure["severity"],
                code=failure["code"],
                category=failure["category"],
                detail=failure.get("detail"),
            ))
        return ir

    def build_from_code(
        self,
        code: KustoCode,
        *,
        ignore_unknown_tables: bool = False,
        semantic_hash: bool = False,
    ) -> QueryIR:
        """Build the IR from an already-parsed ``KustoCode``.

        ``ignore_unknown_tables`` drops the whole unknown-name family from
        :attr:`QueryIR.diagnostics`: :data:`_UNKNOWN_NAME_CODES`, twelve codes
        of which KS204 ("the name X does not refer to any known table") is
        one. Set it when the binding used globals the caller never chose: the
        schemaless paths, :meth:`build` and
        :meth:`kustology.KustoQuery.to_ir` on an unbound parse, analyze
        against ``GlobalState.Default`` for literal and built-in types alone,
        and every name in the query is unresolvable there by construction.

        The parameter names the table case callers reach for; the filter
        covers the whole family -- ``KS205`` on `union isfuzzy=true`,
        ``KS207`` on a `cluster(...)` qualifier, ``KS211`` on an ASIM parser
        function, ``KS142`` on a `T*` wildcard. Some of those carry ``Error``
        severity, so a consumer gating on
        ``any(d.severity == "Error" for d in ir.diagnostics)`` would flip on a
        call where the caller asked for no schema at all.

        A parse the caller bound with their own schema keeps every one of
        them: there, a name the schema does not describe is a real error.

        ``semantic_hash=True`` computes the digest during the build with
        :func:`~kustology.ir.transforms.compute_semantic_hash`, the larger
        part of a build. The default defers it to the first read of
        :attr:`QueryIR.semantic_hash`, which computes and memoizes it then.

        Raises ``ValueError`` when ``code`` is rooted in anything but a
        ``QueryBlock``. A control command roots in a ``CommandBlock``, whose
        arguments are not query positions. Read
        :attr:`kustology.KustoQuery.is_command` first.
        """
        root = code.Syntax
        root_kind = str(root.Kind)
        # Covers ``build()`` too, which routes here. A command block's
        # arguments are not query positions, so every visitor below would
        # read a shape it was not written for and emit IR that looks like a
        # query's.
        if root_kind != "QueryBlock":
            raise ValueError(
                f"The Tier 2 IR models a QueryBlock; this parse is a {root_kind}. "
                "Read KustoQuery.is_command and command_kinds before building "
                "IR from it."
            )

        # Kusto evaluates a literal against the culture live at the moment of
        # access, and the visits below read literal values.
        ensure_invariant_culture()

        raw_text = str(code.Text)

        diagnostics: list[Diagnostic] = []
        for diag in code.GetDiagnostics():
            code_val: str | None = None
            category_val: str | None = None
            try:
                if diag.Code:
                    code_val = str(diag.Code)
            except Exception as e:  # pragma: no cover
                logger.debug("diagnostic Code probe fell through: %s", e)
            if ignore_unknown_tables and code_val in _UNKNOWN_NAME_CODES:
                continue
            try:
                if diag.Category:
                    category_val = str(diag.Category)
            except Exception as e:  # pragma: no cover
                logger.debug("diagnostic Category probe fell through: %s", e)
            diagnostics.append(Diagnostic(
                message=str(diag.Message),
                severity=str(diag.Severity),
                span=Span(text_start=diag.Start, width=diag.Length),
                code=code_val,
                category=category_val,
            ))

        self._let_names = set()
        self._param_names = set()
        self._qualifier_names = set()
        self._element_names = set()
        let_bindings: list[LetBinding] = []
        # ``GetDescendants`` is recursive, so each sweep has to pick out the
        # query's own statements. A statement inside a ``FunctionDeclaration``
        # is in scope only there and is built by
        # ``_visit_function_declaration`` into ``LetFunction.body_lets`` /
        # ``.body_query_parameters``; hoisting it here declares it twice.
        #
        # A ``declare pattern`` body is the same case by another route: its
        # braces hold a ``FunctionBody`` owned by a ``PatternMatch``, so a
        # ``FunctionDeclaration`` filter alone misses it, and
        # ``PatternMatch.body_lets`` already owns the ``let`` written there.
        for ls in root.GetDescendants[LetStatement]():
            if not self._is_a_top_level_statement(ls):
                continue
            binding = self._visit_let_statement(ls)
            let_bindings.append(binding)
            # Registered after its own right-hand side is visited, so
            # ``let A = A | where …`` and a forward reference still name what
            # the cluster has; resolving them to the binding would be a guess.
            self._let_names.add(binding.name)

        # After the ``let`` sweep, so a statement naming an earlier binding
        # reads the binding instead of guessing a column -- ``restrict access
        # to (V)`` over a ``let``-bound view needs this. Every ``let`` is
        # registered by now wherever the statement sits, matching KQL: a
        # ``let`` is in scope for the whole query.
        statements = self._visit_statements(root)

        main_pipeline: Pipeline | None = None
        # Every tabular statement, not only the first: dropping the rest
        # gives ``T | count; U | count`` the IR of ``T | count``, same nodes
        # and same ``semantic_hash``, with the second statement unreachable
        # through ``walk``/``find_all``. A function body's tabular tail hangs
        # off the ``FunctionBody`` instead of being an ``ExpressionStatement``,
        # so ``let f = (x:long) { T | where a > x }; T | count`` reports one.
        # The ancestor filter is the belt to those braces: a statement a
        # future grammar puts in a body lands in the body.
        additional_pipelines: list[Pipeline] = []
        expr_stmts = [
            st for st in root.GetDescendants[ExpressionStatement]()
            if self._is_a_top_level_statement(st)
        ]
        # No ``.Expression is None`` guard, checked against the parser rather
        # than assumed: every ``ExpressionStatement`` constructor call in
        # Kusto.Language either takes a non-null ``Expression`` off a
        # successful grammar match or returns no statement at all
        # (``QueryParser.ParseQueryBlockStatement``: ``if (expr != null)
        # return new ExpressionStatement(expr); return null;``). A malformed
        # source ("T |", "let", bare ";") probes to a placeholder
        # ``NameReference`` (``IsMissing``, zero-width), never a null. The
        # sibling guard on ``LetStatement.Expression`` is unreachable for the
        # same reason (``Required(Expression, CreateMissingExpression)``) and
        # stays there as the belt its own ``pragma: no cover`` discloses.
        if expr_stmts:
            main_pipeline = self._visit_pipeline(expr_stmts[0].Expression)
            for st in expr_stmts[1:]:
                additional_pipelines.append(self._visit_pipeline(st.Expression))
        if not main_pipeline:
            main_pipeline = self._visit_pipeline(root)

        ir = QueryIR(
            raw_text=raw_text,
            let_bindings=let_bindings,
            statements=statements,
            main_pipeline=main_pipeline,
            additional_pipelines=additional_pipelines,
            diagnostics=diagnostics,
        )
        # Every pipeline exists by now, so a binding the query only proves
        # tabular at its use site can be rewritten against those use sites.
        _infer_tabular_lets(ir.let_bindings, [ir.main_pipeline, *ir.additional_pipelines])
        # Every span above came from .NET and counts UTF-16 code units; the
        # IR is a Python surface and reports code points. Spans are volatile,
        # so this cannot move ``semantic_hash`` whichever order the two run in.
        retarget_spans_to_codepoints(ir, Utf16Offsets(raw_text))
        if semantic_hash:
            _ = ir.semantic_hash  # compute now rather than on first read
        return ir

    # -- statements that are neither ``let`` nor tabular ------------------

    @staticmethod
    def _is_a_top_level_statement(node: Any) -> bool:
        """Return True when ``node`` is one of the *query's* own statements.

        ``GetDescendants`` is recursive, so every statement sweep needs this:
        a statement inside a ``let``-function body, a ``declare pattern`` arm,
        or a ``macro-expand`` body belongs to that construct and is built
        there instead. Each ancestor kind below owns a body the grammar fills
        with statements. A construct that opens such a body and is missing
        from this list has its statements built twice, once here and once by
        the visitor that owns the body.
        """
        return (
            node.GetFirstAncestor[FunctionDeclaration]() is None
            and node.GetFirstAncestor[PatternStatement]() is None
            and node.GetFirstAncestor[MacroExpandOperator]() is None
        )

    def _visit_statements(self, root: Any) -> list[AnyStatement]:
        """Build every non-``let``, non-tabular statement, in source order.

        Five .NET classes, one sweep each, merged on ``TextStart``. The sort
        is what makes the list source order: a ``set`` scopes what follows it,
        so ``set querytrace; alias database d = …`` and the same two
        statements the other way round are different queries, and a per-kind
        concatenation renders them identically.

        The ancestor filter excludes a different subset per body kind. A
        ``FunctionBody`` admits only ``let`` and ``QueryParametersStatement``
        beside its tail expression (the other four are a parse error there),
        so a ``FunctionDeclaration`` or ``PatternStatement`` ancestor only
        ever excludes a ``QueryParametersStatement``, which lands on
        ``LetFunction.body_query_parameters``. A ``macro-expand`` body admits
        all five kinds beside ``let`` (probed on a real parse), each landing
        on ``MacroExpandOp.body_statements`` (:meth:`_visit_macro_expand`)
        instead of here, so a ``MacroExpandOperator`` ancestor excludes the
        full set.
        """
        found: list[tuple[int, Any]] = []
        for net_cls, visit in (
            (SetOptionStatement, self._visit_set_option_statement),
            (QueryParametersStatement, self._visit_query_parameters_statement),
            (PatternStatement, self._visit_pattern_statement),
            (AliasStatement, self._visit_alias_statement),
            (RestrictStatement, self._visit_restrict_statement),
        ):
            for st in root.GetDescendants[net_cls]():
                if not self._is_a_top_level_statement(st):
                    continue
                found.append((st.TextStart, visit(st)))
        return [stmt for _, stmt in sorted(found, key=lambda pair: pair[0])]

    def _visit_set_option_statement(self, node: Any) -> SetOptionStmt:
        value_clause = getattr(node, "ValueClause", None)
        value = (
            getattr(value_clause, "Expression", None)
            if value_clause is not None else None
        )
        return SetOptionStmt(
            name=visit_name(node.Name),
            value=self._visit_expr(value) if value is not None else None,
        )

    def _visit_query_parameters_statement(self, node: Any) -> QueryParametersStmt:
        return QueryParametersStmt(
            parameters=self._read_function_parameters(
                getattr(node, "Parameters", None),
            ),
        )

    def _visit_pattern_statement(self, node: Any) -> PatternStmt:
        declaration = getattr(node, "Pattern", None)
        if declaration is None:
            # ``declare pattern P;``, the forward declaration. A pattern with
            # an empty body is a different statement, so the flag records this
            # one instead of it being inferred from empty lists.
            return PatternStmt(name=visit_name(node.Name), declared_only=True)

        parameters = [
            self._visit_typed_name(el) for el in _iter_elements(declaration.Parameters)
        ]
        path_parameter_node = getattr(declaration, "PathParameter", None)
        path_parameter = (
            self._visit_typed_name(path_parameter_node.Parameter)
            if path_parameter_node is not None else None
        )
        return PatternStmt(
            name=visit_name(node.Name),
            parameters=parameters,
            path_parameter=path_parameter,
            matches=[
                self._visit_pattern_match(pm)
                for pm in _iter_elements(declaration.Patterns)
            ],
        )

    def _visit_pattern_match(self, node: Any) -> PatternMatch:
        """Build one arm of a pattern body.

        The body is a ``FunctionBody``, the same node class a ``let``-declared
        function's body is, so :meth:`_visit_function_body` reads it. A
        ``let`` written inside a pattern arm is then scoped and dispatched
        exactly as one written inside a function.
        """
        values = getattr(node, "ParameterValues", None)
        path_value_node = getattr(node, "PathValue", None)
        path_value = (
            getattr(path_value_node, "Value", None)
            if path_value_node is not None else None
        )
        body = getattr(node, "Body", None)
        # The discarded slot is ``body_query_parameters``: a
        # ``declare query_parameters`` inside a pattern arm is a parse error
        # (probed: KS005 "Expected: }"), so ``PatternMatch`` has no field for
        # it.
        body_lets, _, body_pipeline, body_expr = self._visit_function_body(
            body, shadowed=set(),
        )
        return PatternMatch(
            values=[
                self._visit_expr(el) for el in _iter_elements(values.Expressions)
            ] if values is not None else [],
            path_value=(
                self._visit_expr(path_value) if path_value is not None else None
            ),
            body_lets=body_lets,
            body_pipeline=body_pipeline,
            body_expr=body_expr,
            body_span=to_span(body if body is not None else node),
        )

    def _visit_alias_statement(self, node: Any) -> AliasStmt:
        return AliasStmt(
            name=visit_name(node.Name),
            expression=self._visit_expr(node.Expression),
        )

    def _visit_restrict_statement(self, node: Any) -> RestrictStmt:
        with_clause = getattr(node, "WithClause", None)
        properties: list[tuple[str, str]] = []
        if with_clause is not None:
            # ``.Properties`` holds ``NamedParameter``s, the node
            # ``parse-kv``'s ``with (...)`` clause uses, read the same way. A
            # dict would collapse a repeated name onto its last value.
            for prop in _iter_elements(with_clause.Properties):
                prop_name = named_param_name(prop)
                prop_value = named_param_value(prop)
                if prop_name is not None and prop_value is not None:
                    properties.append((prop_name, prop_value))
        return RestrictStmt(
            expressions=[
                self._visit_expr(el) for el in _iter_elements(node.Expressions)
            ],
            properties=properties,
        )

    def _visit_typed_name(self, node: Any) -> TypedNameDecl:
        """Read a ``name:type`` declaration, whatever the builder makes of it.

        ``_visit_expr``'s ``NameAndTypeDeclaration`` branch is the one reader
        of this shape, so a pattern parameter's declared type is read exactly
        as a ``parse`` capture's is. The fallback keeps an error-recovery node
        that carries no type from dropping the parameter.
        """
        decl = self._visit_expr(node)
        if isinstance(decl, TypedNameDecl):
            return decl
        return TypedNameDecl(  # pragma: no cover — defensive
            name=visit_name(node),
            declared_type="unknown",
            span=to_span(node),
        )

    # -- let statements --------------------------------------------------

    def _visit_let_statement(self, ls: Any) -> LetBinding:
        """Build one :class:`LetBinding` from a .NET ``LetStatement``.

        ``ls.Expression`` carries the right-hand side and its .NET class says
        which shape it is:

        * ``FunctionDeclaration``  -> ``rhs_function``
        * anything tabular (see :func:`_is_tabular_rhs`, which includes a
          ``NameReference`` the binder resolved to a table) -> ``rhs_pipeline``
        * anything else            -> ``rhs_expr``

        Parentheses are unwrapped first. ``let A = (T | where …)`` is the
        dominant Sentinel idiom and arrives as a ``ParenthesizedExpression``
        wrapping the ``PipeExpression``; dispatching on the wrapper's class
        drops the whole subtree into ``rhs_expr`` as an ``UnknownExpr``.
        Unwrapping is safe for the scalar path too: ``_visit_expr`` unwraps
        parens itself, so ``let m = (toscalar(...))`` still yields a
        ``ToScalarExpr``.

        A bare ``NameReference`` is tabular only when the binder proves it
        (``let A = OtherTable`` with a schema); unbound it stays an
        expression.
        """
        name = visit_name(ls.Name)
        span = to_span(ls)
        expr = getattr(ls, "Expression", None)
        while expr is not None and str(type(expr).__name__) == "ParenthesizedExpression":
            expr = getattr(expr, "Expression", None)
        if expr is None:  # pragma: no cover — defensive
            return LetBinding(name=name, span=span)

        if str(type(expr).__name__) == "FunctionDeclaration":
            function = self._visit_function_declaration(expr)
            return LetBinding(
                name=name,
                span=span,
                rhs_function=function,
                inner_tables=_collect_inner_tables(function),
                inner_sources=_collect_inner_sources(function),
                inner_time_exprs=_collect_inner_time_exprs(function),
            )

        if _is_tabular_rhs(expr):
            pipeline = self._visit_pipeline(expr)
            return LetBinding(
                name=name,
                span=span,
                rhs_pipeline=pipeline,
                inner_tables=_collect_inner_tables(pipeline),
                inner_sources=_collect_inner_sources(pipeline),
                inner_time_exprs=_collect_inner_time_exprs(pipeline),
            )

        return LetBinding(name=name, span=span, rhs_expr=self._visit_expr(expr))

    def _read_function_parameters(self, params: Any) -> list[LetFunctionParameter]:
        """Read a ``SyntaxList[SeparatedElement[FunctionParameter]]``.

        Two node kinds hand over this list: a ``FunctionDeclaration``
        (through its ``FunctionParameters`` wrapper, hence the unwrap at that
        call site) and a ``QueryParametersStatement`` (directly). One reader
        keeps ``let f = (p:long=1) {…}`` and
        ``declare query_parameters(p:long=1)`` from drifting apart.

        Each ``FunctionParameter`` carries a ``NameAndType`` (the ``p:long``,
        read through ``_visit_expr``'s ``NameAndTypeDeclaration`` branch) and
        an optional ``DefaultValue`` whose ``.Value`` is the literal.
        """
        out: list[LetFunctionParameter] = []
        if params is None:
            return out
        for param in _iter_elements(params):
            name_and_type = getattr(param, "NameAndType", None)
            if name_and_type is None:  # pragma: no cover — defensive
                continue
            default_clause = getattr(param, "DefaultValue", None)
            default_value = (
                getattr(default_clause, "Value", None)
                if default_clause is not None else None
            )
            out.append(LetFunctionParameter(
                decl=self._visit_typed_name(name_and_type),
                default=self._visit_expr(default_value)
                if default_value is not None else None,
            ))
        return out

    def _visit_function_body(
        self, body: Any, *, shadowed: set[str],
    ) -> tuple[list[LetBinding], list[QueryParametersStmt], Pipeline | None, AnyExpr | None]:
        """Read a ``FunctionBody``: its statements, then its tail.

        The grammar restricts the statement list to ``let`` and
        ``declare query_parameters``. The ``let``s are built in order and
        registered as they go, so each is visible to the ones after it and to
        the tail. The tail dispatches through :func:`_is_tabular_rhs`, the
        predicate a ``let`` right-hand side uses, so a tabular tail becomes a
        pipeline and a scalar one an expression.

        ``shadowed`` holds the names the declaration binds, a
        ``let``-function's parameters. Both it and ``_let_names`` are restored
        in ``finally``, so nothing the body declares or shadows survives it.
        The shadow is textual, which keeps it, and ``semantic_hash`` with it,
        independent of whether a schema was supplied.

        Two owners: :meth:`_visit_function_declaration` and
        :meth:`_visit_pattern_match`, whose ``declare pattern`` arm holds a
        ``FunctionBody`` too. A pattern arm passes ``shadowed=set()``: a
        pattern's parameters are matched against the arm's values, not bound
        as names inside the body.
        """
        body_lets: list[LetBinding] = []
        body_query_parameters: list[QueryParametersStmt] = []
        body_pipeline: Pipeline | None = None
        body_expr: AnyExpr | None = None
        if body is None:  # pragma: no cover — defensive
            return body_lets, body_query_parameters, body_pipeline, body_expr

        saved_params = self._param_names
        saved_lets = set(self._let_names)
        self._param_names = saved_params | shadowed
        try:
            stmts = getattr(body, "Statements", None)
            if stmts is not None:
                for st in _iter_elements(stmts):
                    net_kind = str(type(st).__name__)
                    if net_kind == "LetStatement":
                        binding = self._visit_let_statement(st)
                        body_lets.append(binding)
                        self._let_names.add(binding.name)
                    elif net_kind == "QueryParametersStatement":
                        body_query_parameters.append(
                            self._visit_query_parameters_statement(st),
                        )
                    # Anything else here is a parser error-recovery
                    # placeholder: the grammar admits no third statement kind.
            tail = getattr(body, "Expression", None)
            while tail is not None and str(type(tail).__name__) == "ParenthesizedExpression":
                tail = getattr(tail, "Expression", None)
            if tail is not None:
                if _is_tabular_rhs(tail):
                    body_pipeline = self._visit_pipeline(tail)
                else:
                    body_expr = self._visit_expr(tail)
        finally:
            self._param_names = saved_params
            self._let_names = saved_lets

        # The body is its own scope, so its own tail is the only use site that
        # can prove one of its ``let``s tabular.
        if body_pipeline is not None:
            _infer_tabular_lets(body_lets, [body_pipeline])

        return body_lets, body_query_parameters, body_pipeline, body_expr

    def _visit_function_declaration(self, node: Any) -> LetFunction:
        """Build a :class:`LetFunction` from a .NET ``FunctionDeclaration``.

        ``node.Parameters`` is a ``FunctionParameters`` wrapper whose own
        ``.Parameters`` is the list :meth:`_read_function_parameters` reads;
        ``node.Body`` is the ``FunctionBody`` :meth:`_visit_function_body`
        reads, under a shadow of the parameter names.
        """
        outer = getattr(node, "Parameters", None)
        params = self._read_function_parameters(
            getattr(outer, "Parameters", None) if outer is not None else None,
        )

        # A missing keyword is a null reference across the pythonnet boundary;
        # a *recovered* one is a zero-width token, which is the parser saying
        # the query did not write it either.
        view_kw = getattr(node, "ViewKeyword", None)
        is_view = view_kw is not None and getattr(view_kw, "Width", 0) > 0

        body = getattr(node, "Body", None)
        if body is None:  # pragma: no cover — defensive
            return LetFunction(
                is_view=is_view, parameters=params, body_span=to_span(node),
            )

        body_lets, body_query_parameters, body_pipeline, body_expr = (
            self._visit_function_body(
                body, shadowed={p.decl.name for p in params},
            )
        )

        return LetFunction(
            is_view=is_view,
            parameters=params,
            body_lets=body_lets,
            body_query_parameters=body_query_parameters,
            body_pipeline=body_pipeline,
            body_expr=body_expr,
            body_span=to_span(body),
        )

    # -- pipeline / operator dispatch ------------------------------------

    def _visit_pipeline(self, node: Any) -> Pipeline:
        """Fold a pipe chain into a :class:`Pipeline` -- one source, then its operators in order."""
        operators: list[Any] = []
        # The placeholder records the node's own text. A constant would make
        # every unmodeled source hash the same, and an unmodeled shape is the
        # one whose provenance a consumer needs. ``UnknownExpr`` and
        # ``UnknownOp`` follow the same rule.
        source: (
            TableRef | LetRef | FuncCallSource | DataTableSource
            | ExternalDataSource | ImplicitSource | UnknownSource | Pipeline
        ) = UnknownSource(raw_text=_node_text(node), span=to_span(node))

        def walk(n: Any) -> None:
            nonlocal source
            if not n:
                return
            kind = str(type(n).__name__)

            if kind == "PipeExpression":
                walk(n.Expression)
                walk(n.Operator)
                return

            if kind == "ParenthesizedExpression":
                # `join (T)` and `join (T | where X)` arrive wrapped in parens;
                # without unwrapping the RHS pipeline gets UnknownSource.
                walk(n.Expression)
                return

            if kind == "ForkExpression":
                # `fork`'s branch handling descends to `.Expression` before
                # calling here, so this is the belt to those braces: falling
                # through on a `ForkExpression` leaves a fork branch empty,
                # and a caller reaching one by another route still gets the
                # operators. A `Pipeline` has nowhere to put the `a=` name, so
                # `_visit_operator`'s `ForkOperator` branch records it and
                # does not route through this case.
                walk(n.Expression)
                return

            if kind == "MaterializeExpression":
                # `materialize(P)` at source position becomes a nested Pipeline.
                if isinstance(source, UnknownSource):
                    source = self._visit_pipeline(n.Expression)
                return

            if kind == "PathExpression" and isinstance(source, UnknownSource):
                # `cluster("c").database("d").T` / `database("d").*` / `A.T`.
                # The steps before the last are part of what the query
                # reads, so they ride on the TableRef, or on the
                # FuncCallSource when the path ends in a call.
                qualified = path_table_name(n)
                if qualified is not None and qualified[0]:
                    source = self._visit_table_ref(n)
                    return
                call = n.Selector
                if str(type(call).__name__) == "FunctionCallExpression":
                    source = self._read_call_source(n, call, path_heads(n))
                    return

            if kind == "FunctionCallExpression":
                # User-defined table-valued function at source position
                # (for example `findAnomalies(field) | summarize ...`).
                if isinstance(source, UnknownSource):
                    source = self._read_call_source(n, n, [])
                return

            if kind == "DataTableExpression":
                # `datatable(schema)[values]`, an inline tabular literal. The
                # values are part of the query, so they are modeled instead of
                # collapsing into an argument-less FuncCallSource.
                if isinstance(source, UnknownSource):
                    source = self._visit_datatable(n)
                return

            if kind == "ExternalDataExpression":
                # `externaldata(schema)[uris] with (...)` at source position.
                if isinstance(source, UnknownSource):
                    columns, uris, fmt, props = read_external_data(n)
                    source = ExternalDataSource(
                        columns=columns, uris=uris, format=fmt,
                        properties=props, span=to_span(n),
                    )
                return

            if kind.endswith("Operator"):
                op = self._visit_operator(n)
                if op:
                    operators.append(op)
                return

            if (kind in ("TableReference", "NameReference") or "Reference" in kind) and isinstance(
                source, UnknownSource
            ):
                ref = self._visit_table_ref(n)
                if ref.name.lower() not in (
                    "and", "or", "in", "in~", "has", "has_any", "not", "search",
                ):
                    source = ref

        # A pipeline reads its own source, so the names the enclosing
        # operator declared as a scope do not reach it: the ``n`` in
        # ``graph-match (n)-[e]->(m) project p = toscalar(Tbl | where n > 1)``
        # is a column of ``Tbl``, and both a bare ``n`` and an ``n.p`` here
        # would otherwise report a graph element that pipeline cannot see.
        # Both sets are restored in ``finally``, the way
        # :meth:`_visit_graph_clauses` restores them.
        saved_qualifiers = self._qualifier_names
        saved_elements = self._element_names
        self._qualifier_names = set()
        self._element_names = set()
        try:
            walk(node)
        finally:
            self._qualifier_names = saved_qualifiers
            self._element_names = saved_elements
        # Operators-but-no-explicit-source means the source is implicit (parent
        # rows: union-at-root, mv-apply/partition/fork subqueries, join RHS).
        if isinstance(source, UnknownSource) and operators:
            source = ImplicitSource(span=to_span(node))
        pipeline = Pipeline(source=source, operators=operators)
        # ``node`` is the whole pipe chain, so its ``ResultType`` is the last
        # operator's, or the source's for a source-only pipeline. It is the
        # same symbol the per-operator reads use, so the two cannot drift.
        # ``SchemaAttacher`` recomputes the same value; setting it here gives
        # ``to_ir(attach_schema=False)`` the output shape without paying for
        # the provenance pass.
        columns = table_symbol_columns(getattr(node, "ResultType", None))
        if columns is not None:
            pipeline.result_schema = TabularSchema(columns=columns)
        return pipeline

    def _visit_table_ref(self, node: Any) -> TableRef | LetRef:
        """Read a table named in a naming position, wherever the grammar puts one.

        Three positions share this reading: the pipeline's own source,
        ``search in (A, B)`` and ``find in (T, U)``. A separate reader for the
        last two captures a bare string, which cannot express a qualifier, a
        wildcard or a ``let`` alias, all three of which change what the query
        reads; a string read through ``el.ToString().strip()``
        (``IncludeTrivia.All``) also makes ``find in (// note`` ↵ ``T)`` hash
        differently from ``find in (T)``.

        The distinctions this preserves are the ones
        :class:`~kustology.ir.query.TableRef` documents: ``database('d').T``
        names a table in another database, ``T*`` names a set of tables where
        ``['T*']`` names one table called that, and a name an earlier ``let``
        bound is an alias.
        """
        span = to_span(node)
        if str(type(node).__name__) == "PathExpression":
            qualified = path_table_name(node)
            if qualified is not None and qualified[0]:
                tbl, is_wildcard = qualified
                return TableRef(
                    name=tbl,
                    **self._read_qualifiers(path_heads(node)),
                    is_wildcard=is_wildcard,
                    span=span,
                )
        name_node = getattr(node, "Name", None)
        if name_node is not None:
            name = visit_name(name_node)
        elif hasattr(node, "SimpleName"):
            name = str(node.SimpleName).strip()
        else:
            # ``node_text`` is ``IncludeTrivia.Minimal``. The no-argument
            # ``ToString()`` prepends leading trivia, putting a preceding
            # comment in the table name and from there into ``semantic_hash``.
            name = _node_text(node).strip()
        # A function parameter shadows a same-named ``let`` for the length of
        # the body, so inside one this reads the parameter -- a table handed
        # in, not the query's alias. See ``_visit_function_declaration``.
        if name in self._let_names and name not in self._param_names:
            return LetRef(name=name, span=span)
        return TableRef(
            name=name, is_wildcard=is_wildcarded_name(name_node), span=span,
        )

    def _read_datatable(self, node: Any) -> tuple[list[tuple[str, str]], list[list[AnyExpr]]]:
        """Read a ``DataTableExpression`` into ``(columns, rows)``.

        Shared by the source-position (:class:`DataTableSource`) and
        expression-position (:class:`~kustology.ir.expr.DataTableExpr`)
        branches, so the two readings cannot drift.

        ``node.Values`` is a flat ``SyntaxList``; the parser imposes no row
        structure on it, so the rows come from chunking it by the schema's
        column count. A trailing partial chunk is kept: the query is
        malformed, the parser says so with its own diagnostic, and dropping
        the values would hide what the query wrote.

        The schema comes from :func:`read_row_schema`, the single reader for
        every ``name:type`` list in the grammar.
        """
        columns = read_row_schema(getattr(node, "Schema", None))
        cells = [self._visit_expr(el) for el in _iter_elements(node.Values)]
        width = len(columns) or len(cells) or 1
        rows = [cells[i:i + width] for i in range(0, len(cells), width)]
        return columns, rows

    def _visit_datatable(self, node: Any) -> DataTableSource:
        """Build a :class:`DataTableSource` from a ``DataTableExpression``.

        :meth:`_read_datatable` does the columns/rows read, shared with the
        expression-position branch of ``_visit_expr``.
        """
        columns, rows = self._read_datatable(node)
        return DataTableSource(columns=columns, rows=rows, span=to_span(node))

    def _read_call_source(self, node: Any, call: Any, heads: list[Any]) -> FuncCallSource:
        """Read ``call``, qualified by ``heads``, into a source spanning ``node``."""
        # Syntactic only: a table-valued source name is not looked up through
        # the binder. See ``_read_func_call``.
        name, args = self._read_func_call(call, prefer_symbol=False)
        source = FuncCallSource(
            name=name, args=args, span=to_span(node), **self._read_qualifiers(heads),
        )
        columns = table_symbol_columns(getattr(node, "ResultType", None))
        if columns is not None:
            source.result_schema = TabularSchema(columns=columns)
        return source

    def _read_qualifiers(self, heads: list[Any]) -> dict[str, Any]:
        """Sort a path's steps into ``cluster``, ``database`` and ``scope``.

        ``cluster`` and ``database`` take the literal calls that start the
        path. From the first other step on, everything goes to ``scope``, so
        its order is the order written: ``f().database('d').T`` reads a table
        through a local ``f``, and ``database('d').f().T`` calls a stored one.

        Only the first step can name a ``let`` or a parameter. It keeps the
        node such a reference has elsewhere, which is what the ``semantic_hash``
        rename reaches. Every other name is a :class:`QualifierName`.
        """
        fields: dict[str, Any] = {}
        scope: list[AnyExpr] = []
        for i, head in enumerate(heads):
            native = qualifier_argument(head)
            if native is not None and not scope and native[0] not in fields:
                fields[native[0]] = native[1]
                continue
            kind = str(type(head).__name__)
            if kind == "FunctionCallExpression":
                scope.append(self._read_call(head))
                continue
            if kind == "NameReference":
                name = visit_name(head.Name)
                is_local = name in self._param_names or name in self._let_names
                if i > 0 or not is_local:
                    scope.append(QualifierName(name=name, span=to_span(head)))
                    continue
            scope.append(self._visit_expr(head))
        return {**fields, "scope": scope}

    def _read_call(self, node: Any) -> FuncCall:
        """Read a call under the name the query wrote.

        :meth:`_visit_expr` rewrites some built-ins into other nodes, such as
        ``isnull(x)``. A call on a path or after ``invoke`` is not the built-in.
        """
        name, args = self._read_func_call(node, prefer_symbol=False)
        call = FuncCall(
            name=name, args=args, is_time_func=_is_time_func_name(name), span=to_span(node),
        )
        map_semantic_info(node, call)
        return call

    def _read_func_call(
        self, node: Any, *, prefer_symbol: bool,
    ) -> tuple[str, list[AnyExpr]]:
        """Read a ``FunctionCallExpression``'s name and arguments.

        Shared by the source-position branch of :meth:`_visit_pipeline`
        (builds :class:`~kustology.ir.query.FuncCallSource`), the
        expression-position ``FunctionCallExpression`` branch of
        :meth:`_visit_expr` (builds :class:`~kustology.ir.expr.FuncCall`) and
        :meth:`_read_call`, the ``read_external_data`` pattern: one construct
        read two ways is how two readings drift.

        Expression position names the call differently from the others, and
        ``prefer_symbol`` carries that difference inside one reader. Unifying
        them would move ``semantic_hash`` for one side. Each call site records
        why its own ``prefer_symbol`` value fits its position.

        ``prefer_symbol=True`` tries ``node.ReferencedSymbol.Name`` (the
        binder's resolved name) first and falls back to the syntactic name
        when there is no symbol. ``prefer_symbol=False`` reads the syntactic
        name only.
        """
        name = "unknown"
        ref_sym = getattr(node, "ReferencedSymbol", None) if prefer_symbol else None
        if ref_sym is not None:
            try:
                name = ref_sym.Name
            except AttributeError:
                ref_sym = None
        if not ref_sym:
            try:
                name_node = node.Name
                if hasattr(name_node, "SimpleName"):
                    name = str(name_node.SimpleName)
                else:
                    name = visit_name(name_node)
            except AttributeError as e:  # pragma: no cover
                logger.debug("FunctionCall name resolution fell through: %s", e)

        args: list[AnyExpr] = []
        arg_list = getattr(node, "ArgumentList", None)
        if arg_list is not None and hasattr(arg_list, "Expressions"):
            for el in _iter_elements(arg_list.Expressions):
                args.append(self._visit_expr(el))
        return name, args

    def _visit_operator(self, node: Any) -> Operator | None:
        """Dispatch one operator and stamp the ``hint.*`` parameters on it.

        Many operators admit hints (``join``, ``summarize``, ``mv-expand``,
        ``partition``, ``evaluate``, …) and the reading is identical for all
        of them, so one call site here covers every operator, including one
        added later. A per-branch call is a list to maintain, the shape
        AGENTS.md records as drifting every time.

        Microsoft's post-operator schema is read here for the same reason.
        ``<operator node>.ResultType`` is the columns the operator emits, and
        every operator has one, so wrapping the dispatch gives a new operator
        the binder's answer without a hand-written rule.
        """
        op = self._dispatch_operator(node)
        if op is not None:
            hints = extract_hints(node)
            if hints:
                op.hints = hints
            columns = table_symbol_columns(getattr(node, "ResultType", None))
            if columns is not None:
                op.result_schema = TabularSchema(columns=columns)
        return op

    def _dispatch_operator(self, node: Any) -> Operator | None:
        kind = str(type(node).__name__)
        span = to_span(node)
        n = node

        if kind == "FilterOperator":
            return FilterOp(predicate=self._visit_expr(n.Condition), span=span)

        if kind == "ExtendOperator":
            assigns = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    assigns.append(self._visit_assignment(el))
            return ExtendOp(assignments=assigns, span=span)

        if kind == "SummarizeOperator":
            aggs = []
            if hasattr(n, "Aggregates"):
                for el in _iter_elements(n.Aggregates):
                    aggs.append(self._visit_assignment(el, mode="aggregation"))
            by = []
            if hasattr(n, "ByClause") and n.ByClause and hasattr(n.ByClause, "Expressions"):
                for el in _iter_elements(n.ByClause.Expressions):
                    by.append(self._visit_expr_as_assignment(el, mode="grouping"))
            return SummarizeOp(aggregations=aggs, by=by, span=span)

        if kind == "JoinOperator":
            rhs = self._visit_pipeline(n.Expression)
            on_exprs: list[AnyExpr] = []
            if hasattr(n, "ConditionClause") and n.ConditionClause:
                cc = n.ConditionClause
                cc_kind = str(type(cc).__name__)
                if cc_kind == "JoinOnClause":
                    for expr_node in _iter_elements(cc.Expressions):
                        on_exprs.append(self._visit_expr(expr_node))
            return JoinOp(
                # KQL's effective default is ``innerunique``; ``inner`` is a
                # different operator. See JoinOp.
                join_kind=extract_named_param(n, "kind", default="innerunique")
                or "innerunique",
                right=rhs,
                on=on_exprs,
                span=span,
            )

        if kind == "LookupOperator":
            rhs = self._visit_pipeline(n.Expression)
            on_exprs = []
            # On-clause surfaces as `LookupClause` or `ConditionClause` by build.
            cc = getattr(n, "LookupClause", None) or getattr(n, "ConditionClause", None)
            if cc and str(type(cc).__name__) == "JoinOnClause":
                for expr_node in _iter_elements(cc.Expressions):
                    on_exprs.append(self._visit_expr(expr_node))
            return LookupOp(
                # KQL's effective default -- see LookupOp.
                lookup_kind=extract_named_param(n, "kind", default="leftouter")
                or "leftouter",
                right=rhs,
                on=on_exprs,
                span=span,
            )

        if kind == "PartitionByOperator":
            # The partition key is ``Entity``. ``Expression`` is a member of
            # no PartitionByOperator, so reading it raises AttributeError.
            return PartitionOp(
                by=self._visit_expr(n.Entity),
                right=self._visit_pipeline(n.Subquery),
                span=span,
            )

        if kind == "PartitionOperator":
            # `partition [hint.strategy=…] by C (...)`. AST exposes ByExpression
            # and Operand.Subquery (PartitionSubquery → .Subquery). Hints in
            # Parameters are not surfaced by PartitionOp.
            by_node = getattr(n, "ByExpression", None)
            operand = getattr(n, "Operand", None)
            sub_node = getattr(operand, "Subquery", None) if operand is not None else None
            return PartitionOp(
                by=self._visit_expr(by_node) if by_node is not None else UnknownExpr(
                    span=span, raw_text="?", ast_kind="None", reason="Missing partition by",
                ),
                right=self._visit_pipeline(sub_node) if sub_node is not None else Pipeline(
                    source=UnknownSource(raw_text="?", span=span), operators=[],
                ),
                span=span,
            )

        if kind == "ProjectOperator":
            cols = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    cols.append(self._visit_expr_as_assignment(el))
            return ProjectOp(columns=cols, span=span)

        if kind == "ProjectAwayOperator":
            cols = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    cols.append(self._visit_expr(el))
            return ProjectAwayOp(columns=cols, span=span)

        if kind == "ProjectKeepOperator":
            cols = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    cols.append(self._visit_expr(el))
            return ProjectKeepOp(columns=cols, span=span)

        if kind == "ProjectReorderOperator":
            reorder_cols = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    reorder_cols.append(self._visit_reorder_key(el))
            return ProjectReorderOp(columns=reorder_cols, span=span)

        if kind == "ProjectRenameOperator":
            cols = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    cols.append(self._visit_assignment(el))
            return ProjectRenameOp(columns=cols, span=span)

        if kind == "ProjectByNamesOperator":
            names = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    names.append(self._visit_expr(el))
            return ProjectByNamesOp(names=names, span=span)

        if kind == "DistinctOperator":
            cols = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    cols.append(self._visit_expr_as_assignment(el))
            return DistinctOp(columns=cols, span=span)

        if kind == "TakeOperator":
            return TakeOp(count=self._visit_count(n.Expression), span=span)

        if kind == "SampleOperator":
            return SampleOp(count=self._visit_count(n.Expression), span=span)

        if kind == "SortOperator":
            keys = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    keys.append(self._visit_sort_key(el))
            return SortOp(expressions=keys, span=span)

        if kind == "TopOperator":
            return TopOp(
                count=self._visit_count(n.Expression),
                by=self._visit_sort_key(n.ByExpression),
                span=span,
            )

        if kind == "TopHittersOperator":
            # `top-hitters N of C [by V]` spreads over three members:
            # Expression (N), OfExpression (C) and ByClause (whose .Expression
            # is V). ``ValueExpression`` is a member of no node in the
            # assembly. ByClause is a plain None when `by` is absent.
            by_clause = n.ByClause
            return TopHittersOp(
                count=self._visit_count(n.Expression),
                of=self._visit_expr(n.OfExpression),
                by=self._visit_expr(by_clause.Expression) if by_clause is not None else None,
                span=span,
            )

        if kind == "SearchOperator":
            # ``in (A, B)`` scopes the search to those tables; without it the
            # search covers the whole database, which is a different query.
            search_tables: list[Any] = []
            search_in = getattr(n, "InClause", None)
            if search_in is not None and hasattr(search_in, "Expressions"):
                for el in _iter_elements(search_in.Expressions):
                    search_tables.append(self._visit_table_ref(el))
            return SearchOp(
                predicate=self._visit_expr(n.Condition) if hasattr(n, "Condition") else None,
                # KQL's effective default, never None -- see SearchOp.
                search_kind=extract_named_param(n, "kind", default="default")
                or "default",
                tables=search_tables,
                span=span,
            )

        if kind == "UnionOperator":
            pipes = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    pipes.append(self._visit_pipeline(el))
            return UnionOp(
                pipelines=pipes,
                # KQL's effective default, never None -- see UnionOp.
                union_kind=extract_named_param(n, "kind", default="outer") or "outer",
                is_fuzzy=_as_bool(extract_named_param(n, "isfuzzy")),
                withsource=extract_named_param(n, "withsource"),
                span=span,
            )

        if kind == "MakeSeriesOperator":
            aggs = []
            if hasattr(n, "Aggregates"):
                for el in _iter_elements(n.Aggregates):
                    # Aggregates arrive as MakeSeriesExpression wrapping the
                    # SimpleNamedExpression (Count = count()) plus the
                    # `default=` clause. Unwrapping to `.Expression` alone
                    # drops the default, so gap-filling with 0 and with 1
                    # build the same node.
                    inner = getattr(el, "Expression", el)
                    assign = self._visit_assignment(inner, mode="aggregation")
                    default_clause = getattr(el, "DefaultExpression", None)
                    default_expr = (
                        getattr(default_clause, "Expression", None)
                        if default_clause is not None else None
                    )
                    aggs.append(MakeSeriesAggregate(
                        name=assign.name,
                        expr=assign.expr,
                        default=(
                            self._visit_expr(default_expr)
                            if default_expr is not None else None
                        ),
                        span=to_span(el),
                    ))
            by = []
            if hasattr(n, "ByClause") and n.ByClause:
                for el in _iter_elements(n.ByClause.Expressions):
                    by.append(self._visit_assignment(el, mode="grouping"))
            on_col = None
            on_clause = getattr(n, "OnClause", None)
            if on_clause is not None:
                on_expr = getattr(on_clause, "Expression", None)
                if on_expr is not None:
                    on_col = self._visit_expr(on_expr)
            r_from = r_to = r_step = None
            range_clause = getattr(n, "RangeClause", None)
            if range_clause is not None and str(
                type(range_clause).__name__
            ) == "MakeSeriesInRangeClause":
                # `in range(from, to, step)` is a different clause class from
                # `from … to … step …`, carrying the three bounds as
                # positional `Arguments` instead of named sub-clauses. Without
                # this arm the bounds go unrecorded and two series over
                # different windows hash alike.
                arguments = getattr(range_clause, "Arguments", None)
                exprs = getattr(arguments, "Expressions", None) if arguments is not None else None
                if exprs is not None:
                    bounds = [self._visit_expr(el) for el in _iter_elements(exprs)]
                    r_from = bounds[0] if len(bounds) > 0 else None
                    r_to = bounds[1] if len(bounds) > 1 else None
                    r_step = bounds[2] if len(bounds) > 2 else None
            elif range_clause is not None:
                fc = getattr(range_clause, "MakeSeriesFromClause", None)
                if fc is not None and getattr(fc, "Expression", None) is not None:
                    r_from = self._visit_expr(fc.Expression)
                tc = getattr(range_clause, "MakeSeriesToClause", None)
                if tc is not None and getattr(tc, "Expression", None) is not None:
                    r_to = self._visit_expr(tc.Expression)
                sc = getattr(range_clause, "MakeSeriesStepClause", None)
                if sc is not None and getattr(sc, "Expression", None) is not None:
                    r_step = self._visit_expr(sc.Expression)
            return MakeSeriesOp(
                aggregations=aggs, by=by, on_column=on_col,
                range_from=r_from, range_to=r_to, step=r_step,
                span=span,
            )

        if kind == "MvExpandOperator":
            # Each element is an ``MvExpandExpression``: the column plus its
            # optional ``to typeof(...)``. Unwrapping to ``.Expression``
            # discards the declared element type, and leaving the operator's
            # own modifiers (``limit``, ``with_itemindex``, ``bagexpansion``,
            # ``kind``) unread collapses six different queries onto one node.
            mv_cols: list[Any] = []
            if hasattr(n, "Expressions"):
                for mve in _iter_elements(n.Expressions):
                    mv_cols.append(MvExpandColumn(
                        expression=self._visit_expr(mve.Expression),
                        to_typeof=read_to_typeof(mve),
                        span=to_span(mve),
                    ))
            row_limit_clause = getattr(n, "RowLimitClause", None)
            limit_node = (
                getattr(row_limit_clause, "RowLimit", None)
                if row_limit_clause is not None else None
            )
            return MvExpandOp(
                columns=mv_cols,
                row_limit=self._visit_count(limit_node) if limit_node is not None else None,
                with_item_index=extract_named_param(n, "with_itemindex"),
                # One field for two spellings of one modifier, defaulting to
                # KQL's effective ``bag`` -- see MvExpandOp. ``kind`` is read
                # first so a query writing both records the modern spelling.
                expand_kind=(
                    extract_named_param(n, "kind")
                    or extract_named_param(n, "bagexpansion")
                    or "bag"
                ),
                span=span,
            )

        if kind == "MvApplyOperator":
            # Each element is an ``MvApplyExpression``, the shape mv-expand's
            # ``Expressions`` carries. The operator's ``to typeof(...)`` is
            # one field for the whole operator (see MvApplyOp) and can attach
            # to any element in the comma list (verified on a real parse), so
            # the first one written is taken.
            assigns = []
            to_typeof: str | None = None
            if hasattr(n, "Expressions"):
                for mve in _iter_elements(n.Expressions):
                    assigns.append(self._visit_assignment(mve.Expression))
                    if to_typeof is None:
                        to_typeof = read_to_typeof(mve)
            row_limit_clause = getattr(n, "RowLimitClause", None)
            limit_node = (
                getattr(row_limit_clause, "RowLimit", None)
                if row_limit_clause is not None else None
            )
            # n.Subquery wraps the real pipe/operator at .Expression.
            sub = getattr(n, "Subquery", None)
            inner = getattr(sub, "Expression", sub) if sub is not None else None
            return MvApplyOp(
                assignments=assigns,
                to_typeof=to_typeof,
                row_limit=self._visit_count(limit_node) if limit_node is not None else None,
                # Must precede the expression list to parse -- see MvApplyOp.
                item_index=extract_named_param(n, "with_itemindex"),
                right=self._visit_pipeline(inner) if inner is not None else Pipeline(
                    source=UnknownSource(raw_text="?", span=span), operators=[],
                ),
                span=span,
            )

        if kind == "ParseOperator":
            patterns = []
            if hasattr(n, "Patterns"):
                for i in range(n.Patterns.Count):
                    p = n.Patterns[i]
                    patterns.append(self._visit_expr(p))
            return ParseOp(
                target=self._visit_expr(n.Expression) if hasattr(n, "Expression")
                else UnknownExpr(span=span, raw_text="?", ast_kind="None", reason="Missing parse target"),
                patterns=patterns,
                # KQL's effective default, never None -- see ParseOp.
                parse_kind=extract_named_param(n, "kind", default="simple") or "simple",
                flags=extract_named_param(n, "flags"),
                span=span,
            )

        if kind == "ParseWhereOperator":
            patterns = []
            if hasattr(n, "Patterns"):
                for i in range(n.Patterns.Count):
                    p = n.Patterns[i]
                    patterns.append(self._visit_expr(p))
            return ParseWhereOp(
                target=self._visit_expr(n.Expression) if hasattr(n, "Expression")
                else UnknownExpr(span=span, raw_text="?", ast_kind="None", reason="Missing parse target"),
                patterns=patterns,
                parse_kind=extract_named_param(n, "kind", default="simple") or "simple",
                flags=extract_named_param(n, "flags"),
                span=span,
            )

        if kind == "AsOperator":
            return AsOp(name=visit_name(n.Name), span=span)

        if kind == "RangeOperator":
            return RangeOp(
                column=visit_name(n.Name),
                start=self._visit_expr(n.From),
                end=self._visit_expr(n.To),
                step=self._visit_expr(n.Step),
                span=span,
            )

        if kind == "RenderOperator":
            # ``with (title="a")`` and the legacy bare ``kind=stacked`` are
            # one property list written two ways (see RenderOp), so they merge
            # into one dict. The ``with`` clause goes last: the modern
            # spelling wins a collision.
            properties = read_named_params(getattr(n, "Parameters", None))
            with_clause = getattr(n, "WithClause", None)
            if with_clause is not None:
                properties.update(read_named_params(getattr(with_clause, "Properties", None)))
            return RenderOp(
                render_kind=n.ChartType.ToString().strip() if hasattr(n, "ChartType") else "table",
                properties=properties,
                span=span,
            )

        if kind == "EvaluateOperator":
            # `evaluate <plugin>(...) : (x:string)` — .NET node exposes
            # FunctionCall and an optional Schema (EvaluateSchemaClause).
            func_expr = self._visit_expr(n.FunctionCall) if hasattr(n, "FunctionCall") else None
            if not isinstance(func_expr, FuncCall):
                func_expr = FuncCall(name="<unparsed>", args=[], span=span)
            declared_schema: list[tuple[str, str]] | None = None
            declared_schema_star = False
            schema_clause = getattr(n, "Schema", None)
            if schema_clause is not None:
                row_schema = getattr(schema_clause, "Schema", None)
                if row_schema is not None:
                    declared_schema = read_row_schema(row_schema)
                    asterisk = getattr(row_schema, "AsteriskToken", None)
                    declared_schema_star = asterisk is not None and asterisk.Width > 0
                # else: error recovery dropped the inner schema — stays None.
            return EvaluateOp(
                func=func_expr,
                declared_schema=declared_schema,
                declared_schema_star=declared_schema_star,
                span=span,
            )

        if kind == "CountOperator":
            as_name: str | None = None
            clause = getattr(n, "AsIdentifier", None) or getattr(n, "AsClause", None)
            if clause is not None:
                name_node = getattr(clause, "Identifier", None) or getattr(clause, "Name", None)
                if name_node is not None:
                    as_name = visit_name(name_node)
            return CountOp(as_name=as_name, span=span)

        if kind == "PrintOperator":
            cols: list = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    cols.append(self._visit_expr_as_assignment(el))
            return PrintOp(columns=cols, span=span)

        if kind == "GetSchemaOperator":
            # No `.Parameters` list here -- `KindParameter` is the operator's
            # one named-parameter slot, singular. See GetSchemaOp.
            kind_param = getattr(n, "KindParameter", None)
            return GetSchemaOp(
                output_kind=named_param_value(kind_param) if kind_param is not None else None,
                span=span,
            )

        if kind == "ConsumeOperator":
            return ConsumeOp(decodeblocks=extract_named_param(n, "decodeblocks"), span=span)

        if kind == "ExecuteAndCacheOperator":
            return ExecuteAndCacheOp(span=span)

        if kind == "SerializeOperator":
            assigns = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    assigns.append(self._visit_assignment(el))
            return SerializeOp(assignments=assigns, span=span)

        if kind == "InvokeOperator":
            func_node = getattr(n, "Function", None) or getattr(n, "FunctionCall", None)
            qualifiers: dict[str, Any] = {}
            if str(type(func_node).__name__) == "PathExpression":
                qualifiers = self._read_qualifiers(path_heads(func_node))
                func_node = func_node.Selector
            func = (
                self._read_call(func_node)
                if str(type(func_node).__name__) == "FunctionCallExpression"
                else FuncCall(name="<unparsed>", args=[], span=span)
            )
            return InvokeOp(func=func, span=span, **qualifiers)

        if kind == "FindOperator":
            pred = (
                self._visit_expr(n.Condition)
                if hasattr(n, "Condition") and n.Condition else None
            )
            # The shared reader uses ``IncludeTrivia.Minimal`` and keeps the
            # qualifier / wildcard / ``let``-alias distinctions a bare string
            # cannot express. ``el.ToString().strip()`` is the no-argument
            # overload, ``IncludeTrivia.All``, which carries a preceding
            # comment into the table name and from there into the hash.
            tables: list[Any] = []
            in_clause = getattr(n, "InClause", None)
            if in_clause is not None and hasattr(in_clause, "Expressions"):
                for el in _iter_elements(in_clause.Expressions):
                    tables.append(self._visit_table_ref(el))
            project_cols: list[AnyExpr] = []
            project_clause = getattr(n, "Project", None)
            if project_clause is not None and hasattr(project_clause, "Columns"):
                for el in _iter_elements(project_clause.Columns):
                    project_cols.append(self._visit_expr(el))
            return FindOp(
                predicate=pred,
                tables=tables,
                withsource=extract_named_param(n, "withsource"),
                project=project_cols,
                span=span,
            )

        if kind == "FacetOperator":
            cols = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    cols.append(self._visit_expr(el))
            with_pipeline = None
            with_clause = getattr(n, "WithClause", None) or getattr(n, "Subquery", None)
            if with_clause is not None:
                # WithClause may wrap the pipeline at .Expression.
                inner = getattr(with_clause, "Expression", with_clause)
                with_pipeline = self._visit_pipeline(inner)
            return FacetOp(columns=cols, with_pipeline=with_pipeline, span=span)

        if kind == "ForkOperator":
            # Each element is a ``ForkExpression``: the parens belong to it
            # (``OpenParen``/``CloseParen``), the optional ``a=`` prefix is
            # its ``NameEquals`` (a ``NameEqualsClause``), and the branch body
            # is its ``Expression``. Descend to ``.Expression``, which is
            # where the branch's operators are.
            branches = []
            if hasattr(n, "Expressions"):
                for el in _iter_elements(n.Expressions):
                    name_equals = getattr(el, "NameEquals", None)
                    branches.append(ForkBranch(
                        name=visit_name(name_equals.Name) if name_equals is not None else None,
                        pipeline=self._visit_pipeline(el.Expression),
                        span=to_span(el),
                    ))
            return ForkOp(branches=branches, span=span)

        if kind == "AssertSchemaOperator":
            # ``read_row_schema`` reads the type with
            # ``ToString(IncludeTrivia.Minimal)``. The bare ``ToString()`` is
            # ``IncludeTrivia.All`` and prepends the node's leading trivia,
            # which would record ``assert-schema (a: // note\n long)`` as the
            # type ``"// note\n long"`` and hash it differently from the same
            # query without the comment. ``columns`` is load-bearing for the
            # hash. The dict is the only thing this site does not share with
            # the other three readers.
            return AssertSchemaOp(
                columns=dict(read_row_schema(getattr(n, "Schema", None))),
                span=span,
            )

        if kind == "ParseKvOperator":
            target = (
                self._visit_expr(n.Expression)
                if hasattr(n, "Expression") else UnknownExpr(
                    span=span, raw_text="?", ast_kind="None",
                    reason="Missing parse-kv target",
                )
            )
            # ``Keys`` is a RowSchema, the shape ``Schema`` has on the other
            # three readers under a different member name, which is why
            # ``read_row_schema`` accepts the owner as well as the schema.
            # RowSchema has no ``Count`` member.
            # The properties sit on ``WithClause.Properties``, a different
            # member than every other operator's ``.Parameters``, so
            # ``extract_named_param`` does not reach them. A list of pairs:
            # ``quote`` legally repeats and a dict would silently drop one
            # spelling. See ParseKvOp.
            properties: list[tuple[str, str]] = []
            with_clause = getattr(n, "WithClause", None)
            if with_clause is not None:
                props = getattr(with_clause, "Properties", None)
                if props is not None:
                    for prop in _iter_elements(props):
                        prop_name = named_param_name(prop)
                        prop_value = named_param_value(prop)
                        if prop_name is not None and prop_value is not None:
                            properties.append((prop_name, prop_value))
            return ParseKvOp(
                target=target,
                columns=dict(read_row_schema(getattr(n, "Keys", None))),
                properties=properties,
                span=span,
            )

        if kind == "SampleDistinctOperator":
            # ``Expression`` is a required grammar element (``OfExpression``
            # below is optional), so it is unreachable-missing on a real
            # parse. The missing case still says so with the ``UnknownExpr``
            # sentinel used for ``of`` three lines below: a fabricated literal
            # ``0`` is indistinguishable from a real ``sample-distinct 0 of
            # x``.
            count = self._visit_count(n.Expression) if hasattr(n, "Expression") else UnknownExpr(
                span=span, raw_text="?", ast_kind="None",
                reason="Missing sample-distinct count",
            )
            # ``Of`` is not a member of any Kusto.Language type.
            # tests/test_reflection_audit.py rejects probes for names the
            # assembly does not have.
            of_node = getattr(n, "OfExpression", None)
            of = self._visit_expr(of_node) if of_node is not None else UnknownExpr(
                span=span, raw_text="?", ast_kind="None",
                reason="Missing sample-distinct 'of'",
            )
            return SampleDistinctOp(count=count, of=of, span=span)

        if kind == "GraphWhereEdgesOperator":
            return GraphWhereEdgesOp(predicate=self._visit_expr(n.Condition), span=span)

        if kind == "GraphWhereNodesOperator":
            return GraphWhereNodesOp(predicate=self._visit_expr(n.Condition), span=span)

        if kind == "ScanOperator":
            return self._visit_scan(n, span)

        if kind == "TopNestedOperator":
            return self._visit_top_nested(n, span)

        if kind == "MakeGraphOperator":
            return self._visit_make_graph(n, span)
        if kind == "MacroExpandOperator":
            return self._visit_macro_expand(n, span)
        if kind == "GraphMatchOperator":
            return self._visit_graph_match(n, span)
        if kind == "GraphMarkComponentsOperator":
            return self._visit_graph_mark_components(n, span)
        if kind == "GraphShortestPathsOperator":
            return self._visit_graph_shortest_paths(n, span)
        if kind == "GraphToTableOperator":
            return self._visit_graph_to_table(n, span)

        return UnknownOp(
            raw_text=node.ToString(IncludeTrivia.Minimal),
            ast_kind=kind,
            reason="Operator dispatch fell through — kind not in IRBuilder.HANDLED_OPERATOR_KINDS",
            span=span,
        )

    def _visit_count(self, node: Any) -> int | AnyExpr:
        """Return the count operand of a take, sample, or top operator.

        KQL allows any scalar expression here: ``let n = 10; T | take n`` and
        ``take toscalar(U | count)`` are both valid, so parsing the operand's
        text as an ``int`` rejects ordinary queries. An integer literal
        returns a plain ``int``, keeping ``op.count == 5`` comparisons working
        for consumers; every other shape becomes the visited expression.
        """
        if str(node.Kind) in ("LongLiteralExpression", "IntLiteralExpression"):
            return int(node.LiteralValue)
        return self._visit_expr(node)

    def _visit_scan(self, node: Any, span: Span) -> ScanOp:
        """Build a :class:`ScanOp`, with the step names in scope.

        Step names are pushed onto ``_qualifier_names`` for the length of the
        clause bodies, so ``s1.p`` inside a step becomes a qualified
        ``ColumnRef`` instead of a table read. The set is restored in
        ``finally``: a ``scan`` inside a ``join``'s right-hand pipeline must
        not leak its step names to the outer query.

        The ``declare(...)`` list is the same ``FunctionParameter`` list a
        ``let`` function's parameters are, so :meth:`_read_function_parameters`
        reads it unchanged.
        """
        params = read_named_params(getattr(node, "Parameters", None))
        declare_clause = getattr(node, "DeclareClause", None)
        order_clause = getattr(node, "OrderByClause", None)
        partition_clause = getattr(node, "PartitionByClause", None)

        steps_list = getattr(node, "Steps", None)
        raw_steps = list(_iter_elements(steps_list)) if steps_list is not None else []
        saved_qualifiers = self._qualifier_names
        self._qualifier_names = saved_qualifiers | {
            visit_name(s.Name) for s in raw_steps if s.Name is not None
        }
        try:
            steps = [self._visit_scan_step(s) for s in raw_steps]
            order_by = (
                [self._visit_sort_key(el)
                 for el in _iter_elements(order_clause.Expressions)]
                if order_clause is not None else []
            )
            partition_by = (
                [self._visit_expr(el)
                 for el in _iter_elements(partition_clause.Expressions)]
                if partition_clause is not None else []
            )
        finally:
            self._qualifier_names = saved_qualifiers

        return ScanOp(
            with_match_id=params.get("with_match_id"),
            with_step_name=params.get("with_step_name"),
            declarations=self._read_function_parameters(
                declare_clause.Declarations if declare_clause is not None else None,
            ),
            order_by=order_by,
            partition_by=partition_by,
            steps=steps,
            span=span,
        )

    def _visit_scan_step(self, node: Any) -> ScanStep:
        """Build one :class:`ScanStep`.

        ``optional`` follows the step name in the grammar, and an unwritten
        one leaves ``OptionalKeyword`` at ``None``. ``output=`` goes through
        :meth:`_ordering_keyword`, which validates the token text against the
        ``Literal``'s own values: ``output=bogus`` builds a missing token
        whose text is ``""``, and letting that reach pydantic turns a typo
        into a ``ValidationError`` out of ``to_ir()``.

        A ``=> ;`` with nothing after the arrow builds one assignment whose
        name is a zero-width missing node; a name of width zero is skipped.
        """
        computation = getattr(node, "ComputationClause", None)
        assignments: list[Assignment] = []
        if computation is not None:
            for el in _iter_elements(computation.Assignments):
                name_node = getattr(el, "Name", None)
                if name_node is None or name_node.Width == 0:
                    continue
                assignments.append(Assignment(
                    name=visit_name(name_node),
                    expr=self._visit_expr(el.Expression),
                    span=to_span(el),
                ))
        optional_keyword = getattr(node, "OptionalKeyword", None)
        return ScanStep(
            # A step with no written name still carries a condition and
            # assignments, so it is recorded with an empty name.
            name=visit_name(node.Name),
            is_optional=optional_keyword is not None and optional_keyword.Width > 0,
            output=self._ordering_keyword(
                getattr(node, "ScanStepOutput", None), "OutputKind",
                ("all", "last", "none"),
            ),
            condition=self._visit_expr(node.Condition),
            assignments=assignments,
            span=to_span(node),
        )

    def _visit_top_nested(self, node: Any, span: Span) -> TopNestedOp:
        """Build a :class:`TopNestedOp`, one level per clause.

        ``ByExpression`` is an ``OrderedExpression`` only when the level wrote
        ``asc`` or ``desc``; ``by count()`` is the ``FunctionCallExpression``
        itself. Reading ``.Expression`` unconditionally raises
        ``AttributeError`` out of ``to_ir()`` on the common spelling, so the
        class name decides which shape is in hand.
        """
        levels: list[TopNestedLevel] = []
        for clause in _iter_elements(node.Clauses):
            count_node = getattr(clause, "Expression", None)
            by_node = clause.ByExpression
            direction: str | None = None
            if type(by_node).__name__ == "OrderedExpression":
                direction = self._ordering_keyword(
                    getattr(by_node, "Ordering", None), "AscOrDescKeyword",
                    ("asc", "desc"),
                )
                by_node = by_node.Expression
            others_clause = getattr(clause, "WithOthersClause", None)
            levels.append(TopNestedLevel(
                count=self._visit_count(count_node) if count_node is not None else None,
                of=self._visit_expr_as_assignment(clause.OfExpression, mode="grouping"),
                by=self._visit_assignment(by_node, mode="aggregation"),
                direction=direction,
                others=(
                    self._visit_expr(others_clause.Expression)
                    if others_clause is not None else None
                ),
                span=to_span(clause),
            ))
        return TopNestedOp(levels=levels, span=span)

    def _visit_make_graph(self, node: Any, span: Span) -> MakeGraphOp:
        """Build a :class:`MakeGraphOp`.

        ``WithClause`` is one of two clause classes or ``None``, so ``nodes``
        and ``node_id`` are filled by two different queries and never both.
        ``PartitionedByClause.Subquery`` is a bare operator node, which
        :meth:`_visit_pipeline` handles through its ``endswith("Operator")``
        case.

        ``DirectionToken`` carries the written arrow. ``Direction`` is a
        member of no ``MakeGraphOperator``, so reading it raises
        ``AttributeError``. The token is read through
        :meth:`_ordering_keyword`, which validates the text against the
        ``Literal``'s own two values: ``make-graph a`` leaves a token that
        exists holding ``""``, and letting that reach the ``Literal`` raises
        ``ValidationError`` out of ``to_ir()`` on a half-typed operator.
        """
        nodes: list[MakeGraphNodes] = []
        node_id: str | None = None
        with_clause = getattr(node, "WithClause", None)
        if with_clause is not None:
            tables_and_keys = getattr(with_clause, "TablesAndKeys", None)
            if tables_and_keys is not None:
                for el in _iter_elements(tables_and_keys):
                    nodes.append(MakeGraphNodes(
                        node_table=self._visit_table_ref(el.Table),
                        key=self._visit_expr(el.Column),
                        span=to_span(el),
                    ))
            else:
                name_node = getattr(with_clause, "Name", None)
                node_id = visit_name(name_node) if name_node is not None else None

        partition_by: str | None = None
        partition_pipeline: Pipeline | None = None
        partitioned = getattr(node, "PartitionedByClause", None)
        if partitioned is not None:
            partition_by = visit_name(partitioned.Entity)
            subquery = getattr(partitioned, "Subquery", None)
            partition_pipeline = self._visit_pipeline(subquery) if subquery is not None else None

        return MakeGraphOp(
            source=self._visit_expr(node.SourceColumn),
            target=self._visit_expr(node.TargetColumn),
            direction=self._ordering_keyword(
                node, "DirectionToken", ("-->", "--"),
            ),
            nodes=nodes,
            node_id=node_id,
            partition_by=partition_by,
            partition_pipeline=partition_pipeline,
            span=span,
        )

    def _visit_graph_mark_components(self, node: Any, span: Span) -> GraphMarkComponentsOp:
        """Build a :class:`GraphMarkComponentsOp` from its named parameters."""
        params = read_named_params(getattr(node, "Parameters", None))
        component_kind = params.get("kind")
        return GraphMarkComponentsOp(
            with_component_id=params.get("with_component_id"),
            # Microsoft reports an out-of-vocabulary kind itself; letting the
            # text reach the Literal would raise ValidationError out of
            # ``to_ir()`` on a query the parser accepted.
            component_kind=component_kind if component_kind in ("weak", "strong") else None,
            span=span,
        )

    def _visit_graph_to_table(self, node: Any, span: Span) -> GraphToTableOp:
        """Build a :class:`GraphToTableOp`, one entry per output clause.

        A malformed clause carries a missing ``EntityKeyword`` whose text is
        empty and no ``Parameters`` at all, so a clause whose entity is not
        ``nodes`` or ``edges`` is skipped rather than raising on the Literal.
        """
        outputs: list[GraphToTableOutput] = []
        clauses = getattr(node, "OutputClause", None)
        if clauses is not None:
            for clause in _iter_elements(clauses):
                entity = clause.EntityKeyword.Text
                if entity not in ("nodes", "edges"):
                    continue
                as_clause = getattr(clause, "AsClause", None)
                params = read_named_params(getattr(clause, "Parameters", None))
                outputs.append(GraphToTableOutput(
                    entity=entity,
                    alias=visit_name(as_clause.Name) if as_clause is not None else None,
                    node_id=params.get("with_node_id"),
                    source_id=params.get("with_source_id"),
                    target_id=params.get("with_target_id"),
                    span=to_span(clause),
                ))
        return GraphToTableOp(outputs=outputs, span=span)

    # Keyed by an edge's first and last token text, the only record of which
    # arrow the pattern wrote. A bracket-free arrow is a single token, so its
    # ``LastToken`` is ``None`` and the key carries ``None`` in that slot.
    _EDGE_DIRECTIONS: ClassVar[dict[tuple[str, str | None], str]] = {
        ("-[", "]->"): "forward",
        ("<-[", "]-"): "backward",
        ("-[", "]-"): "any",
        ("-->", None): "forward",
        ("<--", None): "backward",
        ("--", None): "any",
    }

    def _visit_graph_patterns(self, node: Any) -> tuple[list[GraphPattern], set[str]]:
        """Read a graph operator's patterns and the names they bind.

        Shared by ``graph-match`` and ``graph-shortest-paths``, which write
        the same pattern grammar. The returned name set scopes the ``where``
        and ``project`` clauses.

        ``GraphMatchPatternNode`` has no ``FirstToken``/``LastToken``
        property, so the direction read stays on the edge branch.
        """
        patterns: list[GraphPattern] = []
        names: set[str] = set()
        for pattern_node in _iter_elements(node.Patterns):
            elements: list[GraphPatternNode | GraphPatternEdge] = []
            for el in _iter_elements(pattern_node.PatternElements):
                name_node = getattr(el, "Name", None)
                name = visit_name(name_node) if name_node is not None else None
                if name:
                    names.add(name)
                if str(type(el).__name__) == "GraphMatchPatternEdge":
                    elements.append(self._visit_graph_pattern_edge(el, name))
                else:
                    elements.append(GraphPatternNode(name=name, span=to_span(el)))
            patterns.append(GraphPattern(elements=elements, span=to_span(pattern_node)))
        return patterns, names

    def _visit_graph_pattern_edge(self, node: Any, name: str | None) -> GraphPatternEdge:
        """Build one :class:`GraphPatternEdge`, hop range included.

        ``Range`` is ``None`` unless the pattern wrote ``*``. Its bounds are
        expressions rather than tokens, so each one goes through
        :meth:`_hop_bound`. An arrow whose tokens match none of the six
        spellings records ``any``, which is what an undirected edge matches.
        """
        last_token = node.LastToken
        edge_range = getattr(node, "Range", None)
        return GraphPatternEdge(
            name=name,
            direction=self._EDGE_DIRECTIONS.get(
                (
                    str(node.FirstToken.Text),
                    None if last_token is None else str(last_token.Text),
                ),
                "any",
            ),
            variable_length=edge_range is not None,
            min_hops=self._hop_bound(getattr(edge_range, "RangeStart", None)),
            max_hops=self._hop_bound(getattr(edge_range, "RangeEnd", None)),
            span=to_span(node),
        )

    def _hop_bound(self, node: Any) -> int | AnyExpr | None:
        """One written hop bound, or ``None`` when the pattern omitted it.

        An unwritten bound is a ``NameReference`` the parser marks missing, so
        ``IsMissing`` is what separates it from a written one. A written bound
        is an expression, and only a whole-number literal shortcuts to ``int``:
        ``*1..toint(3)`` keeps the call as its own IR node, and ``*1..true``
        keeps the boolean, which ``int`` would read as one hop.
        """
        if node is None or node.IsMissing:
            return None
        value = getattr(node, "LiteralValue", None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return self._visit_expr(node)

    def _visit_graph_match(self, node: Any, span: Span) -> GraphMatchOp:
        """Build a :class:`GraphMatchOp` with the pattern names in scope."""
        patterns, names = self._visit_graph_patterns(node)
        where, project = self._visit_graph_clauses(node, names)
        return GraphMatchOp(
            patterns=patterns,
            where=where,
            project=project,
            cycles=self._graph_param(node, "cycles", ("all", "none", "unique_edges")),
            span=span,
        )

    def _visit_graph_shortest_paths(self, node: Any, span: Span) -> GraphShortestPathsOp:
        """Build a :class:`GraphShortestPathsOp` with the pattern names in scope."""
        patterns, names = self._visit_graph_patterns(node)
        where, project = self._visit_graph_clauses(node, names)
        return GraphShortestPathsOp(
            patterns=patterns,
            where=where,
            project=project,
            output=self._graph_param(node, "output", ("all", "any")),
            cycles=self._graph_param(node, "cycles", ("all", "none", "unique_edges")),
            span=span,
        )

    def _visit_graph_clauses(
        self, node: Any, names: set[str],
    ) -> tuple[AnyExpr | None, list[ColumnRef | Assignment | AnyExpr]]:
        """Read ``where`` and ``project`` with the pattern names in scope.

        Both sets are restored in ``finally``: a graph operator inside a
        ``make-graph``'s ``partitioned-by`` body must not leak its element
        names outward.
        """
        saved_qualifiers = self._qualifier_names
        saved_elements = self._element_names
        self._qualifier_names = saved_qualifiers | names
        self._element_names = saved_elements | names
        try:
            where_clause = getattr(node, "WhereClause", None)
            where = (
                self._visit_expr(where_clause.Condition)
                if where_clause is not None else None
            )
            project_clause = getattr(node, "ProjectClause", None)
            project = [
                self._visit_expr_as_assignment(el)
                for el in _iter_elements(project_clause.Expressions)
            ] if project_clause is not None else []
        finally:
            self._qualifier_names = saved_qualifiers
            self._element_names = saved_elements
        return where, project

    @staticmethod
    def _graph_param(node: Any, name: str, allowed: tuple[str, ...]) -> str | None:
        """One graph operator named parameter, validated against its Literal.

        The parser accepts any value here without a diagnostic, so an
        unrecognized one would reach pydantic and raise ``ValidationError``
        out of ``to_ir()`` on a query Microsoft parsed clean. Membership in
        ``allowed`` is the check the ``Literal`` itself applies, the policy
        :meth:`_ordering_keyword` records.
        """
        value = extract_named_param(node, name)
        return value if value in allowed else None

    def _visit_macro_expand(self, node: Any, span: Span) -> MacroExpandOp:
        """Build a :class:`MacroExpandOp`.

        ``EntityGroup`` is a ``NameReference`` for a declared group and an
        ``EntityGroup`` node carrying ``.Entities`` for an inline one, so the
        two spellings fill different fields and neither is a text field.

        ``.StatementList`` is one linear list in source order, so a single
        pass keeps both ``body_lets`` and ``body_statements`` in that order
        with no separate sort — unlike :meth:`_visit_statements`, which
        merges five independent ``GetDescendants`` sweeps and sorts on
        ``TextStart`` for that reason. A ``LetStatement`` goes to
        ``body_lets``; the five kinds :meth:`_visit_statements` also handles
        (``set``, ``declare pattern``, ``alias``, ``restrict``, ``declare
        query_parameters``) go to ``body_statements`` through the same five
        visitor methods; the first ``ExpressionStatement`` is the body's own
        ``pipeline`` and each later one joins ``additional_pipelines``, the
        split :meth:`build` makes over the query's own statement list. The
        loop reads the whole list, so a ``let`` or a ``set`` a query writes
        after the tail is kept: the top-level sweeps skip it, because
        :meth:`_is_a_top_level_statement` excludes a ``MacroExpandOperator``
        ancestor.

        The alias hides an outer ``let`` or parameter of the same name, so it
        leaves ``_let_names`` and ``_param_names`` for the length of the body.
        A body ``let`` hides a parameter from the next statement on.
        Both sets are restored in ``finally``, so a name a body ``let`` binds does
        not survive the operator — the same restore
        :meth:`_visit_function_body` does around a ``let``-function's body.
        """
        # Kusto's error recovery has two ways of saying the ``as`` name is
        # not there: ``macro-expand EG`` leaves ``ScopeReferenceName``
        # ``None``, and ``macro-expand EG as`` builds the clause around a
        # zero-width missing name. Both mean the query wrote no alias.
        scope = getattr(node, "ScopeReferenceName", None)
        alias_node = (
            getattr(scope, "EntityGroupReferenceName", None)
            if scope is not None else None
        )
        alias = (
            visit_name(alias_node)
            if alias_node is not None and alias_node.Width > 0 else None
        )

        group = node.EntityGroup
        entities: list[AnyExpr] = []
        entity_group_name: str | None = None
        if getattr(group, "Entities", None) is not None:
            entities = [self._visit_expr(el) for el in _iter_elements(group.Entities)]
        else:
            entity_group_name = visit_name(group.Name)

        inner: Pipeline | None = None
        extra_pipelines: list[Pipeline] = []
        body_lets: list[LetBinding] = []
        body_statements: list[AnyStatement] = []
        statements = getattr(node, "StatementList", None)
        saved_lets, saved_params = self._let_names, self._param_names
        self._let_names = saved_lets - {alias}
        self._param_names = saved_params - {alias}
        try:
            if statements is not None and statements.Count > 0:
                for stmt in _iter_elements(statements):
                    net_kind = type(stmt).__name__
                    # A ``LetStatement`` also exposes ``.Expression`` (its
                    # right-hand-side value), so picking the first statement
                    # with a non-``None`` ``.Expression`` would bind
                    # ``pipeline`` to a ``let``'s value instead of the
                    # body's tabular expression -- dispatch by class
                    # instead.
                    if net_kind == "LetStatement":
                        binding = self._visit_let_statement(stmt)
                        body_lets.append(binding)
                        self._let_names.add(binding.name)
                        self._param_names.discard(binding.name)
                    elif net_kind == "ExpressionStatement":
                        pipeline = self._visit_pipeline(stmt.Expression)
                        if inner is None:
                            inner = pipeline
                        else:
                            extra_pipelines.append(pipeline)
                    elif net_kind == "SetOptionStatement":
                        body_statements.append(self._visit_set_option_statement(stmt))
                    elif net_kind == "QueryParametersStatement":
                        body_statements.append(
                            self._visit_query_parameters_statement(stmt),
                        )
                    elif net_kind == "PatternStatement":
                        body_statements.append(self._visit_pattern_statement(stmt))
                    elif net_kind == "AliasStatement":
                        body_statements.append(self._visit_alias_statement(stmt))
                    elif net_kind == "RestrictStatement":
                        body_statements.append(self._visit_restrict_statement(stmt))
        finally:
            self._let_names, self._param_names = saved_lets, saved_params

        return MacroExpandOp(
            entity_group_name=entity_group_name,
            entities=entities,
            alias=alias,
            body_lets=body_lets,
            body_statements=body_statements,
            pipeline=inner,
            additional_pipelines=extra_pipelines,
            span=span,
        )

    def _visit_sort_key(self, node: Any) -> SortKey:
        """One ``sort by`` / ``order by`` / ``top … by`` ordering key.

        Two AST shapes reach here and only one carries modifiers. A key with
        any modifier is an ``OrderedExpression`` wrapping the expression plus
        an ``OrderingClause``. A bare key is unwrapped: ``sort by x`` puts a
        plain ``NameReference`` straight into ``SortOperator.Expressions``
        (verified on a real parse), so the ``else`` branch is the common case.

        Both keywords of the clause are independently optional:
        ``sort by x nulls first`` yields an ``OrderingClause`` whose
        ``AscOrDescKeyword`` is ``None``. Unwritten direction becomes KQL's
        effective default, ``desc``, never ``None``. See :class:`SortKey` for
        why the field is declared required.

        Both keyword reads go through :meth:`_ordering_keyword`, which
        validates the text against the ``Literal``'s own two values instead of
        trusting the token's presence.
        """
        span = to_span(node)
        if type(node).__name__ != "OrderedExpression":
            return SortKey(
                expression=self._visit_expr(node), direction="desc", span=span,
            )

        ordering = getattr(node, "Ordering", None)
        # ``or "desc"`` supplies the effective default for both the
        # not-written case and the unreadable one. See :class:`SortKey`.
        direction = self._ordering_keyword(
            ordering, "AscOrDescKeyword", ("asc", "desc"),
        ) or "desc"
        nulls = self._ordering_keyword(
            getattr(ordering, "NullsClause", None) if ordering is not None else None,
            "FirstOrLastKeyword", ("first", "last"),
        )
        return SortKey(
            expression=self._visit_expr(node.Expression),
            direction=direction,
            nulls=nulls,
            span=span,
        )

    def _visit_reorder_key(self, node: Any) -> ReorderKey:
        """One ``project-reorder`` term.

        The same ``OrderedExpression`` shape as :meth:`_visit_sort_key`, with
        the same bare-node common case: ``project-reorder x`` puts a plain
        ``NameReference`` into ``Expressions``, and so does the ``*`` of
        ``project-reorder *, a``, so a wildcard arrives here as a
        ``ColumnRef`` whose name is the wildcard text.

        A missing modifier leaves ``direction`` at ``None``; there is no
        effective default to supply. See :class:`ReorderKey` for why that
        differs from ``SortKey``'s decision and what supplying one collides
        with.

        ``NullsClause`` is not read. The grammar attaches one only to a sort
        ordering, and ``project-reorder x nulls first`` is a syntax error
        (checked on a real parse).
        """
        span = to_span(node)
        if type(node).__name__ != "OrderedExpression":
            return ReorderKey(expression=self._visit_expr(node), span=span)
        return ReorderKey(
            expression=self._visit_expr(node.Expression),
            direction=self._ordering_keyword(
                getattr(node, "Ordering", None), "AscOrDescKeyword", ("asc", "desc"),
            ),
            span=span,
        )

    @staticmethod
    def _ordering_keyword(
        clause: Any, member: str, allowed: tuple[str, ...],
    ) -> str | None:
        """One keyword token off an ordering clause, or ``None``.

        Kusto's error recovery has two ways of saying "the keyword isn't
        there" and only one of them is ``None``. ``sort by x nulls`` builds an
        ``OrderingNullsClause`` that exists, holding a ``FirstOrLastKeyword``
        that also exists but is a missing token whose ``Text`` is ``""``
        (``IsMissing`` is ``True``). A presence check alone lets that empty
        string reach ``Literal["first", "last"]``, and ``to_ir()`` raises
        ``ValidationError`` on a typo: a hard crash, where ``T | take``,
        ``T | where``, ``T | summarize by`` and ``T | sort by`` all build a
        degraded operator and leave the complaint to the diagnostics.
        ``nulls firs`` and ``nulls xyz`` recover the same way.

        Membership in ``allowed`` is the check the ``Literal`` itself applies,
        so nothing gets past here that pydantic would reject, and it holds
        both for a recovery shape that blanks the text and for one that keeps
        the garbage. The direction keyword gets the same treatment. The
        argument that a bad direction cannot arrive (``ascending`` and
        ``descending`` are syntax errors that never reach the token,
        ``ASC``/``Desc`` case-fold cleanly) is empirical, the same kind of
        argument ``FirstOrLastKeyword`` breaks.
        """
        if clause is None:
            return None
        token = getattr(clause, member, None)
        if token is None:
            return None
        text = str(token.Text).strip().lower()
        return text if text in allowed else None

    # -- expression dispatch ---------------------------------------------

    def _visit_expr(self, node: Any) -> AnyExpr:
        if not node:
            return UnknownExpr(
                span=Span(text_start=0, width=0),
                raw_text="", ast_kind="None", reason="Empty node",
            )

        span = to_span(node)
        kind = str(type(node).__name__)
        res: AnyExpr | None = None

        if kind == "ParenthesizedExpression":
            res = self._visit_expr(node.Expression)

        elif kind == "NameReference":
            name = visit_name(node.Name)
            # A bare ``*`` is every remaining column, so it lowers to
            # ``StarExpr``, the node ``distinct *`` builds. The parser spells
            # it as a ``NameReference``, the class it uses for an ordinary
            # column, separated only by the inner name node's
            # ``WildcardedName`` kind; as ``ColumnRef(name="*")`` it would
            # make ``find_all(ir, ColumnRef)`` name a column that does not
            # exist.
            #
            # A prefix wildcard (``a*``) stays a ``ColumnRef``: it names a set
            # of real columns by pattern, the pattern text is the only record
            # of which ones, and ``StarExpr`` has nowhere to keep it. Hence
            # the text check as well as the kind check; the kind alone
            # collapses every prefix wildcard onto ``*``.
            if name == "*" and is_wildcarded_name(node.Name):
                res = StarExpr(span=span)
            # A graph pattern element name shadows a same-named ``let`` for
            # the length of the operator, the way a function parameter
            # shadows one, so this test precedes the ``let`` test. The
            # element is neither a table nor a column: ``project n`` returns
            # the bound node as a property bag.
            elif name in self._element_names:
                res = GraphElementRef(name=name, span=span)
            # A name an earlier ``let`` bound is a query-local value, the
            # expression-position twin of the ``LetRef`` check in
            # ``_visit_table_ref``. It is decided from the statement text
            # alone, so it does not depend on whether a schema was supplied.
            # As a ``ColumnRef`` it would make ``find_all(ir, ColumnRef)``
            # report a column that does not exist. A function parameter of the
            # same name shadows the binding: the body is naming the parameter,
            # and there is no binding to point at.
            elif name in self._let_names and name not in self._param_names:
                res = LetValueRef(name=name, span=span)
            else:
                res = ColumnRef(name=name, span=span)

        elif kind == "NameDeclaration":
            res = ColumnRef(name=visit_name(node), span=span)

        elif kind in ("NameAndTypeDeclaration", "TypedColumnReference"):
            # The same ``name:type`` shape under two node classes:
            # ``NameAndTypeDeclaration`` is a ``parse`` capture (``b:long``,
            # name in ``Name``) and ``TypedColumnReference`` is a
            # ``find … project`` column (``a:string``, name in ``Column``).
            # Both carry the declared type, which a bare ``ColumnRef`` drops,
            # giving a typed and an untyped capture one node and one hash.
            # ``node_text`` reads the type for the reason every other type
            # read in this builder uses it: the no-argument ``ToString()`` is
            # ``IncludeTrivia.All`` and would put a preceding comment in the
            # type string and from there into the hash.
            name_node = getattr(node, "Name", None)
            if name_node is None:
                name_node = getattr(node, "Column", None)
            type_node = getattr(node, "Type", None)
            res = TypedNameDecl(
                name=visit_name(name_node),
                declared_type=(
                    _node_text(type_node).strip() if type_node is not None else "unknown"
                ),
                span=span,
            )

        elif kind == "PathExpression":
            # Collapse `$left.X` / `$right.X` (syntactic) and `T.X` (via binder
            # ReferencedSymbol) into ColumnRef. Dynamic property access stays
            # as PathExpr.
            expr_node = node.Expression
            sel_node = node.Selector
            expr_kind = str(type(expr_node).__name__)
            sel_kind = str(type(sel_node).__name__)
            if expr_kind == "NameReference" and sel_kind == "NameReference":
                lhs_name = visit_name(expr_node.Name)
                rhs_name = visit_name(sel_node.Name)
                if lhs_name in self._qualifier_names:
                    # A ``scan`` step name. Its ``ReferencedSymbol`` is a
                    # ``VariableSymbol``, so the table test below declines and
                    # the reference would otherwise read as a dynamic access.
                    res = ColumnRef(name=rhs_name, qualifier=lhs_name, span=span)
                elif lhs_name in ("$left", "$right") or is_table_symbol(getattr(expr_node, "ReferencedSymbol", None)):
                    side = lhs_name[1:] if lhs_name in ("$left", "$right") else None
                    res = ColumnRef(
                        name=rhs_name,
                        table=None if lhs_name in ("$left", "$right") else lhs_name,
                        join_side=side,
                        span=span,
                    )
            if res is None:
                selector = self._visit_expr(sel_node)
                if isinstance(selector, (LetValueRef, GraphElementRef)):
                    # A name after a dot belongs to what precedes it, so a
                    # ``let`` or graph element that shares it does not bind it.
                    selector = ColumnRef(
                        name=selector.name,
                        span=selector.span,
                        result_type=selector.result_type,
                        result_type_inner=selector.result_type_inner,
                    )
                res = PathExpr(
                    expression=self._visit_expr(expr_node), selector=selector, span=span,
                )

        elif kind == "ElementExpression":
            res = ElementExpr(
                expression=self._visit_expr(node.Expression),
                selector=self._visit_expr(node.Selector),
                span=span,
            )

        elif kind == "SimpleNamedExpression":
            res = NamedExpr(
                name=visit_name(node.Name),
                expression=self._visit_expr(node.Expression),
                span=span,
            )

        elif kind == "CompoundNamedExpression":
            names: list[str] = []
            if hasattr(node, "Names") and node.Names:
                sub_list = node.Names.Names
                for el in _iter_elements(sub_list):
                    names.append(visit_name(el))
            res = CompoundNamedExpr(
                names=names,
                expression=self._visit_expr(node.Expression),
                span=span,
            )

        elif kind == "BracketedExpression":
            res = BracketedExpr(expression=self._visit_expr(node.Expression), span=span)

        elif kind == "PrefixUnaryExpression":
            op_str = node.Operator.ToString().strip()
            operand = self._visit_expr(node.Expression)
            if op_str == "!":
                res = Not(operand=operand, span=span)
            else:
                res = UnaryOp(op=op_str, operand=operand, span=span)

        elif kind == "StarExpression":
            res = StarExpr(span=span)

        elif kind == "LiteralExpression":
            # The .NET node already carries the exact kind; read it rather than
            # re-inferring from the Python type of LiteralValue, which cannot
            # distinguish long from real and collapses datetime/timespan/guid
            # into "string".
            value, ticks = literal_value_and_ticks(node)
            res = LiteralExpr(
                value=value,
                literal_kind=literal_kind_for(node),
                ticks=ticks,
                span=span,
            )

        elif kind == "CompoundStringLiteralExpression":
            # KQL concatenates adjacent string literals, C-style: ``'a' 'b'``
            # is the one value ``"ab"``. The parser has already joined them,
            # so ``LiteralValue`` is the concatenated string and this is a
            # ``LiteralExpr`` like any other; ``span`` still records the
            # multi-token spelling. Without this branch the value falls
            # through to ``UnknownExpr``.
            res = LiteralExpr(
                value=str(node.LiteralValue), literal_kind="string", span=span,
            )

        elif kind == "DynamicExpression":
            # LiteralValue is the JSON body as a string; consumers can json.loads.
            body = node.LiteralValue if hasattr(node, "LiteralValue") else node.ToString()
            res = LiteralExpr(value=str(body), literal_kind="dynamic", span=span)

        elif kind == "BinaryExpression":
            op = node.Operator.ToString().strip().lower()
            left = self._visit_expr(node.Left)
            right = self._visit_expr(node.Right)
            if op == "and":
                res = And(operands=[left, right], span=span)
            elif op == "or":
                res = Or(operands=[left, right], span=span)
            elif op == "matches regex":
                if isinstance(right, LiteralExpr) and isinstance(right.value, str):
                    pattern_str = right.value
                else:
                    pattern_str = node.Right.ToString().strip(" \"'")
                res = RegexMatch(
                    target=left,
                    pattern=pattern_str,
                    case_sensitive=True,
                    span=span,
                )
            else:
                res = BinOp(
                    op=op,
                    # Arithmetic is neither an inclusion nor an exclusion.
                    # The ``"!" in op`` rule alone answers "inclusion" for
                    # every ``+``.
                    polarity=(
                        None if op in ARITHMETIC_OPS
                        else "inclusion" if "!" not in op
                        else "exclusion"
                    ),
                    case_sensitive=_is_case_sensitive_op(op),
                    left=left,
                    right=right,
                    span=span,
                )

        elif kind in ("InExpression", "HasAnyExpression", "HasAllExpression"):
            # KQL `in` / `!in` compare exactly; only the tilde forms fold
            # case. `has_any` / `has_all` are term matches and always fold
            # case. `in`, `!in`, `in~` and `!in~` share the class
            # `InExpression` and differ only in `.Kind`, so the class-name
            # dispatch this branch uses discards the distinction and
            # `canonical_form` renders a case-sensitive `in` as `in~`, a
            # different predicate. `Operator.ToString()` recovers it and is
            # present on a syntax-only parse, where
            # `ReferencedSymbol.OperatorKind` is not, so `op` does not depend
            # on whether a schema was supplied.
            membership_op = node.Operator.ToString().strip().lower()
            res = SetMembership(
                op=membership_op,
                column=self._visit_expr(node.Left),
                values=self._visit_list(node.Right),
                polarity="inclusion" if "!" not in membership_op else "exclusion",
                case_sensitive=(
                    kind == "InExpression" and not membership_op.endswith("~")
                ),
                span=span,
            )

        elif kind == "BetweenExpression":
            # Bounds live in an `ExpressionCouple` via `First`/`Second` —
            # not `Left`/`Right` like other binary expressions.
            couple = node.Right
            low_node = getattr(couple, "First", None)
            high_node = getattr(couple, "Second", None)
            res = Between(
                target=self._visit_expr(node.Left),
                low=self._visit_expr(low_node) if low_node is not None else UnknownExpr(
                    span=span, raw_text="?", ast_kind="None", reason="Missing between low",
                ),
                high=self._visit_expr(high_node) if high_node is not None else UnknownExpr(
                    span=span, raw_text="?", ast_kind="None", reason="Missing between high",
                ),
                polarity="inclusion" if "!" not in node.Operator.ToString() else "exclusion",
                span=span,
            )

        elif kind == "FunctionCallExpression":
            # Prefer the binder-resolved name over the syntactic one. Both
            # bind states this builder sees start from ``GlobalState.Default``
            # (schemaless build and caller-bound parse alike), so built-in
            # name resolution is identical; only which database names resolve
            # differs, and a scalar function name is never one of those.
            name, args = self._read_func_call(node, prefer_symbol=True)

            res = FuncCall(
                name=name, args=args,
                is_time_func=_is_time_func_name(name),
                span=span,
            )

            # Lift case()/iif()/isnotnull()/not() into structural nodes.
            lname = name.lower()
            if lname == "case" and len(args) >= 3 and len(args) % 2 == 1:
                branches = [(args[i], args[i + 1]) for i in range(0, len(args) - 1, 2)]
                res = CaseExpr(branches=branches, default=args[-1], span=span)
            elif lname == "iif" and len(args) == 3:
                res = CaseExpr(branches=[(args[0], args[1])], default=args[2], span=span)
            elif lname in _NULL_TEST_POLARITY and len(args) == 1:
                # All four null/empty tests lower here, so
                # ``find_all(ir, Exists)`` -- "which columns does this query
                # null-check" -- sees the whole query. ``op`` records which
                # function: isnotempty also rejects "", and a bare Exists
                # makes the two predicates indistinguishable. ``polarity`` is
                # the derived companion, as on ``BinOp``.
                res = Exists(
                    op=lname,
                    polarity=_NULL_TEST_POLARITY[lname],
                    target=args[0],
                    span=span,
                )
            elif lname == "not" and len(args) == 1:
                res = Not(operand=args[0], span=span)

        elif kind == "ToScalarExpression":
            res = ToScalarExpr(pipeline=self._visit_pipeline(node.Expression), span=span)

        elif kind == "PipeExpression":
            # A bare pipeline in expression position — the value set of a
            # membership test, `| where User in ((Suspicious | project User))`.
            # No wrapping function names it, so it arrives naked here.
            res = SubqueryExpr(pipeline=self._visit_pipeline(node), span=span)

        elif kind == "ExternalDataExpression":
            # Shared with the source-position branch of ``_visit_pipeline``:
            # the same construct read two ways is how the two readings drift.
            cols, uris, fmt, props = read_external_data(node)
            res = ExternalDataExpr(
                columns=cols, uris=uris, format=fmt, properties=props, span=span,
            )

        elif kind == "DataTableExpression":
            # `datatable(...)[...]` in expression position -- the value set
            # of a membership test, `in ((datatable(x:string)["v", "w"]))`.
            # Shared with the source-position branch of ``_visit_pipeline``
            # via ``_read_datatable`` so the two readings cannot drift.
            columns, rows = self._read_datatable(node)
            res = DataTableExpr(columns=columns, rows=rows, span=span)

        elif kind == "MakeSeriesExpression":
            res = self._visit_expr(node.Expression)

        elif kind == "TypeOfLiteralExpression":
            type_names: list[str] = []
            columns: list[TypedNameDecl] = []
            star_indexes: list[int] = []
            for index, element in enumerate(_iter_elements(node.Types)):
                element_kind = str(type(element).__name__)
                if element_kind == "StarExpression":
                    star_indexes.append(index)
                elif element_kind == "NameAndTypeDeclaration":
                    columns.append(self._visit_typed_name(element))
                else:
                    # PrimitiveTypeExpression. ``node_text`` rather than a bare
                    # ``ToString()``, which is ``IncludeTrivia.All`` and would put a
                    # preceding comment into the type string.
                    type_names.append(_node_text(element).strip())
            res = TypeOfExpr(
                type_names=type_names,
                columns=columns,
                star_indexes=star_indexes,
                span=span,
            )

        if not res:
            res = UnknownExpr(
                span=span, raw_text=node.ToString(IncludeTrivia.Minimal),
                ast_kind=kind, reason="Unsupported expression type",
            )

        map_semantic_info(node, res)
        return res

    # -- visitor-stateful helpers ----------------------------------------

    def _visit_assignment(self, node: Any, mode: str = "aggregation") -> Assignment:
        kind = str(type(node).__name__)
        if kind == "SimpleNamedExpression":
            return Assignment(
                name=visit_name(node.Name),
                expr=self._visit_expr(node.Expression),
                span=to_span(node),
            )
        auto = self._auto_name(node, mode)
        return Assignment(
            name=auto if auto is not None else node.ToString().strip(),
            expr=self._visit_expr(node),
            span=to_span(node),
        )

    def _visit_expr_as_assignment(self, node: Any, mode: str = "aggregation") -> ColumnRef | Assignment | AnyExpr:
        kind = str(type(node).__name__)
        if kind == "SimpleNamedExpression":
            return self._visit_assignment(node, mode=mode)
        # Bare column refs carry their own name; leave them unwrapped.
        if kind == "NameReference":
            return self._visit_expr(node)
        # In grouping context, an unnamed function call's canonical name is
        # Microsoft's own auto-name (``by bin(TG, 1h)`` -> ``TG``, but
        # ``by gettype(x)`` -> ``type_x`` -- not every wrapper projects the
        # inner column). Wrap as Assignment so downstream consumers see it.
        if mode == "grouping":
            auto = self._auto_name(node, "grouping")
            if auto is not None:
                return Assignment(
                    name=auto,
                    expr=self._visit_expr(node),
                    span=to_span(node),
                )
        return self._visit_expr(node)

    def _auto_name(self, node: Any, mode: str) -> str | None:
        """Canonical KQL output column name for an unnamed expression.

        Microsoft's own naming is the primary source:
        :meth:`_function_result_name` ports ``GetFunctionResultName``
        (Binder_Projection.cs:612-700). Its read is per-expression and
        independent of the table's schema (aggregates live in
        ``GlobalState.Default``), so the name is the same bound or unbound,
        which matters because ``Assignment.name`` is hashed.

        The ``f"{fname}_{first_col}"`` / ``f"{fname}_"`` fallback applies only
        in the cases :meth:`_function_result_name` documents itself as
        returning None for. A prefix alone is not one of them:
        ``make_list(x + y)`` -> ``list_``, because C# has a prefix to
        concatenate even when the argument itself isn't nameable. This method
        returns None only when no canonical name is derivable at all, and the
        caller then falls back to source text.

        - ``mode="aggregation"``: ``count()`` -> ``count_``, ``avg(X)`` ->
          ``avg_X``, ``make_set(s)`` -> ``set_s``, ``buildschema(d)`` ->
          ``schema_d``. ``COLUMN_NAMED_AGGREGATES`` and the percentile
          literal-token case take precedence over the symbol read. They
          answer the multi-output (``arg_max(t, *)`` -> ``t``) and
          percentile-value (``percentile(a, 95)`` -> ``percentile_a_95``)
          cases Microsoft's per-column name cannot, because
          ``Assignment.name`` names one call, not the columns a star or a
          value list expands into.
        - ``mode="grouping"``: the symbol read applies here too
          (``bin(TG, 1h)`` -> ``TG``, ``gettype(x)`` -> ``type_x``), falling
          back to the first column argument's own name when the symbol does
          not resolve to one. It diverges from Microsoft's naming when a
          grouping function's own ``ResultNameKind`` is ``None`` --
          ``tolower``, ``toupper``, ``hash``, ``endofday``, ``dayofweek``,
          ``substring``, ``strcat``, ``isempty``, ``array_length``,
          ``coalesce``, ``extract`` (DLL-confirmed). Microsoft's ``ColumnN``
          counter is query-global and scope-sensitive (skips names bindable in
          scope, tables included; resets in function bodies; carries across
          statements), which cannot be reproduced bind-stably and would shift
          the hashed ``Assignment.name`` under unrelated edits. Deterministic
          first-bare-column naming applies instead, wherever
          ``_visit_assignment`` names an unnamed call
          (``extend tolower(s)`` → ``tolower_s``).
        """
        kind = str(type(node).__name__)
        if kind == "ParenthesizedExpression" and hasattr(node, "Expression"):
            return self._auto_name(node.Expression, mode)
        if kind == "NameReference":
            try:
                return visit_name(node.Name) if hasattr(node, "Name") else None
            except Exception:  # pragma: no cover
                return None
        if kind != "FunctionCallExpression":
            return None

        fname: str | None = None
        ref_sym = getattr(node, "ReferencedSymbol", None)
        if ref_sym is not None:
            try:
                fname = ref_sym.Name
            except AttributeError:
                fname = None
        if not fname:
            try:
                name_node = node.Name
                fname = (
                    str(name_node.SimpleName)
                    if hasattr(name_node, "SimpleName")
                    else visit_name(name_node)
                )
            except AttributeError:
                fname = None

        first_col: str | None = None
        first_literal: Any = None
        arg_count = 0
        if hasattr(node, "ArgumentList") and node.ArgumentList:
            try:
                arg_count = node.ArgumentList.Expressions.Count
            except AttributeError:  # pragma: no cover
                arg_count = 0
            try:
                for el in _iter_elements(node.ArgumentList.Expressions):
                    inner_kind = str(type(el).__name__)
                    if inner_kind == "NameReference" and first_col is None:
                        try:
                            first_col = visit_name(el.Name)
                        except Exception as e:  # pragma: no cover
                            logger.debug("first-column name probe fell through: %s", e)
                    elif inner_kind == "LiteralExpression" and first_literal is None:
                        first_literal = getattr(el, "LiteralValue", None)
            except Exception as e:  # pragma: no cover
                logger.debug("argument-list walk fell through: %s", e)

        if mode == "grouping":
            auto = self._function_result_name(node, first_col, arg_count)
            return auto if auto is not None else first_col

        # aggregation mode
        if not fname:
            return None
        lowered = fname.lower()
        if lowered in COLUMN_NAMED_AGGREGATES:
            # ``take_any(a)`` is ``a`` and ``arg_max(t, *)`` starts with
            # ``t``: the column keeps its own name, prefixed with the symbol's
            # own ``ResultNamePrefix`` when it has one (``argmin(s)`` ->
            # ``min_s``, the multi-output shape ``arg_min`` has under a
            # different prefix; ``AddFunctionTupleResultColumn`` applies it
            # per member column, not ``GetFunctionResultName``). With no named
            # column (``take_any(*)``) the generic form stands. What the star
            # expands to is Microsoft's answer on ``Operator.result_schema``;
            # this names only the ``Assignment``.
            prefix = getattr(ref_sym, "ResultNamePrefix", None) if ref_sym is not None else None
            if prefix is not None:
                return f"{prefix}_{first_col}" if first_col else f"{prefix}_"
            return first_col or f"{lowered}_"
        if lowered in PERCENTILE_AGGREGATES and first_col and first_literal is not None:
            # ``ResultNameKind`` is ``None`` for the whole percentile family
            # -- the value suffix is not a symbol property, so it stays a
            # hand-written spelling.
            return f"percentile_{first_col}_{percentile_token(first_literal)}"
        auto = self._function_result_name(node, first_col, arg_count)
        if auto is not None:
            return auto
        return f"{fname}_{first_col}" if first_col else f"{fname}_"

    def _function_result_name(
        self, node: Any, first_arg_name: str | None, arg_count: int,
    ) -> str | None:
        """Port of Microsoft's ``GetFunctionResultName`` (Binder_Projection.cs:612-700).

        Reads ``ResultNameKind`` / ``ResultNamePrefix`` off the call's
        resolved ``FunctionSymbol`` and applies the same 8-kind switch
        Microsoft's binder uses to name a function-call column, folding
        ``NameAndFirstArgument`` / ``NameAndOnlyArgument`` into their
        ``Prefix...`` counterparts with ``prefix = symbol.Name`` as the C#
        does. ``first_arg_name`` is the caller's first-argument column name,
        ``None`` when the first argument is not a bare column reference; the
        builder's paren-unwrap/``NameReference`` walk stands in for
        ``GetExpressionResultName``. ``arg_count`` is the argument list's
        length.

        An unnamed first argument does not by itself fall through. C#
        string-concatenates a null name (``prefix + "_" + name``), so
        ``PrefixAndFirstArgument`` / ``PrefixAndOnlyArgument`` with a prefix
        still returns ``f"{prefix}_"`` for an argument that is not a bare
        column reference (``make_list(x + y)`` -> ``list_``, matching
        Microsoft exactly). Only the bare-column walk is ported, so a name
        Microsoft derives from a richer expression shape
        (``GetExpressionResultName``'s ``PathExpression`` /
        ``ElementExpression`` cases) is out of reach: ``treepath(D[0])`` is
        Microsoft's ``tree_D_0`` and this port's ``tree_``.

        Returns None when the symbol is unresolved (an unresolved function,
        or a raw ``KustoCode.Parse`` tree with no binder pass at all), its
        ``ResultNameKind`` is ``None``, a kind's own argument-count
        precondition fails
        (``OnlyArgument`` / ``PrefixAndOnlyArgument`` with other than one
        argument), or the kind has no prefix and no argument name to report
        at all; the caller falls back to ``<fn>_<col>``.
        ``FirstArgumentValueIfColumn`` always falls through: it requires a
        row-scope lookup of a string-literal argument, and no aggregate in
        Microsoft's library uses it.
        """
        sym = getattr(node, "ReferencedSymbol", None)
        if sym is None:
            return None
        try:
            result_kind = str(sym.ResultNameKind)
            prefix = sym.ResultNamePrefix
        except AttributeError:
            return None
        if result_kind == "None":
            return None
        if result_kind == "NameAndFirstArgument":
            prefix = sym.Name
            result_kind = "PrefixAndFirstArgument"
        elif result_kind == "NameAndOnlyArgument":
            prefix = sym.Name
            result_kind = "PrefixAndOnlyArgument"

        if result_kind == "PrefixAndFirstArgument":
            if arg_count > 0:
                if first_arg_name is None:
                    # Binder_Projection.cs:634-641: ``prefix + "_" + name``
                    # with a null ``name`` is still ``prefix + "_"`` in C#
                    # (null-concat is ""); ``make_list(x + y)`` -> ``list_``.
                    return f"{prefix}_" if prefix is not None else None
                return f"{prefix}_{first_arg_name}" if prefix is not None else first_arg_name
            return f"{prefix}_" if prefix is not None else None
        if result_kind == "PrefixAndOnlyArgument":
            if arg_count == 1:
                if first_arg_name is None:
                    return f"{prefix}_" if prefix is not None else None
                return f"{prefix}_{first_arg_name}" if prefix is not None else first_arg_name
            return None
        if result_kind == "FirstArgument":
            return first_arg_name if arg_count > 0 else None
        if result_kind == "PrefixOnly":
            return prefix if prefix is not None else None
        if result_kind == "OnlyArgument":
            return first_arg_name if arg_count == 1 else None
        # FirstArgumentValueIfColumn, and any future kind: fall back rather
        # than guess.
        return None

    def _visit_list(self, node: Any) -> list[AnyExpr]:
        exprs: list[AnyExpr] = []
        if not node:
            return exprs
        kind = str(type(node).__name__)
        if kind == "ParenthesizedExpression":
            return self._visit_list(node.Expression)
        if kind == "ExpressionList" and hasattr(node, "Expressions"):
            return self._visit_list(node.Expressions)
        if "SyntaxList" in kind or hasattr(node, "Count"):
            for i in range(node.Count):
                element = node[i]
                if hasattr(element, "Element"):
                    exprs.append(self._visit_expr(element.Element))
                else:
                    exprs.append(self._visit_expr(element))
        else:
            r = self._visit_expr(node)
            if r:
                exprs.append(r)
        return exprs

