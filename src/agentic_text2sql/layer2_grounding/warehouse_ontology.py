"""Offline auto-ontology clustering, Steiner join resolution, and view grain cards."""

from __future__ import annotations

import heapq
import re
from collections import defaultdict
from dataclasses import dataclass

from agentic_text2sql.contracts.catalog import CatalogSnapshot, TableInfo
from agentic_text2sql.layer2_grounding.warehouse_cards import is_historical_table, wants_historical
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_grounding import _terms
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    declared_relationships,
)


@dataclass(frozen=True)
class DomainCluster:
    name: str
    tables: tuple[str, ...]
    hist_tables: tuple[str, ...]
    key_columns: tuple[str, ...]


@dataclass(frozen=True)
class SteinerJoinPlan:
    tables: tuple[str, ...]
    added_bridges: tuple[str, ...]
    edges: tuple[Relationship, ...]

    def render_join_hints(self) -> tuple[str, ...]:
        lines: list[str] = []
        for edge in self.edges:
            if edge.evidence == "declared_fk":
                tag = "[FK N:1 SAFE]"
            elif edge.evidence == "profiled_candidate" and edge.target_unique is not False:
                tag = f"[JOIN N:1 SAFE {edge.matched}/{edge.samples}]"
            elif edge.target_unique is False:
                tag = "[M:N REPEATED TARGET - PRE-AGGREGATE BEFORE JOINING]"
            else:
                tag = f"[PARTIAL OVERLAP {edge.matched}/{edge.samples} - VERIFY]"
            lines.append(f"{tag} {edge.text()}")
        return tuple(lines)


def _cluster_stem(table_name: str) -> str:
    cleaned = re.sub(r"(?:_hist(?:_\d+)?|_new|_all|_old|_bak)$", "", table_name.casefold())
    parts = [p for p in cleaned.split("_") if p]
    if not parts:
        return "general"
    head = parts[0]
    aliases = {
        "fac": "building_space",
        "fclt": "building_space",
        "buildings": "building_space",
        "space": "building_space",
        "zpm": "building_space",
        "cis": "course_subject",
        "course": "course_subject",
        "subject": "course_subject",
        "drupal": "course_subject",
        "academic": "course_subject",
        "sis": "department_student",
        "student": "department_student",
        "mit": "department_student",
        "hr": "organization_hr",
        "employee": "organization_hr",
        "library": "library_reserves",
        "moira": "mailing_lists",
        "iap": "iap_sessions",
        "tip": "tip_materials",
    }
    return aliases.get(head, head)


def build_domain_clusters(catalog: CatalogSnapshot) -> tuple[DomainCluster, ...]:
    """Partition catalog tables into cohesive domain clusters with live/hist separation."""
    live_by_cluster: dict[str, list[TableInfo]] = defaultdict(list)
    hist_by_cluster: dict[str, list[str]] = defaultdict(list)
    for table in catalog.tables:
        stem = _cluster_stem(table.name)
        if is_historical_table(table.name):
            hist_by_cluster[stem].append(table.name)
        else:
            live_by_cluster[stem].append(table)

    clusters: list[DomainCluster] = []
    for name in sorted(set(live_by_cluster) | set(hist_by_cluster)):
        live_tables = sorted(live_by_cluster.get(name, ()), key=lambda t: t.name)
        keys: list[str] = []
        for tbl in live_tables:
            for col in tbl.columns:
                if col.primary_key_position or col.name.casefold().endswith(("_key", "_id")):
                    if col.name not in keys:
                        keys.append(col.name)
        clusters.append(
            DomainCluster(
                name=name,
                tables=tuple(t.name for t in live_tables),
                hist_tables=tuple(sorted(hist_by_cluster.get(name, ()))),
                key_columns=tuple(keys[:10]),
            )
        )
    return tuple(clusters)


def render_cluster_overview(
    catalog: CatalogSnapshot, question: str, *, max_clusters: int | None = None
) -> str:
    """Compact domain-cluster map for hierarchical schema selection on wide warehouses."""
    q_terms = _terms(question)
    allow_hist = wants_historical(question)
    clusters = build_domain_clusters(catalog)
    scored: list[tuple[int, str, DomainCluster]] = []
    for cluster in clusters:
        c_terms = _terms(
            cluster.name + " " + " ".join(cluster.tables) + " " + " ".join(cluster.key_columns)
        )
        overlap = len(q_terms & c_terms)
        scored.append((-overlap, cluster.name, cluster))
    scored.sort()
    lines: list[str] = []
    shown = scored[:max_clusters] if max_clusters is not None else scored
    for _, _, cluster in shown:
        names = list(cluster.tables)
        if allow_hist:
            names.extend(cluster.hist_tables)
        if not names:
            continue
        lines.append(f"[{cluster.name}] {', '.join(names[:14])}")
    if max_clusters is not None and len(scored) > max_clusters:
        other_names = [c.name for _, _, c in scored[max_clusters:] if c.tables]
        if other_names:
            lines.append("[other_domains] " + ", ".join(other_names))
    return "\n".join(lines)


def _edge_quality_key(edge: Relationship) -> tuple[int, int, int, int, str]:
    """Rank edges between the same table pair: FK > N:1 unique > matching names > matched."""
    left_names = {left.casefold() for left, _ in edge.pairs}
    right_names = {right.casefold() for _, right in edge.pairs}
    same_col_suffix = 0 if (left_names & right_names) else 1
    return (
        0 if edge.evidence == "declared_fk" else 1,
        0 if edge.target_unique is True else (1 if edge.target_unique is None else 2),
        same_col_suffix,
        -edge.matched,
        edge.text(),
    )


