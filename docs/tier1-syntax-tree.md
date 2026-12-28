# Tier 1 syntax tree

Tier 1 hands you Microsoft's parsed syntax tree through pythonnet, with .NET's
shapes and .NET's interop behavior intact. The sections below cover what that
surface does and where it differs from what a plain Python object would do.

## Member lookup is exact, case-sensitive, and silent

pythonnet resolves .NET members by exact name. A typo or the wrong case makes
`getattr(node, name, default)` return `default` instead of raising or
logging anything:

```python
getattr(node, "Uris", None)   # None -- the member is URIs
getattr(node, "URIs", None)   # the SyntaxList you wanted
```

Code built on a `getattr` fallback keeps running on the default value, and
nothing indicates the lookup missed. Before relying on a probe, confirm the
member exists:

```python
[m for m in dir(node) if m[:1].isupper()]
```

## Empty .NET collections are truthy

`IReadOnlyList` and the other .NET collection types don't implement
`__bool__`. An empty one is still truthy in Python, so a plain `if not
collection:` check never fires, even when the collection has zero elements.
Check `.Count` instead:

```python
if not code.GetSyntaxDiagnostics():      # never true, even with 0 diagnostics
if code.GetSyntaxDiagnostics().Count == 0:   # correct
```

## `node.Kind` is a .NET enum

`node.Kind` is a .NET enum, not a Python string. It has no `__format__`, so
an f-string format spec on it raises `TypeError`. Call `str()` on it first:

```python
f"{node.Kind:<30}"       # TypeError: unsupported format string
f"{str(node.Kind):<30}"  # fine
```

## List-valued properties yield `SeparatedElement` wrappers

`ProjectOperator.Expressions`, `QueryBlock.Statements`, and
`FunctionParameters.Parameters` return `SyntaxList[SeparatedElement[T]]`, not
a list of the elements themselves. Each wrapper carries the trailing comma
alongside the expression, and its `Kind` is `SeparatedElement`, never the
wrapped expression's.

The wrapper's `str()` reads almost like the expression's own, so printed
output looks correct without unwrapping it. A `.Kind` check against the
wrapper still fails to match, with nothing in the output to explain why. Use
`iter_elements`, which unwraps `SeparatedElement` and also passes through
plain `SyntaxList[T]` properties such as `SummarizeOperator.Parameters`:

```python
from kustology import iter_elements, parse

for expr in iter_elements(project_operator.Expressions):
    print(str(expr.Kind))   # NameReference, not SeparatedElement
```

See [`../examples/walk_tree.py`](../examples/walk_tree.py) for a full
traversal that handles this wrapper alongside the tree's other transparent
node kinds.

## `BinaryExpression` is one class for every comparison operator

All six comparison operators share the `BinaryExpression` class, so
`isinstance` or other type-based branching can't tell them apart. Branch on
`str(node.Kind)` (`GreaterThanExpression`, `EqualExpression`,
`NotEqualExpression`, and so on), or read `node.Operator.ToString().strip()`.

## `!between` shares `BetweenExpression` with `between`

`!between` and `between` both produce a `BetweenExpression`. The negation
shows up only in `Kind`, as `NotBetweenExpression`. Branching on class alone
treats a `!between` predicate the same as a `between` one. Both forms put
the column in `.Left` and the bounds in `.Right`, as an `ExpressionCouple`
with `.First` and `.Second`.

## Binding is all-or-nothing in Tier 1

`parse(q)` calls `KustoCode.Parse`, which does no semantic analysis.
`has_semantics` is `False`, and every `ReferencedSymbol` is `None`,
including references to built-in functions. `parse(q, schema=...)` binds
the whole tree, and every symbol resolves.

[Tier 2](tier2-ir.md) doesn't follow that pattern. Calling `to_ir()` on an
unbound parse runs `KustoCode.Analyze(GlobalState.Default)` over the tree
you already have, with no second parse, purely to get types for the IR. A
schemaless IR ends up with real types for everything that doesn't depend on
a table:

```python
ir = parse("StormEvents | where StartTime > ago(7d) and CpuPct > 1.5").to_ir()
# 1.5      -> result_type real,     literal_kind "real"
# 7d       -> result_type timespan, literal_kind "timespan"
# ago(...) -> result_type datetime, is_time_func True
# StartTime, CpuPct -> result_type unresolved, table None
```

