"""Replay recoverable BEAVER DW candidates against frozen result digests, offline."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sqlglot import exp

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, MySQLTarget
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer2_grounding.domain_router import (
    profile_mysql_table_scales,
    route_question_domains,
)
from agentic_text2sql.layer2_grounding.mysql_catalog import inspect_mysql
from agentic_text2sql.layer2_grounding.value_index import CellValueIndex
from agentic_text2sql.layer2_grounding.warehouse_atlas import WarehouseSemanticAtlas
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer4_validation.mysql_policy import MySQLSafetyPolicy, parse_mysql_read
from agentic_text2sql.layer4_validation.warehouse_intent_shadow import (
    inspect_candidate_intent,
    propose_intent_repairs,
    question_checks,
)
from agentic_text2sql.layer6_application.db_prober import resolve_mysql_named_values
from agentic_text2sql_eval.mysql_results import ResultDigest, result_digest, result_outcome
from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from scripts.prepare_beaver_dw import digest
from scripts.score_beaver_dw import MYSQL, PIPE, mysql_instance


def saved_candidates(row: dict[str, Any], trace: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Retain exact text and provenance. Raw drafts may precede runtime rewrites."""
    candidates: dict[str, list[str]] = {}
    for index, attempt in enumerate(row["attempts"]):
        response = attempt.get("response")
        sql = response.get("sql") if isinstance(response, dict) else None
        if isinstance(sql, str) and sql.strip():
            candidates.setdefault(sql, []).append(f"attempt:{index}:{attempt['stage']}")
    for event in trace:
        if event["event"] == "candidate_intent_shadow" and isinstance(event.get("sql"), str):
            candidates.setdefault(event["sql"], []).append(
                f"executed:{event['candidate']}:{event['repair_step']}"
            )
    if row.get("sql"):
        candidates.setdefault(row["sql"], []).append("selected")
    return candidates


