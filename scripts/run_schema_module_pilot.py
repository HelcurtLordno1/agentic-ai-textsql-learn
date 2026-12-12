"""Score frozen historical schema evidence and cached-vector controls, with zero model calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import time
from pathlib import Path
from typing import Any

import faiss

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.planning import LogicalPlan
from agentic_text2sql.layer2_grounding.schema_linker import link_schema
from agentic_text2sql.layer2_grounding.service import IndexService
from agentic_text2sql.layer3_generation.a1_prompt import (
    build_a1_prompt,
    build_evidence,
    complete_empty_relation_context,
)
from agentic_text2sql_eval.module_schema import (
    Coverage,
    SchemaItems,
    aggregate,
    context_items,
    coverage,
    prompt_items,
    reference_dependencies,
)

EMBEDDING_DIGEST = "7907646426070047a77226ac3e684fbbe8410524f7b4a74d02837e43f2146bab"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


def canonical_items(items: SchemaItems | None) -> dict[str, Any] | None:
    if items is None:
        return None
    return {
        "tables": sorted(items.tables),
        "columns": sorted(items.columns),
        "joins": sorted([list(pair) for pair in items.joins]),
    }


def paired_bootstrap(differences: list[float]) -> dict[str, Any]:
    rng = random.Random(20261029)
    samples = sorted(
        sum(rng.choice(differences) for _ in differences) / len(differences) for _ in range(2000)
    )
    return {
        "N_databases": len(differences),
        "replicates": 2000,
        "seed": 20261029,
        "mean_delta": sum(differences) / len(differences),
        "percentile95": [samples[49], samples[1949]],
    }


def run(root: Path, evidence_root: Path, final: Path) -> None:
    started = time.monotonic()
    faiss.omp_set_num_threads(1)
    frozen = load(evidence_root / "J02/protocol-freeze.json")
    for relative, expected in frozen["freeze_sha256"].items():
        if digest(evidence_root / "J02" / relative) != expected:
            raise ValueError(f"Frozen protocol/annotation changed: {relative}")
    cases = load(evidence_root / "J02/pilot_manifest.json")["cases"]
    labels = {c["id"]: c for c in load(evidence_root / "J02/reviewed_labels.json")["cases"]}
    inventory = load(evidence_root / "J00/artifact_inventory.json")
    # Preserve every inventoried source row/artifact and refuse unannounced changes.
    for path, expected in inventory["files_sha256"].items():
        if digest(Path(path)) != expected:
            raise ValueError(f"Historical input changed: {path}")
    rows: dict[str, dict[str, Any]] = {}
    outcomes: dict[str, dict[str, Any]] = {}
    for suite in ("spider", "olist"):
        for line in (final / f"composite-{suite}.jsonl").read_text().splitlines():
            item = json.loads(line)
            rows[item["case_id"]] = item["result"]
        for item in load(final / f"composite-{suite}-report.json")["details"]:
            outcomes[item["id"]] = item
    index_root = root / "data/indexes/p3_1_semantic"
    query_path = root / "data/artifacts/p3_1/query_embeddings.json"
    cache = load(query_path)
    cache_before = digest(query_path)
    catalogs: dict[str, CatalogSnapshot] = {}
    index_hashes: dict[str, str] = {}
    for db in sorted({c["db_id"] for c in cases}):
        base = index_root / db
        version = load(base / "active.json")["version_id"]
        catalog = base / "versions" / version / "catalog.json"
        catalogs[db] = CatalogSnapshot.model_validate_json(catalog.read_text())
        index_hashes[str(catalog)] = digest(catalog)
        index_hashes[str(base / "active.json")] = digest(base / "active.json")

    def no_embedding_build(texts: list[str]) -> list[list[float]]:
        raise AssertionError("Offline pilot forbids model/index construction")

    def cached_query(question: str) -> list[float]:
        key = EMBEDDING_DIGEST + ":" + question
        if key not in cache:
            raise ValueError("Missing cached vector: no inference fallback allowed")
        return [float(value) for value in cache[key]["vector"]]

    index_service = IndexService(index_root, "bge-m3:latest", EMBEDDING_DIGEST, no_embedding_build)
    historical: list[dict[str, Any]] = []
    controls: list[dict[str, Any]] = []
    schema_checks: list[dict[str, Any]] = []
    for case in cases:
        identifier, db = case["id"], case["db_id"]
        catalog = catalogs[db]
        ref = SchemaItems.model_validate(labels[identifier]["reference"])
        if reference_dependencies(case["gold_sql"], catalog) != ref:
            raise ValueError(f"Extractor differs from frozen annotation: {identifier}")
        result = rows[identifier]
        trace = result.get("assessment") or {}
        saved_context = result.get("schema_context")
        if saved_context and saved_context["catalog_hash"] != catalog.catalog_hash:
            raise ValueError("Saved context belongs to another catalog")
        stored = (trace.get("prompts") or {}).get("draft") or {}
        prompt = stored.get("rendered_prompt")
        if prompt and hashlib.sha256(prompt.encode()).hexdigest() != stored["sha256"]:
            raise ValueError("Saved prompt hash mismatch")
        seen_context = context_items(saved_context)
        seen_prompt = prompt_items(prompt, trace.get("evidence", []))
        record: dict[str, Any] = {
            "id": identifier,
            "suite": case["suite"],
            "db_id": db,
            "language": case["language"],
            "difficulty": case["difficulty"],
            "question": case["question"],
            "reference_sql": case["gold_sql"],
            "reference": canonical_items(ref),
            "selected_context": canonical_items(seen_context),
            "actual_prompt": canonical_items(seen_prompt),
            "context": coverage(ref, seen_context).model_dump(mode="json"),
            "prompt": coverage(ref, seen_prompt).model_dump(mode="json"),
            "saved_outcome": outcomes[identifier],
            "annotation_note": labels[identifier]["note"],
            "question_ambiguity": labels[identifier]["question_ambiguity"],
        }
        historical.append(record)
        if case["suite"] != "spider":
            continue  # Olist cache is incomplete; no outcome-dependent matched subset.
        retriever = index_service.load(db, cached_query)
        for k in (5, 10, 20):
            for mode in ("bm25", "dense", "hybrid"):
                retrieved = retriever.retrieve(case["question"], mode=mode, top_k=k)
                ranked = SchemaItems(
                    tables=frozenset(d.document.table.casefold() for d in retrieved.candidates),
                    columns=frozenset(
                        f"{d.document.table}.{d.document.column}".casefold()
                        for d in retrieved.candidates
                        if d.document.column is not None
                    ),
                )
                row: dict[str, Any] = {
                    "id": identifier,
                    "db_id": db,
                    "mode": mode,
                    "k": k,
                    "retrieval": coverage(ref, ranked).model_dump(mode="json"),
                    "ranked_document_ids": [d.document.document_id for d in retrieved.candidates],
                }
                try:
                    linked = link_schema(
                        LogicalPlan(question_language="other", task_type="lookup"),
                        retrieved,
                        catalog,
                        token_budget=1200,
                    )
                    recovered = complete_empty_relation_context(catalog, linked, token_budget=1200)
                    evidence = build_evidence(case["question"], catalog, recovered, "")
                    replay_prompt = build_a1_prompt(evidence)
                    replay_seen = prompt_items(
                        replay_prompt, [e.model_dump(mode="json") for e in evidence]
                    )
                    row["prompt"] = coverage(ref, replay_seen).model_dump(mode="json")
                    row["context_tokens"] = recovered.estimated_tokens
                    if mode == "hybrid" and k == 20:
                        schema_checks.append(
                            {
                                "id": identifier,
                                "context_matches_saved": recovered.model_dump() == saved_context,
                                "prompt_sha256_matches_saved": hashlib.sha256(
                                    replay_prompt.encode()
                                ).hexdigest()
                                == stored.get("sha256"),
                            }
                        )
                except ValueError as exc:
                    # A failed linker is an observed empty output, not missing historical data.
                    row["prompt"] = coverage(ref, SchemaItems()).model_dump(mode="json")
                    row["link_error"] = str(exc)
                controls.append(row)
    hist_summary: dict[str, Any] = {}
    for suite in ("spider", "olist"):
        selected = [row for row in historical if row["suite"] == suite]
        hist_summary[suite] = {
            stage: aggregate([Coverage.model_validate(row[stage]) for row in selected])
            for stage in ("context", "prompt")
        }
    control_summary: dict[str, Any] = {}
    for k in (5, 10, 20):
        for mode in ("bm25", "dense", "hybrid"):
            selected = [row for row in controls if row["k"] == k and row["mode"] == mode]
            control_summary[f"{mode}@{k}"] = {
                stage: aggregate([Coverage.model_validate(row[stage]) for row in selected])
                for stage in ("retrieval", "prompt")
            }
    paired: dict[str, Any] = {}
    by_config = {(row["mode"], row["k"], row["id"]): row for row in controls}
    ids = [case["id"] for case in cases if case["suite"] == "spider"]
    for k in (5, 10, 20):
        for other in ("bm25", "dense"):
            differences = [
                float(by_config["hybrid", k, identifier]["prompt"]["all_dependencies"])
                - float(by_config[other, k, identifier]["prompt"]["all_dependencies"])
                for identifier in ids
            ]
            paired[f"hybrid_minus_{other}@{k}"] = paired_bootstrap(differences)
    write(evidence_root / "J04/per_case.json", historical)
    write(evidence_root / "J04/control_replay.json", controls)
    write(
        evidence_root / "J04/summary.json",
        {
            "protocol": "schema-dependency-pilot-v1",
            "historical": hist_summary,
            "controls": control_summary,
            "paired_bootstrap": paired,
            "historical_replay_checks": schema_checks,
            "model_requests": 0,
            "control_cases": 20,
            "control_configurations": 9,
            "all_reference_checks_passed": True,
        },
    )
    if digest(query_path) != cache_before:
        raise ValueError("Query embedding cache was mutated")
    for path, expected in inventory["files_sha256"].items():
        if digest(Path(path)) != expected:
            raise ValueError("Historical artifact mutated")
    write(
        evidence_root / "J04/execution.json",
        {
            "elapsed_seconds": time.monotonic() - started,
            "model_requests": 0,
            "network_model_fallback": "FORBIDDEN",
            "faiss_threads": 1,
            "query_cache_sha256": cache_before,
            "catalog_pointer_hashes": index_hashes,
            "frozen_input_hashes": frozen["freeze_sha256"],
            "scorer_sha256": digest(root / "src/agentic_text2sql_eval/module_schema.py"),
            "runner_sha256": digest(Path(__file__)),
            "historical_input_hashes_unchanged": True,
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument(
        "--evidence-root", type=Path, default=Path("data/artifacts/module-benchmark-20261029")
    )
    parser.add_argument("--composite-dir", type=Path, required=True)
    args = parser.parse_args()
    run(args.root.resolve(), args.evidence_root.resolve(), args.composite_dir.resolve())


if __name__ == "__main__":
    main()