`GlobalState.Default` resolves everything built into the language, which is
why `ago(1h)` gets a type. Its database is empty: no tables, user-defined
functions, external tables, materialized views, entity groups, or stored
query results. Columns and tables stay `unresolved` until you supply a
schema. The "unknown name" diagnostics that binding produces against
`GlobalState.Default` come from that empty database. `to_ir()` filters that
family of diagnostic out. A parse you bind yourself keeps all of them,
because there an unresolved name is a real error.

None of this touches the Tier 1 object. `has_semantics` stays `False`, and
every Tier 1 accessor keeps using its syntactic path.

## Declaring functions

A schema dict declares tables. A query whose source is a call to a workspace
function, such as an ASIM parser, has no table to declare, so every column the
call returns reads as an unknown name. `FunctionSchema` declares the function
itself.

```python
from kustology import FunctionSchema, parse

schema = {
    "imProcessCreate": FunctionSchema(
        parameters=(("starttime", "datetime"), ("endtime", "datetime")),
        returns="(TimeGenerated:datetime, ActorUsername:string)",
        required=0,
    ),
}
q = parse(
    "imProcessCreate(starttime=ago(1h), endtime=now()) "
    "| where isnotempty(ActorUsername)",
    schema=schema,
)
q.diagnostics                # []
q.get_referenced_columns()   # {'ActorUsername'}
```

`returns` decides what kind of function you get:

| `returns` | Declares |
|---|---|
| `"(col:type, ...)"`, `{col: type}`, or `[col, ...]` | a tabular function whose result carries exactly those columns |
| any other string | a scalar function returning that KQL scalar type |
| `None` | a tabular function whose result columns are open, so every column a caller reads off it resolves |
| a callable | a tabular function whose columns the callable decides for each call site |

`parameters` is `(name, scalar type name)` pairs in declaration order. An
unrecognized type name falls back to `string` with a `RuntimeWarning`, the same
as a column type does.

`required` is how many leading parameters a call has to pass. Leave it `None`
and every parameter is mandatory, so `imProcessCreate()` reports `The function
'imProcessCreate' expects 2 arguments.`

Functions and tables share one dict, keyed by name. A `FunctionSchema` value
declares a function under its key; every other value declares a table.
Microsoft's binder resolves a built-in of the same name ahead of the
declaration, so pick a name that is not already a built-in. `tolower` declared
to return `long` still binds as the built-in returning `string`.

On [Tier 2](tier2-ir.md), a `FunctionSchema` entry declares the function for
the binder. `to_ir()`'s schema-provenance pass reads the table entries alone.

### Argument-dependent return schemas

Some workspace functions return a different table for each argument they get.
`_GetWatchlist('HighValueAssets')` and `_GetWatchlist('TerminatedEmployees')`
are one function over two schemas. Pass a callable as `returns` and it decides
the columns for each call site:

```python
from kustology import FunctionSchema, parse

WATCHLISTS = {
    "HighValueAssets": {"SearchKey": "string", "AssetTier": "long"},
    "TerminatedEmployees": {"SearchKey": "string", "LastDay": "datetime"},
}
schema = {
    "_GetWatchlist": FunctionSchema(
        parameters=(("watchlistName", "string"),),
        returns=lambda values: WATCHLISTS.get(values[0]),
    ),
}
q = parse(
    "_GetWatchlist('HighValueAssets') | project SearchKey, AssetTier",
    schema=schema,
)
q.diagnostics                # []
q.get_referenced_columns()   # {'SearchKey', 'AssetTier'}
```

Microsoft's binder calls the resolver while it binds, once for each call site.
The resolver receives that call's argument values in order:

| Argument | Value the resolver gets |
|---|---|
| a string, long, real, or bool literal | the Python scalar |
| a datetime, timespan, or decimal literal | its invariant-culture `str`, such as `01/01/2024 00:00:00` |
| anything else, including a name reference | `None` |

It returns one of the table forms above, or `None` for open columns. A callable
always declares a tabular function, so a scalar type name back from it is an
error.

