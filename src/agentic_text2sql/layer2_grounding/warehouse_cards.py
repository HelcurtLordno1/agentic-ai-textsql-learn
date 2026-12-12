"""Compact catalog directory cards and pruned multi-turn warehouse rendering."""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from agentic_text2sql.contracts.catalog import CatalogSnapshot, TableInfo
from agentic_text2sql.layer2_grounding.context_packer import estimate_tokens
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence, words
from agentic_text2sql.layer2_grounding.warehouse_grounding import _terms, render_warehouse_context
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    declared_relationships,
)

_HIST_SUFFIX = re.compile(r"(?:_hist(?:_\d+)?|_archive|_bak|_old)$", re.IGNORECASE)
_HIST_CUES = {"history", "historical", "archive", "archived", "changelog", "audit"}
_GENERIC_DOMAIN_VALUES = {
    "all",
    "class",
    "code",
    "count",
    "date",
    "false",
    "flag",
    "level",
    "list",
    "mode",
    "name",
    "none",
    "null",
    "number",
    "status",
    "total",
    "true",
    "type",
    "year",
}
_IMPERATIVE_LIST = re.compile(r"(?:^|[.!?]\s+|,\s*)list\s+(?:the|all|each|every|[a-z]+)\b", re.I)


def is_historical_table(name: str) -> bool:
    return bool(_HIST_SUFFIX.search(name))


def wants_historical(question: str) -> bool:
    return bool(_HIST_CUES & set(words(question)))


def is_meaningful_domain_match(
    question: str,
    query_words: tuple[str, ...],
    table: TableInfo,
    column_name: str,
    value: str,
) -> bool:
    """Reject placeholder values and imperative-verb false hits like leading 'List ...'."""
    cleaned = value.strip()
    if not cleaned or cleaned.upper() in {"(NULL)", "NULL", "N/A", "NONE", "NAN"}:
        return False
    phrase = words(cleaned)
    if len("".join(phrase)) < 4 or not any(ch.isalpha() for ch in cleaned):
        return False
    if not any(
        query_words[i : i + len(phrase)] == phrase
        for i in range(len(query_words) - len(phrase) + 1)
    ):
        return False
    if len(phrase) > 1:
        return True
    token = phrase[0]
    if token not in _GENERIC_DOMAIN_VALUES:
        return True
    if f"'{token}'" in question.casefold() or f'"{token}"' in question.casefold():
        return True
    if token == "list" and _IMPERATIVE_LIST.search(question):
        # Allow only if another table/column term (e.g. moira, owner, mailing) is in the question.
        entity_terms = (set(words(table.name)) | set(words(column_name))) - {
            token,
            "type",
            "status",
            "flag",
            "mode",
            "code",
            "name",
        }
        return bool(entity_terms & set(query_words))
    entity_terms = (set(words(table.name)) | set(words(column_name))) - {token}
    return bool(entity_terms & set(query_words))


def rank_catalog_tables(
    catalog: CatalogSnapshot,
    question: str,
    *,
    evidence: WarehouseEvidence | None = None,
    priority_tables: tuple[str, ...] = (),
) -> list[TableInfo]:
    """Rank all catalog tables for a question, boosting priority hits and pushing _hist down."""
    from agentic_text2sql.layer2_grounding.warehouse_ontology import _cluster_stem

    q_terms = _terms(question)
    allow_hist = wants_historical(question)
    priority_set = {t.casefold() for t in priority_tables}
    descriptions: dict[str, str] = {}
    if evidence is not None:
        for term in evidence.dictionary:
            key = f"{term.table}.{term.column}" if term.column else term.table
            descriptions[key] = f"{descriptions.get(key, '')} {term.phrase} {term.definition}"

    all_terms = {
        t.name: _terms(t.name + " " + descriptions.get(t.name, ""))
        | set().union(
            *(_terms(c.name + " " + descriptions.get(f"{t.name}.{c.name}", "")) for c in t.columns)
        )
        for t in catalog.tables
    }
    df = Counter(word for terms in all_terms.values() for word in terms)
    n_tables = max(1, len(catalog.tables))
    weights = {w: 1.0 + (n_tables / count) ** 0.5 for w, count in df.items()}

    def score_table(table: TableInfo) -> tuple[int, int, float, str]:
        t_terms = _terms(table.name + " " + descriptions.get(table.name, ""))
        c_terms = all_terms[table.name] - t_terms
        cluster_terms = _terms(_cluster_stem(table.name))
        t_score = sum(weights.get(w, 0.0) for w in (q_terms & t_terms)) * 2.5
        c_score = sum(weights.get(w, 0.0) for w in (q_terms & c_terms))
        cluster_bonus = len(q_terms & cluster_terms) * 6.0
        hist_penalty = 1 if (is_historical_table(table.name) and not allow_hist) else 0
        prio = 0 if table.name.casefold() in priority_set else 1
        return (hist_penalty, prio, -(t_score + c_score + cluster_bonus), table.name)

    return sorted(catalog.tables, key=score_table)


