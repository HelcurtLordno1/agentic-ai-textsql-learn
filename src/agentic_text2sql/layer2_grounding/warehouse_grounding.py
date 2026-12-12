"""Table-balanced warehouse retrieval with bounded relationship closure."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict, deque

from agentic_text2sql.adapters.mysql import quote_mysql
from agentic_text2sql.contracts.catalog import CatalogSnapshot, TableInfo
from agentic_text2sql.contracts.retrieval import EvidenceItem, SchemaContext
from agentic_text2sql.layer2_grounding.context_packer import estimate_tokens
from agentic_text2sql.layer2_grounding.document_builder import build_documents
from agentic_text2sql.layer2_grounding.keyword_index import KeywordIndex, normalize_tokens
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    declared_relationships,
)

_STOP = set(
    "a an and as at are be by can could do does for from get give has have how i in is it "
    "list me of on or please provide return show that the their there these this to was were "
    "what when where which who will with would you".split()
)


def _terms(value: str) -> set[str]:
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    terms = set(normalize_tokens(separated)) - _STOP
    for word in tuple(terms):
        if len(word) > 4 and word.endswith("ies"):
            terms.add(word[:-3] + "y")
        elif len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
            terms.add(word[:-1])
    return terms


def render_warehouse_context(
    tables: dict[str, TableInfo],
    columns: set[tuple[str, str]],
    edges: tuple[Relationship, ...],
    *,
    compact: bool = False,
    compact_names: bool = False,
) -> str:
    def identifier(name: str) -> str:
        if compact_names and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return name
        return quote_mysql(name)

    lines = []
    for name, table in sorted(tables.items()):
        parts = [
            identifier(c.name) if compact else f"{quote_mysql(c.name)} {c.data_type}"
            for c in table.columns
            if (name, c.name) in columns
        ]
        primary = sorted(
            (c for c in table.columns if c.primary_key_position),
            key=lambda c: c.primary_key_position,
        )
        if primary and all((name, c.name) in columns for c in primary):
            parts.append("PK (" + ", ".join(identifier(c.name) for c in primary) + ")")
        separator = "," if compact_names else ", "
        lines.append(f"{identifier(name)}({separator.join(parts)})")
    for edge in edges:
        if edge.source_table in tables and edge.target_table in tables:
            pairs = {(edge.source_table, a) for a, _ in edge.pairs} | {
                (edge.target_table, b) for _, b in edge.pairs
            }
            if pairs <= columns:
                label = "FK" if edge.evidence == "declared_fk" else "Candidate join, verify grain"
                if compact_names and edge.evidence != "declared_fk":
                    label = "Sampled join"
                if edge.target_unique is False:
                    label = "Sampled overlap (repeated target, verify grain)"
                if edge.evidence == "observed_overlap":
                    repeat = ", target repeats" if edge.target_unique is False else ""
                    label = (
                        f"Sampled overlap {edge.matched}/{edge.samples}{repeat}, verify coverage"
                    )
                lines.append(f"{label}: {edge.text()}")
    return "\n".join(lines)


class WarehouseGrounder:
    def __init__(
        self,
        catalog: CatalogSnapshot,
        *,
        token_budget: int = 1000,
        max_tables: int = 6,
        profiled: tuple[Relationship, ...] = (),
        descriptions: dict[str, str] | None = None,
        compact: bool = False,
        compact_names: bool = False,
    ) -> None:
        if not 128 <= token_budget <= 2000 or not 1 <= max_tables <= (18 if compact else 10):
            raise ValueError("Warehouse retrieval budget is outside supported bounds")
        self.catalog = catalog
        self.compact = compact
        self.compact_names = compact_names
        self.token_budget = token_budget
        self.max_tables = max_tables
        self.tables = {t.name: t for t in catalog.tables}
        self.edges = (*declared_relationships(catalog), *profiled)
        self.adjacent: dict[str, list[tuple[str, Relationship]]] = defaultdict(list)
        for edge in sorted(self.edges, key=lambda e: (e.evidence != "declared_fk", e.text())):
            if edge.target_unique is False or edge.evidence == "observed_overlap":
                continue
            self.adjacent[edge.source_table].append((edge.target_table, edge))
            self.adjacent[edge.target_table].append((edge.source_table, edge))

        descriptions = descriptions or {}
        self.docs = build_documents(catalog, descriptions)
        self.keyword = KeywordIndex(self.docs)
        self.table_terms = {t: _terms(t + " " + descriptions.get(t, "")) for t in self.tables}
        self.column_terms = {
            (t.name, c.name): _terms(c.name + " " + descriptions.get(f"{t.name}.{c.name}", ""))
            for t in catalog.tables
            for c in t.columns
        }
        self.all_terms = {
            t.name: self.table_terms[t.name]
            | set().union(*(self.column_terms[t.name, c.name] for c in t.columns))
            for t in catalog.tables
        }
        frequency = Counter(term for terms in self.all_terms.values() for term in terms)
        self.weights = {
            term: math.log1p(len(self.tables) / count) for term, count in frequency.items()
        }

    def _connection(
        self, target: str, selected: set[str]
    ) -> tuple[tuple[str, ...], tuple[Relationship, ...]]:
        queue: deque[tuple[str, tuple[str, ...], tuple[Relationship, ...]]] = deque(
            [(target, (target,), ())]
        )
        matches: list[tuple[tuple[str, ...], tuple[Relationship, ...]]] = []
        distance = 3
        while queue:
            name, path, used = queue.popleft()
            if len(used) > distance:
                break
            if name in selected:
                distance = len(used)
                matches.append((path, used))
            elif len(used) < 2:
                for neighbor, edge in self.adjacent[name]:
                    if neighbor not in path:
                        queue.append((neighbor, (*path, neighbor), (*used, edge)))
        if matches:
            declared = [
                pair for pair in matches if all(edge.evidence == "declared_fk" for edge in pair[1])
            ]
            best = declared or matches
            if len(best) == 1:
                return best[0]
        return (target,), ()

    def ground(
        self,
        question: str,
        *,
        focus_tables: tuple[str, ...] = (),
        focus_columns: tuple[tuple[str, str], ...] = (),
        token_budget: int | None = None,
        table_limit: int | None = None,
    ) -> SchemaContext:
        limit = self.token_budget if token_budget is None else token_budget
        if not 128 <= limit <= self.token_budget:
            raise ValueError("Schema budget is outside the configured bounds")
        max_tables = self.max_tables if table_limit is None else table_limit
        if not 1 <= max_tables <= self.max_tables:
            raise ValueError("Schema table limit is outside the configured bounds")
        focus = set(focus_columns)
        focus_order = {name: len(focus_tables) - pos for pos, name in enumerate(focus_tables)}
        terms = _terms(question) & self.weights.keys()

        def weight(words: set[str]) -> float:
            return sum(self.weights[word] for word in sorted(words))

        # Aggregate at the table level so wide relations cannot consume all slots.
        bm25: dict[str, float] = defaultdict(float)
        for index, score in self.keyword.search(question, len(self.docs)):
            table_name = self.docs[index].table
            bm25[table_name] = max(bm25[table_name], score)
        scores: dict[str, float] = {}
        ordered_columns: dict[str, list[str]] = {}
        for name, table in self.tables.items():
            column_rank = sorted(
                (
                    (
                        weight(terms & self.column_terms[name, c.name])
                        + 24 * ((name, c.name) in focus),
                        c.name,
                    )
                    for c in table.columns
                ),
                key=lambda pair: (-pair[0], pair[1]),
            )
            ordered_columns[name] = [c for _, c in column_rank]
            scores[name] = (
                2 * weight(terms & self.table_terms[name])
                + sum(score for score, _ in column_rank[:2])
                + min(10, bm25[name]) * 0.12
                + 80 * focus_order.get(name, 0)
            )

        selected: dict[str, TableInfo] = {}
        columns: set[tuple[str, str]] = set()
        used_edges: list[Relationship] = []
        covered: set[str] = set()
        remaining = {name for name, score in scores.items() if score > 0}
        while remaining and len(selected) < max_tables:
            target = min(
                remaining,
                key=lambda name: (
                    -(scores[name] + weight((terms & self.all_terms[name]) - covered)),
                    name,
                ),
            )
            remaining.remove(target)
            path, edges = self._connection(target, set(selected))
            proposed = {**selected, **{name: self.tables[name] for name in path}}
            if len(proposed) > max_tables:
                path, edges = (target,), ()
                proposed = {**selected, target: self.tables[target]}
            proposal_columns = columns | {
                (name, c.name)
                for name in path
                for c in self.tables[name].columns
                if c.primary_key_position
            }
            proposal_columns.update(
                (name, ordered_columns[name][0]) for name in path if ordered_columns[name]
            )
            for edge in edges:
                proposal_columns.update((edge.source_table, a) for a, _ in edge.pairs)
                proposal_columns.update((edge.target_table, b) for _, b in edge.pairs)
            all_edges = tuple([*used_edges, *edges])
            if (
                estimate_tokens(
                    render_warehouse_context(
                        proposed,
                        proposal_columns,
                        all_edges,
                        compact=self.compact,
                        compact_names=self.compact_names,
                    )
                )
                <= limit
            ):
                selected = proposed
                columns = proposal_columns
                used_edges.extend(edges)
                covered.update(terms & self.all_terms[target])
                remaining.difference_update(path)
        if not selected:
            raise ValueError("No schema relations fit the question and schema budget")

        if self.compact:
            existing = {edge.text() for edge in used_edges}
            candidates = [
                edge
                for edge in self.edges
                if edge.target_unique is not False
                and edge.evidence != "observed_overlap"
                and edge.text() not in existing
                and edge.source_table in selected
                and edge.target_table in selected
            ]
            for edge in candidates:
                if len(used_edges) >= 12:
                    break
                proposed_edges = (*used_edges, edge)
                endpoints = {(edge.source_table, a) for a, _ in edge.pairs} | {
                    (edge.target_table, b) for _, b in edge.pairs
                }
                proposed_columns = columns | endpoints
                if (
                    estimate_tokens(
                        render_warehouse_context(
                            selected,
                            proposed_columns,
                            proposed_edges,
                            compact=True,
                            compact_names=self.compact_names,
                        )
                    )
                    <= limit
                ):
                    used_edges.append(edge)
                    columns = proposed_columns

        # Add matching columns across the selected tables after securing join keys.
        additions = sorted(
            (
                -(
                    weight(terms & self.column_terms[t, c])
                    + 50 * ((t, c) in focus)
                    + (4 if self.compact and t in focus_order else 0)
                ),
                pos,
                t,
                c,
            )
            for t in selected
            for pos, c in enumerate(ordered_columns[t])
            if self.compact or terms & self.column_terms[t, c]
        )
        for _, _, table_name, column in additions:
            proposal = columns | {(table_name, column)}
            if (
                estimate_tokens(
                    render_warehouse_context(
                        selected,
                        proposal,
                        tuple(used_edges),
                        compact=self.compact,
                        compact_names=self.compact_names,
                    )
                )
                <= limit
            ):
                columns = proposal
        rendered = render_warehouse_context(
            selected,
            columns,
            tuple(used_edges),
            compact=self.compact,
            compact_names=self.compact_names,
        )
        return SchemaContext(
            db_id=self.catalog.db_id,
            catalog_hash=self.catalog.catalog_hash,
            selected_tables=sorted(selected),
            selected_columns=[f"{t}.{c}" for t, c in sorted(columns)],
            joins=[e.text() for e in used_edges],
            evidence=[
                EvidenceItem(evidence_id=e.text(), kind=e.evidence, table=e.source_table, score=0)
                for e in used_edges
            ],
            rendered_context=rendered,
            estimated_tokens=estimate_tokens(rendered),
        )