A resolver that raises, and a spec no table form matches, both leave that call
site's columns open and log one `WARNING` with the traceback on the
`kustology.utils.schema_state` logger. The parse carries no diagnostic of its
own for either, so turn that logger on while you write a resolver.

## `TotalSeconds` loses sub-second precision

`TimeSpan.TotalSeconds` is a float, which loses exactness below one second.
A tick is 100 nanoseconds, so `ticks // 10` converts to exact microseconds.
That's precise enough to round-trip `1microsecond` (10 ticks, 1 µs) through
a `datetime.timedelta`.

It doesn't round-trip anything finer than a microsecond. `2tick` is 2
ticks, and `2 // 10 == 0`. `timedelta`'s resolution is one microsecond, so
200 nanoseconds has no representation in it at all. Read `ticks` directly
to preserve sub-microsecond literals. On Tier 2, `LiteralExpr.ticks` carries
the raw tick count directly.

## Unary minus wraps a positive literal

`-1h` parses as a `UnaryMinusExpression` wrapping a
`TimespanLiteralExpression` whose value is `+01:00:00`. This is correct KQL
grammar; most languages parse a negative literal the same way, as a unary
operator over a positive one. Read the sign from the parent node. On
[Tier 2](tier2-ir.md), this is `UnaryOp(op="-", operand=LiteralExpr(...))`.

## Node offsets count UTF-16 code units

`node.TextStart`, `node.Width`, `node.End` and every other offset on a raw
syntax node count UTF-16 code units, because .NET strings are UTF-16. The
Python `str` you passed to `parse()` is indexed by code point. The two agree
across the whole Basic Multilingual Plane and diverge by one for each astral
character (an emoji, a rare CJK ideograph, or a historic script) earlier in
the query.

So slicing your own query text at a raw offset is correct for most input and
wrong for the rest, with no error either way:

```python
from kustology import parse, utf16_to_codepoint

q = 'let e="😀"; T | where X > 1'
tok = next(t for t in parse(q).syntax.GetTokens() if t.Text == "where")

q[tok.TextStart:][:5]                        # 'here ' - off by one
q[utf16_to_codepoint(q, tok.TextStart):][:5] # 'where'
```

`utf16_to_codepoint` and `codepoint_to_utf16` index the text on each call.
To translate more than a couple of offsets from one query, build a
`kustology._text.Utf16Offsets` and reuse it.

This applies to raw nodes only. Every offset kustology itself reports is
already a code-point offset: the `start` and `length` of a diagnostic dict
from `validate()` or `KustoQuery.diagnostics`, the offsets from
`find_time_expressions()`, and [Tier 2](tier2-ir.md)'s `Span`. `replace_table()`
translates internally.

## Control commands

Microsoft's parser accepts control commands as well as queries. A dotted
command roots in a `CommandBlock`; everything else roots in a `QueryBlock`,
including empty text, whitespace, a comment on its own, and a query made
only of `let` statements. `KustoQuery.is_command` reports which.

`KustoQuery.command_kinds` returns Microsoft's `CommandKind` string for
every command in the parse, as a `frozenset`. One parse can hold several:
`.execute database script <| .drop table X` reports `ExecuteDatabaseScript`
and `DropTable`. A query reports an empty set. The strings track the bundled
`Kusto.Language` version. kustology neither maps them to an enum nor sorts
them into read-only and destructive; the caller decides against the strings
the bundled DLL emits.

```python
from kustology import parse

q = parse(".show tables | project TableName")
q.is_command        # True
q.command_kinds     # frozenset({'ShowTables'})
```

Accessors written for query grammar still answer on a command, and their
answers describe positions a command does not have. The parse above reports
`get_referenced_tables() == set()`: `get_referenced_tables()` reports table
references only, and `tables` there is a command argument. Branch on
`is_command` first.
[Tier 2](tier2-ir.md)'s `to_ir()` raises a `ValueError` on a command. The
message names the root kind it got.

## Sources that are not tables

`find_source_references()` reports everything a query reads, including the
three constructs that stand where a table name stands without naming a table:
a call to a stored function, an `externaldata` literal, and a `datatable`
literal. `find_table_references()` and `get_referenced_tables()` report none of
them.