def adjacent_schema_tables(
    catalog: CatalogSnapshot,
    question: str,
    selected: tuple[str, ...],
    evidence: WarehouseEvidence,
) -> tuple[str, ...]:
    """Rank a bounded alternative of new tables adjacent to already selected tables."""
    anchors = {table.casefold() for table in selected}
    neighbors: dict[str, set[str]] = defaultdict(set)
    for relation in (*declared_relationships(catalog), *evidence.relationships):
        source, target = relation.source_table.casefold(), relation.target_table.casefold()
        neighbors[source].add(target)
        neighbors[target].add(source)
    ranked = [
        table.name
        for table in rank_catalog_tables(catalog, question, evidence=evidence)
        if table.kind == "table"
        and table.name.casefold() not in anchors
        and neighbors[table.name.casefold()] & anchors
        and (not is_historical_table(table.name) or wants_historical(question))
    ]
    ranked.sort(key=lambda name: -min(2, len(neighbors[name.casefold()] & anchors)))
    return tuple(ranked[:2])


def render_table_directory_cards(
    catalog: CatalogSnapshot,
    question: str,
    *,
    evidence: WarehouseEvidence | None = None,
    priority_tables: tuple[str, ...] = (),
    allowed_tables: set[str] | None = None,
    scale_tags: dict[str, str] | None = None,
    token_budget: int = 1250,
    max_cols_per_card: int = 7,
) -> str:
    """Render compact directory cards covering relevant (optionally domain-routed) tables."""
    q_terms = _terms(question)
    ranked = rank_catalog_tables(
        catalog, question, evidence=evidence, priority_tables=priority_tables
    )
    if allowed_tables is not None:
        allowed_cf = {t.casefold() for t in allowed_tables} | {
            t.casefold() for t in priority_tables
        }
        filtered = [t for t in ranked if t.name.casefold() in allowed_cf]
        if filtered:
            ranked = filtered
    tags = scale_tags or {}
    lines: list[str] = []
    for table in ranked:
        pks = [c.name for c in table.columns if c.primary_key_position]
        matched = [c.name for c in table.columns if q_terms & _terms(c.name) and c.name not in pks]
        key_like = [
            c.name
            for c in table.columns
            if c.name not in pks
            and c.name not in matched
            and c.name.casefold().endswith(("_id", "_key", "_code", "_name", "_title"))
        ]
        rest = [
            c.name
            for c in table.columns
            if c.name not in pks and c.name not in matched and c.name not in key_like
        ]
        chosen = (pks + matched + key_like + rest)[:max_cols_per_card]
        suffix = f",+{len(table.columns) - len(chosen)}" if len(table.columns) > len(chosen) else ""
        tag = tags.get(table.name, "")
        card = f"{table.name}{tag}({','.join(chosen)}{suffix})"
        candidate = "\n".join([*lines, card])
        if estimate_tokens(candidate) > token_budget:
            break
        lines.append(card)
    return "\n".join(lines)


