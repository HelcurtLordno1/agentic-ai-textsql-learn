"""Score saved B interventions only after owned model/server cleanup."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter

from agentic_text2sql_eval.olist_acceptance import _rows_equal, load_olist_acceptance
from agentic_text2sql_eval.runtime_checkpoint import atomic_json
from agentic_text2sql_eval.saved_sql_intervention import read_json
from agentic_text2sql_eval.spider_release import _execute, _has_order, execution_equal
from scripts.run_guarded_semantic import DIRECTORY, ROOT, checked_plan


def main():
    plan = checked_plan()
    state = read_json(DIRECTORY / "state.json")
    if state["phase"] not in {"PAUSED", "DIAGNOSTIC_COMPLETE", "COMPLETE"}:
        raise ValueError("Scoring requires owned cleanup and a quiescent state")
    rows = [json.loads(s) for s in (DIRECTORY / "predictions.jsonl").read_text().splitlines()]
    if len(rows) not in {2, 40, 260}:
        raise ValueError("Only completed pilots/diagnostic/full are scored")
    cases = {
        r["id"]: r for r in read_json(ROOT / "data/artifacts/mentor-audit-20261029/cases.json")
    }
    baseline = {
        r["id"]: r
        for r in read_json(ROOT / "data/artifacts/mentor-semantic-20261105/r2/scored-details.json")
    }
    olist = {
        r.id: r for r in load_olist_acceptance(ROOT / "evals/configs/olist-acceptance-60.jsonl")
    }
    a_outputs = {
        r["id"]: r
        for r in read_json(ROOT / "data/artifacts/mentor-semantic-20261105/r2/interventions.json")
    }
    review = {
        r["id"]: r
        for r in read_json(ROOT / "data/artifacts/mentor-audit-20261029/error_review.json")
    }
    details = []
    started = time.monotonic()
    for row in rows:
        c = cases[row["case_id"]]
        b = baseline[c["id"]]
        correct = b["c0_correct"]
        admitted = False
        error = None
        if row["sql"]:
            path = (
                ROOT / "data/processed/olist.sqlite"
                if c["suite"] == "olist"
                else ROOT
                / "data/raw/spider/spider_data/database"
                / c["db_id"]
                / f"{c['db_id']}.sqlite"
            )
            connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                connection.execute("PRAGMA query_only=ON")
                actual = _execute(connection, row["sql"], 180)
                admitted = True
                gold = _execute(connection, c["reference_sql"], 180)
                correct = (
                    execution_equal(actual, gold, ordered=_has_order(c["reference_sql"]))
                    if c["suite"] == "spider"
                    else _rows_equal(
                        actual,
                        gold,
                        order_matters=olist[c["id"]].result_order_matters,
                        tolerance=olist[c["id"]].tolerance,
                    )
                )
            except sqlite3.Error as exc:
                error = str(exc)
                correct = b["c0_correct"]
            finally:
                connection.close()
        if row.get("combined_origin") == "A":
            if (
                not a_outputs[c["id"]]["admitted"]
                or row["combined_sql"] != a_outputs[c["id"]]["candidate_sql"]
            ):
                raise ValueError("A fallback differs from preserved intervention")
            combined_correct = b["candidate_correct"]
        else:
            combined_correct = correct
        details.append(
            {
                "id": c["id"],
                "suite": c["suite"],
                "c0_correct": b["c0_correct"],
                "a_correct": b["candidate_correct"],
                "b_correct": correct,
                "combined_correct": combined_correct,
                "combined_origin": row.get("combined_origin"),
                "a_flagged": a_outputs[c["id"]]["admitted"],
                "review_status": review.get(c["id"], {}).get("review_status"),
                "admitted": admitted,
                "flagged": bool(row["sql"] or row.get("findings")),
                "error": error,
            }
        )
    totals = Counter()
    for r in details:
        totals["gain_vs_c0"] += not r["c0_correct"] and r["b_correct"]
        totals["loss_vs_c0"] += r["c0_correct"] and not r["b_correct"]
        totals["gain_vs_a"] += not r["a_correct"] and r["b_correct"]
        totals["loss_vs_a"] += r["a_correct"] and not r["b_correct"]
        totals["combined_gain_vs_a"] += not r["a_correct"] and r["combined_correct"]
        totals["combined_loss_vs_a"] += r["a_correct"] and not r["combined_correct"]
        totals["combined_loss_vs_c0"] += r["c0_correct"] and not r["combined_correct"]
        totals["new_clear_detector_tp"] += (
            r["flagged"]
            and not r["a_flagged"]
            and not r["c0_correct"]
            and r["review_status"] == "CLEAR_DIFFERENCE"
        )
        totals["detector_fp"] += r["flagged"] and r["c0_correct"]
    quality = (
        len(rows) >= 40
        and (
            totals["combined_gain_vs_a"] > 0
            or (totals["new_clear_detector_tp"] > 0 and totals["detector_fp"] == 0)
        )
        and totals["combined_loss_vs_c0"] == 0
        and totals["combined_loss_vs_a"] == 0
        and not any(r["error"] for r in details)
    )
    summary = {
        "N": len(rows),
        "paired": dict(totals),
        "quality_pass": quality,
        "details": details,
        "seconds": time.monotonic() - started,
        "model_calls": sum(len(r["attempts"]) for r in rows),
        "guarded_wall_seconds": sum(r["wall_seconds"] for r in rows),
        "service_seconds": sum(r.get("service_seconds", 0) for r in rows),
    }
    atomic_json(DIRECTORY / f"score-{len(rows)}.json", summary)
    if quality:
        atomic_json(
            DIRECTORY / "quality-pass.json",
            {"source": plan["source"], "scored_N": len(rows), "passed": True},
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