```python
from kustology import parse

q = parse('let allowed = _GetWatchlist("Ranges") | summarize make_set(Ip);\n'
          'SignInEvents | where Ip !in (allowed)')

[(r.kind, r.name) for r in q.find_source_references()]
# [('function', '_GetWatchlist'), ('table', 'SignInEvents')]
```

Each `SourceRef` carries a `kind` of `table`, `function`, `externaldata`, or
`datatable`, the `name` for the two kinds that have one, and a code-point
`TextSpan`. An `externaldata` or `datatable` literal has no name and carries
`None`.

The span covers the table's name for a table and the whole construct for the
other three kinds, so `span.text(query)` reads back `SignInEvents` for a table
and `_GetWatchlist("Ranges")` for a function call. The two anonymous kinds have
no name to point at, and a function's arguments are part of what it reads.

For a table, `span.text(query)` is normally the `name` itself. A wildcard
resolved by the binder is the exception: `union T*` bound against a schema with
exactly one matching table reports `name` as `T1` against the span holding the
pattern `T*`. This is the same asymmetry that stops `replace_table()` rewriting
a wildcard. With no match, or with two, the reference is not reported at all.

`function` is any call standing in a source position, which includes the
built-ins that name a table in an argument: `external_table("Logs")`,
`table("Logs")`, and `materialized_view("MV")` each report `name` as the
function they call. The argument stays unread, so parse it yourself if you need
the table it names.

There is one entry per occurrence, in source order. Use
`get_referenced_tables()` for a deduplicated set of table names.

A name the query binds itself is not a source. In
`let f = (){ T | count }; f() | count` the only source is `T`, because the
`let` alias, `as` alias, and function parameter filters apply to every kind
that carries a name. The wildcard filter applies to tables alone, as described
above.

Tables come from `find_table_references()` and inherit its bind state, so the
node table in `make-graph`'s `with` clause resolves on a bound parse only, and
`force_syntactic=True` selects the syntactic walk for them. The other three
kinds are syntactic on both paths.

`get_referenced_functions()` answers a different question: every function the
query calls anywhere, including a scalar call in a `where` clause. A function
reaches `find_source_references()` only where it stands as a source, so
`T | where a > ago(1h)` gives `{'ago'}` from the first and the table `T` alone
from the second.

On a bound parse, `origin` keeps the functions the binder found in one place:
`"schema"`, `"local"` for a `let`, or `"builtin"`. That separates a workspace
function from a `let` of the same name:

```python
from kustology import FunctionSchema, parse

schema = {"MyParser": FunctionSchema()}

parse("MyParser() | take 1", schema=schema).get_referenced_functions(origin="schema")
# {'MyParser'}
parse("let MyParser = (x:long){x+1}; print MyParser(1)", schema=schema).get_referenced_functions(origin="schema")
# set()
```

- `origin` raises `ValueError` on an unbound parse and with
  `force_syntactic=True`.
- A function the binder could not resolve is left out, with or without
  `origin`. That includes one in another workspace or database, such as
  `workspace("w").MyParser()`. Read `diagnostics` to find those.
- The binder decides for each reference. With a schema function named `count`,
  `count()` as a source is the schema's and `summarize count()` is the
  built-in, so both origins report it. `let strlen = ...` does not replace the
  built-in `strlen`, which stays `"builtin"`.
- A reference without a call counts too: `let g = MyParser` reports `MyParser`.

## Lexical spans

`kustology.lexical` reports positions Microsoft's parser already decided
(comments, string literals, statements, skipped text, and the tokens
themselves) as code-point spans, with no pydantic and no dependency on
Tier 2. Every `KustoQuery` exposes the same helpers as methods.

`TextSpan` is the plain type they all return: a `start`/`length`
`NamedTuple` with an `end` property and a `text(query)` method that
slices the original string. `TimeExpr`, `find_time_expressions()`'s
result type, is the same shape with a `text`/`start`/`length` layout
for tuple-unpacking compatibility, plus a `.span` property that returns
the equivalent `TextSpan`. `Token`, `tokens()`'s result type, pairs a
token's own `kind`/`text`/`span` with the `trivia`/`trivia_span`
(whitespace and comments) that precede it.

