"""Compare retrieval arms offline on the exposed DW development cohort."""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError
from sqlglot.optimizer.scope import traverse_scope

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLTarget
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.planning import LogicalPlan
from agentic_text2sql.contracts.retrieval import SchemaContext
from agentic_text2sql.layer2_grounding.context_packer import estimate_tokens
from agentic_text2sql.layer2_grounding.mysql_catalog import inspect_mysql
from agentic_text2sql.layer2_grounding.warehouse_grounding import WarehouseGrounder
from agentic_text2sql.layer2_grounding.warehouse_relations import profile_mysql_relationships
from agentic_text2sql.layer6_application.warehouse_service import render_prompt
from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from scripts.prepare_beaver_dw import digest
from scripts.run_guarded_beaver_dw import make_grounding
from scripts.score_beaver_dw import GOLD_SHA256, MYSQL, PIPE, catalog_queries, mysql_instance

type Edge = tuple[str, str]


def binds(sql: str, catalog: CatalogSnapshot) -> tuple[set[str], set[Edge]]:
    """Score only references resolved to physical columns within a SQL scope."""
    tree = sqlglot.parse_one(sql, read="mysql")
    inventory = {t.name.casefold(): {c.name.casefold() for c in t.columns} for t in catalog.tables}
    columns: set[str] = set()
    edges: set[Edge] = set()
    try:
        for scope in traverse_scope(tree):
            sources = {
                alias.casefold(): source.name.casefold()
                for alias, (_, source) in scope.selected_sources.items()
                if isinstance(source, exp.Table)
            }
            resolved: dict[int, str] = {}
            for col in scope.columns:
                if col.table:
                    owners = {sources.get(col.table.casefold(), "")}
                elif len(scope.selected_sources) == len(sources):
                    owners = set(sources.values())
                else:
                    continue
                col_name = col.name.casefold()
                matches = {owner for owner in owners if col_name in inventory.get(owner, ())}
                if len(matches) == 1:
                    qualified = f"{matches.pop()}.{col_name}"
                    columns.add(qualified)
                    resolved[id(col)] = qualified
            scope_select = scope.expression
            if isinstance(scope_select, exp.Select):
                for join in scope_select.args.get("joins", ()):
                    on = join.args.get("on")
                    if on is None:
                        continue
                    for test in on.flatten() if isinstance(on, exp.And) else (on,):
                        if isinstance(test, exp.EQ):
                            left = resolved.get(id(test.this))
                            right = resolved.get(id(test.expression))
                            if left and right and left.split(".")[0] != right.split(".")[0]:
                                edges.add(tuple(sorted((left, right))))
    except OptimizeError:
        return set(), set()
    return columns, edges


def coverage(
    context: SchemaContext,
    tables: set[str],
    columns: set[str],
    edges: set[Edge],
    *,
    question: str,
    planned: bool = False,
) -> dict[str, int | bool]:
    found_tables = {t.casefold() for t in context.selected_tables}
    found_columns = {c.casefold() for c in context.selected_columns}
    found_edges = {
        tuple(sorted(eq.casefold().split(" = ")))
        for line in context.joins
        for eq in line.split(" AND ")
    }
    return {
        "tables_hit": len(tables & found_tables),
        "tables_total": len(tables),
        "all_tables": tables <= found_tables and bool(tables),
        "columns_hit": len(columns & found_columns),
        "columns_total": len(columns),
        "join_keys_visible": sum(a in found_columns and b in found_columns for a, b in edges),
        "join_keys_explicit": len(found_edges & edges),
        "join_keys_total": len(edges),
        "prompt_tokens": estimate_tokens(
            render_prompt(question, context.rendered_context, planned=planned)
        ),
    }


def run(local: Path, output: Path) -> None:
    manifest = catalog_queries(local)
    labels = json.loads((local / "dev_dw.json").read_text(encoding="utf-8"))
    snapshot_id = digest(local / "dw_mysql_dump.zip")
    client = MySQLClient(MySQLTarget(MYSQL, "dw", "beaver_eval", PIPE, "PIPE"))
    with mysql_instance(local, output / "p1-mysql.log"):
        catalog = inspect_mysql(client)
        profile = profile_mysql_relationships(client, catalog, snapshot_id)
    atomic_json(output / "catalog.json", catalog.model_dump(mode="json"))
    atomic_json(output / "relation-profile.json", profile.model_dump(mode="json"))
    baseline = make_grounding(catalog)
    neutral = LogicalPlan(question_language="other", task_type="lookup")
    grounded = WarehouseGrounder(catalog)
    profiled = WarehouseGrounder(catalog, profiled=profile.relationships)
    rows = []
    for item, label in zip(manifest, labels, strict=True):
        question = item["question"]
        ref_tables = {t.split("#sep#")[-1].casefold() for t in label["gold_tables"]}
        ref_columns, ref_edges = binds(item["sql"], catalog)
        results = {}
        for name, ground in (
            ("bm25", lambda q: baseline.ground(q, neutral)),
            ("balanced", grounded.ground),
            ("balanced_profiled", profiled.ground),
        ):
            started = time.perf_counter()
            context = ground(question)
            metrics = coverage(context, ref_tables, ref_columns, ref_edges, question=question)
            results[name] = {**metrics, "ms": (time.perf_counter() - started) * 1000}
        rows.append({"case_id": item["case_id"], **results})
    summary = {}
    for name in ("bm25", "balanced", "balanced_profiled"):
        cases = [row[name] for row in rows]
        summary[name] = {
            key: sum(c[key] for c in cases)
            for key in (
                "tables_hit",
                "tables_total",
                "all_tables",
                "columns_hit",
                "columns_total",
                "join_keys_visible",
                "join_keys_explicit",
                "join_keys_total",
            )
        }
        summary[name]["max_prompt_tokens"] = max(c["prompt_tokens"] for c in cases)
        summary[name]["median_ms"] = statistics.median(c["ms"] for c in cases)
        summary[name]["all_table_gains"] = [
            r["case_id"] for r in rows if r[name]["all_tables"] and not r["bm25"]["all_tables"]
        ]
        summary[name]["all_table_losses"] = [
            r["case_id"] for r in rows if not r[name]["all_tables"] and r["bm25"]["all_tables"]
        ]
    atomic_json(
        output / "p1-coverage.json",
        {
            "cohort": len(rows),
            "catalog_hash": catalog.catalog_hash,
            "snapshot_id": snapshot_id,
            "reference_sha256": GOLD_SHA256,
            "token_budget": 1000,
            "table_cap": 6,
            "profile_attempts": profile.attempted,
            "profile_failures": profile.failed,
            "profile_edges": len(profile.relationships),
            "summary": summary,
            "cases": rows,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("local", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if (args.output / "p1-coverage.json").exists():
        parser.error("Choose a fresh audit output directory")
    run(args.local.resolve(), args.output)
