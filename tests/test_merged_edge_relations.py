"""A node pair that carries two relations keeps each relation's own attributes (#182).

A DiGraph holds one edge per node pair. `build_graph` merged a second
relation onto the pair as a name only, so the merged edge kept the
first-sorted relation's confidence, file and location. A function both called
and passed as a value by the same caller lost the reference's location, and
`stats` counted only the first relation.

Spec: docs/superpowers/specs/2026-10-04-python-value-references-design.md §5.2.
"""
from __future__ import annotations

from typing import Any

import pytest

from graphite import graph as graph_module
from graphite.graph import build_graph
from graphite.health import resolution_health
from graphite.query import query


def _node(node_id: str, kind: str = "function") -> dict[str, Any]:
    return {"id": node_id, "kind": kind, "name": node_id, "source_file": "a.py"}


def _edge(relation: str, confidence: str, line: int, target: str = "b") -> dict[str, Any]:
    return {
        "source": "a", "target": target, "relation": relation, "source_file": "a.py",
        "confidence": confidence, "source_location": f"L{line}", "weight": 1.0,
    }


def _attrs(data: dict[str, Any], relation: str) -> dict[str, Any]:
    return graph_module.relation_attrs(data, relation)


def test_a_merged_pair_keeps_each_relations_attributes_in_both_orders() -> None:
    calls = _edge("calls", "LOCAL_CALL", 3)
    references = _edge("references", "PY_VALUE_REFERENCE", 5)
    for edges in ([calls, references], [references, calls]):
        g = build_graph([_node("a"), _node("b")], [dict(e) for e in edges])
        data = g["a"]["b"]
        assert _attrs(data, "calls")["confidence"] == "LOCAL_CALL"
        assert _attrs(data, "calls")["source_location"] == "L3"
        assert _attrs(data, "references")["confidence"] == "PY_VALUE_REFERENCE"
        assert _attrs(data, "references")["source_location"] == "L5"
        # Each relation's own weight; the pair's weight is the sum.
        assert _attrs(data, "calls")["weight"] == _attrs(data, "references")["weight"] == 1.0
        assert data["weight"] == 2.0


def test_contains_and_references_keep_the_references_attributes() -> None:
    g = build_graph(
        [_node("a"), _node("b")],
        [_edge("contains", "EXTRACTED", 2), _edge("references", "PY_VALUE_REFERENCE", 4)],
    )
    data = g["a"]["b"]
    assert _attrs(data, "contains")["source_location"] == "L2"
    assert _attrs(data, "references")["source_location"] == "L4"
    assert _attrs(data, "references")["confidence"] == "PY_VALUE_REFERENCE"


def test_an_unmerged_edge_reads_its_own_attributes() -> None:
    g = build_graph([_node("a"), _node("b")], [_edge("calls", "LOCAL_CALL", 3)])
    data = g["a"]["b"]
    assert "by_relation" not in data
    assert _attrs(data, "calls")["confidence"] == "LOCAL_CALL"
    assert _attrs(data, "references") == {}


def test_an_edge_from_an_older_build_reads_its_top_level_attributes() -> None:
    # A graph written by 1.10.0 merged relations by name only.
    data = {"relation": "calls", "relations": ["calls", "references"], "confidence": "X"}
    assert _attrs(data, "references") == data
    assert _attrs(data, "imports") == {}


@pytest.mark.parametrize(
    "damage",
    [
        {"references": None},
        {"references": ["L5"]},
        ["calls", "references"],
    ],
    ids=["null slice", "list slice", "list in place of the map"],
)
def test_a_damaged_by_relation_answers_without_raising(damage: Any) -> None:
    """graph.json is read back from disk and can be hand-edited or damaged. A
    slice that is not a mapping raised AttributeError from `query._row`, outside
    the answer's fail-open guard (deferred minor 2 of #182's final review). A
    damaged slice answers as no attributes; a damaged map as an older build."""
    calls = _edge("calls", "LOCAL_CALL", 3)
    calls["sites"] = [3]
    g = build_graph(
        [_node("a"), _node("b")], [calls, _edge("references", "PY_VALUE_REFERENCE", 5)]
    )
    data = g["a"]["b"]
    if isinstance(damage, dict):
        data["by_relation"].update(damage)
    else:
        data["by_relation"] = damage

    for relation in ("calls", "references"):
        assert isinstance(_attrs(data, relation), dict)
    (row,) = query(g, "callers b")["callers"]
    assert row["via"] == ["calls", "references"]
    if isinstance(damage, dict):
        assert row["sites"] == {"calls": [3], "references": []}


def test_stats_counts_every_relation_of_a_merged_edge() -> None:
    g = build_graph(
        [_node("a"), _node("b")],
        [_edge("calls", "LOCAL_CALL", 3), _edge("references", "PY_VALUE_REFERENCE", 5)],
    )
    assert query(g, "stats")["edges_by_relation"] == {"calls": 1, "references": 1}


def test_health_reads_the_calls_attributes_whatever_sorts_first() -> None:
    # `annotates` sorts before `calls`. Read first-wins, the call would take its
    # EXTERNAL_CALL confidence and leave the denominator as an external call.
    g = build_graph(
        [_node("a")],
        [
            _edge("annotates", "EXTERNAL_CALL", 2, target="missing"),
            _edge("calls", "LOCAL_CALL", 3, target="missing"),
        ],
    )
    cell = resolution_health(g)["by_language"]["python"]["calls"]
    assert (cell["total"], cell["bound"], cell["external"]) == (1, 0, 0)