def render_focused_warehouse_schema(
    catalog: CatalogSnapshot,
    table_names: tuple[str, ...],
    question: str,
    *,
    evidence: WarehouseEvidence | None = None,
    probed_notes: tuple[str, ...] = (),
    scale_tags: dict[str, str] | None = None,
    include_rendered_edges: bool = True,
    token_budget: int = 1350,
) -> tuple[tuple[str, ...], str]:
    """Render full-detail schema for a small focused subset of tables + verified joins."""
    by_case = {t.name.casefold(): t for t in catalog.tables}
    tables: dict[str, TableInfo] = {}
    for raw in table_names:
        tbl = by_case.get(raw.strip().casefold())
        if tbl is not None:
            tables[tbl.name] = tbl
    if not tables:
        for tbl in rank_catalog_tables(catalog, question, evidence=evidence)[:5]:
            tables[tbl.name] = tbl

    q_terms = _terms(question)
    all_edges: list[Relationship] = list(declared_relationships(catalog))
    if evidence is not None:
        all_edges.extend(evidence.relationships)
    edges: list[Relationship] = [
        edge for edge in all_edges if edge.source_table in tables and edge.target_table in tables
    ]
    # Deduplicate undirected table pairs while keeping strongest provenance first.
    seen_pairs: dict[frozenset[str], Relationship] = {}
    for edge in sorted(
        edges,
        key=lambda e: (
            e.evidence != "declared_fk",
            e.evidence == "observed_overlap",
            e.target_unique is False,
            -e.matched,
            e.text(),
        ),
    ):
        pair_key = frozenset({edge.source_table.casefold(), edge.target_table.casefold()})
        seen_pairs.setdefault(pair_key, edge)
    chosen_edges = tuple(seen_pairs.values())[:16]

    columns: set[tuple[str, str]] = set()
    for tname, table in tables.items():
        for col in table.columns:
            if col.primary_key_position:
                columns.add((tname, col.name))
    for edge in chosen_edges:
        for left, right in edge.pairs:
            columns.add((edge.source_table, left))
            columns.add((edge.target_table, right))
    # Guarantee any table.column referenced in verified literal/join probe notes is present.
    col_lookup = {
        (tname.casefold(), col.name.casefold()): (tname, col.name)
        for tname, table in tables.items()
        for col in table.columns
    }
    for note in probed_notes:
        for ref_tbl, ref_col in re.findall(
            r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b", note
        ):
            canonical = col_lookup.get((ref_tbl.casefold(), ref_col.casefold()))
            if canonical is not None:
                columns.add(canonical)

    all_notes = list(probed_notes)
    if scale_tags:
        scale_parts = [
            f"{tname}{scale_tags[tname]}" for tname in sorted(tables) if tname in scale_tags
        ]
        if scale_parts:
            all_notes.insert(
                0,
                "TABLE_SCALES (push WHERE/GROUP BY into CTEs before joining FACT tables): "
                + ", ".join(scale_parts),
            )

    # Reserve at least 55% of token_budget for table schemas so wide tables keep their columns.
    notes_cap = min(max(180, int(token_budget * 0.45)), max(180, token_budget - 420))
    packed_notes: list[str] = []
    for note in all_notes:
        candidate_notes = "\n".join([*packed_notes, note])
        if estimate_tokens(candidate_notes) <= notes_cap:
            packed_notes.append(note)
    notes_block = "\n".join(packed_notes)
    reserve_notes = estimate_tokens(notes_block + "\n") if notes_block else 0
    schema_budget = max(256, token_budget - reserve_notes)

    # Greedily add columns prioritizing question term matches, then remaining columns up to budget.
    ranked_cols = sorted(
        (
            (
                -len(q_terms & _terms(col.name)),
                0 if col.name.casefold().endswith(("_id", "_key", "_code", "_name")) else 1,
                idx,
                tname,
                col.name,
            )
            for tname, table in tables.items()
            for idx, col in enumerate(table.columns)
            if (tname, col.name) not in columns
        )
    )
    active_edges = list(chosen_edges) if include_rendered_edges else []
    while active_edges:
        candidate = render_warehouse_context(
            tables, columns, tuple(active_edges), compact=True, compact_names=True
        )
        if estimate_tokens(candidate) <= schema_budget:
            break
        active_edges.pop()

    for _, _, _, tname, cname in ranked_cols:
        proposal = columns | {(tname, cname)}
        rendered = render_warehouse_context(
            tables, proposal, tuple(active_edges), compact=True, compact_names=True
        )
        if estimate_tokens(rendered) <= schema_budget:
            columns = proposal

    final_schema = render_warehouse_context(
        tables, columns, tuple(active_edges), compact=True, compact_names=True
    )
    rendered_full = f"{final_schema}\n{notes_block}".strip() if notes_block else final_schema
    return tuple(sorted(tables)), rendered_full


