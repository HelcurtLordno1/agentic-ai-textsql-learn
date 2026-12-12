"""Stage 0 Domain-First Router & Scale-Aware Table Profiler (LinkAlign / DBCopilot / RSL-SQL)."""

from __future__ import annotations

import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError
from agentic_text2sql.contracts.catalog import CatalogSnapshot, TableInfo
from agentic_text2sql.layer2_grounding.value_index import ValueHit
from agentic_text2sql.layer2_grounding.warehouse_cards import (
    _stem_term,
    is_historical_table,
    wants_historical,
)
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_grounding import _terms
from agentic_text2sql.layer2_grounding.warehouse_ontology import (
    DomainCluster,
    build_domain_clusters,
)
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    declared_relationships,
)

ScaleTier = Literal["DIM", "MED", "FACT"]


@dataclass(frozen=True)
class TableScale:
    """Offline row-count tier used to guide predicate pushdown and safe literal probing."""

    table: str
    approx_rows: int
    tier: ScaleTier

    def compact_tag(self) -> str:
        if self.approx_rows >= 1_000_000:
            size = f"{self.approx_rows / 1_000_000:.1f}Mr"
        elif self.approx_rows >= 1_000:
            size = f"{round(self.approx_rows / 1_000)}Kr"
        else:
            size = f"{self.approx_rows}r"
        return f"[{self.tier} ~{size}]"


@dataclass(frozen=True)
class DomainProfile:
    """Data-driven business domain community with distinctive attribute vocabulary and bridges."""

    cluster: DomainCluster
    distinctive_terms: tuple[str, ...]
    all_terms: frozenset[str]
    neighbor_domains: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.cluster.name

    @property
    def live_tables(self) -> tuple[str, ...]:
        return self.cluster.tables


@dataclass(frozen=True)
class DomainRoutingDecision:
    """Output of Stage 0 Domain-First Routing before Table and Column Selection."""

    selected_domains: tuple[DomainProfile, ...]
    candidate_tables: tuple[str, ...]
    bridge_tables: tuple[str, ...]
    pruned_table_count: int
    total_live_tables: int
    rationale: tuple[str, ...]
    other_domain_names: tuple[str, ...]

    def render_compact_domains(self, *, allow_hist: bool = False) -> str:
        lines: list[str] = []
        for prof in self.selected_domains:
            names = list(prof.cluster.tables)
            if allow_hist:
                names.extend(prof.cluster.hist_tables)
            if names:
                lines.append(f"[{prof.name}] {', '.join(names[:14])}")
        if self.bridge_tables:
            lines.append("[cross_domain_bridges] " + ", ".join(self.bridge_tables[:8]))
        if self.other_domain_names:
            lines.append("[pruned_domains] " + ", ".join(self.other_domain_names))
        return "\n".join(lines)


def classify_row_scale(approx_rows: int) -> ScaleTier:
    if approx_rows <= 1_000:
        return "DIM"
    if approx_rows <= 50_000:
        return "MED"
    return "FACT"


def profile_mysql_table_scales(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    *,
    timeout_seconds: float = 2.0,
) -> dict[str, TableScale]:
    """Fetch approximate row counts for all catalog tables via one information_schema query."""
    schema_lit = catalog.db_id.replace("\\", "\\\\").replace("'", "''")
    sql = (
        "SELECT TABLE_NAME, COALESCE(TABLE_ROWS, 0) AS approx_rows "
        "FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA = '{schema_lit}'"
    )
    valid = {t.name.casefold(): t.name for t in catalog.tables}
    scales: dict[str, TableScale] = {}
    try:
        res = client.fetch(sql, timeout_seconds=timeout_seconds, max_bytes=64_000)
    except MySQLQueryError:
        return scales
    for row in res.rows:
        if len(row) < 2 or row[0] is None:
            continue
        canonical = valid.get(str(row[0]).casefold())
        if canonical is None:
            continue
        try:
            cnt = max(0, int(row[1] or "0"))
        except ValueError:
            continue
        scales[canonical] = TableScale(
            table=canonical, approx_rows=cnt, tier=classify_row_scale(cnt)
        )
    return scales


def profile_sqlite_table_scales(
    database: Path,
    catalog: CatalogSnapshot,
) -> dict[str, TableScale]:
    """Read lightweight table scale hints from sqlite_stat1 or bounded counts."""
    uri = f"file:{database.resolve().as_uri().removeprefix('file:')}?mode=ro"
    valid = {t.name.casefold(): t.name for t in catalog.tables if t.kind == "table"}
    scales: dict[str, TableScale] = {}
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        try:
            stat_rows = conn.execute("SELECT tbl, stat FROM sqlite_stat1").fetchall()
            for tbl, stat in stat_rows:
                canonical = valid.get(str(tbl).casefold())
                if canonical and stat:
                    first = str(stat).split()[0]
                    if first.isdigit():
                        cnt = int(first)
                        scales[canonical] = TableScale(
                            table=canonical, approx_rows=cnt, tier=classify_row_scale(cnt)
                        )
        except sqlite3.Error:
            pass
    return scales


