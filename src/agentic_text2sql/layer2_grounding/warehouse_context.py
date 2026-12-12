"""Compact warehouse context including question-matched operational evidence."""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import combinations

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.retrieval import EvidenceItem, SchemaContext
from agentic_text2sql.layer2_grounding.context_packer import estimate_tokens
from agentic_text2sql.layer2_grounding.warehouse_cards import is_meaningful_domain_match
from agentic_text2sql.layer2_grounding.warehouse_evidence import (
    WarehouseEvidence,
    contains_phrase,
    words,
)
from agentic_text2sql.layer2_grounding.warehouse_grounding import (
    WarehouseGrounder,
    render_warehouse_context,
)
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship


class WarehouseContext:
    def __init__(
        self,
        catalog: CatalogSnapshot,
        evidence: WarehouseEvidence,
        snapshot_id: str,
        *,
        wide: bool = False,
        recall: bool = False,
        bound: bool = False,
        rank_paths: bool = False,
    ) -> None:
        evidence.validate_catalog(catalog, snapshot_id)
        self.catalog = catalog
        self.evidence = evidence
        self.wide = wide
        self.recall = recall
        self.bound = bound
        self.rank_paths = rank_paths
        if rank_paths and not bound:
            raise ValueError("Join-path ranking requires bound SQL")
        if bound and not recall:
            raise ValueError("Bound SQL requires recall evidence")
        self.sampled_routes = tuple(
            edge for edge in evidence.relationships if edge.target_unique is not None
        )
        if recall and not wide:
            raise ValueError("Recall expansion requires the Wide base context")
        descriptions: dict[str, str] = {}
        for term in evidence.dictionary:
            key = f"{term.table}.{term.column}" if term.column else term.table
            descriptions[key] = f"{descriptions.get(key, '')} {term.phrase} {term.definition}"
        self.grounder = WarehouseGrounder(
            catalog,
            token_budget=1950,
            max_tables=18 if recall else 16 if wide else 14,
            compact=True,
            compact_names=wide,
            profiled=tuple(edge for edge in evidence.relationships if edge.target_unique is None),
            descriptions=descriptions,
        )
        self.table_by_case = {t.name.casefold(): t.name for t in catalog.tables}

    def directory(self, context: SchemaContext, question: str = "") -> tuple[str, ...]:
        """List plausible missing relations without repeating the whole catalog."""
        selected = set(context.selected_tables)
        terms = set(words(question))
        scores = self.grounder.weights
        neighbors = {neighbor for name in selected for neighbor, _ in self.grounder.adjacent[name]}

        def relevance(name: str) -> tuple[float, str]:
            table_terms = terms & self.grounder.table_terms[name]
            column_terms = terms & self.grounder.all_terms[name]
            weighted = sum(scores[term] for term in sorted(column_terms))
            weighted += sum(scores[term] for term in sorted(table_terms))
            return -(weighted + (2 if name in neighbors else 0)), name

        result = []
        max_bytes, max_tables = (300, 10) if self.wide else (240, 8)
        used = 0
        for name in sorted(self.table_by_case.values(), key=relevance):
            cost = len(name.encode()) + 3
            if name not in selected and used + cost <= max_bytes:
                result.append(name)
                used += cost
            if len(result) == max_tables:
                break
        return tuple(result)

    def expand(
        self, context: SchemaContext, requested: list[str], question: str = ""
    ) -> tuple[str, ...]:
        visible = {name.casefold(): name for name in self.directory(context, question)}
        names = tuple(name.casefold() for name in requested)
        if not self.wide and any(name not in visible for name in names):
            return ()
        return tuple(dict.fromkeys(visible[name] for name in names if name in visible))

    def ground(
        self, question: str, *, requested: tuple[str, ...] = (), token_budget: int = 1650
    ) -> SchemaContext:
        query = words(question)
        ranked: list[tuple[int, EvidenceItem, str]] = []
        for term in self.evidence.dictionary:
            phrase = words(term.phrase)
            if contains_phrase(query, phrase):
                ranked.append(
                    (
                        100 + len(phrase),
                        EvidenceItem(
                            evidence_id=term.source,
                            kind="owner_dictionary",
                            table=term.table,
                            column=term.column,
                            score=1,
                        ),
                        f"{term.phrase} in {term.table}: {term.definition}",
                    )
                )
        table_map = {t.name: t for t in self.catalog.tables}
        for domain in self.evidence.domains:
            table_obj = table_map.get(domain.table)
            if table_obj is None:
                continue
            for value in domain.values:
                phrase = words(value)
                if is_meaningful_domain_match(question, query, table_obj, domain.column, value):
                    ranked.append(
                        (
                            len(phrase),
                            EvidenceItem(
                                evidence_id=f"domain:{domain.table}.{domain.column}",
                                kind="data_value",
                                table=domain.table,
                                column=domain.column,
                                score=1,
                            ),
                            f"{domain.table}.{domain.column} has value {value!r}",
                        )
                    )
        facts = sorted(ranked, key=lambda item: (-item[0], item[2]))[:6]
        columns = tuple((item.table, item.column) for _, item, _ in facts if item.column)
        tables = tuple(
            dict.fromkeys(requested + tuple(item.table for score, item, _ in facts if score >= 100))
        )
        spare = min(180, sum(estimate_tokens(line + "\n") for _, _, line in facts))
        context = self.grounder.ground(
            question,
            focus_tables=tables,
            focus_columns=columns,
            token_budget=max(128, token_budget - spare),
            table_limit=16 if self.recall else None,
        )
        fact_items = []
        lines = [context.rendered_context]
        for _, item, line in facts:
            if (
                item.table in context.selected_tables
                and (
                    item.column is None or f"{item.table}.{item.column}" in context.selected_columns
                )
                and estimate_tokens("\n".join([*lines, line])) <= token_budget
            ):
                fact_items.append(item)
                lines.append(line)
        rendered = "\n".join(lines)
        return context.model_copy(
            update={
                "evidence": [*context.evidence, *fact_items],
                "rendered_context": rendered,
                "estimated_tokens": estimate_tokens(rendered),
            }
        )

    def supplement(
        self, context: SchemaContext, question: str, *, token_budget: int, route_headroom: int = 0
    ) -> SchemaContext:
        """Add ranked owners and their columns without evicting draft evidence."""
        ranker = self.grounder
        base_tables = set(context.selected_tables)
        base_columns = set(context.selected_columns)
        base_edges = {edge.text(): edge for edge in ranker.edges if edge.text() in context.joins}
        terms = set(words(question))

        def weight(matches: set[str]) -> float:
            return sum(ranker.weights.get(term, 0.0) for term in sorted(matches))

        matched = set().union(*(ranker.all_terms[name] for name in base_tables))
        focus = tuple(
            (item.table, item.column)
            for item in context.evidence
            if item.column is not None and item.kind in {"owner_dictionary", "data_value"}
        )
        widened = ranker.ground(
            question,
            focus_tables=tuple(dict.fromkeys(table for table, _ in focus)),
            focus_columns=focus,
            token_budget=min(1050, token_budget),
        )
        ranked_owners = sorted(
            set(widened.selected_tables) - base_tables,
            key=lambda name: (
                -weight((terms - matched) & ranker.all_terms[name]),
                -weight(terms & ranker.table_terms[name]),
                -weight(terms & ranker.all_terms[name]),
                name,
            ),
        )
        tables = {name: ranker.tables[name] for name in sorted(base_tables)}
        columns = {
            (name, column.name)
            for name, table in tables.items()
            for column in table.columns
            if f"{name}.{column.name}" in base_columns
        }
        edges = tuple(base_edges[key] for key in context.joins)

        def schema() -> str:
            return render_warehouse_context(
                tables, columns, edges, compact=True, compact_names=True
            )

        notes = context.rendered_context.removeprefix(schema())

        def fits(limit: int = token_budget) -> bool:
            return estimate_tokens(schema() + notes) <= limit

        wider_columns = set(widened.selected_columns)
        added: set[str] = set()
        for name in ranked_owners[:2]:
            table = ranker.tables[name]
            selected = {
                (name, col.name)
                for col in table.columns
                if col.primary_key_position or f"{name}.{col.name}" in wider_columns
            }
            tables[name] = table
            columns.update(selected)
            if fits():
                added.add(name)
            else:
                columns.difference_update(selected)
                del tables[name]

        for edge in ranker.edges:
            if (
                edge.text() in base_edges
                or not {edge.source_table, edge.target_table} <= tables.keys()
                or not {edge.source_table, edge.target_table} & added
            ):
                continue
            new_columns = (
                {(edge.source_table, left) for left, _ in edge.pairs}
                | {(edge.target_table, right) for _, right in edge.pairs}
            ) - columns
            columns.update(new_columns)
            edges = (*edges, edge)
            if not fits():
                edges = edges[:-1]
                columns.difference_update(new_columns)

        best = sorted(
            (
                (
                    -weight(terms & ranker.column_terms[name, col.name]),
                    -weight(terms & ranker.table_terms[name]),
                    len(table.columns),
                    name,
                    col.name,
                )
                for name, table in tables.items()
                for col in table.columns
                if (name, col.name) not in columns
            )
        )
        for _, _, _, name, column in best:
            columns.add((name, column))
            if not fits():
                columns.remove((name, column))

        if route_headroom:
            route_limit = estimate_tokens(schema() + notes) + route_headroom
            bridge = self.bridge_for(question, set(tables))
            if bridge:
                left, right = bridge
                middle = left.source_table
                tables[middle] = ranker.tables[middle]
                operands = {
                    (table, column)
                    for edge in bridge
                    for a, b in edge.pairs
                    for table, column in ((edge.source_table, a), (edge.target_table, b))
                } - columns
                columns.update(operands)
                edges = (*edges, left, right)
                if not fits(route_limit):
                    edges = edges[:-2]
                    columns.difference_update(operands)
                    del tables[middle]
            candidates = sorted(
                (
                    edge
                    for edge in self.sampled_routes
                    if {edge.source_table, edge.target_table} <= tables.keys()
                ),
                key=lambda edge: (
                    -weight(
                        terms
                        & (
                            ranker.all_terms[edge.source_table]
                            | ranker.all_terms[edge.target_table]
                        )
                    ),
                    edge.evidence == "observed_overlap",
                    edge.target_unique is False,
                    edge.text(),
                ),
            )

            def join_identity(edge: Relationship) -> tuple[tuple[str, str], ...]:
                return tuple(
                    sorted(
                        (p, q) if p < q else (q, p)
                        for left, right in edge.pairs
                        for p, q in (
                            (f"{edge.source_table}.{left}", f"{edge.target_table}.{right}"),
                        )
                    )
                )

            known = {join_identity(edge) for edge in edges}
            for route in candidates:
                identity = join_identity(route)
                if identity in known:
                    continue
                operands = (
                    {(route.source_table, left) for left, _ in route.pairs}
                    | {(route.target_table, right) for _, right in route.pairs}
                ) - columns
                columns.update(operands)
                edges = (*edges, route)
                if fits(route_limit):
                    known.add(identity)
                else:
                    edges = edges[:-1]
                    columns.difference_update(operands)

        rendered = schema() + notes
        route_evidence = [
            EvidenceItem(
                evidence_id=edge.text(),
                kind="repeat_target_overlap" if edge.target_unique is False else edge.evidence,
                table=edge.source_table,
                score=0,
            )
            for edge in edges
            if edge.text() not in base_edges
        ]
        return context.model_copy(
            update={
                "selected_tables": sorted(tables),
                "selected_columns": [f"{table}.{col}" for table, col in sorted(columns)],
                "joins": [edge.text() for edge in edges],
                "evidence": [*context.evidence, *route_evidence],
                "rendered_context": rendered,
                "estimated_tokens": estimate_tokens(rendered),
            }
        )

    def add_ranked_paths(
        self, context: SchemaContext, question: str, *, spare_tokens: int
    ) -> SchemaContext:
        """Use remaining space without dropping a bound table, field or relationship."""
        if spare_tokens <= 0:
            return context
        ranker = self.grounder
        terms = set(words(question))
        tables = {name: ranker.tables[name] for name in context.selected_tables}
        columns = set(context.selected_columns)
        selected = {
            (name, column.name)
            for name, table in tables.items()
            for column in table.columns
            if f"{name}.{column.name}" in columns
        }
        inventory = {edge.text(): edge for edge in (*ranker.edges, *self.sampled_routes)}
        original = tuple(inventory[line] for line in context.joins)

        def render(edges: tuple[Relationship, ...]) -> str:
            return render_warehouse_context(
                tables, selected, edges, compact=True, compact_names=True
            )

        notes = context.rendered_context.removeprefix(render(original))
        if notes == context.rendered_context:
            return context
        added: list[Relationship] = []
        represented: set[frozenset[str]] = set()
        for edge in self.rank_relationships(question):
            endpoints = frozenset((edge.source_table, edge.target_table))
            missing = endpoints - tables.keys()
            if (
                edge.text() in context.joins
                or endpoints in represented
                or len(missing) > 1
                or not all(terms & ranker.all_terms[name] for name in endpoints)
            ):
                continue
            if missing:
                owner = next(iter(missing))
                anchor = next(iter(endpoints - missing))
                if len(tables) >= len(context.selected_tables) + 2 or not terms & (
                    ranker.table_terms[owner] - ranker.table_terms[anchor]
                ):
                    continue
                tables[owner] = ranker.tables[owner]
            operands = {(edge.source_table, a) for a, _ in edge.pairs} | {
                (edge.target_table, b) for _, b in edge.pairs
            }
            operands -= selected
            selected.update(operands)
            proposed = render((*added, edge, *original)) + notes
            if estimate_tokens(proposed) > context.estimated_tokens + spare_tokens:
                selected.difference_update(operands)
                for name in missing:
                    del tables[name]
                continue
            added.append(edge)
            represented.add(endpoints)

        if not added:
            return context
        rendered = render((*added, *original)) + notes
        return context.model_copy(
            update={
                "selected_tables": sorted(tables),
                "selected_columns": [f"{table}.{col}" for table, col in sorted(selected)],
                "joins": [edge.text() for edge in (*added, *original)],
                "evidence": [
                    *context.evidence,
                    *(
                        EvidenceItem(
                            evidence_id=edge.text(),
                            kind="repeat_target_overlap"
                            if edge.target_unique is False
                            else edge.evidence,
                            table=edge.source_table,
                            score=0,
                        )
                        for edge in added
                    ),
                ],
                "rendered_context": rendered,
                "estimated_tokens": estimate_tokens(rendered),
            }
        )

    def rank_relationships(self, question: str) -> tuple[Relationship, ...]:
        """Put evidence connecting distinct question roles ahead of generic shared keys."""
        ranker = self.grounder
        terms = set(words(question))
        key_frequency = Counter(
            column.name.casefold() for table in self.catalog.tables for column in table.columns
        )
        weights = ranker.weights

        def weight(matches: set[str]) -> float:
            return sum(weights.get(term, 0.0) for term in sorted(matches))

        def priority(edge: Relationship) -> tuple[float, str]:
            left, right = edge.source_table, edge.target_table
            left_role = terms & ranker.all_terms[left]
            right_role = terms & ranker.all_terms[right]
            key_score = 0.0
            for source, target in edge.pairs:
                left_key = ranker.column_terms[left, source]
                right_key = ranker.column_terms[right, target]
                specificity = 4 / max(
                    key_frequency[source.casefold()], key_frequency[target.casefold()]
                )
                key_score += (
                    weight(terms & (left_key | right_key))
                    + specificity
                    + int(source.casefold() == target.casefold())
                )
            score = (
                weight(terms & (ranker.table_terms[left] | ranker.table_terms[right]))
                + weight(left_role | right_role)
                + weight(left_role ^ right_role) / 2
                + key_score / len(edge.pairs)
                + (3 if edge.evidence == "declared_fk" else edge.matched / max(1, edge.samples))
                + int(edge.target_unique is True)
            )
            sort_key = any(
                "sort" in ranker.column_terms[left, a] or "sort" in ranker.column_terms[right, b]
                for a, b in edge.pairs
            )
            return -(score - 5 * sort_key), edge.text()

        return tuple(sorted((*ranker.edges, *self.sampled_routes), key=priority))

    def bridge_for(
        self, question: str, selected: set[str]
    ) -> tuple[Relationship, Relationship] | None:
        """Find a supported two-edge bridge between distinct question roles."""
        ranker = self.grounder
        terms = set(words(question))
        anchors = {table: terms & ranker.all_terms[table] for table in selected}
        groups: dict[str, list[Relationship]] = defaultdict(list)
        existing = (*ranker.edges, *self.sampled_routes)
        connected = {
            frozenset((edge.source_table, edge.target_table))
            for edge in existing
            if edge.evidence == "declared_fk"
            or (edge.evidence == "profiled_candidate" and edge.target_unique is not False)
        }
        for edge in existing:
            if edge.source_table not in selected and anchors.get(edge.target_table):
                groups[edge.source_table].append(edge)
        scored: list[tuple[float, float, int, str, Relationship, Relationship]] = []
        for source, edges in groups.items():
            for left, right in combinations(edges, 2):
                lt, rt = left.target_table, right.target_table
                left_terms, right_terms = anchors[lt], anchors[rt]
                if (
                    not (left_terms - right_terms and right_terms - left_terms)
                    or frozenset((lt, rt)) in connected
                    or {a for a, _ in left.pairs} & {a for a, _ in right.pairs}
                ):
                    continue
                relevance = sum(ranker.weights[word] for word in sorted(left_terms | right_terms))
                unique = sum(edge.target_unique is True for edge in (left, right))
                weakest = min(
                    edge.matched / edge.samples if edge.samples else 1.0 for edge in (left, right)
                )
                scored.append((-relevance, -weakest, -unique, source, left, right))
        if not scored:
            return None
        scored.sort(key=lambda row: (*row[:4], row[4].text(), row[5].text()))
        head = scored[0]
        if any(row[:3] == head[:3] and row[3] != head[3] for row in scored[1:]):
            return None
        return head[4], head[5]
