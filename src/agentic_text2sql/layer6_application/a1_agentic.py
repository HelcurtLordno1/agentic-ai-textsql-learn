"""Multi-turn SQLite agentic runner with FTS5 values, grain cards, EXPLAIN, and pairwise voting."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path

from agentic_text2sql.adapters.llm.base import SQLTextLLM, call_sql_text, unload_provider_model
from agentic_text2sql.contracts.assessment import (
    A1Trace,
    CandidateEvaluation,
    ClauseAssessment,
    PromptRecord,
    SemanticEvidence,
)
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.planning import LogicalPlan, RouteIntent
from agentic_text2sql.contracts.retrieval import SchemaContext
from agentic_text2sql.contracts.sql import DirectRunResult, DirectStatus, SqlCandidate
from agentic_text2sql.contracts.validation import ErrorClass, ValidationReport
from agentic_text2sql.exceptions import StructuredOutputError, Text2SQLError
from agentic_text2sql.layer1_reasoning.router import QueryRouter
from agentic_text2sql.layer2_grounding.domain_router import profile_sqlite_table_scales
from agentic_text2sql.layer2_grounding.service import GroundingService
from agentic_text2sql.layer2_grounding.value_index import CellValueIndex
from agentic_text2sql.layer2_grounding.warehouse_ontology import render_view_grain_cards
from agentic_text2sql.layer3_generation.a1_prompt import (
    A1_PROMPT_VERSION,
    build_evidence,
    complete_empty_relation_context,
    enforce_prompt_budget,
)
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
from agentic_text2sql.layer3_generation.normalizer import CandidateNormalizer
from agentic_text2sql.layer4_validation.clause_critic import assess_clauses
from agentic_text2sql.layer4_validation.execution_sanity import analyze_execution_sanity
from agentic_text2sql.layer4_validation.executor import ReadOnlySQLiteExecutor
from agentic_text2sql.layer4_validation.explain_guard import check_sqlite_explain
from agentic_text2sql.layer4_validation.output_contract import compile_output_contract
from agentic_text2sql.layer4_validation.owner_feedback import column_owner_feedback
from agentic_text2sql.layer4_validation.parser import SQLParseError
from agentic_text2sql.layer4_validation.policy import SQLSafetyPolicy
from agentic_text2sql.layer4_validation.service import ValidationService
from agentic_text2sql.layer6_application.db_prober import probe_sqlite_literals, run_sqlite_probe
from agentic_text2sql.settings import Settings
from agentic_text2sql.workflow.budgets import RequestBudget, request_scope

_REPAIRABLE_SQLITE = {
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


class A1AgenticRunner:
    """Anytime SQLite agentic synthesis with DB probing, KV-cache reuse, and pairwise voting."""

    def __init__(
        self,
        provider: SQLTextLLM,
        settings: Settings,
        *,
        grounding: GroundingService | None = None,
        value_index: CellValueIndex | None = None,
    ) -> None:
        self.provider = provider
        self.settings = settings
        self.grounding = grounding
        self.value_index = value_index
        self.normalizer = CandidateNormalizer()
        self.safety = SQLSafetyPolicy(resolve_derived_columns=settings.resolve_derived_columns)

    def _call_model(
        self,
        budget: RequestBudget,
        stage: str,
        prompt: str,
        trace: A1Trace,
        *,
        output_tokens: int,
        temperature: float = 0.0,
        seed: int | None = None,
    ) -> str:
        tokens = enforce_prompt_budget(prompt, self.settings.agentic_input_token_budget)
        trace.prompts[stage] = PromptRecord(
            sha256=hashlib.sha256(prompt.encode()).hexdigest(),
            estimated_tokens=tokens,
            output_token_cap=output_tokens,
            rendered_prompt=prompt[:12000],
        )
        with request_scope(budget, stage, output_tokens):
            if not getattr(self.provider, "uses_request_budget", False):
                budget.consume(stage)
            return call_sql_text(
                self.provider,
                prompt=prompt,
                model=self.settings.ollama_model,
                think=False,
                temperature=temperature,
                seed=seed,
                keep_alive=self.settings.agentic_keep_alive,
            )

    def _probe_database(
        self,
        question: str,
        database: Path,
        catalog: CatalogSnapshot,
        evidence_items: tuple[SemanticEvidence, ...],
        value_notes: tuple[str, ...],
        budget: RequestBudget,
        trace: A1Trace,
    ) -> tuple[str, ...]:
        if self.settings.agentic_probe_rounds <= 0 or not budget.has_time_for_branch(
            self.settings.agentic_soft_deadline_reserve_seconds
        ):
            return value_notes
        schema_text = "\n\n".join(
            item.text for item in evidence_items if item.kind in {"catalog", "domain"}
        )
        probe_prompt = (
            "Inspect this SQLite schema before writing the final query.\n"
            "Write 1 to 3 short read-only SELECT probes (LIMIT 15) to verify exact categorical "
            "filter values, sample rows, or grain "
            "(e.g. SELECT DISTINCT status FROM ... LIMIT 15).\n"
            "If no probes are needed, reply `TABLES: READY`.\n"
            "Otherwise reply with lines `PROBE: SELECT ...`.\n"
            + json.dumps(
                {"question": question, "value_hits": value_notes, "schema": schema_text},
                ensure_ascii=False,
            )
        )
        if enforce_prompt_budget_safe(probe_prompt, self.settings.agentic_input_token_budget):
            try:
                raw = self._call_model(
                    budget,
                    "probe",
                    probe_prompt,
                    trace,
                    output_tokens=min(384, self.settings.agentic_output_token_budget),
                    temperature=0.0,
                )
            except (ValueError, Text2SQLError):
                return value_notes
            plan = parse_exploration_response(raw)
            notes = list(value_notes)
            for probe_sql in plan.probes:
                notes.append(run_sqlite_probe(database, catalog, probe_sql).format_compact())
            return tuple(notes)
        return value_notes

    def _evaluate_sql(
        self,
        sql_text: str,
        question: str,
        database: Path,
        catalog: CatalogSnapshot,
        budget: RequestBudget,
        stage: str,
    ) -> CandidateEvaluation:
        budget.check()
        candidate = SqlCandidate(sql=sql_text, confidence=1.0)
        record = None
        checks: ClauseAssessment | None = None
        try:
            record = self.normalizer.normalize(
                candidate,
                model_name=self.settings.ollama_model,
                prompt_version=A1_PROMPT_VERSION if stage.startswith("draft") else "a1-repair-v2",
                catalog_hash=catalog.catalog_hash,
                prompt_estimated_tokens=0,
            )
            checks = assess_clauses(question, record.normalized_sql, catalog)
        except SQLParseError:
            pass
        if checks is None:
            checks = assess_clauses(question, "SELECT 1", catalog)
        sql = record.normalized_sql if record is not None else candidate.sql
        policy = self.safety.evaluate(sql, catalog)
        result = None
        if not policy.allowed:
            validation = ValidationReport(
                accepted=False,
                error_class=policy.error_class,
                safe_message=policy.safe_message,
                repair_eligible=policy.error_class in _REPAIRABLE_SQLITE,
            )
        else:
            if self.settings.agentic_use_explain_guard:
                exp_report = check_sqlite_explain(database, sql)
                if not exp_report.safe and exp_report.warning:
                    return CandidateEvaluation(
                        raw_sql=sql_text,
                        candidate=record,
                        policy=policy,
                        validation=ValidationReport(
                            accepted=False,
                            error_class=ErrorClass.TIMEOUT,
                            safe_message=exp_report.warning,
                            repair_eligible=True,
                        ),
                        checks=checks,
                        result=None,
                        origin="model",
                    )
            service = ValidationService(
                policy=self.safety,
                executor=ReadOnlySQLiteExecutor(
                    timeout_seconds=min(10, max(2.0, budget.remaining_seconds))
                ),
            )
            validation, result = service.run(database, sql, catalog)
        return CandidateEvaluation(
            raw_sql=sql_text,
            candidate=record,
            policy=policy,
            validation=validation,
            checks=checks,
            result=result,
            origin="model",
        )

    def _select_champion(
        self,
        question: str,
        schema_evidence: str,
        exec_cands: list[ExecutedCandidate],
        budget: RequestBudget,
        trace: A1Trace,
    ) -> tuple[ExecutedCandidate, str]:
        winner = select_majority_candidate(exec_cands)
        clusters = distinct_non_empty_clusters(exec_cands)
        if len(clusters) < 2 or not budget.has_time_for_branch(
            self.settings.agentic_soft_deadline_reserve_seconds
        ):
            return winner, "agentic_majority_vote"

        if self.settings.agentic_pairwise_selection:
            champion = clusters[0]
            compared = False
            for idx, challenger in enumerate(clusters[1:4], start=1):
                if not budget.has_time_for_branch(
                    self.settings.agentic_soft_deadline_reserve_seconds
                ):
                    break
                pair_prompt = build_pairwise_prompt(
                    question, schema_evidence, champion, challenger, dialect="sqlite"
                )
                if not enforce_prompt_budget_safe(
                    pair_prompt, self.settings.agentic_input_token_budget
                ):
                    break
                try:
                    raw = self._call_model(
                        budget,
                        f"select_pair_{idx}",
                        pair_prompt,
                        trace,
                        output_tokens=64,
                        temperature=0.0,
                    )
                    compared = True
                    if parse_pairwise_winner(raw) == "B":
                        champion = challenger
                except (ValueError, Text2SQLError):
                    break
            return (
                (champion, "agentic_pairwise_tournament")
                if compared
                else (winner, "agentic_majority_vote")
            )

        tie_prompt = build_tiebreak_prompt(question, schema_evidence, clusters, dialect="sqlite")
        if enforce_prompt_budget_safe(tie_prompt, self.settings.agentic_input_token_budget):
            try:
                raw_choice = self._call_model(
                    budget,
                    "select",
                    tie_prompt,
                    trace,
                    output_tokens=128,
                    temperature=0.0,
                )
                picked = parse_tiebreak_choice(raw_choice, min(4, len(clusters)))
                if picked is not None:
                    return clusters[picked], "agentic_execution_tiebreak"
            except (ValueError, Text2SQLError):
                pass
        return winner, "agentic_majority_vote"

    def run(self, question: str, database: Path, catalog: CatalogSnapshot) -> DirectRunResult:
        started = time.monotonic()
        timings: dict[str, float] = {}
        budget = RequestBudget(
            self.settings.agentic_max_requests,
            self.settings.agentic_case_deadline_seconds,
            allow_extended=True,
        )
        trace = A1Trace(
            trace_version="a1-agentic-v2",
            critic_mode=self.settings.critic_mode,
            generation_format="sql_text",
            feedback_mode=self.settings.repair_feedback_mode,
            max_requests=budget.max_requests,
            compute_policy=self.settings.compute_policy,
            repairability_routing=self.settings.repairability_routing,
        )
        context: SchemaContext | None = None
        selected_eval: CandidateEvaluation | None = None
        run_id = str(uuid.uuid4())

        def finish(
            status: DirectStatus,
            message: str | None = None,
            error: ErrorClass | None = None,
        ) -> DirectRunResult:
            trace.attempts = list(budget.attempts)
            trace.actual_generation_requests = len(budget.attempts)
            preview = selected_eval.result if selected_eval else None
            if selected_eval is not None:
                trace.semantic_status = selected_eval.checks.semantic_status
                trace.executed_sql = (
                    selected_eval.policy.normalized_sql
                    if selected_eval.validation.accepted
                    else None
                )
                trace.result_truncated = bool(preview and preview.truncated)
            return DirectRunResult(
                run_id=run_id,
                question=question,
                status=status,
                route_reason=route.reason,
                prompt_versions={
                    "generator": "a1-agentic-sql-v2",
                    "critic": "a1-execution-sanity-v2",
                    "corrector": "a1-agentic-repair-v2",
                },
                candidate=selected_eval.candidate if selected_eval else None,
                schema_context=context.model_dump(mode="json") if context else None,
                result_columns=preview.columns if preview else [],
                result_rows=preview.rows if preview else [],
                error_class=error.value if error else None,
                safe_message=message,
                assessment=trace.model_dump(mode="json"),
                latency_ms={**timings, "total": (time.monotonic() - started) * 1000},
            )

        route = QueryRouter().route(question)
        if catalog.db_id != "olist" and route.reason.startswith("Olist has no"):
            route = route.model_copy(
                update={
                    "intent": RouteIntent.QUERY,
                    "reason": "Read-oriented question on supplied catalog",
                }
            )
        if route.intent is not RouteIntent.QUERY:
            return finish(
                {
                    RouteIntent.CLARIFY: DirectStatus.CLARIFY,
                    RouteIntent.UNSUPPORTED: DirectStatus.UNSUPPORTED,
                    RouteIntent.WRITE_REQUEST: DirectStatus.WRITE_BLOCKED,
                }[route.intent],
                route.reason,
            )

        try:
            g_started = time.monotonic()
            if self.grounding is not None:
                neutral = LogicalPlan(question_language="other", task_type="lookup")
                context = self.grounding.ground(question, neutral)
                if self.settings.recover_empty_relations:
                    context = complete_empty_relation_context(
                        catalog, context, token_budget=self.grounding.token_budget
                    )
            domain = ""
            if catalog.db_id == "olist":
                glossary = self.settings.project_root / "datasets/olist/business_glossary.yaml"
                if glossary.is_file():
                    domain = glossary.read_text(encoding="utf-8")
            trace.evidence = build_evidence(question, catalog, context, domain)
            timings["grounding"] = (time.monotonic() - g_started) * 1000
        except (ValueError, OSError, Text2SQLError) as exc:
            return finish(DirectStatus.GROUNDING_ERROR, str(exc))

        try:
            v_index = self.value_index
            if v_index is None and self.settings.agentic_value_index_path is not None:
                if self.settings.agentic_value_index_path.is_file():
                    try:
                        v_index = CellValueIndex(self.settings.agentic_value_index_path, catalog)
                    except ValueError:
                        v_index = None
            index_hits = v_index.search(question, limit=6) if v_index is not None else ()
            live_hits = probe_sqlite_literals(database, catalog, question, existing_hits=index_hits)
            value_notes = tuple(
                hit.format_note() for hit in tuple(dict.fromkeys([*live_hits, *index_hits]))[:6]
            )
            probe_notes = self._probe_database(
                question, database, catalog, trace.evidence, value_notes, budget, trace
            )
            schema_parts = [
                item.text for item in trace.evidence if item.kind in {"catalog", "domain"}
            ]
            view_cards = render_view_grain_cards(catalog)
            if view_cards:
                schema_parts.append(view_cards)
            sqlite_scales = profile_sqlite_table_scales(database, catalog)
            if sqlite_scales:
                scale_summary = ", ".join(
                    f"{name}{ts.compact_tag()}" for name, ts in sorted(sqlite_scales.items())[:12]
                )
                schema_parts.append(f"TABLE_SCALES: {scale_summary}")
            if probe_notes:
                schema_parts.append("Probed facts:\n" + "\n".join(probe_notes))
            schema_evidence = "\n\n".join(schema_parts)
            static_payload = json.dumps(
                {"question": question, "evidence": schema_evidence}, ensure_ascii=False
            )

            executed: list[tuple[CandidateEvaluation, ExecutedCandidate]] = []
            eval_by_sql: dict[str, CandidateEvaluation] = {}
            last_eval: CandidateEvaluation | None = None

            for cand_idx in range(self.settings.agentic_num_candidates):
                if executed and not budget.has_time_for_branch(
                    self.settings.agentic_soft_deadline_reserve_seconds
                ):
                    break
                if not budget.can_request():
                    break
                _, strategy = DIVERSE_GENERATION_STRATEGIES[
                    cand_idx % len(DIVERSE_GENERATION_STRATEGIES)
                ]
                gen_prompt = (
                    "Answer the question with one read-only SQLite query using ONLY provided "
                    "schema. Use exact literal values observed in evidence/probe notes, never "
                    "invent custom functions, and never put SQL comments (-- or /* */) inside "
                    "the SQL block.\n"
                    f"{static_payload}\n"
                    f"{strategy}\n"
                    "Return one ```sql ... ``` block."
                )
                temp = 0.0 if cand_idx == 0 else self.settings.agentic_candidate_temperature
                seed = self.settings.ollama_seed + cand_idx
                stage_name = "draft" if cand_idx == 0 else f"draft_{cand_idx}"
                try:
                    raw = self._call_model(
                        budget,
                        stage_name,
                        gen_prompt,
                        trace,
                        output_tokens=self.settings.agentic_output_token_budget,
                        temperature=temp,
                        seed=seed,
                    )
                    sql_text = extract_sql_candidate(raw)
                except (ValueError, Text2SQLError, StructuredOutputError) as exc:
                    trace.stage_errors[stage_name] = str(exc)
                    continue
                if sql_text is None:
                    continue

                current_sql = sql_text
                for repair_step in range(2):
                    eval_res = self._evaluate_sql(
                        current_sql,
                        question,
                        database,
                        catalog,
                        budget,
                        stage_name if repair_step == 0 else f"repair_{cand_idx}",
                    )
                    trace.evaluations.append(eval_res)
                    if eval_res.candidate is not None:
                        trace.candidates.append(eval_res.candidate)
                    last_eval = eval_res

                    if eval_res.validation.accepted and self.settings.bounded_output_contracts:
                        norm_sql = (
                            eval_res.candidate.normalized_sql
                            if eval_res.candidate
                            else eval_res.raw_sql
                        )
                        contract = compile_output_contract(question, norm_sql, catalog)
                        if contract.eligible and contract.planned_sql:
                            contract_eval = self._evaluate_sql(
                                contract.planned_sql,
                                question,
                                database,
                                catalog,
                                budget,
                                "deterministic_repair",
                            )
                            if (
                                contract_eval.validation.accepted
                                and contract_eval.result is not None
                            ):
                                eval_res = contract_eval
                                trace.evaluations.append(eval_res)
                                if eval_res.candidate is not None:
                                    trace.candidates.append(eval_res.candidate)

                    if eval_res.validation.accepted and eval_res.result is not None:
                        norm_sql = (
                            eval_res.candidate.normalized_sql
                            if eval_res.candidate
                            else eval_res.raw_sql
                        )
                        sanity = analyze_execution_sanity(
                            norm_sql, eval_res.result, catalog, dialect="sqlite"
                        )
                        exec_cand = make_executed_candidate(
                            cand_idx,
                            norm_sql,
                            eval_res.result,
                            sanity,
                            dialect="sqlite",
                        )
                        eval_by_sql[norm_sql] = eval_res
                        if (
                            not sanity.has_issues
                            or repair_step == 1
                            or not budget.has_time_for_branch(
                                self.settings.agentic_soft_deadline_reserve_seconds
                            )
                        ):
                            executed.append((eval_res, exec_cand))
                            break
                        feedback: dict[str, object] = {
                            "sql": norm_sql,
                            "sanity_warnings": sanity.summary,
                            "preview_columns": eval_res.result.columns,
                            "preview_rows": eval_res.result.rows[:3],
                        }
                    else:
                        err_cls = eval_res.validation.error_class
                        if (
                            repair_step == 1
                            or err_cls not in _REPAIRABLE_SQLITE
                            or not budget.has_time_for_branch(
                                self.settings.agentic_soft_deadline_reserve_seconds
                            )
                        ):
                            break
                        feedback = {
                            "sql": current_sql,
                            "error_class": err_cls,
                            "message": eval_res.validation.safe_message,
                        }
                        if err_cls is ErrorClass.UNKNOWN_COLUMN:
                            hints = column_owner_feedback(eval_res.validation.safe_message, catalog)
                            if hints:
                                feedback["catalog_owner_facts"] = hints

                    repair_prompt = (
                        "Fix the SQLite query using `evidence` and `feedback`. "
                        "Return one ```sql ... ``` block.\n"
                        + json.dumps(
                            {
                                "question": question,
                                "evidence": schema_evidence,
                                "feedback": feedback,
                            },
                            ensure_ascii=False,
                        )
                    )
                    try:
                        raw_repair = self._call_model(
                            budget,
                            f"repair_{cand_idx}",
                            repair_prompt,
                            trace,
                            output_tokens=self.settings.agentic_output_token_budget,
                            temperature=0.0,
                        )
                        next_sql = extract_sql_candidate(raw_repair)
                    except (ValueError, Text2SQLError, StructuredOutputError):
                        break
                    if next_sql is None or next_sql.strip() == current_sql.strip():
                        if eval_res.validation.accepted and eval_res.result is not None:
                            norm_sql = (
                                eval_res.candidate.normalized_sql
                                if eval_res.candidate
                                else eval_res.raw_sql
                            )
                            executed.append(
                                (
                                    eval_res,
                                    make_executed_candidate(
                                        cand_idx,
                                        norm_sql,
                                        eval_res.result,
                                        analyze_execution_sanity(
                                            norm_sql, eval_res.result, catalog, dialect="sqlite"
                                        ),
                                        dialect="sqlite",
                                    ),
                                )
                            )
                        break
                    current_sql = next_sql

            if not executed:
                if last_eval is None:
                    return finish(DirectStatus.MODEL_ERROR, "No SQL candidate produced")
                selected_eval = last_eval
                err = last_eval.validation.error_class
                status = (
                    DirectStatus.POLICY_BLOCKED
                    if err is ErrorClass.POLICY_VIOLATION
                    else DirectStatus.INVALID_SQL
                    if err is ErrorClass.SYNTAX_ERROR
                    else DirectStatus.EXECUTION_ERROR
                    if last_eval.policy.allowed
                    else DirectStatus.VALIDATION_FAILED
                )
                return finish(status, last_eval.validation.safe_message, err)

            exec_cands = [cand for _, cand in executed]
            winner, reason = self._select_champion(
                question, schema_evidence, exec_cands, budget, trace
            )
            trace.selection_reason = reason
            selected_eval = eval_by_sql[winner.sql]
            if selected_eval.candidate in trace.candidates:
                trace.selected_candidate_index = trace.candidates.index(selected_eval.candidate)
            return finish(
                DirectStatus.SUCCEEDED,
                "Executed read-only via agentic probing and execution tournament",
            )
        finally:
            unload_provider_model(self.provider, model=self.settings.ollama_model)


def enforce_prompt_budget_safe(prompt: str, max_tokens: int) -> bool:
    try:
        enforce_prompt_budget(prompt, max_tokens)
        return True
    except ValueError:
        return False