def json_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def shadow_replay(
    campaign: Path,
    output: Path,
    local: Path | None = None,
    *,
    historical_predictions: Path | None = None,
    scores: Path | None = None,
    roster: Path | None = None,
    score_repairs: bool = False,
) -> None:
    if output.exists():
        raise ValueError("Shadow output already exists")
    catalog_path = campaign / "mysql-catalog.json"
    atlas_path = campaign / "warehouse-atlas.json"
    index_path = campaign / "cell-values.sqlite"
    questions_path = campaign / "questions.json"
    predictions = historical_predictions or campaign / "predictions.jsonl"
    plan = json.loads((campaign / "plan.json").read_bytes())
    rows = json_lines(predictions)
    if score_repairs and (local is None or scores is None):
        raise ValueError("Repair scoring needs the pinned MySQL snapshot and scores")
    if historical_predictions is not None and (scores is None or roster is None):
        raise ValueError("Historical replay needs its score artifact and frozen roster")
    scored: dict[str, dict[str, Any]] = {}
    if scores is not None:
        baseline = json.loads(scores.read_bytes())
        if (
            baseline["prediction_sha256"] != digest(predictions)
            or baseline["snapshot_id"] != plan["mysql_dump_sha256"]
            or baseline["epoch_utc"] != plan["mysql_epoch"]
            or baseline["protocol"] != "mysql-xml-v1"
            or baseline["catalog"] != f"dw:{plan['catalog_hash']}"
            or [row["case_id"] for row in rows] != [row["case_id"] for row in baseline["results"]]
        ):
            raise ValueError("Historical roster, predictions, score or snapshot differ")
        scored = {row["case_id"]: row for row in baseline["results"]}
    if historical_predictions is not None and roster is not None and scores is not None:
        selection = json.loads(roster.read_bytes())
        if selection["historical_baseline_sha256"] != digest(scores):
            raise ValueError("Historical roster does not match baseline")
        ordered_ids = (
            *selection["regression_controls_from_r12"],
            *selection["stable_reference_r12_execution_failure"],
            *selection["stable_reference_r12_mismatch"],
        )
        if len(ordered_ids) != len(set(ordered_ids)):
            raise ValueError("Historical replay roster has duplicate IDs")
        by_id = {row["case_id"]: row for row in rows}
        rows = [by_id[case_id] for case_id in ordered_ids]
    for path, key in (
        (catalog_path, "mysql_catalog_sha256"),
        (atlas_path, "atlas_sha256"),
        (index_path, "value_index_sha256"),
        (questions_path, "questions_sha256"),
    ):
        if digest(path) != plan[key]:
            raise ValueError(f"Frozen input changed: {path}")
    catalog = CatalogSnapshot.model_validate_json(catalog_path.read_bytes())
    relationships = WarehouseSemanticAtlas.load(atlas_path, catalog).to_relationships()
    index = CellValueIndex(index_path, catalog)
    questions = {row["case_id"]: row["question"] for row in json.loads(questions_path.read_bytes())}
    records = []
    policy = MySQLSafetyPolicy()
    client = None
    bundle = None
    if local is not None:
        evidence_path = campaign / "warehouse-evidence.json"
        if (
            digest(local / "dw_mysql_dump.zip") != plan["mysql_dump_sha256"]
            or digest(evidence_path) != plan["warehouse_evidence_sha256"]
        ):
            raise ValueError("Frozen snapshot or warehouse evidence changed")
        bundle = WarehouseEvidence.model_validate_json(evidence_path.read_bytes())
        client = MySQLClient(
            MySQLTarget(MYSQL, "dw", "beaver_eval", PIPE, "PIPE"), epoch=plan["mysql_epoch"]
        )
    with mysql_instance(local, output.with_suffix(".mysql.log")) if local else nullcontext():
        table_rows = {}
        if client is not None:
            if inspect_mysql(client).catalog_hash != catalog.catalog_hash:
                raise ValueError("Live catalog differs from the frozen catalog")
            table_rows = {
                key: scale.approx_rows
                for key, scale in profile_mysql_table_scales(client, catalog).items()
            }
        for row in rows:
            question = questions[row["case_id"]]
            hits = index.search(question)
            checks = question_checks(question, hits)
            if client is not None:
                domains = route_question_domains(
                    catalog, question, evidence=bundle, value_hits=hits, max_domains=3
                )
                checks = resolve_mysql_named_values(
                    client,
                    catalog,
                    question,
                    checks,
                    allowed_tables=set(domains.candidate_tables),
                    table_rows=table_rows,
                )
            sql = row.get("sql")
            try:
                tree = parse_mysql_read(sql) if sql else None
            except (ValueError, PermissionError):
                tree = None
            findings = (
                inspect_candidate_intent(tree, catalog, checks, relationships)
                if isinstance(tree, exp.Query)
                else ()
            )
            repair_trials = []
            previous = scored.get(row["case_id"], {})
            if (
                score_repairs
                and client is not None
                and isinstance(tree, exp.Query)
                and previous.get("reference_self_match") is True
            ):
                reference = ResultDigest(**previous["reference"])
                for repair in propose_intent_repairs(tree, catalog, checks, relationships):
                    outcome = "policy_rejected"
                    if policy.evaluate(repair.sql, catalog).allowed:
                        try:
                            result = client.fetch(
                                repair.sql, timeout_seconds=30, max_bytes=64 * 2**20
                            )
                        except MySQLQueryError:
                            outcome = "execution_error"
                        else:
                            outcome = result_outcome(
                                result_digest(result, ordered=previous["ordered"]), reference
                            )
                    repair_trials.append({**asdict(repair), "outcome": outcome})
            records.append(
                {
                    "case_id": row["case_id"],
                    "historical_outcome": previous.get("outcome"),
                    "observations": [asdict(item) for item in findings],
                    "selected_sql_present": bool(sql),
                    "repair_trials": repair_trials,
                }
            )
    atomic_json(
        output,
        {
            "prediction_sha256": digest(predictions),
            "atlas_sha256": plan["atlas_sha256"],
            "bounded_mysql_name_lookup": client is not None,
            "repair_scoring": score_repairs,
            "scores_sha256": digest(scores) if scores is not None else None,
            "roster_sha256": digest(roster) if roster is not None else None,
            "scope": (
                "Selected SQL with frozen offline index and Atlas. "
                "The optional bounded name lookup is independent of historical live probes."
            ),
            "cases": records,
        },
    )


