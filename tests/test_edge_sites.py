"""A call or reference edge keeps every site line it folded (#182).

`_merge` folds duplicate (source, target, relation) edges into one and kept
only the first site, so `callers` could say that a function passes another
as a value but not where. The survivor now lists the lines of every site it
absorbs: numerically, at most 20, with the full count when there are more.

Spec: docs/superpowers/specs/2026-10-04-python-value-references-design.md §5.2.
"""
from __future__ import annotations

import copy
from typing import Any

from graphite.extract import ast as ast_module
from graphite.extract.ast import ExtractionResult, _merge


def _result(*edges: dict[str, Any]) -> ExtractionResult:
    result = ExtractionResult()
    result.nodes = [
        {"id": n, "kind": "function", "name": n, "source_file": "a.py"} for n in ("user", "fn")
    ]
    result.edges = list(edges)
    return result


def _edge(line: int | None, relation: str = "calls", source_file: str = "a.py") -> dict[str, Any]:
    edge: dict[str, Any] = {
        "source": "user", "target": "fn", "relation": relation, "source_file": source_file,
        "confidence": "EXTRACTED", "weight": 1.0,
    }
    if line is not None:
        edge["source_location"] = f"L{line}"
    return edge


def _merged(*edges: dict[str, Any]) -> dict[str, Any]:
    (edge,) = _merge([_result(*edges)]).edges
    return edge


def test_sites_are_numerically_ordered() -> None:
    assert _merged(_edge(100), _edge(9), _edge(12))["sites"] == [9, 12, 100]


def test_a_line_with_two_sites_is_listed_once() -> None:
    edge = _merged(_edge(7), _edge(7), _edge(3))
    assert edge["sites"] == [3, 7]
    assert "sites_total" not in edge


def test_twenty_lines_carry_no_total() -> None:
    assert ast_module.SITES_CAP == 20
    edge = _merged(*(_edge(line) for line in range(1, 21)))
    assert edge["sites"] == list(range(1, 21))
    assert "sites_total" not in edge


def test_twenty_one_lines_are_capped_with_a_total() -> None:
    edge = _merged(*(_edge(line) for line in range(1, 22)))
    assert edge["sites"] == list(range(1, 21))
    assert edge["sites_total"] == 21


def test_only_calls_and_references_carry_sites() -> None:
    assert "sites" in _merged(_edge(4, "references"))
    assert "sites" not in _merged(_edge(4, "contains"))
    assert "sites" not in _merged(_edge(4, "imports"))


def test_every_language_carries_sites() -> None:
    assert _merged(_edge(5, source_file="a.ts"), _edge(2, source_file="a.ts"))["sites"] == [2, 5]


def test_an_edge_with_no_location_carries_no_sites() -> None:
    assert "sites" not in _merged(_edge(None))


def test_an_unlocated_site_does_not_hide_the_located_ones() -> None:
    assert _merged(_edge(None), _edge(8))["sites"] == [8]


def test_merge_does_not_change_its_input_and_is_repeatable() -> None:
    # An extraction read again from the cache is the same dicts: a survivor
    # changed in place would gather its sites again on every build.
    result = _result(_edge(9), _edge(4))
    before = copy.deepcopy(result.edges)
    first = _merge([result]).edges
    second = _merge([result]).edges
    assert result.edges == before
    assert first == second
    assert first[0]["sites"] == [4, 9]


def test_weight_still_counts_every_site() -> None:
    assert _merged(_edge(7), _edge(7), _edge(3))["weight"] == 3.0