def build_domain_profiles(
    catalog: CatalogSnapshot,
    *,
    evidence: WarehouseEvidence | None = None,
) -> tuple[DomainProfile, ...]:
    """Build offline domain communities with IDF-ranked distinctive terms and cross-domain edges."""
    clusters = build_domain_clusters(catalog)
    by_name: dict[str, TableInfo] = {t.name: t for t in catalog.tables}
    table_to_domain: dict[str, str] = {}
    for cluster in clusters:
        for tname in (*cluster.tables, *cluster.hist_tables):
            table_to_domain[tname] = cluster.name

    # Collect stemmed vocabulary per domain (live tables + columns + dictionary definitions).
    descriptions: dict[str, str] = {}
    if evidence is not None:
        for term in evidence.dictionary:
            key = f"{term.table}.{term.column}" if term.column else term.table
            descriptions[key] = f"{descriptions.get(key, '')} {term.phrase} {term.definition}"

    domain_term_counts: dict[str, Counter[str]] = {}
    for cluster in clusters:
        counts: Counter[str] = Counter()
        for word in _terms(cluster.name):
            counts[_stem_term(word)] += 3
        for tname in cluster.tables:
            tbl = by_name.get(tname)
            if tbl is None:
                continue
            for word in _terms(tbl.name + " " + descriptions.get(tbl.name, "")):
                counts[_stem_term(word)] += 2
            for col in tbl.columns:
                for word in _terms(col.name + " " + descriptions.get(f"{tbl.name}.{col.name}", "")):
                    counts[_stem_term(word)] += 1
        domain_term_counts[cluster.name] = counts

    df = Counter(term for counts in domain_term_counts.values() for term in counts)
    n_domains = max(1, len(clusters))

    # Build cross-domain neighbor map from declared FKs + profiled/observed relationships.
    all_edges: list[Relationship] = list(declared_relationships(catalog))
    if evidence is not None:
        all_edges.extend(evidence.relationships)
    cross_neighbors: dict[str, set[str]] = defaultdict(set)
    for edge in all_edges:
        d_src = table_to_domain.get(edge.source_table)
        d_tgt = table_to_domain.get(edge.target_table)
        if d_src and d_tgt and d_src != d_tgt:
            cross_neighbors[d_src].add(d_tgt)
            cross_neighbors[d_tgt].add(d_src)

    profiles: list[DomainProfile] = []
    for cluster in clusters:
        counts = domain_term_counts[cluster.name]
        ranked_terms = sorted(
            counts.items(),
            key=lambda kv: (-(kv[1] * math.log1p(n_domains / max(1, df[kv[0]]))), kv[0]),
        )
        distinctive = tuple(term for term, _ in ranked_terms[:16])
        profiles.append(
            DomainProfile(
                cluster=cluster,
                distinctive_terms=distinctive,
                all_terms=frozenset(counts.keys()),
                neighbor_domains=tuple(sorted(cross_neighbors.get(cluster.name, ()))),
            )
        )
    return tuple(profiles)