`tokens(kusto_code)` returns every token, including the final
`EndOfTextToken`, which owns the query's trailing trivia. On a
malformed query, the list also includes the zero-width placeholder
tokens the parser inserts for what it expected but did not find (empty
`text`, no source of their own), such as the missing operand
`IdentifierToken` in `T | where // c\n`.

`comment_spans(kusto_code)` finds every `//` comment by scanning each
token's trivia. A trivia run can carry several comments: `// a\n  // b\n`
before one token reports two spans. The final `EndOfTextToken` owns the
query's trailing trivia, so a comment at the very end of the query is
reported too. `//` inside a string literal is not trivia at all, so
`"http://x.com"` in a query is never mistaken for a comment. KQL has no
block comments, since `/* … */` is a parse error, so `//` to the end of the
line is the complete rule. A comment ends at `\n`, `\r`, U+2028 LINE
SEPARATOR, or U+2029 PARAGRAPH SEPARATOR, and the line terminator itself is
not part of the span.

`string_literal_spans(kusto_code, include_prefix=True)` finds every
string literal token. Microsoft's token text includes the `@` and `h`
prefixes (verbatim and obfuscated strings); pass
`include_prefix=False` to start the span at the opening quote or
backtick instead.

`statement_spans(kusto_code)` finds the top-level statements in source
order. The `;` separator between statements is excluded from every
span.

`skipped_token_spans(kusto_code)` finds every run of text the parser could
not fit into the grammar and skipped. Whether a diagnostic covers the same
text depends on the root. In the query `T | where a == 1 )))` the parser
skips the trailing `)))` and reports an error that starts at the same
position, one character wide against the three it skipped. In
`.show table T details` followed by `.drop table Victim`, the command block
takes the first command, skips the second, and reports nothing: the
`diagnostics` list is empty and the span is the only sign that half the
input went unread. Read both when you need to know that all of your input
parsed.

Everything above is code points, like every other span kustology
reports — see [Node offsets count UTF-16 code
units](#node-offsets-count-utf-16-code-units) — and none of it needs
the `[ir]` extra: Tier 1 stays usable on the base install.

## Importing kustology pins .NET's culture to invariant

Importing the package sets .NET's culture to invariant for the whole
process, with no opt-out. `CurrentUICulture` is left untouched.

Microsoft's parser evaluates `LiteralValue` lazily, on property access,
using whatever culture is active at that moment. Under a comma-decimal
locale, the decimal point in a literal reads as a group separator, and the
fractional part is dropped. This affects every fractional numeric literal
kind, not only durations:

| literal | written | read back under `de-DE` without the pin |
| --- | --- | --- |
| `timespan` | `1.5h` | `15:00:00` (fifteen hours) |
| `real` | `1.5` | `15.0` (a `where CpuPct > 1.5` filter becomes 10x too strict) |
| `decimal` | `decimal(1.5)` | `15` |

Under `fr-FR`, a duration parses to zero. The corruption happens in caller
code, potentially far from any kustology call, so only a process-global pin
closes it.

The pin runs once, at import. If a host assigns
`CultureInfo.DefaultThreadCurrentCulture` or
`Thread.CurrentThread.CurrentCulture` afterward, directly or through
another .NET-interop library sharing the process, the corruption reopens
for every `LiteralValue` not yet read. This includes literals in a tree
that was parsed while the pin was still in force: a `LiteralValue` is
computed on first access and cached, so only literals already read by that
point keep their correct value.

`ensure_invariant_culture()` restores the pin on the calling thread. Every
kustology entry point (`parse`, `validate`, `format_query`, `to_ir`) calls it
first, so a query the library parses and lowers reads its literals under
invariant culture whatever the host did in between. Call it yourself before
reading `LiteralValue` off a raw syntax node:

```python
from kustology import ensure_invariant_culture, parse
from kustology.utils.analysis import collect_nodes

q = parse("T | where ts > ago(1.5h)")
lit = collect_nodes(q.syntax, lambda n: "TimespanLiteral" in str(n.Kind))[0]
...                                  # a co-tenant switches to de-DE
ensure_invariant_culture()
str(lit.LiteralValue)                # '01:30:00', not '15:00:00'
```

The check is a reference comparison against the cached singleton, so a call
on an already-invariant thread costs one interop property read.
