# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Eddie Allan

"""``compute_semantic_hash`` is exactly ``_digest(_payload(_canonicalize(node)))``.

Pinning the three-way split keeps an edit to one stage from moving the digest
unnoticed. ``_canonicalize`` also records spans before ``_clear_volatile``
wipes them, the one hook :mod:`kustology.ir.similarity` needs from a pipeline
that has no other use for it.
"""

import copy

from kustology import parse
from kustology.ir import FilterOp, Span, compute_semantic_hash, merge_consecutive_filters, walk
from kustology.ir.transforms import _canonicalize, _digest, _payload


def _ir(q):
    return parse(q).to_ir(semantic_hash=False)


def test_split_pipeline_equals_compute_semantic_hash():
    ir = _ir("let n = 5;\nT | where a > n | where b == 1 | summarize count() by c")
    assert _digest(_payload(_canonicalize(ir))) == compute_semantic_hash(ir)


def test_canonicalize_records_spans_before_clearing_them():
    q = "let n = 5;\nT | where a > n | take 1"
    ir = _ir(q)
    spans: dict[int, Span | None] = {}
    canonical = _canonicalize(ir, spans=spans)
    assert all(isinstance(n, Span) or id(n) in spans for n in walk(canonical))
    assert spans[id(canonical.main_pipeline)].text(q) == "T | where a > n | take 1"
    assert canonical.main_pipeline.operators[0].span == Span(text_start=0, width=0)  # volatile, cleared


def test_merged_filter_span_covers_every_merged_where():
    q = "T | where a > 1 | where b > 2 | take 1"
    ir = _ir(q)
    merge_consecutive_filters(ir)
    (merged,) = [op for op in ir.main_pipeline.operators if isinstance(op, FilterOp)]
    assert merged.span.text(q) == "where a > 1 | where b > 2"


def test_merged_filter_span_widens_when_the_first_predicate_is_already_an_and():
    q = "T | where a > 1 and b > 2 | where c > 3 | take 1"
    ir = _ir(q)
    merge_consecutive_filters(ir)
    (merged,) = [op for op in ir.main_pipeline.operators if isinstance(op, FilterOp)]
    assert merged.span.text(q) == "where a > 1 and b > 2 | where c > 3"


def test_merged_filter_span_widens_regardless_of_which_where_carries_the_and():
    q = "T | where c > 3 | where a > 1 and b > 2 | take 1"
    ir = _ir(q)
    merge_consecutive_filters(ir)
    (merged,) = [op for op in ir.main_pipeline.operators if isinstance(op, FilterOp)]
    assert merged.span.text(q) == "where c > 3 | where a > 1 and b > 2"


def test_the_merged_predicate_spans_what_the_merged_operator_does():
    """The ``And`` holds the operands of every merged ``where``.

    A consumer highlighting ``predicate.span``, such as a linter underlining
    the offending condition, has to reach all of them.
    """
    for q in (
        "T | where a > 1 | where b > 2 | take 1",              # fresh ``And``
        "T | where a > 1 and c > 3 | where b > 2 | take 1",    # appended in place
    ):
        ir = _ir(q)
        merge_consecutive_filters(ir)
        (merged,) = [op for op in ir.main_pipeline.operators if isinstance(op, FilterOp)]
        assert merged.predicate.span.text(q) == merged.span.text(q)


def test_an_unmerged_filter_keeps_its_predicates_own_span():
    """No run to merge, no widening: the predicate spans only the expression."""
    q = "T | where a > 1 | take 1"
    ir = _ir(q)
    merge_consecutive_filters(ir)
    (only,) = [op for op in ir.main_pipeline.operators if isinstance(op, FilterOp)]
    assert only.span.text(q) == "where a > 1"
    assert only.predicate.span.text(q) == "a > 1"


def test_a_copy_computes_its_own_digest_rather_than_inheriting_one():
    """``cached_property`` memoizes into ``__dict__``, which pydantic copies.

    Copy-then-mutate is the workflow ``merge_consecutive_filters`` and
    ``normalize_expressions`` document, so a copy answering its first read with
    the source's digest is wrong exactly where the docs send people.
    """
    ir = parse("T | where a > 1 | take 1").to_ir()
    source = ir.semantic_hash

    copied = ir.model_copy(deep=True)
    copied.main_pipeline.operators.pop()
    assert copied.semantic_hash == compute_semantic_hash(copied)
    assert copied.semantic_hash != source
    assert ir.semantic_hash == source  # the source keeps its own memo

    shallow = ir.model_copy()
    assert shallow.semantic_hash == source  # unmutated, so it recomputes to the same value

    deep = copy.deepcopy(ir)
    deep.main_pipeline.operators.pop()
    assert deep.semantic_hash == compute_semantic_hash(deep) != source


def test_the_digest_still_serializes_after_a_copy():
    """Evicting the memo must not make the computed field disappear from a dump."""
    ir = parse("T | where a > 1 | take 1").to_ir()
    assert ir.model_dump()["semantic_hash"] == ir.semantic_hash
    assert ir.model_copy(deep=True).model_dump()["semantic_hash"] == ir.semantic_hash


def test_a_deep_copy_of_an_ir_shares_its_spans():
    """A deep copy rebuilds every node except the spans, which it hands over by reference.

    A ``Span`` is frozen, so a shared instance cannot let one copy rewrite
    another's offsets. Spans are the largest single class in an IR, and
    ``compute_semantic_hash`` deep-copies the whole tree on every call.
    """
    ir = _ir("T | where a == 1 | project b")
    copied = copy.deepcopy(ir)

    assert copied is not ir
    assert copied.main_pipeline.operators[0] is not ir.main_pipeline.operators[0]
    assert copied.main_pipeline.operators[0].span is ir.main_pipeline.operators[0].span


def test_a_macro_expand_body_hashes_alike_without_source_offsets():
    """Hand-built IR has no real spans, so the hash must not need them to
    number the ``let``s of two body statements."""
    ir = parse(
        "macro-expand EG as X ("
        "macro-expand EH as Y (let a = 1; T | where x == a); "
        "macro-expand EH as Y (let b = 2; U | where x == b))",
    ).to_ir()
    unplaced = ir.model_copy(deep=True)
    for node in walk(unplaced):
        if "span" in type(node).model_fields:
            object.__setattr__(node, "span", Span(text_start=0, width=0))

    assert compute_semantic_hash(unplaced) == compute_semantic_hash(ir)
