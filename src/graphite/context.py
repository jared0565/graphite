"""Agent-focused compact graph context for selected files or nodes."""
from __future__ import annotations

from collections import deque
from typing import Any

import networkx as nx

from .answer_contract import (
    GRADE_INCONCLUSIVE,
    build_answer_block,
    empty_marker,
    is_case_ambiguous,
    is_degraded,
    is_unmeasured,
    languages_for_nodes,
)
from .health import ratio_percent, resolution_health
from .listing import listing_lines
from .query import _find_node_detail

_CONTEXT_LIST_CAP = 30

_TEST_SUFFIXES = (
    ".test.ts",
    ".spec.ts",
    ".test.tsx",
    ".spec.tsx",
    ".test.js",
    ".spec.js",
    ".test.py",
    ".spec.py",
)


def build_context(
    g: nx.DiGraph,
    inputs: list[str],
    *,
    depth: int = 2,
    neighbor_limit: int = 20,
) -> dict[str, Any]:
    """Build compact context for code agents without dumping the full graph."""
    if depth < 0:
        raise ValueError("context depth must be zero or greater")
    if neighbor_limit <= 0:
        raise ValueError("context neighbor limit must be greater than zero")

    matched: list[dict[str, Any]] = []
    missing: list[str] = []
    start_nodes: list[str] = []
    case_ambiguous = False
    for item in inputs:
        detail = _find_node_detail(g, item)
        if detail:
            start_nodes.append(detail.node)
            entry: dict[str, Any] = {
                "input": item,
                "node": _node_summary(g, detail.node),
                "match_type": detail.match_type,
            }
            if detail.alternates:
                entry["alternates"] = detail.alternates
                entry["alternates_total"] = detail.alternates_total
            if detail.case_ambiguous:
                entry["case_ambiguous"] = True
                case_ambiguous = True
            matched.append(entry)
        else:
            missing.append(item)

    impact = _reverse_impact(g, start_nodes, depth)
    dependency_pairs = {node: _neighbors(g, node, outgoing=True, limit=neighbor_limit) for node in start_nodes}
    dependent_pairs = {node: _neighbors(g, node, outgoing=False, limit=neighbor_limit) for node in start_nodes}
    direct_dependencies = {node: items for node, (items, _) in dependency_pairs.items()}
    direct_dependents = {node: items for node, (items, _) in dependent_pairs.items()}
    neighbor_totals = {
        "direct_dependencies": {node: total for node, (_, total) in dependency_pairs.items()},
        "direct_dependents": {node: total for node, (_, total) in dependent_pairs.items()},
    }
    communities = _community_peers(g, start_nodes, limit=neighbor_limit)
    risk = [_risk_summary(g, node) for node in start_nodes]

    health = resolution_health(g)
    total = len(impact["impacted_files"]) + len(impact["likely_tests"])
    matched_languages = languages_for_nodes(g, start_nodes)
    try:
        block = build_answer_block(
            g,
            relations=("calls", "imports"),
            languages=matched_languages,
            total=total,
            empty_meaning="no impacted files or tests reachable through bound edges",
            case_ambiguous=case_ambiguous,
            targets=start_nodes,
        )
    except Exception:
        block = None
    if block is not None:
        inconclusive = block["grade"] == GRADE_INCONCLUSIVE
    elif start_nodes and not matched_languages:
        # Matched real nodes, but none have an applicable code language (e.g.
        # markdown/config) -- nothing to grade, not a resolution gap.
        inconclusive = False
    else:
        inconclusive = (
            not impact["impacted_files"]
            and not impact["likely_tests"]
            and not health["healthy"]
        )

    result: dict[str, Any] = {
        "metadata": {
            "node_count": g.number_of_nodes(),
            "edge_count": g.number_of_edges(),
            "density": nx.density(g),
        },
        "inputs": inputs,
        "matched": matched,
        "missing": missing,
        "depth": depth,
        "direct_dependencies": direct_dependencies,
        "direct_dependents": direct_dependents,
        "neighbor_totals": neighbor_totals,
        "impact": impact,
        "communities": communities,
        "risk": risk,
        "resolution_health": health,
        "inconclusive": inconclusive,
    }
    if block is not None:
        result["answer"] = block
    return result