def audit_candidates(local: Path, campaign: Path, scores: Path, output: Path) -> None:
    if output.exists():
        raise ValueError("Candidate audit already exists")
    predictions = campaign / "predictions.jsonl"
    baseline = json.loads(scores.read_bytes())
    rows = json_lines(predictions)
    if (
        baseline["prediction_sha256"] != digest(predictions)
        or baseline["snapshot_id"] != digest(local / "dw_mysql_dump.zip")
        or baseline["protocol"] != "mysql-xml-v1"
        or [row["case_id"] for row in rows] != [row["case_id"] for row in baseline["results"]]
    ):
        raise ValueError("Scored checkpoint and replay snapshot differ")

    cases = []
    client = MySQLClient(
        MySQLTarget(MYSQL, "dw", "beaver_eval", PIPE, "PIPE"), epoch=baseline["epoch_utc"]
    )
    policy = MySQLSafetyPolicy()
    with mysql_instance(local, output.with_suffix(".mysql.log")):
        catalog = inspect_mysql(client)
        if baseline["catalog"] != f"{catalog.db_id}:{catalog.catalog_hash}":
            raise ValueError("Live catalog differs from scored catalog")
        for row, scored in zip(rows, baseline["results"], strict=True):
            if not scored.get("reference_self_match"):
                raise ValueError("A stable frozen reference is required")
            reference = ResultDigest(**scored["reference"])
            candidates = []
            trace_path = campaign / "cases" / row["case_id"] / "steps.jsonl"
            trace = json_lines(trace_path) if trace_path.is_file() else []
            for sql, origins in saved_candidates(row, trace).items():
                decision = policy.evaluate(sql, catalog)
                outcome = "policy_rejected"
                if decision.allowed:
                    try:
                        result = client.fetch(sql, timeout_seconds=30, max_bytes=64 * 2**20)
                        actual = result_digest(result, ordered=scored["ordered"])
                        outcome = result_outcome(actual, reference)
                    except MySQLQueryError:
                        outcome = "execution_error"
                candidates.append(
                    {
                        "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
                        "origins": origins,
                        "outcome": outcome,
                    }
                )
            selected = next((c["outcome"] for c in candidates if "selected" in c["origins"]), None)
            if (
                scored["outcome"] in {"match", "mismatch", "empty_agreement"}
                and selected != scored["outcome"]
            ):
                raise ValueError(f"Selected replay differs from frozen score for {row['case_id']}")
            found = any(c["outcome"] == "match" for c in candidates)
            cases.append(
                {
                    "case_id": row["case_id"],
                    "selected_outcome": scored["outcome"],
                    "matching_candidate_recovered": found,
                    "matching_unselected_recovered": found and selected != "match",
                    "executed_events": sum(e["event"] == "candidate_executed" for e in trace),
                    "executed_sql_events_recovered": sum(
                        e["event"] == "candidate_intent_shadow" for e in trace
                    ),
                    "candidates": candidates,
                }
            )
            print(row["case_id"], len(candidates), found, flush=True)
    atomic_json(
        output,
        {
            "prediction_sha256": digest(predictions),
            "frozen_scores_sha256": digest(scores),
            "snapshot_id": baseline["snapshot_id"],
            "candidate_outcomes": dict(
                Counter(c["outcome"] for row in cases for c in row["candidates"])
            ),
            "matching_candidate_cases": sum(row["matching_candidate_recovered"] for row in cases),
            "matching_unselected_cases": sum(row["matching_unselected_recovered"] for row in cases),
            "scope": "Recoverable attempt responses, trace SQL when present, and final SQL.",
            "cases": cases,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", type=Path)
    parser.add_argument("--campaign", type=Path, required=True)
    parser.add_argument("--scores", type=Path)
    parser.add_argument("--shadow-only", action="store_true")
    parser.add_argument("--historical-predictions", type=Path)
    parser.add_argument("--roster", type=Path)
    parser.add_argument("--score-repairs", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.shadow_only:
        shadow_replay(
            args.campaign,
            args.output,
            args.local,
            historical_predictions=args.historical_predictions,
            scores=args.scores,
            roster=args.roster,
            score_repairs=args.score_repairs,
        )
    elif args.local is None or args.scores is None:
        parser.error("--local and --scores are required for candidate replay")
    else:
        audit_candidates(args.local, args.campaign, args.scores, args.output)
