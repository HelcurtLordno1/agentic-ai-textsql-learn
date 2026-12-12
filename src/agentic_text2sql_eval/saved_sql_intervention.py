"""Gold-separated, saved-final-SQL intervention evaluation. Never calls a model."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentic_text2sql.adapters.sqlite_text import decode_sqlite_text
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer4_validation.policy import SQLSafetyPolicy
from agentic_text2sql.layer4_validation.semantic_projection import (
    ProjectionInput,
    review_projection,
)
from agentic_text2sql_eval.olist_acceptance import _rows_equal, load_olist_acceptance
from agentic_text2sql_eval.spider_release import (
    _execute,
    _has_order,
    execution_equal,
    load_release_cases,
    sha256_file,
)


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    version: int = 1
    revision: str
    output_dir: Path
    historical_dir: Path
    spider_root: Path
    spider_manifest: Path
    olist_manifest: Path
    olist_database: Path
    index_root: Path
    review_ledger: Path
    sql_timeout_seconds: float = Field(gt=0, le=180)
    max_rows: int = Field(gt=0, le=100000)
    arm: str = "A"
    model_calls: bool = False
    decision: str


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def load_config(path: Path) -> ExperimentConfig:
    config = ExperimentConfig.model_validate_json(path.read_text(encoding="utf-8"))
    if config.arm != "A" or config.model_calls:
        raise ValueError("This offline entrypoint supports only model-free A")
    return config


def source_identity(root: Path, config_path: Path) -> dict[str, Any]:
    paths = {
        config_path.resolve(),
        *(root / name for name in ("Makefile", "pyproject.toml", "uv.lock")),
    }
    for folder in ("src", "scripts", "configs", "tests"):
        paths.update(
            p.resolve()
            for p in (root / folder).rglob("*")
            if p.is_file() and p.suffix in {".py", ".j2", ".json", ".yaml", ".yml"}
        )
    hashes = {str(p): sha256_file(p) for p in sorted(paths)}
    return {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
        "files": hashes,
        "sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(),
    }


def verify_identity(root: Path, config_path: Path, output: Path) -> dict[str, Any]:
    prepared: dict[str, Any] = read_json(output / "identity.json")
    if prepared["source"] != source_identity(root, config_path):
        raise ValueError("Source/config/HEAD changed: prepare a fresh revision")
    for path, digest in prepared["inputs"].items():
        if sha256_file(Path(path)) != digest:
            raise ValueError(f"Historical input changed: {path}")
    if sha256_file(output / "inputs.json") != prepared["runtime_inputs_sha256"]:
        raise ValueError("Prepared runtime inputs changed")
    return prepared


def _loaded(root: Path, config: ExperimentConfig) -> dict[str, list[Any]]:
    _, spider = load_release_cases(root / config.spider_root, root / config.spider_manifest)
    olist = load_olist_acceptance(root / config.olist_manifest)
    if len(spider) != 200 or len(olist) != 60:
        raise ValueError("Expected complete Spider200/Olist60")
    return {"spider": spider, "olist": olist}


def _historical(
    root: Path, config: ExperimentConfig, suite: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    base = root / config.historical_dir
    rows = [
        json.loads(line)
        for line in (base / f"composite-{suite}.jsonl").read_text().splitlines()
        if line.strip()
    ]
    labels = read_json(base / f"composite-{suite}-report.json")["details"]
    predictions = {row["case_id"]: row["result"] for row in rows}
    by_id = {row["id"]: row for row in labels}
    if (
        len(predictions) != len(rows)
        or len(by_id) != len(labels)
        or predictions.keys() != by_id.keys()
    ):
        raise ValueError("Duplicate or mismatched historical IDs")
    return predictions, by_id


def prepare(root: Path, config_path: Path) -> dict[str, Any]:
    config = load_config(config_path)
    output = root / config.output_dir
    if output.exists():
        verify_identity(root, config_path, output)
        return {"status": "PREPARED_EXISTING", "output": str(output)}
    cases = _loaded(root, config)
    inputs: dict[str, str] = {}

    def track(path: Path) -> Path:
        inputs[str(path.resolve())] = sha256_file(path)
        return path

    for path in (
        config.spider_manifest,
        config.olist_manifest,
        config.review_ledger,
        config.olist_database,
    ):
        track(root / path)
    for name in ("dev.json", "tables.json"):
        track(root / config.spider_root / name)
    catalogs: dict[str, CatalogSnapshot] = {}
    runtime: list[dict[str, Any]] = []
    coverage: Counter[str] = Counter()
    for suite, suite_cases in cases.items():
        historical, labels = _historical(root, config, suite)
        if set(historical) != {case.id for case in suite_cases}:
            raise ValueError("Manifest/prediction ID coverage mismatch")
        for ending in ("jsonl", "-report.json"):
            filename = (
                f"composite-{suite}.{ending}" if ending == "jsonl" else f"composite-{suite}{ending}"
            )
            track(root / config.historical_dir / filename)
        for case in suite_cases:
            db = getattr(case, "db_id", "olist")
            if db not in catalogs:
                base = root / config.index_root / db
                version = read_json(track(base / "active.json"))["version_id"]
                path = track(base / "versions" / version / "catalog.json")
                catalogs[db] = CatalogSnapshot.model_validate_json(path.read_text())
                if suite == "spider":
                    track(root / config.spider_root / "database" / db / f"{db}.sqlite")
            saved = historical[case.id]
            selected = saved["assessment"]["selected_candidate_index"]
            sql = (
                saved["assessment"]["evaluations"][selected]["raw_sql"]
                if selected is not None
                else None
            )
            coverage[suite] += 1
            coverage["sql"] += sql is not None
            coverage["correct_controls"] += bool(labels[case.id]["result_correct"])
            # The wrapper ID stays outside the strict runtime boundary.
            runtime.append(
                {
                    "id": case.id,
                    "suite": suite,
                    "db_id": db,
                    "payload": ProjectionInput(
                        question=case.question, sql=sql, catalog=catalogs[db]
                    ).model_dump(mode="json")
                    if sql is not None
                    else None,
                }
            )
    if dict(coverage) != {"spider": 200, "sql": 259, "correct_controls": 205, "olist": 60}:
        raise ValueError(f"Unexpected C0 cohort: {coverage}")
    write_json(output / "inputs.json", runtime)
    identity = {
        "revision": config.revision,
        "source": source_identity(root, config_path),
        "inputs": inputs,
        "runtime_inputs_sha256": sha256_file(output / "inputs.json"),
        "coverage": dict(coverage),
    }
    write_json(output / "identity.json", identity)
    return {"status": "PREPARED", "coverage": dict(coverage), "output": str(output)}


def replay(root: Path, config_path: Path) -> dict[str, Any]:
    config = load_config(config_path)
    output = root / config.output_dir
    verify_identity(root, config_path, output)
    baseline = read_json(output / "baseline-summary.json")
    if baseline["baseline_replay_mismatches"] or baseline["manifest_N"] != 260:
        raise ValueError("A requires a complete matching baseline replay first")
    started = time.monotonic()
    results = []
    for row in read_json(output / "inputs.json"):
        payload = row["payload"]
        result = {
            "id": row["id"],
            "suite": row["suite"],
            "review": None,
            "admitted": False,
            "attempted": False,
            "candidate_sql": payload["sql"] if payload else None,
            "admission_reason": "No selected SQL" if payload is None else "UNKNOWN: retain C0",
        }
        if payload is not None:
            request = ProjectionInput.model_validate(payload)
            before = time.monotonic()
            review = review_projection(request)
            result["review"] = review.model_dump(mode="json")
            result["review_seconds"] = time.monotonic() - before
            if review.contract.eligible and review.contract.planned_sql:
                sql = review.contract.planned_sql
                policy = SQLSafetyPolicy(resolve_derived_columns=True).evaluate(
                    sql, request.catalog
                )
                result["policy"] = policy.model_dump(mode="json")
                if policy.allowed:
                    result["attempted"] = True
                    database = (
                        root / config.olist_database
                        if row["suite"] == "olist"
                        else root
                        / config.spider_root
                        / "database"
                        / row["db_id"]
                        / f"{row['db_id']}.sqlite"
                    )
                    try:
                        with closing(_connect(database)) as connection:
                            _execute(
                                connection,
                                sql,
                                config.sql_timeout_seconds,
                                max_rows=config.max_rows,
                            )
                        result.update(
                            admitted=True,
                            candidate_sql=sql,
                            admission_reason=(
                                "Licensed edit passed read-only policy and bounded execution"
                            ),
                        )
                    except sqlite3.Error as exc:
                        result["admission_reason"] = f"Execution refused edit: {type(exc).__name__}"
                else:
                    result["admission_reason"] = policy.safe_message
        results.append(result)
    write_json(output / "interventions.json", results)
    write_json(
        output / "replay.json",
        {
            "seconds": time.monotonic() - started,
            "N": len(results),
            "model_calls": 0,
            "interventions_sha256": sha256_file(output / "interventions.json"),
        },
    )
    verify_identity(root, config_path, output)
    return {
        "N": len(results),
        "licensed": sum(bool(r["review"] and r["review"]["contract"]["eligible"]) for r in results),
        "admitted": sum(r["admitted"] for r in results),
        "model_calls": 0,
    }


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.text_factory = decode_sqlite_text
    connection.execute("PRAGMA query_only=ON")
    return connection


def confusion(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(
        "TP"
        if r["flagged"] and not r["c0_correct"]
        else "FP"
        if r["flagged"]
        else "TN"
        if r["c0_correct"]
        else "FN"
        for r in rows
    )
    tp, fp, fn, tn = (counts[k] for k in ("TP", "FP", "FN", "TN"))
    return {
        "N": len(rows),
        "TP": tp,
        "FP": fp,
        "FN": fn,
        "TN": tn,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
    }


def score(root: Path, config_path: Path, *, baseline_only: bool = False) -> dict[str, Any]:
    config = load_config(config_path)
    output = root / config.output_dir
    identity = verify_identity(root, config_path, output)
    started = time.monotonic()
    cases = _loaded(root, config)
    runtime = {row["id"]: row for row in read_json(output / "inputs.json")}
    interventions = (
        {}
        if baseline_only
        else {row["id"]: row for row in read_json(output / "interventions.json")}
    )
    if not baseline_only:
        replay_record = read_json(output / "replay.json")
        if replay_record["interventions_sha256"] != sha256_file(output / "interventions.json"):
            raise ValueError("Interventions changed since model-free replay")
    if not baseline_only and interventions.keys() != runtime.keys():
        raise ValueError("Incomplete intervention coverage")
    ledger = {row["id"]: row for row in read_json(root / config.review_ledger)}
    details: list[dict[str, Any]] = []
    mismatches: list[str] = []
    for suite, suite_cases in cases.items():
        historical, labels = _historical(root, config, suite)
        connections: dict[str, sqlite3.Connection] = {}
        try:
            for case in suite_cases:
                db = getattr(case, "db_id", "olist")
                if db not in connections:
                    path = (
                        root / config.olist_database
                        if suite == "olist"
                        else root / config.spider_root / "database" / db / f"{db}.sqlite"
                    )
                    connections[db] = _connect(path)
                connection = connections[db]
                try:
                    gold = _execute(
                        connection,
                        case.gold_sql,
                        config.sql_timeout_seconds,
                        max_rows=config.max_rows,
                    )
                except sqlite3.Error as exc:
                    raise ValueError(f"Bounded gold replay failed for {case.id}: {exc}") from exc
                saved = historical[case.id]
                selected = runtime[case.id]["payload"]
                c0_rows: list[list[Any]] = []
                c0_correct = False
                if selected is not None:
                    if suite == "spider":
                        c0_rows = _execute(
                            connection,
                            selected["sql"],
                            config.sql_timeout_seconds,
                            max_rows=config.max_rows,
                        )
                        c0_correct = saved["status"] == "SUCCEEDED" and execution_equal(
                            c0_rows, gold, ordered=_has_order(case.gold_sql)
                        )
                    else:
                        # Match original acceptance scorer: saved final result rows,
                        # not LIMIT-injected SQL, against freshly executed gold.
                        c0_rows = saved["result_rows"]
                        c0_correct = saved["status"] == "SUCCEEDED" and _rows_equal(
                            c0_rows,
                            gold,
                            order_matters=case.result_order_matters,
                            tolerance=case.tolerance,
                        )
                if c0_correct != labels[case.id]["result_correct"]:
                    mismatches.append(case.id)
                intervention = interventions.get(case.id)
                candidate_correct = c0_correct
                admitted = bool(intervention and intervention["admitted"])
                flagged = bool(
                    intervention
                    and intervention["review"]
                    and intervention["review"]["contract"]["eligible"]
                )
                if admitted and intervention is not None:
                    actual = _execute(
                        connection,
                        intervention["candidate_sql"],
                        config.sql_timeout_seconds,
                        max_rows=config.max_rows,
                    )
                    candidate_correct = (
                        execution_equal(actual, gold, ordered=_has_order(case.gold_sql))
                        if suite == "spider"
                        else _rows_equal(
                            actual,
                            gold,
                            order_matters=case.result_order_matters,
                            tolerance=case.tolerance,
                        )
                    )
                details.append(
                    {
                        "id": case.id,
                        "suite": suite,
                        "selected": selected is not None,
                        "c0_correct": c0_correct,
                        "candidate_correct": candidate_correct,
                        "flagged": flagged,
                        "admitted": admitted,
                        "attempted": bool(intervention and intervention["attempted"]),
                        "review_status": ledger.get(case.id, {}).get(
                            "review_status",
                            "EX_CORRECT_CONTROL" if c0_correct else "NO_SELECTED_SQL",
                        ),
                        "origin": labels[case.id].get("compute_origin"),
                        "expected_result_hash": hashlib.sha256(repr(gold).encode()).hexdigest(),
                    }
                )
        finally:
            for connection in connections.values():
                connection.close()
    if mismatches:
        raise ValueError(f"C0 label replay mismatch; do not advance: {mismatches}")
    summary: dict[str, Any] = {
        "revision": config.revision,
        "scope": "Historical saved-final-SQL intervention, not new end-to-end generation",
        "manifest_N": 260,
        "selected_N": 259,
        "model_calls": 0,
        "new_http_attempts": 0,
        "new_tokens": 0,
        "baseline_replay_mismatches": mismatches,
        "source_sha256": identity["source"]["sha256"],
        "suites": {},
    }
    for suite in ("spider", "olist"):
        group = [r for r in details if r["suite"] == suite]
        final = [r for r in group if r["selected"]]
        gains = [r["id"] for r in group if not r["c0_correct"] and r["candidate_correct"]]
        losses = [r["id"] for r in group if r["c0_correct"] and not r["candidate_correct"]]
        selected_correct_attempted = sum(r["admitted"] and r["c0_correct"] for r in group)
        summary["suites"][suite] = {
            "N": len(group),
            "selected_N": len(final),
            "c0_correct": sum(r["c0_correct"] for r in group),
            "candidate_correct": sum(r["candidate_correct"] for r in group),
            "gains": gains,
            "losses": losses,
            "licensed": sum(r["flagged"] for r in group),
            "attempted": sum(r["attempted"] for r in group),
            "admitted": sum(r["admitted"] for r in group),
            "unknown": sum(not r["flagged"] for r in final),
            "unchanged": sum(not r["admitted"] for r in group),
            "correct_controls": sum(r["c0_correct"] for r in group),
            "correct_attempted": selected_correct_attempted,
            "conditional_harm": len(losses) / selected_correct_attempted
            if selected_correct_attempted
            else None,
            "detector_final_ex_proxy": confusion(final),
            "detector_final_clear_reviewed": confusion(
                [
                    r
                    for r in final
                    if r["review_status"] in {"CLEAR_DIFFERENCE", "EX_CORRECT_CONTROL"}
                ]
            ),
            "prior_correct_loss_ledger": [r for r in group if r["id"] in losses],
        }
    summary["seconds"] = time.monotonic() - started
    summary["gate_A_useful_no_observed_loss"] = (
        not baseline_only
        and sum(len(s["gains"]) for s in summary["suites"].values()) > 0
        and not any(s["losses"] for s in summary["suites"].values())
    )
    summary["B_decision"] = (
        "NOT_NEEDED_UNDER_PLAN_GATE_A"
        if summary["gate_A_useful_no_observed_loss"]
        else "NOT_DECIDED"
    )
    verify_identity(root, config_path, output)
    write_json(output / ("baseline-summary.json" if baseline_only else "summary.json"), summary)
    write_json(
        output / ("baseline-details.json" if baseline_only else "scored-details.json"), details
    )
    return summary