def find_bridge_tables(
    catalog: CatalogSnapshot,
    selected_tables: set[str],
    *,
    evidence: WarehouseEvidence | None = None,
    limit: int = 3,
) -> tuple[str, ...]:
    """Suggest bridge tables connecting disconnected components of `selected_tables`."""
    all_edges: list[Relationship] = list(declared_relationships(catalog))
    if evidence is not None:
        all_edges.extend(
            e
            for e in evidence.relationships
            if e.evidence == "profiled_candidate" and e.target_unique is not False
        )
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in all_edges:
        adj[edge.source_table].add(edge.target_table)
        adj[edge.target_table].add(edge.source_table)

    bridges: list[tuple[int, str]] = []
    for table in catalog.tables:
        if table.name in selected_tables or is_historical_table(table.name):
            continue
        hits = len(adj[table.name] & selected_tables)
        if hits >= 2:
            bridges.append((-hits, table.name))
    bridges.sort()
    return tuple(name for _, name in bridges[:limit])


_CONCEPT_IGNORE = {
    "all",
    "average",
    "code",
    "count",
    "data",
    "date",
    "different",
    "each",
    "from",
    "have",
    "high",
    "highest",
    "identify",
    "list",
    "load",
    "lowest",
    "mailing",
    "many",
    "maximum",
    "minimum",
    "most",
    "multiple",
    "name",
    "number",
    "order",
    "provide",
    "same",
    "separate",
    "separately",
    "show",
    "specific",
    "subscribed",
    "table",
    "that",
    "their",
    "total",
    "type",
    "value",
    "with",
}