def route_question_domains(
    catalog: CatalogSnapshot,
    question: str,
    *,
    evidence: WarehouseEvidence | None = None,
    value_hits: tuple[ValueHit, ...] = (),
    max_domains: int = 3,
    min_tables_for_pruning: int = 12,
) -> DomainRoutingDecision:
    """Stage 0 Domain-First Router: isolate relevant business domains before table/column selection.

    Combines LinkAlign's Irrelevant Information Isolation with DBCopilot's relation-aware routing
    and RSL-SQL's recall hedging (always retains literal-anchored domains and cross-domain bridges).
    """
    profiles = build_domain_profiles(catalog, evidence=evidence)
    allow_hist = wants_historical(question)
    live_tables = [t.name for t in catalog.tables if allow_hist or not is_historical_table(t.name)]

    # On small single-domain databases (e.g., Spider/Olist), pass all domains without pruning.
    if len(live_tables) < min_tables_for_pruning or len(profiles) <= max_domains:
        return DomainRoutingDecision(
            selected_domains=profiles,
            candidate_tables=tuple(live_tables),
            bridge_tables=(),
            pruned_table_count=0,
            total_live_tables=len(live_tables),
            rationale=("small_catalog_bypass",),
            other_domain_names=(),
        )

    q_stems = {_stem_term(w) for w in _terms(question) if len(w) >= 3}
    table_to_domain: dict[str, str] = {}
    for prof in profiles:
        for tname in (*prof.cluster.tables, *prof.cluster.hist_tables):
            table_to_domain[tname] = prof.name

    # Signal 1: Literal value anchors pin their owning domain(s) with high confidence.
    literal_domains: dict[str, list[str]] = defaultdict(list)
    for hit in value_hits:
        dom = table_to_domain.get(hit.table)
        if dom:
            literal_domains[dom].append(hit.table)

    # Signal 2: IDF-weighted semantic domain overlap across table names, attributes, and domain IDs.
    df = Counter(term for prof in profiles for term in prof.all_terms)
    n_domains = max(1, len(profiles))
    idf = {term: 1.0 + math.log1p(n_domains / max(1, cnt)) for term, cnt in df.items()}

    scored: list[tuple[float, str, DomainProfile, str]] = []
    for prof in profiles:
        if not prof.cluster.tables and not (allow_hist and prof.cluster.hist_tables):
            continue
        name_stems = {_stem_term(w) for w in _terms(prof.name)}
        table_stems = {_stem_term(w) for t in prof.cluster.tables for w in _terms(t)}
        distinctive_set = set(prof.distinctive_terms)

        name_overlap = q_stems & name_stems
        table_overlap = q_stems & table_stems
        attr_overlap = q_stems & prof.all_terms
        dist_overlap = q_stems & distinctive_set

        lit_tables = literal_domains.get(prof.name, [])
        lit_score = 50.0 if lit_tables else 0.0
        lex_score = (
            sum(idf.get(w, 1.0) for w in name_overlap) * 4.0
            + sum(idf.get(w, 1.0) for w in table_overlap) * 2.5
            + sum(idf.get(w, 1.0) for w in dist_overlap) * 2.0
            + sum(idf.get(w, 1.0) for w in attr_overlap) * 1.0
        )
        total = lit_score + lex_score
        reasons: list[str] = []
        if lit_tables:
            reasons.append(f"literal={lit_tables[0]}")
        if name_overlap:
            reasons.append("domain=" + ",".join(sorted(name_overlap)[:3]))
        if dist_overlap:
            reasons.append("terms=" + ",".join(sorted(dist_overlap)[:4]))
        elif attr_overlap:
            reasons.append("attr=" + ",".join(sorted(attr_overlap)[:4]))
        reason_str = f"{prof.name} ({'; '.join(reasons) or 'fallback'}, score={total:.1f})"
        scored.append((-total, prof.name, prof, reason_str))

    scored.sort(key=lambda item: (item[0], item[1]))

    # Always keep all literal-anchored domains + top lexical domains up to max_domains.
    chosen: list[DomainProfile] = []
    chosen_names: set[str] = set()
    rationales: list[str] = []

    for neg_score, name, prof, reason in scored:
        score = -neg_score
        is_literal = name in literal_domains
        if is_literal and name not in chosen_names:
            chosen.append(prof)
            chosen_names.add(name)
            rationales.append(reason)

    top_lex_score = max(
        (-neg for neg, name, _, _ in scored if name not in literal_domains),
        default=0.0,
    )
    for neg_score, name, prof, reason in scored:
        if len(chosen) >= max_domains:
            break
        if name in chosen_names:
            continue
        score = -neg_score
        # Require meaningful lexical evidence once at least 2 domains are already selected.
        if len(chosen) >= 2 and top_lex_score > 0 and score < top_lex_score * 0.45:
            continue
        if score <= 0 and chosen:
            continue
        chosen.append(prof)
        chosen_names.add(name)
        rationales.append(reason)

    if not chosen and scored:
        chosen.append(scored[0][2])
        chosen_names.add(scored[0][1])
        rationales.append(scored[0][3])

    candidate_list: list[str] = []
    for prof in chosen:
        for tname in prof.cluster.tables:
            if tname not in candidate_list:
                candidate_list.append(tname)
        if allow_hist:
            for tname in prof.cluster.hist_tables:
                if tname not in candidate_list:
                    candidate_list.append(tname)

    # Retain 1-hop cross-domain bridge tables connecting two different selected domains.
    bridge_tables: list[str] = []
    if len(chosen_names) >= 2:
        all_edges: list[Relationship] = list(declared_relationships(catalog))
        if evidence is not None:
            all_edges.extend(evidence.relationships)
        cand_set = set(candidate_list)
        adj: dict[str, set[str]] = defaultdict(set)
        for edge in all_edges:
            adj[edge.source_table].add(edge.target_table)
            adj[edge.target_table].add(edge.source_table)
        for tname in live_tables:
            if tname in cand_set:
                continue
            touched_domains = {
                table_to_domain[nb]
                for nb in adj.get(tname, ())
                if nb in cand_set and nb in table_to_domain
            }
            if len(touched_domains) >= 2:
                bridge_tables.append(tname)
                candidate_list.append(tname)
                if len(bridge_tables) >= 4:
                    break

    other_domains = tuple(
        prof.name for prof in profiles if prof.name not in chosen_names and prof.cluster.tables
    )
    pruned = max(0, len(live_tables) - len(candidate_list))
    return DomainRoutingDecision(
        selected_domains=tuple(chosen),
        candidate_tables=tuple(candidate_list),
        bridge_tables=tuple(bridge_tables),
        pruned_table_count=pruned,
        total_live_tables=len(live_tables),
        rationale=tuple(rationales),
        other_domain_names=other_domains,
    )