def format_context_markdown(context: dict[str, Any]) -> str:
    """Render compact context as Markdown for humans and agents."""
    meta = context["metadata"]
    lines = [
        "# Graphite Context",
        "",
        f"- Nodes: {meta['node_count']}",
        f"- Edges: {meta['edge_count']}",
        f"- Depth: {context['depth']}",
    ]
    if context["missing"]:
        lines.append(f"- Missing inputs: {', '.join(context['missing'])}")

    lines.extend(["", "## Matched"])
    for item in context["matched"]:
        node = item["node"]
        lines.append(
            f"- `{item['input']}` -> `{node['id']}` "
            f"({node['kind']}, in={node['in_degree']}, out={node['out_degree']})"
        )

    lines.extend(["", "## Impact"])
    impact = context["impact"]
    health = context.get("resolution_health") or {}
    unhealthy = health.get("healthy") is False
    answer = context.get("answer")
    if impact["impacted_files"] or impact["likely_tests"]:
        marker = empty_marker(answer)
        lines.extend(
            listing_lines(
                impact["impacted_files"],
                lambda path: f"`{path}`",
                header="Impacted files:",
                cap=_CONTEXT_LIST_CAP,
                indent="",
                empty=marker,
            )
        )
    elif context.get("inconclusive"):
        if answer:
            meaning = answer.get(
                "empty_meaning", "no impacted files or tests reachable through bound edges"
            )
            lines.append(
                f"Impacted files: none found — INCONCLUSIVE: {meaning}; "
                "treat as unverified and confirm with grep."
            )
        else:
            lines.append(
                "Impacted files: none found — INCONCLUSIVE: only "
                f"{ratio_percent(health, 'imports')} of import edges and "
                f"{ratio_percent(health, 'calls')} of call edges resolved in this "
                "graph; treat as unverified and confirm with grep."
            )
    else:
        answer_meaning = (answer or {}).get("empty_meaning")
        if answer_meaning:
            lines.append(f"Impacted files: none found — {answer_meaning}")
        else:
            lines.append("Impacted files: none found")
    if impact["impacted_files"] or impact["likely_tests"]:
        lines.extend(
            listing_lines(
                impact["likely_tests"],
                lambda path: f"`{path}`",
                header="Likely tests:",
                cap=_CONTEXT_LIST_CAP,
                indent="",
                empty=empty_marker(answer),
            )
        )
    if unhealthy and (impact["impacted_files"] or impact["likely_tests"]):
        lines.append(
            f"note: resolution health low (imports {ratio_percent(health, 'imports')}, "
            f"calls {ratio_percent(health, 'calls')}) — this list may be incomplete."
        )

    empty = not impact["impacted_files"] and not impact["likely_tests"]
    if answer:
        if empty or is_degraded(answer) or is_unmeasured(answer) or is_case_ambiguous(answer):
            cells = ", ".join(
                f"{relation} ({language}) {langs[language]['ratio']:.2f}"
                for relation, langs in sorted(answer.get("health", {}).items())
                for language in sorted(langs)
            )
            grade = answer["grade"].replace("_", "-")
            line = f"answer health: {cells} — {grade}" if cells else f"answer health: — {grade}"
            lines.append(line)
            if answer.get("caveats"):
                lines.append("known limits: " + "; ".join(c["summary"] for c in answer["caveats"]))

    lines.extend(["", "## Direct Dependents"])
    # Guarded read: contexts built before neighbor_totals existed still render.
    totals = context.get("neighbor_totals") or {}
    dependents = context["direct_dependents"]
    if unhealthy and all(not neighbors for neighbors in dependents.values()):
        lines.append("no direct dependents found — inconclusive (resolution health low)")
    else:
        _append_neighbor_section(lines, dependents, totals.get("direct_dependents"))

    lines.extend(["", "## Direct Dependencies"])
    _append_neighbor_section(lines, context["direct_dependencies"], totals.get("direct_dependencies"))

    lines.extend(["", "## Risk Signals"])
    for item in context["risk"]:
        flags = ", ".join(item["flags"]) if item["flags"] else "none"
        lines.append(f"- `{item['id']}`: {flags}")

    return "\n".join(lines) + "\n"


