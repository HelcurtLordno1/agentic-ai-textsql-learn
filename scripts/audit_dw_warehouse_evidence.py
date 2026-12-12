"""Measure evidence coverage on the exposed DW cohort without running the model."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer2_grounding.context_packer import estimate_tokens
from agentic_text2sql.layer2_grounding.warehouse_context import WarehouseContext
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer6_application.warehouse_service import evidence_prompt
from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from scripts.audit_warehouse_grounding import binds, coverage
from scripts.prepare_beaver_dw import digest
from scripts.score_beaver_dw import catalog_queries


def audit(local: Path, catalog_path: Path, evidence_path: Path, output: Path) -> None:
    manifest = catalog_queries(local)
    labels = json.loads((local / "dev_dw.json").read_text(encoding="utf-8"))
    catalog = CatalogSnapshot.model_validate_json(catalog_path.read_bytes())
    bundle = WarehouseEvidence.model_validate_json(evidence_path.read_bytes())
    grounder = WarehouseContext(catalog, bundle, digest(local / "dw_mysql_dump.zip"))
    rows = []
    for item, label in zip(manifest, labels, strict=True):
        question = item["question"]
        tables = {t.split("#sep#")[-1].casefold() for t in label["gold_tables"]}
        columns, edges = binds(item["sql"], catalog)
        context, prompt = evidence_prompt(grounder, question, 2800)
        scores = coverage(context, tables, columns, edges, question=question)
        rows.append(
            {
                "case_id": item["case_id"],
                **scores,
                "prompt_tokens": estimate_tokens(prompt),
                "value_evidence": sum(e.kind == "data_value" for e in context.evidence),
                "directory_all_tables": tables
                <= {
                    t.casefold()
                    for t in (*context.selected_tables, *grounder.directory(context, question))
                },
            }
        )
    counts = {
        key: sum(r[key] for r in rows)
        for key in rows[0]
        if key
        not in {
            "case_id",
            "prompt_tokens",
        }
    }
    atomic_json(
        output,
        {
            "cohort": len(rows),
            "evidence_sha256": digest(evidence_path),
            "max_prompt_tokens": max(r["prompt_tokens"] for r in rows),
            "summary": counts,
            "cases": rows,
        },
    )
    print(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("local", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a fresh audit file")
    audit(args.local, args.catalog, args.evidence, args.output)
