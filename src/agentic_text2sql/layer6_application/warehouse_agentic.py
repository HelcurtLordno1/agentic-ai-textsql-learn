"""Multi-turn agentic MySQL orchestrator with FTS5 values, Steiner joins, EXPLAIN, and voting."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from sqlglot import exp
from sqlglot.errors import SqlglotError

from agentic_text2sql.adapters.llm.base import SQLTextLLM, call_sql_text, unload_provider_model
from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError
from agentic_text2sql.contracts.assessment import PromptRecord
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.planning import RouteIntent
from agentic_text2sql.contracts.retrieval import SchemaContext
from agentic_text2sql.contracts.sql import DirectStatus
from agentic_text2sql.contracts.validation import ErrorClass
from agentic_text2sql.exceptions import StructuredOutputError, Text2SQLError
from agentic_text2sql.layer1_reasoning.router import QueryRouter
from agentic_text2sql.layer2_grounding.context_packer import estimate_tokens
from agentic_text2sql.layer2_grounding.domain_router import (
    DomainRoutingDecision,
    profile_mysql_table_scales,
    route_question_domains,
)
from agentic_text2sql.layer2_grounding.value_index import CellValueIndex, ValueHit
from agentic_text2sql.layer2_grounding.warehouse_atlas import (
    WarehouseSemanticAtlas,
    backward_recall_missing_tables,
)
from agentic_text2sql.layer2_grounding.warehouse_cards import (
    adjacent_schema_tables,
    deduplicate_mirror_table_families,
    find_missing_concept_tables,
    rank_catalog_tables,
    render_focused_warehouse_schema,
    render_table_directory_cards,
    wants_historical,
)
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_ontology import steiner_join_subgraph
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    declared_relationships,
)
from agentic_text2sql.layer3_generation.a1_prompt import enforce_prompt_budget
from agentic_text2sql.layer3_generation.candidate_ensemble import (
    DIVERSE_GENERATION_STRATEGIES,
    ExecutedCandidate,
    build_pairwise_prompt,
    build_tiebreak_prompt,
    distinct_non_empty_clusters,
    extract_sql_candidate,
    make_executed_candidate,
    parse_exploration_response,
    parse_pairwise_winner,
    parse_tiebreak_choice,
    select_majority_candidate,
)
from agentic_text2sql.layer4_validation.execution_sanity import analyze_execution_sanity
from agentic_text2sql.layer4_validation.explain_guard import (
    check_mysql_explain,
    verify_full_execution_safety,
)
from agentic_text2sql.layer4_validation.mysql_auto_healer import auto_heal_mysql_sql
from agentic_text2sql.layer4_validation.mysql_binding import check_mysql_bindings
from agentic_text2sql.layer4_validation.mysql_policy import MySQLSafetyPolicy, parse_mysql_read
from agentic_text2sql.layer4_validation.mysql_result_contract import (
    check_group_grain,
    compile_explicit_grain,
)
from agentic_text2sql.layer4_validation.warehouse_grain import composite_key_warnings
from agentic_text2sql.layer4_validation.warehouse_intent_shadow import (
    IntentChecks,
    inspect_candidate_intent,
    question_checks,
)
from agentic_text2sql.layer6_application.cte_debugger import debug_cte_pipeline
from agentic_text2sql.layer6_application.db_prober import (
    components_connected_with_hints,
    diagnose_empty_mysql_query,
    diagnose_null_columns_mysql,
    discover_bridge_tables_via_overlap,
    probe_mysql_join_overlaps,
    probe_mysql_literals,
    profile_mysql_table_semantics,
    resolve_mysql_named_values,
    run_mysql_probe,
    sample_mysql_tables,
)
from agentic_text2sql.settings import Settings
from agentic_text2sql.workflow.budgets import RequestBudget, request_scope

if TYPE_CHECKING:
    from agentic_text2sql.layer6_application.warehouse_service import (
        WarehouseAttempt,
        WarehouseRun,
    )

_AGENTIC_REPAIRABLE = {
    ErrorClass.AGGREGATION_ERROR,
    ErrorClass.AMBIGUOUS_COLUMN,
    ErrorClass.DIALECT_ERROR,
    ErrorClass.RESULT_LIMIT,
    ErrorClass.RESULT_SHAPE_MISMATCH,
    ErrorClass.SYNTAX_ERROR,
    ErrorClass.TIMEOUT,
    ErrorClass.TYPE_OR_FUNCTION_ERROR,
    ErrorClass.UNKNOWN_COLUMN,
    ErrorClass.UNKNOWN_TABLE,
}


_SAFE_REPAIRABLE_POLICY_SNIPPETS = (
    "SQL comments are forbidden",
    "Unresolved or side-effectful MySQL function",
)


def _format_mysql_error_feedback(exc: MySQLQueryError) -> str:
    """Build actionable, cell-free MySQL diagnostic feedback using sanitized identifier metadata."""
    if exc.category in {ErrorClass.TIMEOUT, ErrorClass.RESULT_LIMIT}:
        return (
            "Query timed out or exceeded byte budget; simplify joins, "
            f"pre-aggregate CTEs before joining, or remove Cartesian paths. ({exc})"
        )
    ident = exc.identifier
    if exc.code == 1054 and ident:
        return (
            f"{exc}: Unknown column `{ident}`. Verify exact column ownership in the schema "
            "and check CTE output aliases."
        )
    if exc.code == 1055:
        if ident:
            return (
                f"{exc}: ONLY_FULL_GROUP_BY violation on `{ident}`. Add `{ident}` to GROUP BY "
                "or wrap it in an aggregate (MAX/MIN/ANY_VALUE)."
            )
        return (
            f"{exc}: ONLY_FULL_GROUP_BY violation. Every non-aggregated SELECT/ORDER BY column "
            "must appear in GROUP BY or be wrapped in MAX/MIN/ANY_VALUE."
        )
    if exc.code == 1052 and ident:
        return f"{exc}: Ambiguous column `{ident}`. Qualify it with its table/CTE alias."
    if exc.code == 1146 and ident:
        return f"{exc}: Table `{ident}` does not exist in this catalog."
    if exc.code == 1064:
        hint = (
            "Check MySQL 8 syntax: use `GROUP BY a, b WITH ROLLUP` (never `GROUP BY ROLLUP(...)`), "
            "backtick reserved aliases like `rank`, and avoid dialect extensions."
        )
        if ident:
            return f"{exc}: MySQL 8 syntax error {ident}. {hint}"
        return f"{exc}: {hint}"
    if exc.code in {1111, 1140}:
        return (
            f"{exc}: Invalid GROUP BY / aggregate usage. Move ungrouped columns into GROUP BY, "
            "use a subquery before aggregating, or wrap non-key expressions in MAX/MIN."
        )
    if exc.code in {1235, 3593}:
        return (
            f"{exc}: Unsupported MySQL 8 clause/window construct (e.g. LIMIT inside subquery/IN "
            "or unsupported window frame). Rewrite as a JOIN against a derived table/CTE."
        )
    if exc.code == 1250:
        return (
            f"{exc}: Table alias out of scope inside ORDER BY of UNION. Wrap the UNION in a "
            "derived subquery and reference outer aliases instead of table.col."
        )
    if exc.code == 1305 and ident:
        return f"{exc}: Function `{ident}` is not available in MySQL 8; use standard MySQL 8 SQL."
    return str(exc)


def _is_repairable_failure(error_class: ErrorClass | None, feedback: str | None) -> bool:
    if error_class in _AGENTIC_REPAIRABLE:
        return True
    if error_class is ErrorClass.POLICY_VIOLATION and feedback:
        return any(snippet in feedback for snippet in _SAFE_REPAIRABLE_POLICY_SNIPPETS)
    return False


def _append_step_trace(path: Path | None, record: dict[str, object]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()


def _save_best_so_far(path: Path | None, winner: ExecutedCandidate) -> None:
    if path is None:
        return
    best_path = path.with_name("best_so_far.json")
    tmp_path = best_path.with_suffix(".json.tmp")
    payload = {
        "candidate_index": winner.index,
        "sql": winner.sql,
        "fingerprint": winner.fingerprint,
        "columns": winner.preview.columns,
        "row_count_preview": len(winner.preview.rows),
        "truncated": winner.preview.truncated,
        "sanity_clean": winner.is_clean,
        "sanity_summary": winner.sanity.summary,
    }
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(best_path)


def _compute_verified_join_ratio(
    tree: exp.Query,
    catalog: CatalogSnapshot,
    relationships: tuple[Relationship, ...],
) -> float:
    """Measure the fraction of SQL equi-join table pairs backed by verified FK/evidence/Atlas."""
    by_name = {t.name.casefold(): t.name for t in catalog.tables}
    alias_map: dict[str, str] = {}
    for tbl in tree.find_all(exp.Table):
        tlow = tbl.name.casefold()
        if tlow in by_name:
            alias_map[tbl.alias_or_name.casefold()] = tlow

    known_pairs: set[frozenset[str]] = set()
    for rel in (*declared_relationships(catalog), *relationships):
        known_pairs.add(frozenset({rel.source_table.casefold(), rel.target_table.casefold()}))

    join_pairs: set[frozenset[str]] = set()
    for join in tree.find_all(exp.Join):
        on_expr = join.args.get("on")
        if on_expr is None:
            continue
        for eq in on_expr.find_all(exp.EQ):
            left, right = eq.this, eq.expression
            if (
                isinstance(left, exp.Column)
                and isinstance(right, exp.Column)
                and left.table
                and right.table
            ):
                lt = alias_map.get(left.table.casefold())
                rt = alias_map.get(right.table.casefold())
                if lt and rt and lt != rt:
                    join_pairs.add(frozenset({lt, rt}))

    if not join_pairs:
        return 1.0
    matched = sum(1 for pair in join_pairs if pair in known_pairs)
    return matched / len(join_pairs)


def _stage_output_cap(
    base_cap: int,
    *,
    error_class: ErrorClass | None = None,
    variant: int | None = None,
) -> int:
    """Bound output tokens per stage to prevent verbose drift and ReadTimeout on local 14B."""
    if error_class in {
        ErrorClass.SYNTAX_ERROR,
        ErrorClass.UNKNOWN_COLUMN,
        ErrorClass.AMBIGUOUS_COLUMN,
        ErrorClass.AGGREGATION_ERROR,
        ErrorClass.UNKNOWN_TABLE,
    }:
        return min(768, base_cap)
    if variant == 2:
        return min(896, base_cap)
    return base_cap


class WarehouseAgenticService:
    """Anytime multi-turn warehouse SQL synthesis with KV-cache reuse and execution selection."""

    def __init__(
        self,
        provider: SQLTextLLM,
        settings: Settings,
        client: MySQLClient,
        catalog: CatalogSnapshot,
        *,
        evidence: WarehouseEvidence | None = None,
        value_index: CellValueIndex | None = None,
        atlas: WarehouseSemanticAtlas | None = None,
        step_trace_path: Path | None = None,
    ) -> None:
        if catalog.dialect != "mysql" or client.target.schema != catalog.db_id:
            raise ValueError("The runtime requires the matching native MySQL catalog")
        if evidence is not None:
            evidence.validate_catalog(catalog, evidence.snapshot_id)
        self.provider = provider
        self.settings = settings
        self.client = client
        self.catalog = catalog
        self.evidence = evidence
        self.value_index = value_index or self._load_value_index(settings, catalog)
        self.atlas = atlas or self._load_atlas(settings, catalog)
        self.step_trace_path = step_trace_path or settings.agentic_step_trace_path
        self.policy = MySQLSafetyPolicy()

    @staticmethod
    def _load_atlas(settings: Settings, catalog: CatalogSnapshot) -> WarehouseSemanticAtlas | None:
        path = settings.agentic_atlas_path
        if path is None or not path.is_file():
            return None
        try:
            return WarehouseSemanticAtlas.load(path, catalog)
        except (ValueError, OSError):
            return None

    def _all_relationships(self) -> tuple[Relationship, ...]:
        rels: list[Relationship] = []
        if self.evidence is not None:
            rels.extend(self.evidence.relationships)
        if self.atlas is not None:
            rels.extend(self.atlas.to_relationships())
        return tuple(rels)

    def _merged_evidence(self) -> WarehouseEvidence | None:
        if self.atlas is None:
            return self.evidence
        atlas_rels = self.atlas.to_relationships()
        if not atlas_rels:
            return self.evidence
        if self.evidence is None:
            return WarehouseEvidence(
                catalog_hash=self.catalog.catalog_hash,
                snapshot_id="atlas",
                domains=(),
                relationships=atlas_rels,
                relation_probes=0,
                value_probes=0,
                failed_probes=0,
            )
        return self.evidence.model_copy(
            update={"relationships": (*self.evidence.relationships, *atlas_rels)}
        )

    @staticmethod
    def _load_value_index(settings: Settings, catalog: CatalogSnapshot) -> CellValueIndex | None:
        path = settings.agentic_value_index_path
        if path is None or not path.is_file():
            return None
        try:
            return CellValueIndex(path, catalog)
        except ValueError:
            return None

    def _call_model(
        self,
        budget: RequestBudget,
        stage: str,
        prompt: str,
        prompts_log: dict[str, PromptRecord],
        *,
        output_tokens: int,
        temperature: float = 0.0,
        seed: int | None = None,
    ) -> str:
        tokens = enforce_prompt_budget(prompt, self.settings.agentic_input_token_budget)
        prompts_log[stage] = PromptRecord(
            sha256=hashlib.sha256(prompt.encode()).hexdigest(),
            estimated_tokens=tokens,
            rendered_prompt=prompt[:12000],
            output_token_cap=output_tokens,
        )
        t0 = time.monotonic()
        with request_scope(budget, stage, output_tokens):
            if not getattr(self.provider, "uses_request_budget", False):
                budget.consume(stage)
            response = call_sql_text(
                self.provider,
                prompt=prompt,
                model=self.settings.ollama_model,
                think=False,
                temperature=temperature,
                seed=seed,
                keep_alive=self.settings.agentic_keep_alive,
            )
        _append_step_trace(
            self.step_trace_path,
            {
                "event": "llm_call",
                "stage": stage,
                "prompt_tokens_est": tokens,
                "output_tokens_cap": output_tokens,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                "remaining_s": round(budget.remaining_seconds, 1),
            },
        )
        return response

    def _explore_and_probe(
        self,
        question: str,
        value_hits: tuple[ValueHit, ...],
        domain_decision: DomainRoutingDecision,
        scale_tags: dict[str, str],
        budget: RequestBudget,
        prompts_log: dict[str, PromptRecord],
    ) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
        """Stage 1: Select tables inside routed domains, then enrich bridges, joins, and samples."""
        value_notes = [hit.format_note() for hit in value_hits[:6]]
        priority_tables = tuple(dict.fromkeys(hit.table for hit in value_hits[:6]))
        cluster_map = domain_decision.render_compact_domains(allow_hist=wants_historical(question))
        overhead = estimate_tokens(cluster_map + "\n".join(value_notes)) + 300
        cards_budget = min(720, max(320, self.settings.agentic_input_token_budget - overhead))
        allowed_set = (
            set(domain_decision.candidate_tables)
            if domain_decision.pruned_table_count > 0
            else None
        )
        cards = render_table_directory_cards(
            self.catalog,
            question,
            evidence=self.evidence,
            priority_tables=priority_tables,
            allowed_tables=allowed_set,
            scale_tags=scale_tags,
            token_budget=cards_budget,
        )
        known_tables = {t.name.casefold(): t.name for t in self.catalog.tables}
        all_edges = tuple(declared_relationships(self.catalog)) + (
            self.evidence.relationships if self.evidence is not None else ()
        )
        selected: list[str] = list(priority_tables[:4])
        probe_notes: list[str] = list(value_notes)
        verified_value_joins: list[str] = []

        for round_idx in range(self.settings.agentic_probe_rounds):
            if not budget.has_time_for_branch(self.settings.agentic_soft_deadline_reserve_seconds):
                break
            if round_idx == 0:
                prompt = (
                    "Inspect these domain-routed MySQL 8 warehouse tables to answer the question.\n"
                    "1. Choose 2 to 7 tables from routed_domains / directory_cards covering all "
                    "entities, filters, join bridges, and requested output attributes.\n"
                    "2. Optionally write 1 to 2 short read-only SELECT probes (LIMIT 15), ONE "
                    "query per PROBE: line (sample rows of chosen tables will be fetched "
                    "automatically).\n"
                    "Reply ONLY with:\n"
                    "TABLES: t1, t2, ...\n"
                    "PROBE: SELECT ... (optional)\n"
                    "Or reply INSUFFICIENT_EVIDENCE only if no table can possibly answer.\n"
                    + json.dumps(
                        {
                            "question": question,
                            "observed_values": value_notes,
                            "routed_domains": cluster_map,
                            "directory_cards": cards,
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                probe_schema_budget = max(
                    380,
                    self.settings.agentic_input_token_budget - estimate_tokens(question) - 340,
                )
                _, focused = render_focused_warehouse_schema(
                    self.catalog,
                    tuple(selected),
                    question,
                    evidence=self.evidence,
                    probed_notes=tuple(probe_notes),
                    scale_tags=scale_tags,
                    include_rendered_edges=False,
                    token_budget=probe_schema_budget,
                )
                prompt = (
                    "Review selected schema, sample rows, and probe/join notes.\n"
                    "A prior probe failed or selected tables have disconnected join paths.\n"
                    "Add any missing tables (for filters, joins, or requested output columns) "
                    "and probe keys if needed, replying TABLES: ... and optional PROBE: ...\n"
                    "If the schema already covers all joins and requested columns, reply: "
                    "TABLES: READY\n"
                    f"Question:\n{question}\n\n"
                    f"Schema & Notes:\n{focused}"
                )
                with_clusters = f"{prompt}\n\nRouted domains:\n{cluster_map}"
                if estimate_tokens(with_clusters) <= self.settings.agentic_input_token_budget:
                    prompt = with_clusters
            try:
                raw = self._call_model(
                    budget,
                    f"probe_{round_idx}" if round_idx else "probe",
                    prompt,
                    prompts_log,
                    output_tokens=min(384, self.settings.agentic_output_token_budget),
                    temperature=0.0,
                )
            except (ValueError, Text2SQLError) as exc:
                _append_step_trace(
                    self.step_trace_path,
                    {"event": "probe_error", "round": round_idx, "error": str(exc)},
                )
                break
            plan = parse_exploration_response(raw)
            if plan.insufficient_evidence and not selected:
                return (), (), True
            for name in plan.tables:
                if name.upper() == "READY":
                    continue
                canonical = known_tables.get(name.casefold())
                if canonical and canonical not in selected:
                    selected.append(canonical)
            if not plan.probes and round_idx > 0:
                break
            for probe_sql in plan.probes:
                outcome = run_mysql_probe(self.client, self.catalog, probe_sql)
                # Keep only non-empty successful probe results so bad probes never poison draft.
                if outcome.ok and outcome.rows:
                    probe_notes.append(outcome.format_compact())
                _append_step_trace(
                    self.step_trace_path,
                    {
                        "event": "db_probe",
                        "sql": probe_sql,
                        "ok": outcome.ok,
                        "rows": len(outcome.rows),
                    },
                )
            if not selected and round_idx == 0:
                selected = [
                    t.name
                    for t in rank_catalog_tables(
                        self.catalog,
                        question,
                        evidence=self.evidence,
                        priority_tables=priority_tables,
                    )[:5]
                ]
            if round_idx == 0:
                # Deterministically enrich missing attribute tables, 1-hop bridges, and samples.
                for extra in find_missing_concept_tables(
                    self.catalog, set(selected), question, evidence=self.evidence, limit=2
                ):
                    if extra not in selected:
                        selected.append(extra)
                # Drop redundant mirror table families (e.g., fac_* + fclt_*) before Steiner.
                selected = list(
                    deduplicate_mirror_table_families(
                        self.catalog, tuple(selected), question, evidence=self.evidence
                    )
                )
                prelim_steiner = steiner_join_subgraph(
                    self.catalog,
                    tuple(selected[:8]),
                    question,
                    evidence=self.evidence,
                    max_bridges=2,
                )
                selected = list(prelim_steiner.tables[:9])
                value_join_hints = probe_mysql_join_overlaps(
                    self.client,
                    self.catalog,
                    tuple(selected[:8]),
                    prelim_steiner.edges,
                    value_hits=value_hits,
                )
                bridge_tables: tuple[str, ...] = ()
                bridge_join_hints: tuple[str, ...] = ()
                # Only search for extra overlap bridges if direct value joins did NOT already
                # connect all selected components, and strictly respect Stage 0 domain isolation.
                if not components_connected_with_hints(
                    tuple(selected[:8]), prelim_steiner.edges, value_join_hints
                ):
                    bridge_tables, bridge_join_hints = discover_bridge_tables_via_overlap(
                        self.client,
                        self.catalog,
                        tuple(selected[:8]),
                        prelim_steiner.edges,
                        all_edges,
                        value_hits=value_hits,
                        allowed_bridges=allowed_set,
                    )
                if bridge_tables:
                    for b in bridge_tables:
                        if b not in selected:
                            selected.append(b)
                    prelim_steiner = steiner_join_subgraph(
                        self.catalog,
                        tuple(selected[:8]),
                        question,
                        evidence=self.evidence,
                        max_bridges=2,
                    )
                    selected = list(prelim_steiner.tables[:9])
                all_value_joins = tuple(dict.fromkeys([*bridge_join_hints, *value_join_hints]))[:4]
                for hint in all_value_joins:
                    if hint not in verified_value_joins:
                        verified_value_joins.append(hint)
                probed_tables = {
                    known_tables[m.casefold()]
                    for note in probe_notes
                    if note.startswith("PROBE ") and "ERROR:" not in note
                    for m in re.findall(r"(?i)\bFROM\s+`?([A-Za-z_][A-Za-z0-9_]*)`?", note)
                    if m.casefold() in known_tables
                }
                unsampled_tables = tuple(t for t in selected[:8] if t not in probed_tables)
                sample_notes = sample_mysql_tables(
                    self.client,
                    self.catalog,
                    unsampled_tables,
                    question=question,
                    value_hits=value_hits,
                )
                probe_notes = list(dict.fromkeys([*all_value_joins, *probe_notes, *sample_notes]))
                _append_step_trace(
                    self.step_trace_path,
                    {
                        "event": "auto_grounding",
                        "tables": selected,
                        "steiner_edges": len(prelim_steiner.edges),
                        "promoted_bridges": list(bridge_tables),
                        "value_join_hints": list(all_value_joins),
                        "samples": len(sample_notes),
                    },
                )
                # Skip a costly second LLM exploration call once tables & joins are grounded.
                has_join_path = (
                    len(selected) <= 1 or bool(prelim_steiner.edges) or bool(all_value_joins)
                )
                if has_join_path:
                    break

        if not selected:
            selected = [
                t.name
                for t in rank_catalog_tables(
                    self.catalog,
                    question,
                    evidence=self.evidence,
                    priority_tables=priority_tables,
                )[:6]
            ]
        # Bidirectional RSL-SQL/LinkAlign concept-coverage check: pull missing populated tables.
        recalled_tables, recall_notes = backward_recall_missing_tables(
            self.catalog,
            question,
            tuple(selected),
            atlas=self.atlas,
            allowed_tables=allowed_set,
            max_add=2,
        )
        if recalled_tables:
            selected = list(dict.fromkeys([*selected, *recalled_tables]))
            probe_notes.extend(recall_notes)

        merged_evidence = self._merged_evidence()
        # Connect final selected tables through minimum-cost Steiner join paths + value overlaps.
        steiner = steiner_join_subgraph(
            self.catalog,
            tuple(selected[:8]),
            question,
            evidence=merged_evidence,
            max_bridges=2,
        )
        final_tables = steiner.tables[:9]
        join_hints = steiner.render_join_hints()
        extra_overlaps: tuple[str, ...] = ()
        if not components_connected_with_hints(
            final_tables[:8], steiner.edges, tuple(verified_value_joins)
        ):
            extra_overlaps = probe_mysql_join_overlaps(
                self.client,
                self.catalog,
                final_tables[:8],
                steiner.edges,
                value_hits=value_hits,
            )
        semantic_notes = (
            self.atlas.render_table_semantic_hints(final_tables[:6], question)
            if self.atlas is not None
            else profile_mysql_table_semantics(
                self.client,
                self.catalog,
                final_tables[:6],
                question=question,
            )
        )
        combined_notes = tuple(
            dict.fromkeys(
                [*join_hints, *verified_value_joins, *semantic_notes, *extra_overlaps, *probe_notes]
            )
        )[:18]
        return final_tables, combined_notes, False

    @staticmethod
    def _build_static_prompt_prefix(question: str, focused_schema: str) -> str:
        # Keep the static schema prefix byte-identical across draft & repair for KV-cache reuse.
        return (
            "Write one read-only MySQL 8 query answering the question using ONLY the schema.\n"
            "Honor exact requested output columns (no unrequested _key/_id or ranking helper "
            "columns), entity grain, JOIN cardinality/verified join hints, NULLs, dates, "
            "and explicit ASC/DESC ordering.\n"
            "In MySQL 8 use `GROUP BY a, b WITH ROLLUP` (NEVER `GROUP BY ROLLUP(...)`), backtick "
            "reserved aliases like `rank`, and use CONCAT/CONCAT_WS (NEVER ||) for strings.\n"
            "Verify every qualified column `alias.COLUMN` exists in that exact table's column "
            "list above before writing SQL, using exact literal string/code values observed in "
            "the schema / SAMPLE / PROBE notes. Never invent custom functions (e.g. VALUE_HIT) "
            "and NEVER include SQL comments (-- or /* */) inside the SQL block.\n\n"
            f"Question:\n{question}\n\n"
            f"Schema & Verified Notes:\n{focused_schema}\n\n"
        )

    def _build_generation_prompt(
        self,
        question: str,
        focused_schema: str,
        *,
        variant: int,
    ) -> str:
        _, strategy_text = DIVERSE_GENERATION_STRATEGIES[
            variant % len(DIVERSE_GENERATION_STRATEGIES)
        ]
        return (
            f"{self._build_static_prompt_prefix(question, focused_schema)}"
            f"{strategy_text}\n"
            "Return one ```sql ... ``` block."
        )

    def _evaluate_and_repair_candidate(
        self,
        *,
        cand_idx: int,
        initial_sql: str,
        question: str,
        focused_schema: str,
        selected_tables: tuple[str, ...],
        probe_notes: tuple[str, ...],
        scale_tags: dict[str, str],
        budget: RequestBudget,
        prompts_log: dict[str, PromptRecord],
        attempts_log: list[WarehouseAttempt],
        intent_checks: IntentChecks | None = None,
    ) -> tuple[ExecutedCandidate | None, ErrorClass | None, str | None]:
        from agentic_text2sql.layer6_application.warehouse_service import (
            WarehouseAnswer,
            WarehouseAttempt,
        )

        sql_text = initial_sql
        failed_drafts: set[str] = set()
        last_err: ErrorClass | None = None
        last_msg: str | None = None
        best_fallback: ExecutedCandidate | None = None
        relationships = self._all_relationships()
        known_tables = {t.name.casefold(): t.name for t in self.catalog.tables}

        max_steps = 3
        for repair_step in range(max_steps):
            stage: Literal["draft", "repair"] = "draft" if repair_step == 0 else "repair"
            heal = auto_heal_mysql_sql(sql_text, self.catalog)
            if heal.healed:
                sql_text = heal.sql
                _append_step_trace(
                    self.step_trace_path,
                    {
                        "event": "sql_auto_healed",
                        "candidate": cand_idx,
                        "step": repair_step,
                        "actions": list(heal.actions),
                    },
                )
            answer = WarehouseAnswer(status="answer", sql=sql_text)
            attempt = WarehouseAttempt(stage=stage, response=answer)
            attempts_log.append(attempt)

            decision = self.policy.evaluate(sql_text, self.catalog)
            attempt.error_class = decision.error_class
            attempt.feedback = decision.safe_message

            if decision.allowed and decision.normalized_sql is not None:
                sql = decision.normalized_sql
                try:
                    tree = parse_mysql_read(sql)
                except (ValueError, PermissionError, SqlglotError) as exc:
                    attempt.error_class = ErrorClass.SYNTAX_ERROR
                    attempt.feedback = str(exc)
                    tree = None

                if tree is not None:
                    full_join = any(join.side == "FULL" for join in tree.find_all(exp.Join))
                    binding = () if full_join else check_mysql_bindings(tree, self.catalog)
                    grain = (
                        check_group_grain(question, tree) if not binding and not full_join else None
                    )
                    if grain is not None and (compiled := compile_explicit_grain(tree, grain)):
                        compiled_decision = self.policy.evaluate(compiled, self.catalog)
                        if compiled_decision.allowed:
                            sql, grain = compiled, None
                    attempt.warnings = composite_key_warnings(tree, self.catalog)
                    if full_join:
                        attempt.error_class = ErrorClass.DIALECT_ERROR
                        attempt.feedback = (
                            "FULL OUTER JOIN is unavailable in MySQL 8. Use LEFT JOIN plus "
                            "UNION ALL for unmatched right rows."
                        )
                    elif binding:
                        attempt.error_class = ErrorClass.UNKNOWN_COLUMN
                        attempt.missing_identifier = binding[0].identifier
                        attempt.feedback = " ".join(issue.message for issue in binding)
                    else:
                        explain_blocked = False
                        if self.settings.agentic_use_explain_guard:
                            exp_report = check_mysql_explain(self.client, sql)
                            if not exp_report.safe and exp_report.warning:
                                attempt.error_class = ErrorClass.TIMEOUT
                                attempt.feedback = exp_report.warning
                                explain_blocked = True
                                _append_step_trace(
                                    self.step_trace_path,
                                    {
                                        "event": "explain_blocked",
                                        "candidate": cand_idx,
                                        "estimated_work": exp_report.estimated_work,
                                        "warning": exp_report.warning,
                                    },
                                )
                        if not explain_blocked:
                            preview = None
                            try:
                                budget.check()
                                preview = self.client.preview(
                                    sql,
                                    timeout_seconds=min(15, max(2.0, budget.remaining_seconds)),
                                )
                            except MySQLQueryError as exc:
                                # Zero-LLM post-error AST heal for 1052/1054/1055/1064/1235.
                                post_heal = (
                                    auto_heal_mysql_sql(
                                        sql,
                                        self.catalog,
                                        error_code=exc.code,
                                        error_identifier=exc.identifier,
                                    )
                                    if exc.code in {1052, 1054, 1055, 1064, 1235}
                                    else None
                                )
                                if post_heal is not None and post_heal.healed:
                                    healed_dec = self.policy.evaluate(post_heal.sql, self.catalog)
                                    if healed_dec.allowed and healed_dec.normalized_sql is not None:
                                        _append_step_trace(
                                            self.step_trace_path,
                                            {
                                                "event": "sql_post_error_healed",
                                                "candidate": cand_idx,
                                                "step": repair_step,
                                                "mysql_code": exc.code,
                                                "actions": list(post_heal.actions),
                                            },
                                        )
                                        try:
                                            sql = healed_dec.normalized_sql
                                            tree = parse_mysql_read(sql)
                                            preview = self.client.preview(
                                                sql,
                                                timeout_seconds=min(
                                                    15, max(2.0, budget.remaining_seconds)
                                                ),
                                            )
                                        except (MySQLQueryError, ValueError, SqlglotError) as exc2:
                                            if isinstance(exc2, MySQLQueryError):
                                                exc = exc2
                                            preview = None
                                if preview is None:
                                    attempt.error_class = exc.category
                                    attempt.mysql_code = exc.code
                                    attempt.missing_identifier = exc.identifier
                                    attempt.feedback = _format_mysql_error_feedback(exc)
                            except Text2SQLError:
                                attempt.error_class = ErrorClass.TIMEOUT
                                attempt.feedback = "Invocation deadline exhausted"

                            if preview is not None:
                                full_exec_ok = True
                                full_exec_warn: str | None = None
                                touches_fact = any(
                                    "[FACT" in scale_tags.get(t.name.casefold(), "")
                                    for t in tree.find_all(exp.Table)
                                )
                                if (
                                    self.settings.agentic_use_explain_guard
                                    and (preview.truncated or touches_fact)
                                    and tree.args.get("limit") is None
                                    and budget.remaining_seconds > 12.0
                                ):
                                    full_exec_ok, full_exec_warn = verify_full_execution_safety(
                                        self.client,
                                        sql,
                                        timeout_seconds=min(
                                            8.0, max(2.0, budget.remaining_seconds)
                                        ),
                                    )
                                sanity = analyze_execution_sanity(
                                    sql,
                                    preview,
                                    self.catalog,
                                    dialect="mysql",
                                    relationships=relationships,
                                    question=question,
                                )
                                v_join_ratio = _compute_verified_join_ratio(
                                    tree, self.catalog, relationships
                                )
                                candidate = make_executed_candidate(
                                    cand_idx,
                                    sql,
                                    preview,
                                    sanity,
                                    dialect="mysql",
                                    warnings=tuple(attempt.warnings),
                                    full_exec_verified=full_exec_ok,
                                    verified_join_ratio=v_join_ratio,
                                )
                                _append_step_trace(
                                    self.step_trace_path,
                                    {
                                        "event": "candidate_executed",
                                        "candidate": cand_idx,
                                        "repair_step": repair_step,
                                        "rows": len(preview.rows),
                                        "cols": preview.columns,
                                        "clean": candidate.is_clean,
                                        "full_exec_verified": full_exec_ok,
                                        "verified_join_ratio": round(v_join_ratio, 2),
                                        "sanity": sanity.summary,
                                    },
                                )
                                if intent_checks is not None:
                                    observations = inspect_candidate_intent(
                                        tree, self.catalog, intent_checks, relationships
                                    )
                                    _append_step_trace(
                                        self.step_trace_path,
                                        {
                                            "event": "candidate_intent_shadow",
                                            "candidate": cand_idx,
                                            "repair_step": repair_step,
                                            "sql": sql,
                                            "observations": [asdict(item) for item in observations],
                                        },
                                    )
                                if full_exec_ok and not sanity.has_issues and grain is None:
                                    return candidate, None, None
                                if (
                                    best_fallback is None
                                    or candidate.penalty < best_fallback.penalty
                                ):
                                    best_fallback = candidate
                                if repair_step == max_steps - 1 or not budget.has_time_for_branch(
                                    self.settings.agentic_soft_deadline_reserve_seconds
                                ):
                                    return best_fallback, None, None
                                attempt.error_class = (
                                    ErrorClass.TIMEOUT
                                    if not full_exec_ok
                                    else ErrorClass.RESULT_SHAPE_MISMATCH
                                )
                                parts = []
                                if full_exec_warn:
                                    parts.append(full_exec_warn)
                                if grain is not None:
                                    parts.append(grain.message)
                                if sanity.has_issues:
                                    parts.append(sanity.summary)
                                    diag_notes: list[str] = []
                                    if sanity.is_empty:
                                        diag_notes.extend(
                                            diagnose_empty_mysql_query(
                                                self.client, self.catalog, sql
                                            )
                                        )
                                        diag_notes.extend(
                                            debug_cte_pipeline(
                                                self.client,
                                                self.catalog,
                                                sql,
                                                timeout_seconds=2.0,
                                            )
                                        )
                                    if sanity.has_all_zero_aggregate:
                                        null_cols = tuple(
                                            m.group(1)
                                            for f in sanity.findings
                                            if f.code == "SUSPICIOUS_ALL_ZERO_COLUMN"
                                            if (m := re.search(r"`([^`]+)`", f.message))
                                        )
                                        diag_notes.extend(
                                            diagnose_null_columns_mysql(
                                                self.client,
                                                self.catalog,
                                                sql,
                                                null_cols,
                                                selected_tables,
                                            )
                                        )
                                    if diag_notes:
                                        parts.extend(dict.fromkeys(diag_notes))
                                        _append_step_trace(
                                            self.step_trace_path,
                                            {
                                                "event": "repair_diagnostics",
                                                "candidate": cand_idx,
                                                "repair_step": repair_step,
                                                "notes": list(dict.fromkeys(diag_notes)),
                                            },
                                        )
                                    parts.append(
                                        f"Preview cols={preview.columns}, "
                                        f"sample_rows={preview.rows[:3]}"
                                    )
                                attempt.feedback = " ".join(parts)

            last_err = attempt.error_class
            last_msg = attempt.feedback
            failed_drafts.add(sql_text.strip())
            if repair_step == max_steps - 1 or not _is_repairable_failure(
                attempt.error_class, attempt.feedback
            ):
                break
            if not budget.has_time_for_branch(self.settings.agentic_soft_deadline_reserve_seconds):
                break

            # Keep EVERY table referenced in the failed SQL + verified join hints/samples in repair.
            sql_tables = [
                known_tables[m.casefold()]
                for m in re.findall(r"(?i)\b(?:FROM|JOIN)\s+`?([A-Za-z_][A-Za-z0-9_]*)`?", sql_text)
                if m.casefold() in known_tables
            ]
            repair_tables = tuple(dict.fromkeys([*selected_tables, *sql_tables]))[:9]
            failure_text = (
                f"Error: {attempt.error_class.value if attempt.error_class else 'ERROR'}\n"
                f"Feedback: {attempt.feedback or ''}\n"
                f"Failed SQL:\n{sql_text}"
            )
            # Reuse exact static draft prefix when repair tables match so Ollama hits KV cache.
            cached_repair_prompt = (
                f"{self._build_static_prompt_prefix(question, focused_schema)}"
                "Repair the failed SQL below using ONLY the schema and verified notes above. "
                "Address EVERY item in Feedback directly and keep pure executable SQL with NO "
                "SQL comments.\n"
                f"{failure_text}\n\n"
                "Return one ```sql ... ``` block."
            )
            if (
                set(repair_tables) <= set(selected_tables)
                and estimate_tokens(cached_repair_prompt)
                <= self.settings.agentic_input_token_budget
            ):
                repair_prompt = cached_repair_prompt
            else:
                repair_schema_budget = max(
                    360,
                    self.settings.agentic_input_token_budget
                    - estimate_tokens(question)
                    - estimate_tokens(failure_text)
                    - 260,
                )
                has_steiner_hints = any(
                    note.startswith(
                        ("[FK ", "[JOIN ", "[M:N ", "[PARTIAL OVERLAP ", "[VERIFIED VALUE JOIN ")
                    )
                    for note in probe_notes
                )
                _, repair_schema = render_focused_warehouse_schema(
                    self.catalog,
                    repair_tables,
                    question,
                    evidence=self.evidence,
                    probed_notes=probe_notes,
                    scale_tags=scale_tags,
                    include_rendered_edges=not has_steiner_hints,
                    token_budget=repair_schema_budget,
                )
                repair_prompt = (
                    "Fix the MySQL 8 query using ONLY the schema and verified join/sample notes.\n"
                    "Follow [VERIFIED VALUE JOIN ...] and [JOIN N:1 SAFE ...] hints exactly, use "
                    "exact observed literals for WHERE filters, and NEVER include SQL comments "
                    "(-- or /* */) or invented functions.\n\n"
                    f"Question:\n{question}\n\n"
                    f"Schema & Verified Notes:\n{repair_schema}\n\n"
                    f"{failure_text}\n\n"
                    "Return one ```sql ... ``` block."
                )
            repair_stage = (
                f"repair_{cand_idx}" if repair_step == 0 else f"repair_{cand_idx}_{repair_step}"
            )
            repair_cap = _stage_output_cap(
                self.settings.agentic_output_token_budget, error_class=attempt.error_class
            )
            try:
                raw_repair = self._call_model(
                    budget,
                    repair_stage,
                    repair_prompt,
                    prompts_log,
                    output_tokens=repair_cap,
                    temperature=0.0,
                )
                repaired_sql = extract_sql_candidate(raw_repair)
            except (ValueError, Text2SQLError, StructuredOutputError):
                break
            if repaired_sql is None or repaired_sql.strip() in failed_drafts:
                break
            sql_text = repaired_sql

        return best_fallback, last_err, last_msg

    def _select_champion(
        self,
        question: str,
        focused_schema: str,
        executed: list[ExecutedCandidate],
        budget: RequestBudget,
        prompts_log: dict[str, PromptRecord],
    ) -> ExecutedCandidate:
        winner = select_majority_candidate(executed)
        clusters = distinct_non_empty_clusters(executed)
        if len(clusters) < 2 or not budget.has_time_for_branch(
            self.settings.agentic_soft_deadline_reserve_seconds
        ):
            return winner

        if self.settings.agentic_pairwise_selection:
            champion = clusters[0]
            for idx, challenger in enumerate(clusters[1:4], start=1):
                if not budget.has_time_for_branch(
                    self.settings.agentic_soft_deadline_reserve_seconds
                ):
                    break
                pair_prompt = build_pairwise_prompt(
                    question, focused_schema, champion, challenger, dialect="mysql"
                )
                if estimate_tokens(pair_prompt) > self.settings.agentic_input_token_budget:
                    break
                try:
                    raw = self._call_model(
                        budget,
                        f"select_pair_{idx}",
                        pair_prompt,
                        prompts_log,
                        output_tokens=64,
                        temperature=0.0,
                    )
                    if parse_pairwise_winner(raw) == "B":
                        champion = challenger
                except (ValueError, Text2SQLError):
                    break
            return champion

        tie_prompt = build_tiebreak_prompt(question, focused_schema, clusters, dialect="mysql")
        if estimate_tokens(tie_prompt) <= self.settings.agentic_input_token_budget:
            try:
                raw_choice = self._call_model(
                    budget,
                    "select",
                    tie_prompt,
                    prompts_log,
                    output_tokens=128,
                    temperature=0.0,
                )
                picked = parse_tiebreak_choice(raw_choice, min(4, len(clusters)))
                if picked is not None:
                    return clusters[picked]
            except (ValueError, Text2SQLError):
                pass
        return winner

    def run(self, question: str) -> WarehouseRun:
        from agentic_text2sql.layer6_application.warehouse_service import WarehouseRun

        started = time.monotonic()
        budget = RequestBudget(
            self.settings.agentic_max_requests,
            self.settings.agentic_case_deadline_seconds,
            allow_extended=True,
        )
        result = WarehouseRun(
            status=DirectStatus.GROUNDING_ERROR,
            arm="native-agentic",
            catalog_hash=self.catalog.catalog_hash,
        )

        def finish(status: DirectStatus, message: str | None = None) -> WarehouseRun:
            result.status = status
            result.message = message
            result.requests = len(budget.attempts)
            result.elapsed_ms = (time.monotonic() - started) * 1000
            _append_step_trace(
                self.step_trace_path,
                {
                    "event": "case_finished",
                    "status": status.value,
                    "requests": result.requests,
                    "elapsed_ms": round(result.elapsed_ms, 1),
                    "has_sql": result.sql is not None,
                },
            )
            return result

        route = QueryRouter(warehouse=True).route(question)
        if route.intent != RouteIntent.QUERY:
            status = {
                RouteIntent.WRITE_REQUEST: DirectStatus.WRITE_BLOCKED,
                RouteIntent.CLARIFY: DirectStatus.CLARIFY,
                RouteIntent.UNSUPPORTED: DirectStatus.UNSUPPORTED,
            }[route.intent]
            return finish(status, route.reason)

        try:
            # Stage 0a: Lightweight offline/catalog table scale profile (1 metadata query, <10ms).
            table_scales = profile_mysql_table_scales(self.client, self.catalog)
            table_rows = {name: ts.approx_rows for name, ts in table_scales.items()}
            scale_tags = {name: ts.compact_tag() for name, ts in table_scales.items()}

            # Stage 0b: Offline FTS5 + domain-prioritized live literal discovery.
            index_hits = self.value_index.search(question, limit=8) if self.value_index else ()
            prelim_domains = route_question_domains(
                self.catalog,
                question,
                evidence=self.evidence,
                value_hits=index_hits,
                max_domains=3,
            )
            live_hits = probe_mysql_literals(
                self.client,
                self.catalog,
                question,
                existing_hits=index_hits,
                allowed_tables=set(prelim_domains.candidate_tables)
                if prelim_domains.pruned_table_count > 0
                else None,
                table_rows=table_rows,
            )
            value_hits = tuple(dict.fromkeys([*live_hits, *index_hits]))[:8]
            intent_checks = (
                resolve_mysql_named_values(
                    self.client,
                    self.catalog,
                    question,
                    question_checks(question, value_hits),
                    allowed_tables=set(prelim_domains.candidate_tables),
                    table_rows=table_rows,
                )
                if self.settings.agentic_intent_shadow and self.step_trace_path is not None
                else None
            )

            merged_evidence = self._merged_evidence()
            # Stage 0c: Final Domain-First Routing with literal anchors (LinkAlign / DBCopilot).
            domain_decision = route_question_domains(
                self.catalog,
                question,
                evidence=merged_evidence,
                value_hits=value_hits,
                max_domains=3,
            )
            _append_step_trace(
                self.step_trace_path,
                {
                    "event": "domain_routing",
                    "selected_domains": [d.name for d in domain_decision.selected_domains],
                    "candidate_tables_count": len(domain_decision.candidate_tables),
                    "pruned_table_count": domain_decision.pruned_table_count,
                    "bridge_tables": list(domain_decision.bridge_tables),
                    "rationale": list(domain_decision.rationale),
                    "scales_profiled": len(table_scales),
                },
            )
            _append_step_trace(
                self.step_trace_path,
                {
                    "event": "literal_discovery",
                    "index_hits": len(index_hits),
                    "live_hits": [h.format_note() for h in live_hits],
                },
            )
            selected_tables, probe_notes, insufficient = self._explore_and_probe(
                question, value_hits, domain_decision, scale_tags, budget, result.prompts
            )
            if insufficient:
                result.error_class = ErrorClass.MISSING_EVIDENCE
                return finish(DirectStatus.CLARIFY, "Insufficient catalog or question evidence")

            has_steiner_hints = any(
                note.startswith(
                    ("[FK ", "[JOIN ", "[M:N ", "[PARTIAL OVERLAP ", "[VERIFIED VALUE JOIN ")
                )
                for note in probe_notes
            )
            # Reserve headroom below agentic_input_token_budget so repair feedback fits
            # with the exact static draft prefix intact (preserving Ollama KV cache).
            schema_budget = min(
                1680,
                max(
                    400,
                    self.settings.agentic_input_token_budget - estimate_tokens(question) - 520,
                ),
            )
            packed_tables, focused_schema = render_focused_warehouse_schema(
                self.catalog,
                selected_tables,
                question,
                evidence=merged_evidence,
                probed_notes=probe_notes,
                scale_tags=scale_tags,
                include_rendered_edges=not has_steiner_hints,
                token_budget=schema_budget,
            )
            result.requested_tables = packed_tables
            result.schema_context = SchemaContext(
                db_id=self.catalog.db_id,
                catalog_hash=self.catalog.catalog_hash,
                selected_tables=list(packed_tables),
                selected_columns=[
                    f"{t.name}.{c.name}"
                    for t in self.catalog.tables
                    if t.name in set(packed_tables)
                    for c in t.columns
                ],
                joins=[],
                evidence=[],
                rendered_context=focused_schema,
                estimated_tokens=estimate_tokens(focused_schema),
            )

            executed: list[ExecutedCandidate] = []
            last_error: ErrorClass | None = None
            last_message: str | None = None
            model_failures = 0

            is_simple_query = len(packed_tables) <= 2 and not any(
                "[FACT" in scale_tags.get(tbl.casefold(), "") for tbl in packed_tables
            )
            draft_schemas = [(packed_tables, focused_schema)] * self.settings.agentic_num_candidates
            if self.settings.agentic_adjacent_schema and merged_evidence is not None:
                extra = adjacent_schema_tables(
                    self.catalog, question, packed_tables, merged_evidence
                )
                if extra:
                    alt_tables, alt_schema = render_focused_warehouse_schema(
                        self.catalog,
                        (*packed_tables, *extra),
                        question,
                        evidence=merged_evidence,
                        probed_notes=probe_notes,
                        scale_tags=scale_tags,
                        token_budget=schema_budget,
                    )
                    if (
                        set(packed_tables) < set(alt_tables)
                        and estimate_tokens(alt_schema) <= schema_budget
                    ):
                        draft_schemas.insert(1, (alt_tables, alt_schema))

            selection_schema = focused_schema
            for cand_idx, (branch_tables, branch_schema) in enumerate(draft_schemas):
                # Adaptive fast-path: skip extra consensus branches on simple queries once two
                # candidates execute cleanly (full-exec verified) with identical non-empty results.
                if (
                    is_simple_query
                    and len(executed) >= 2
                    and executed[0].fingerprint == executed[1].fingerprint
                    and executed[0].is_clean
                    and executed[1].is_clean
                    and executed[0].full_exec_verified
                    and executed[1].full_exec_verified
                    and bool(executed[0].preview.rows)
                ):
                    break
                # Anytime cutoff: once a valid SQL exists, stop starting branches near deadline.
                if executed and not budget.has_time_for_branch(
                    self.settings.agentic_soft_deadline_reserve_seconds
                ):
                    break
                if not budget.can_request():
                    break
                gen_prompt = self._build_generation_prompt(
                    question, branch_schema, variant=cand_idx
                )
                if branch_tables != packed_tables:
                    _append_step_trace(
                        self.step_trace_path,
                        {
                            "event": "adjacent_schema_draft",
                            "candidate": cand_idx,
                            "added_tables": sorted(set(branch_tables) - set(packed_tables)),
                        },
                    )
                temp = 0.0 if cand_idx == 0 else self.settings.agentic_candidate_temperature
                seed = self.settings.ollama_seed + cand_idx
                stage_name = "draft" if cand_idx == 0 else f"draft_{cand_idx}"
                draft_cap = _stage_output_cap(
                    self.settings.agentic_output_token_budget, variant=cand_idx
                )
                try:
                    raw = self._call_model(
                        budget,
                        stage_name,
                        gen_prompt,
                        result.prompts,
                        output_tokens=draft_cap,
                        temperature=temp,
                        seed=seed,
                    )
                    sql_candidate = extract_sql_candidate(raw)
                except (ValueError, Text2SQLError, StructuredOutputError) as exc:
                    model_failures += 1
                    last_message = str(exc)
                    _append_step_trace(
                        self.step_trace_path,
                        {"event": "draft_error", "candidate": cand_idx, "error": str(exc)},
                    )
                    continue
                if sql_candidate is None:
                    continue

                cand, err, msg = self._evaluate_and_repair_candidate(
                    cand_idx=cand_idx,
                    initial_sql=sql_candidate,
                    question=question,
                    focused_schema=branch_schema,
                    selected_tables=branch_tables,
                    probe_notes=probe_notes,
                    scale_tags=scale_tags,
                    budget=budget,
                    prompts_log=result.prompts,
                    attempts_log=result.attempts,
                    intent_checks=intent_checks,
                )
                if cand is not None:
                    executed.append(cand)
                    if branch_tables != packed_tables:
                        selection_schema = branch_schema
                    _save_best_so_far(self.step_trace_path, select_majority_candidate(executed))
                if err is not None:
                    last_error = err
                    last_message = msg

            # Guaranteed-Executable Minimal-Join Fallback: when all multi-table candidates failed
            # (e.g. EXPLAIN timeout or binding error), attempt one compact pre-aggregated draft
            # over the top 3 core tables before exiting with no valid SQL.
            if (
                not executed
                and packed_tables
                and budget.can_request()
                and budget.has_time_for_branch(30.0)
            ):
                core_tables = packed_tables[:3]
                _, mini_schema = render_focused_warehouse_schema(
                    self.catalog,
                    core_tables,
                    question,
                    evidence=self._merged_evidence(),
                    probed_notes=probe_notes[:8],
                    scale_tags=scale_tags,
                    include_rendered_edges=not has_steiner_hints,
                    token_budget=min(960, schema_budget),
                )
                fb_prompt = (
                    f"{self._build_static_prompt_prefix(question, mini_schema)}"
                    "Fallback Strategy (Minimal Safe Executable SQL): Previous complex drafts "
                    f"failed ({last_error.value if last_error else 'ERROR'}). Write the simplest "
                    "valid MySQL 8 query using ONLY the core tables above. Pre-aggregate or "
                    "filter any large table in a CTE BEFORE joining so it executes fast without "
                    "Cartesian explosion. Return one ```sql ... ``` block."
                )
                try:
                    raw_fb = self._call_model(
                        budget,
                        "fallback_minimal",
                        fb_prompt,
                        result.prompts,
                        output_tokens=min(768, self.settings.agentic_output_token_budget),
                        temperature=0.0,
                        seed=self.settings.ollama_seed + 99,
                    )
                    fb_sql = extract_sql_candidate(raw_fb)
                except (ValueError, Text2SQLError, StructuredOutputError):
                    fb_sql = None
                if fb_sql is not None:
                    fb_cand, fb_err, fb_msg = self._evaluate_and_repair_candidate(
                        cand_idx=len(draft_schemas),
                        initial_sql=fb_sql,
                        question=question,
                        focused_schema=mini_schema,
                        selected_tables=core_tables,
                        probe_notes=probe_notes,
                        scale_tags=scale_tags,
                        budget=budget,
                        prompts_log=result.prompts,
                        attempts_log=result.attempts,
                        intent_checks=intent_checks,
                    )
                    if fb_cand is not None:
                        executed.append(fb_cand)
                        _save_best_so_far(self.step_trace_path, select_majority_candidate(executed))
                    elif fb_err is not None:
                        last_error = fb_err
                        last_message = fb_msg

            if not executed:
                if model_failures and last_error is None:
                    return finish(
                        DirectStatus.MODEL_ERROR, last_message or "Model generation failed"
                    )
                result.error_class = last_error or ErrorClass.MISSING_EVIDENCE
                status = (
                    DirectStatus.POLICY_BLOCKED
                    if result.error_class is ErrorClass.POLICY_VIOLATION
                    else DirectStatus.CLARIFY
                    if result.error_class is ErrorClass.MISSING_EVIDENCE
                    else DirectStatus.EXECUTION_ERROR
                    if result.error_class in {ErrorClass.TIMEOUT, ErrorClass.RESULT_LIMIT}
                    else DirectStatus.VALIDATION_FAILED
                )
                return finish(status, last_message or "No valid SQL candidate executed")

            winner = self._select_champion(
                question, selection_schema, executed, budget, result.prompts
            )
            _save_best_so_far(self.step_trace_path, winner)
            result.sql = winner.sql
            result.preview = winner.preview
            result.error_class = None
            return finish(DirectStatus.SUCCEEDED)
        finally:
            # Mandatory end-of-case unload keeps intra-case KV-cache fast and inter-case idle clean.
            unload_provider_model(self.provider, model=self.settings.ollama_model)