def _append_neighbor_section(
    lines: list[str],
    groups: dict[str, list[dict[str, Any]]],
    totals: dict[str, int] | None = None,
) -> None:
    if not groups:
        lines.append("none")
        return
    for node, neighbors in groups.items():
        lines.append(f"- `{node}`")
        if not neighbors:
            lines.append("  - none")
            continue
        # No second cap here: build_context already applied neighbor_limit. A
        # slice at this layer silently overrode the user's explicit flag (#11).
        for neighbor in neighbors:
            sf = f" [{neighbor['source_file']}]" if neighbor.get("source_file") else ""
            lines.append(f"  - `{neighbor['id']}` ({neighbor['kind']}){sf}")
        hidden = (totals or {}).get(node, len(neighbors)) - len(neighbors)
        if hidden > 0:
            lines.append(f"  - ... {hidden} more")


def _node_summary(g: nx.DiGraph, node: str) -> dict[str, Any]:
    attrs = g.nodes[node]
    return {
        "id": node,
        "name": attrs.get("name", node),
        "kind": attrs.get("kind", "unknown"),
        "source_file": attrs.get("source_file"),
        "community": attrs.get("community"),
        "in_degree": g.in_degree(node),
        "out_degree": g.out_degree(node),
    }


def _neighbors(
    g: nx.DiGraph, node: str, *, outgoing: bool, limit: int
) -> tuple[list[dict[str, Any]], int]:
    """Capped neighbour summaries, and the uncapped total they were taken from.

    The total is what lets a consumer tell a complete list from a truncated one;
    without it a list exactly `limit` long is ambiguous.
    """
    ids = sorted(g.successors(node) if outgoing else g.predecessors(node))
    return [_node_summary(g, neighbor) for neighbor in ids[:limit]], len(ids)


def _reverse_impact(g: nx.DiGraph, start_nodes: list[str], depth: int) -> dict[str, Any]:
    visited: set[str] = set(start_nodes)
    queue: deque[tuple[str, int]] = deque((node, 0) for node in start_nodes)
    impacted_nodes: set[str] = set()
    while queue:
        node, dist = queue.popleft()
        if dist >= depth:
            continue
        for pred in sorted(g.predecessors(node)):
            if pred in visited:
                continue
            visited.add(pred)
            impacted_nodes.add(pred)
            queue.append((pred, dist + 1))

    impacted_files: set[str] = set()
    likely_tests: set[str] = set()
    for node in impacted_nodes.union(start_nodes):
        source_file = g.nodes[node].get("source_file")
        if not source_file:
            continue
        if _is_test_file(source_file):
            likely_tests.add(source_file)
        elif node not in start_nodes:
            impacted_files.add(source_file)

    return {
        "matched_nodes": sorted(start_nodes),
        "impacted_files": sorted(impacted_files),
        "likely_tests": sorted(likely_tests),
        "impacted_node_count": len(impacted_nodes),
    }


def _community_peers(g: nx.DiGraph, start_nodes: list[str], *, limit: int) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for node in start_nodes:
        community = g.nodes[node].get("community")
        if community is None:
            continue
        peers = [n for n in g.nodes if n != node and g.nodes[n].get("community") == community]
        result[node] = {
            "community": community,
            "peer_count": len(peers),
            "sample": [_node_summary(g, peer) for peer in sorted(peers)[:limit]],
        }
    return result


def _risk_summary(g: nx.DiGraph, node: str) -> dict[str, Any]:
    in_degree = g.in_degree(node)
    out_degree = g.out_degree(node)
    flags: list[str] = []
    if in_degree >= 10:
        flags.append("high fan-in: many files depend on this")
    if out_degree >= 25:
        flags.append("high fan-out: broad dependency surface")
    if in_degree == 0:
        flags.append("no direct dependents found")
    if out_degree == 0:
        flags.append("no direct dependencies found")
    return {
        "id": node,
        "in_degree": in_degree,
        "out_degree": out_degree,
        "flags": flags,
    }


def _is_test_file(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return "/tests/" in f"/{normalized}" or normalized.endswith(_TEST_SUFFIXES)
