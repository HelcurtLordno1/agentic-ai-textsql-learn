"""Replay the frozen DW baseline or score a fresh native arm, entirely offline."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from sqlglot.errors import ErrorLevel, SqlglotError

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, MySQLTarget
from agentic_text2sql.layer2_grounding.mysql_catalog import inspect_mysql
from agentic_text2sql.layer4_validation.mysql_policy import MySQLSafetyPolicy
from agentic_text2sql_eval.mysql_results import (
    compare_diagnostics,
    result_digest,
    result_outcome,
)
from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from scripts.prepare_beaver_dw import digest
from scripts.score_beaver_dw import (
    GOLD_SHA256,
    MYSQL,
    PIPE,
    catalog_queries,
    mysql_instance,
    select_statement,
)


def audit(
    local: Path,
    predictions: Path,
    output: Path,
    *,
    epoch: int,
    native: bool,
    baseline_scores: Path | None,
    diagnostic_prefix: int | None = None,
    cohort_manifest: Path | None = None,
    reference_timeout_seconds: float = 60.0,
) -> None:
    queries = catalog_queries(local)
    if cohort_manifest is not None:
        manifest = json.loads(cohort_manifest.read_text(encoding="utf-8"))
        by_id = {row["case_id"]: row for row in queries}
        if (
            len(manifest) != len(queries)
            or {row.get("case_id") for row in manifest} != set(by_id)
            or any(
                row != {"case_id": row["case_id"], "question": by_id[row["case_id"]]["question"]}
                for row in manifest
            )
        ):
            raise ValueError("Cohort manifest must contain the complete pinned ID/question roster")
        queries = [by_id[row["case_id"]] for row in manifest]
    cohort_total = len(queries)
    if diagnostic_prefix is not None:
        if not 1 <= diagnostic_prefix < cohort_total:
            raise ValueError("Diagnostic prefix must be smaller than the full cohort")
        queries = queries[:diagnostic_prefix]
    proposed = [json.loads(line) for line in predictions.read_text(encoding="utf-8").splitlines()]
    if [row["case_id"] for row in proposed] != [row["case_id"] for row in queries]:
        raise ValueError("Predictions must match the selected pinned cohort in order")
    previous = history = None
    snapshot_id = digest(local / "dw_mysql_dump.zip")
    arm = "legacy_sqlite_translated"
    if native:
        arms = {row.get("arm") for row in proposed}
        if len(arms) != 1 or None in arms:
            raise ValueError("Native predictions must have one explicit arm")
        arm = arms.pop()
    if baseline_scores is not None:
        history = json.loads(baseline_scores.read_text(encoding="utf-8"))
        if [row["case_id"] for row in history["results"]] != [row["case_id"] for row in queries]:
            raise ValueError("Baseline scores must have the same cohort and order")
        if native and (
            history.get("epoch_utc") != epoch or history.get("protocol") != "mysql-xml-v1"
        ):
            raise ValueError(
                "Native comparison requires a replayed baseline under the same protocol"
            )
        previous = {
            row["case_id"]: row.get("outcome") or row["a1"]["outcome"] for row in history["results"]
        }
    client = MySQLClient(MySQLTarget(MYSQL, "dw", "beaver_eval", PIPE, "PIPE"), epoch=epoch)
    records = []
    output.parent.mkdir(parents=True, exist_ok=True)
    with mysql_instance(local, output.with_suffix(".mysql.log")):
        catalog = inspect_mysql(client)
        metadata = client.target.schema + ":" + catalog.catalog_hash
        if (
            native
            and history is not None
            and (
                history.get("catalog") != metadata
                or history.get("snapshot_id") != snapshot_id
                or history.get("reference_sha256") != GOLD_SHA256
            )
        ):
            raise ValueError("Baseline catalog, snapshot or reference fingerprint differs")
        policy = MySQLSafetyPolicy()
        for row, candidate in zip(queries, proposed, strict=True):
            # Author SQL is pinned and trusted offline. It includes one reference using
            # session variables, which remain prohibited in model-generated SQL.
            ref_tree = select_statement(row["sql"], "mysql")
            ordered = ref_tree.args.get("order") is not None

            def fetch_rows(sql: str, *, timeout: float = 30.0):
                return client.fetch(sql, timeout_seconds=timeout, max_bytes=64 * 2**20)

            case = row["case_id"]
            record: dict[str, object] = {
                "case_id": case,
                "ordered": ordered,
                "status": candidate.get("status"),
                "error_class": candidate.get("error_class"),
            }
            if previous is not None:
                record["baseline_outcome"] = previous[case]
            try:
                ref_rows = fetch_rows(row["sql"], timeout=reference_timeout_seconds)
                ref_rows_again = fetch_rows(row["sql"], timeout=reference_timeout_seconds)
                reference = result_digest(ref_rows, ordered=ordered)
                reference_again = result_digest(ref_rows_again, ordered=ordered)
            except MySQLQueryError as exc:
                record.update(outcome="reference_error", error=str(exc), code=exc.code)
            else:
                record["reference"] = asdict(reference)
                record["reference_self_match"] = reference == reference_again
                sql = (
                    candidate.get("sql")
                    if native
                    else candidate.get("a1_sql", candidate.get("sql"))
                )
                if reference != reference_again:
                    record["outcome"] = "reference_unstable"
                elif not sql:
                    record["outcome"] = "no_valid_sql"
                else:
                    try:
                        if not native:
                            sql = select_statement(sql, "sqlite").sql(
                                dialect="mysql", unsupported_level=ErrorLevel.RAISE
                            )
                        select_statement(sql, "mysql")
                        if native:
                            decision = policy.evaluate(sql, catalog)
                            if not decision.allowed:
                                raise ValueError(decision.safe_message)
                        cand_rows = fetch_rows(sql, timeout=30.0)
                        actual = result_digest(cand_rows, ordered=ordered)
                        record["candidate"] = asdict(actual)
                        record["outcome"] = result_outcome(actual, reference)
                        record["diagnostics"] = asdict(
                            compare_diagnostics(
                                cand_rows,
                                ref_rows,
                                ordered=ordered,
                                candidate_sql=sql,
                                reference_sql=row["sql"],
                            )
                        )
                    except (MySQLQueryError, ValueError, SqlglotError) as exc:
                        record.update(outcome="candidate_execution_error", error=str(exc))
                        if isinstance(exc, MySQLQueryError):
                            record["code"] = exc.code
            records.append(record)
            print(case, record["outcome"], flush=True)
    diag_rows = [row["diagnostics"] for row in records if isinstance(row.get("diagnostics"), dict)]

    def _mean(key: str) -> float | None:
        vals = [float(d[key]) for d in diag_rows if isinstance(d.get(key), (int, float))]
        return round(sum(vals) / len(vals), 4) if vals else None

    atomic_json(
        output,
        {
            "protocol": "mysql-xml-v1",
            "catalog": metadata,
            "cohort": len(queries),
            "cohort_total": cohort_total,
            "snapshot_id": snapshot_id,
            "epoch_utc": epoch,
            "reference_sha256": GOLD_SHA256,
            "prediction_sha256": digest(predictions),
            "cohort_manifest_sha256": digest(cohort_manifest) if cohort_manifest else None,
            "baseline_scores_sha256": digest(baseline_scores) if baseline_scores else None,
            "arm": arm,
            **(
                {
                    "strict_ex_target": 50,
                    "target_met": sum(r["outcome"] == "match" for r in records) >= 50
                    and all(r.get("reference_self_match") is True for r in records),
                }
                if arm == "native-evidence" and len(records) == cohort_total
                else {}
            ),
            "reference_self_matches": sum(
                row.get("reference_self_match") is True for row in records
            ),
            "counts": dict(Counter(str(row["outcome"]) for row in records)),
            "diagnostic_summary": {
                "evaluated": len(diag_rows),
                "relaxed_matches": sum(bool(d.get("relaxed_match")) for d in diag_rows),
                "mean_row_f1": _mean("row_f1"),
                "mean_table_f1": _mean("table_f1"),
                "mean_column_recall": _mean("column_recall"),
                "mean_join_recall": _mean("join_recall"),
            },
            "gains": [
                r["case_id"]
                for r in records
                if previous is not None
                and r["outcome"] == "match"
                and r["baseline_outcome"] != "match"
            ],
            "losses": [
                r["case_id"]
                for r in records
                if r.get("baseline_outcome") == "match" and r["outcome"] != "match"
            ],
            "results": records,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("local", type=Path)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--epoch", type=int, required=True)
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--diagnostic-prefix", type=int)
    parser.add_argument("--cohort-manifest", type=Path)
    parser.add_argument("--baseline-scores", type=Path)
    parser.add_argument("--reference-timeout", type=float, default=60.0)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a fresh score output")
    audit(
        args.local.resolve(),
        args.predictions,
        args.output,
        epoch=args.epoch,
        native=args.native,
        baseline_scores=args.baseline_scores,
        diagnostic_prefix=args.diagnostic_prefix,
        cohort_manifest=args.cohort_manifest,
        reference_timeout_seconds=args.reference_timeout,
    )
