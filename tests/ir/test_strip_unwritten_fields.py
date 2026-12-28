# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Eddie Allan

"""The unwritten-default strip is one table-driven pass over the dumped payload.

``compute_semantic_hash`` drops an operator's modifier keys while every one is
still at its unwritten default, so declaring a modifier does not move the
digest of a query that never writes one. ``tests/ir/test_hash_battery.py``
covers that end to end; these tests pin the helper's own contract, down to the
parts an end-to-end test cannot isolate, and hold one row of the table to a
real parse.
"""

import json

import pytest

pytest.importorskip("pydantic")

from kustology import parse
from kustology.ir.transforms import (
    _UNWRITTEN_DEFAULTS,
    _canonicalize,
    _payload,
    _strip_unwritten_fields,
)


def test_an_all_default_operator_loses_its_modifier_keys():
    payload = {"kind": "evaluate", "declared_schema": None, "declared_schema_star": False}

    _strip_unwritten_fields(payload)

    assert payload == {"kind": "evaluate"}


def test_a_partly_written_operator_keeps_every_key():
    """One written flag holds the whole row, so the digest reflects the write."""
    payload = {
        "kind": "mv_apply",
        "to_typeof": None,
        "row_limit": 5,
        "item_index": None,
    }

    _strip_unwritten_fields(payload)

    assert payload == {
        "kind": "mv_apply",
        "to_typeof": None,
        "row_limit": 5,
        "item_index": None,
    }


def test_a_foreign_dict_carrying_the_same_kind_tag_is_left_alone():
    """Without the presence check this matches the gate and crashes on ``del``."""
    payload = {"kind": "consume", "something": "else"}

    _strip_unwritten_fields(payload)

    assert payload == {"kind": "consume", "something": "else"}


def test_a_list_valued_default_strips():
    """``[]`` compares by equality; identity would never match a fresh dump."""
    payload = {"kind": "parse_kv", "properties": []}

    _strip_unwritten_fields(payload)

    assert payload == {"kind": "parse_kv"}


def test_a_written_list_survives():
    payload = {"kind": "parse_kv", "properties": ["a"]}

    _strip_unwritten_fields(payload)

    assert payload == {"kind": "parse_kv", "properties": ["a"]}


def test_zero_does_not_read_as_false():
    """Scalar defaults compare by identity, so ``0 == False`` cannot strip."""
    payload = {"kind": "getschema", "output_kind": 0}

    _strip_unwritten_fields(payload)

    assert payload == {"kind": "getschema", "output_kind": 0}


def test_the_pass_reaches_every_kind_wherever_it_sits():
    """One traversal covers the whole table, at any depth and inside lists."""
    payload = {
        "kind": "query",
        "ops": [
            {"kind": "evaluate", "declared_schema": None, "declared_schema_star": False},
            {"nested": {"kind": "consume", "decodeblocks": None}},
        ],
        "sub": {"kind": "getschema", "output_kind": None},
    }

    _strip_unwritten_fields(payload)

    assert payload == {
        "kind": "query",
        "ops": [{"kind": "evaluate"}, {"nested": {"kind": "consume"}}],
        "sub": {"kind": "getschema"},
    }


@pytest.mark.parametrize("kind", sorted(_UNWRITTEN_DEFAULTS))
def test_every_row_in_the_table_strips(kind):
    """A row added to the table without a working default fails here."""
    payload = {"kind": kind, **_UNWRITTEN_DEFAULTS[kind]}

    _strip_unwritten_fields(payload)

    assert payload == {"kind": kind}


def test_an_unqualified_column_ref_leaves_no_qualifier_key_in_the_payload():
    """A real parse holds the ``column_ref`` row to the digest it guards.

    Every reference in this query writes no qualifier, so the key is absent
    from the payload the digest is computed over.
    """
    payload = _payload(_canonicalize(parse("T | where a > 1").to_ir()))

    assert "qualifier" not in json.dumps(payload)


@pytest.mark.parametrize(
    ("query", "absent"),
    [
        ("database('d').T | take 1", {"scope"}),
        ("F() | take 1", {"scope", "cluster", "database"}),
    ],
)
def test_an_unwritten_qualifier_leaves_no_key_in_the_payload(query, absent):
    """Declaring a qualifier must not move the digest of a query without one."""
    payload = _payload(_canonicalize(parse(query).to_ir()))

    assert absent.isdisjoint(payload["main_pipeline"]["source"])


def test_an_unqualified_invoke_leaves_no_qualifier_key_in_the_payload():
    payload = _payload(_canonicalize(parse("T | invoke F()").to_ir()))

    (invoke,) = payload["main_pipeline"]["operators"]
    assert {"scope", "cluster", "database"}.isdisjoint(invoke)