def _edge_weight(edge: Relationship, target_table: str, allow_hist: bool) -> float:
    base = (
        1.0
        if edge.evidence == "declared_fk"
        else 1.5
        if edge.evidence == "profiled_candidate" and edge.target_unique is not False
        else 3.0
        if edge.evidence == "profiled_candidate"
        else 4.0
    )
    if is_historical_table(target_table) and not allow_hist:
        base += 5.0
    return base


def steiner_join_subgraph(
    catalog: CatalogSnapshot,
    selected_tables: tuple[str, ...],
    question: str = "",
    *,
    evidence: WarehouseEvidence | None = None,
    max_bridges: int = 3,
) -> SteinerJoinPlan:
    """Connect selected tables via minimum-cost FK/profiled join paths and bridge tables."""
    valid_names = {t.name for t in catalog.tables}
    terminals = [t for t in dict.fromkeys(selected_tables) if t in valid_names]
    if len(terminals) <= 1:
        return SteinerJoinPlan(tables=tuple(terminals), added_bridges=(), edges=())

    allow_hist = wants_historical(question)
    all_edges: list[Relationship] = list(declared_relationships(catalog))
    if evidence is not None:
        all_edges.extend(evidence.relationships)

    adj: dict[str, list[tuple[str, float, Relationship]]] = defaultdict(list)
    for edge in all_edges:
        if edge.source_table not in valid_names or edge.target_table not in valid_names:
            continue
        adj[edge.source_table].append(
            (edge.target_table, _edge_weight(edge, edge.target_table, allow_hist), edge)
        )
        adj[edge.target_table].append(
            (edge.source_table, _edge_weight(edge, edge.source_table, allow_hist), edge)
        )

    connected: set[str] = {terminals[0]}
    remaining: set[str] = set(terminals[1:])
    added_bridges: list[str] = []
    chosen_edges: dict[str, Relationship] = {}

    while remaining:
        # Multi-source Dijkstra from `connected` to the nearest remaining terminal.
        heap: list[tuple[float, str, tuple[str, ...], tuple[Relationship, ...]]] = [
            (0.0, node, (node,), ()) for node in sorted(connected)
        ]
        best_cost: dict[str, float] = dict.fromkeys(connected, 0.0)
        found: tuple[tuple[str, ...], tuple[Relationship, ...]] | None = None

        while heap:
            cost, node, path, edges = heapq.heappop(heap)
            if cost > best_cost.get(node, float("inf")):
                continue
            if node in remaining:
                found = (path, edges)
                break
            if len(edges) >= 3:
                continue
            for nxt, w, edge in adj.get(node, ()):
                if nxt in path:
                    continue
                ncost = cost + w
                if ncost < best_cost.get(nxt, float("inf")):
                    best_cost[nxt] = ncost
                    heapq.heappush(heap, (ncost, nxt, (*path, nxt), (*edges, edge)))

        if found is None:
            # Start a new connected component from an unreached terminal so silos still link up.
            next_seed = sorted(remaining)[0]
            remaining.remove(next_seed)
            connected.add(next_seed)
            continue
        path_nodes, path_edges = found
        new_bridges = [n for n in path_nodes[1:-1] if n not in connected and n not in remaining]
        if len(added_bridges) + len(new_bridges) > max_bridges:
            remaining.discard(path_nodes[-1])
            continue
        for b in new_bridges:
            if b not in added_bridges:
                added_bridges.append(b)
        connected.update(path_nodes)
        remaining.difference_update(path_nodes)
        for edge in path_edges:
            chosen_edges.setdefault(edge.text(), edge)

    final_tables = tuple(dict.fromkeys([*terminals, *added_bridges]))
    table_set = set(final_tables)
    # Include safe direct edges between already-chosen tables as well.
    for edge in all_edges:
        if (
            edge.source_table in table_set
            and edge.target_table in table_set
            and (edge.evidence == "declared_fk" or edge.target_unique is not False)
        ):
            chosen_edges.setdefault(edge.text(), edge)
    # Deduplicate undirected table pairs, keeping the single highest-confidence edge per pair
    # so mirror/redundant key candidates never crowd out other table pairs.
    best_by_pair: dict[frozenset[str], Relationship] = {}
    for edge in sorted(chosen_edges.values(), key=_edge_quality_key):
        pair_key = frozenset({edge.source_table.casefold(), edge.target_table.casefold()})
        best_by_pair.setdefault(pair_key, edge)
    ordered_edges = tuple(sorted(best_by_pair.values(), key=_edge_quality_key))[:16]
    return SteinerJoinPlan(
        tables=final_tables,
        added_bridges=tuple(added_bridges),
        edges=ordered_edges,
    )


def render_view_grain_cards(catalog: CatalogSnapshot) -> str:
    """Summarize semantic views (keys + pre-aggregated metrics) so models avoid grain errors."""
    lines: list[str] = []
    for table in catalog.tables:
        if table.kind != "view":
            continue
        key_cols = [
            c.name
            for c in table.columns
            if c.primary_key_position or c.name.casefold().endswith(("_id", "_key"))
        ]
        agg_cols = [
            c.name
            for c in table.columns
            if any(
                tok in c.name.casefold()
                for tok in ("avg", "average", "sum", "total", "count", "min", "max", "rate")
            )
        ]
        grain = key_cols[0] if key_cols else "derived_row"
        agg_note = (
            f"pre-aggregated={','.join(agg_cols[:6])} (do not average averages without weights)"
            if agg_cols
            else "detail/enriched view"
        )
        lines.append(
            f"VIEW_GRAIN {table.name}: grain={grain}; keys={','.join(key_cols[:4]) or 'none'}; "
            f"{agg_note}"
        )
    return "\n".join(lines)