def _stem_term(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def find_missing_concept_tables(
    catalog: CatalogSnapshot,
    selected_tables: set[str],
    question: str,
    *,
    evidence: WarehouseEvidence | None = None,
    limit: int = 2,
) -> tuple[str, ...]:
    """Suggest tables covering high-signal question attribute terms missing from selected_tables."""
    q_terms = {_stem_term(t) for t in _terms(question) if len(t) >= 4 and t not in _CONCEPT_IGNORE}
    if not q_terms:
        return ()
    allow_hist = wants_historical(question)
    by_name = {t.name: t for t in catalog.tables}
    covered_terms: set[str] = set()
    for tname in selected_tables:
        tbl = by_name.get(tname)
        if tbl is None:
            continue
        covered_terms.update(_stem_term(t) for t in _terms(tbl.name))
        for col in tbl.columns:
            covered_terms.update(_stem_term(t) for t in _terms(col.name))

    missing = q_terms - covered_terms

    # Build neighbor sets from declared/profiled relationships so connected tables are preferred.
    neighbors: set[str] = set()
    unique_neighbors: set[str] = set()
    all_edges: list[Relationship] = list(declared_relationships(catalog))
    if evidence is not None:
        all_edges.extend(evidence.relationships)
    for edge in all_edges:
        if edge.source_table in selected_tables:
            neighbors.add(edge.target_table)
            if edge.evidence == "declared_fk" or edge.target_unique is True:
                unique_neighbors.add(edge.target_table)
        if edge.target_table in selected_tables:
            neighbors.add(edge.source_table)
            if edge.evidence == "declared_fk" or edge.target_unique is True:
                unique_neighbors.add(edge.source_table)

    # Check 2-term compound attributes (e.g., "department" + "phone") not co-located on any
    # selected column, where a 1-hop 1:1/N:1 neighbor has a single column holding both stems.
    selected_col_stems = [
        {_stem_term(w) for w in _terms(col.name)}
        for tname in selected_tables
        if (tbl := by_name.get(tname)) is not None
        for col in tbl.columns
    ]
    candidates: list[tuple[float, str]] = []
    for table in catalog.tables:
        if table.name in selected_tables or table.name not in unique_neighbors:
            continue
        if is_historical_table(table.name) and not allow_hist:
            continue
        compound_hits = 0
        for col in table.columns:
            cstems = {_stem_term(w) for w in _terms(col.name)}
            overlap = q_terms & cstems
            if len(overlap) >= 2 and not any(overlap <= sc for sc in selected_col_stems):
                compound_hits += 1
        if compound_hits:
            candidates.append((-(compound_hits * 6.0 + 3.0), table.name))

    if missing:
        # Prefer terms that are selective (appear in <= 20 tables) for real missing attributes.
        term_tables: dict[str, list[TableInfo]] = defaultdict(list)
        for table in catalog.tables:
            if is_historical_table(table.name) and not allow_hist:
                continue
            col_terms = {
                _stem_term(t)
                for t in set().union(*(_terms(c.name) for c in table.columns)) | _terms(table.name)
            }
            for term in missing & col_terms:
                term_tables[term].append(table)

        selective_missing = {term for term, tbls in term_tables.items() if 1 <= len(tbls) <= 20}
        if selective_missing:
            for table in catalog.tables:
                if table.name in selected_tables:
                    continue
                if is_historical_table(table.name) and not allow_hist:
                    continue
                col_terms = {_stem_term(t) for c in table.columns for t in _terms(c.name)}
                tbl_terms = {_stem_term(t) for t in _terms(table.name)}
                hits = selective_missing & (col_terms | tbl_terms)
                if not hits:
                    continue
                # Score by uncovered selective terms, overall question overlap, and graph link.
                q_overlap = len(q_terms & (col_terms | tbl_terms))
                neighbor_bonus = 3.0 if table.name in neighbors else 0.0
                score = len(hits) * 4.0 + q_overlap * 1.5 + neighbor_bonus
                candidates.append((-score, table.name))

    candidates.sort()
    return tuple(dict.fromkeys(name for _, name in candidates))[:limit]


def _normalized_col_set(table: TableInfo, prefix: str) -> set[str]:
    pfx = prefix.casefold() + "_"
    out: set[str] = set()
    for col in table.columns:
        low = col.name.casefold()
        if low.startswith(pfx):
            low = low[len(pfx) :]
        out.add(low)
    return out


def deduplicate_mirror_table_families(
    catalog: CatalogSnapshot,
    selected_tables: tuple[str, ...],
    question: str,
    *,
    evidence: WarehouseEvidence | None = None,
) -> tuple[str, ...]:
    """Drop redundant synonym/mirror prefix families (e.g. fac_* vs fclt_*) when both are picked."""
    if len(selected_tables) < 4:
        return selected_tables
    by_name = {t.name: t for t in catalog.tables}
    q_terms = _terms(question)

    # Group tables by their leading prefix before '_': prefix -> {suffix: table_name}
    families: dict[str, dict[str, str]] = defaultdict(dict)
    for tname in selected_tables:
        if "_" not in tname or tname not in by_name:
            continue
        prefix, suffix = tname.split("_", 1)
        if len(prefix) >= 2 and suffix:
            families[prefix.casefold()][suffix.casefold()] = tname

    if len(families) < 2:
        return selected_tables

    all_edges: list[Relationship] = list(declared_relationships(catalog))
    if evidence is not None:
        all_edges.extend(evidence.relationships)

    prefixes = sorted(families)
    dropped: set[str] = set()
    for i, p1 in enumerate(prefixes):
        for p2 in prefixes[i + 1 :]:
            shared_suffixes = sorted(set(families[p1]) & set(families[p2]))
            if len(shared_suffixes) < 2:
                continue
            mirror_pairs = 0
            for suf in shared_suffixes:
                t1 = by_name[families[p1][suf]]
                t2 = by_name[families[p2][suf]]
                c1 = _normalized_col_set(t1, p1)
                c2 = _normalized_col_set(t2, p2)
                union = c1 | c2
                if union and (len(c1 & c2) / len(union)) >= 0.5:
                    mirror_pairs += 1
            if mirror_pairs < 2:
                continue

            # Keep the better-grounded family (more edges, more question overlap, explicit mention).
            def _family_score(pfx: str) -> tuple[int, int, int, int, str]:
                members = set(families[pfx].values())
                internal_edges = sum(
                    1 for e in all_edges if e.source_table in members and e.target_table in members
                )
                explicit = 1 if pfx in q_terms else 0
                q_hits = sum(
                    len(q_terms & _terms(col.name))
                    for tname in members
                    for col in by_name[tname].columns
                )
                return (explicit, internal_edges, q_hits, -len(pfx), pfx)

            # Higher tuple wins; break ties cleanly toward shorter/lexicographically earlier prefix.
            s1, s2 = _family_score(p1), _family_score(p2)
            loser = p2 if (s1[:4], p2) >= (s2[:4], p1) else p1
            for suf in shared_suffixes:
                dropped.add(families[loser][suf])

    if not dropped:
        return selected_tables
    return tuple(t for t in selected_tables if t not in dropped)
