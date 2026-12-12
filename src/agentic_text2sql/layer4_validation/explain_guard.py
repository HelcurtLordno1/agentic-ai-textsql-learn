"""Pre-execution EXPLAIN guard to catch Cartesian explosions before hitting query timeouts."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError
from agentic_text2sql.layer4_validation.executor import ReadOnlySQLiteExecutor


@dataclass(frozen=True)
class ExplainReport:
    safe: bool
    estimated_work: int
    full_scan_tables: tuple[str, ...] = ()
    bottleneck_tables: tuple[str, ...] = ()
    cte_blueprint: str | None = None
    warning: str | None = None


def check_mysql_explain(
    client: MySQLClient,
    sql: str,
    *,
    max_estimated_work: int = 50_000_000,
    timeout_seconds: float = 3.0,
) -> ExplainReport:
    """Run read-only MySQL EXPLAIN and flag unindexed Cartesian multi-table explosions."""
    try:
        res = client.fetch(f"EXPLAIN {sql}", timeout_seconds=timeout_seconds, max_bytes=128_000)
    except (MySQLQueryError, ValueError):
        return ExplainReport(safe=True, estimated_work=0)

    cols = {name.casefold(): idx for idx, name in enumerate(res.columns)}
    if "rows" not in cols or "type" not in cols:
        return ExplainReport(safe=True, estimated_work=0)

    id_idx = cols.get("id")
    table_idx = cols.get("table")
    type_idx = cols["type"]
    key_idx = cols.get("key")
    rows_idx = cols["rows"]
    extra_idx = cols.get("extra")

    block_work: dict[str, int] = defaultdict(lambda: 1)
    block_full_scans: dict[str, list[str]] = defaultdict(list)
    block_scan_sizes: dict[str, list[tuple[int, str]]] = defaultdict(list)
    block_hash_joins: dict[str, int] = defaultdict(int)
    block_bnl: dict[str, int] = defaultdict(int)

    for row in res.rows:
        if rows_idx >= len(row) or type_idx >= len(row):
            continue
        block_id = str(row[id_idx]) if (id_idx is not None and id_idx < len(row)) else "1"
        raw_rows = row[rows_idx]
        est = int(raw_rows) if (raw_rows is not None and str(raw_rows).isdigit()) else 1
        block_work[block_id] *= max(1, est)

        scan_type = str(row[type_idx] or "").upper()
        key_val = row[key_idx] if (key_idx is not None and key_idx < len(row)) else None
        extra_val = (
            str(row[extra_idx] or "") if (extra_idx is not None and extra_idx < len(row)) else ""
        )
        tbl = (
            str(row[table_idx] or "?") if (table_idx is not None and table_idx < len(row)) else "?"
        )
        if scan_type == "ALL" and not key_val and est >= 500:
            block_full_scans[block_id].append(f"{tbl}(~{est})")
            block_scan_sizes[block_id].append((est, tbl))
            extra_low = extra_val.casefold()
            if "hash join" in extra_low:
                block_hash_joins[block_id] += 1
            if "block nested loop" in extra_low:
                block_bnl[block_id] += 1

    worst_block = max(block_work, key=lambda bid: block_work[bid], default="1")
    worst_work = block_work.get(worst_block, 0)
    worst_scans = tuple(block_full_scans.get(worst_block, ()))
    hash_count = block_hash_joins.get(worst_block, 0)

    # MySQL 8 equi-joins over 2 unindexed tables execute via O(N+M) hash join rather than O(N*M)
    # nested loops, unless falling back to Block Nested Loop or raw product reaches >=2.5B.
    has_bnl = block_bnl.get(worst_block, 0) > 0
    is_two_table_hash_join = len(worst_scans) == 2 and hash_count >= 1 and not has_bnl
    effective_limit = (
        max(max_estimated_work, 2_500_000_000) if is_two_table_hash_join else max_estimated_work
    )

    if worst_work > effective_limit and len(worst_scans) >= 2:
        ranked_scans = sorted(block_scan_sizes.get(worst_block, ()), reverse=True)
        top_names = tuple(dict.fromkeys(tbl for _, tbl in ranked_scans[:2]))
        blueprint = None
        if len(top_names) >= 2:
            t1, t2 = top_names[0], top_names[1]
            blueprint = (
                f"CTE Pre-Aggregation Blueprint: filter & GROUP BY/SELECT DISTINCT on the join "
                f"key inside separate CTEs for `{t1}` and `{t2}` FIRST so each CTE shrinks to "
                f"distinct entity keys, then JOIN those compact CTEs (never flat-join raw `{t1}` "
                f"x `{t2}`)."
            )
        elif top_names:
            t1 = top_names[0]
            blueprint = (
                f"CTE Pre-Aggregation Blueprint: filter & pre-aggregate `{t1}` inside a CTE "
                f"grouped by its join key BEFORE joining other tables."
            )
        warning_text = (
            f"EXPLAIN predicts a runaway join (~{worst_work:,} row combinations) across "
            f"unindexed full scans: {', '.join(worst_scans)}. "
            + (
                blueprint
                if blueprint
                else "Pre-aggregate CTEs at entity grain before joining or join on indexed columns."
            )
        )
        return ExplainReport(
            safe=False,
            estimated_work=worst_work,
            full_scan_tables=worst_scans,
            bottleneck_tables=top_names,
            cte_blueprint=blueprint,
            warning=warning_text,
        )
    return ExplainReport(safe=True, estimated_work=worst_work, full_scan_tables=worst_scans)


def verify_full_execution_safety(
    client: MySQLClient,
    sql: str,
    *,
    timeout_seconds: float = 8.0,
) -> tuple[bool, str | None]:
    """Verify an unbounded query completes within timeout without `sql_select_limit=200`.

    Catches queries that pass fast preview ONLY because `sql_select_limit=200` stopped early
    before hitting a full-table/multi-join timeout (`candidate_execution_error` during scoring).
    """
    clean_sql = sql.strip().rstrip(";")
    if not clean_sql:
        return True, None
    probe_sql = f"SELECT COUNT(*) AS _full_rows FROM ({clean_sql}) AS _exec_gate"
    try:
        client.fetch(probe_sql, timeout_seconds=timeout_seconds, max_bytes=32_000)
        return True, None
    except MySQLQueryError as exc:
        if exc.code == 3024 or "deadline" in str(exc).lower() or "timeout" in str(exc).lower():
            return (
                False,
                "Full unbounded execution timed out (only the first 200 preview rows finished). "
                "Pre-aggregate or filter large tables in separate CTEs before joining so the "
                "complete result set computes quickly without relying on LIMIT 200.",
            )
        # Non-timeout errors on wrapper (e.g. duplicate column names in derived table) are benign.
        return True, None
    except ValueError:
        return True, None


def check_sqlite_explain(
    database: Path,
    sql: str,
    *,
    timeout_seconds: float = 2.0,
) -> ExplainReport:
    """Run SQLite EXPLAIN QUERY PLAN and flag extreme multi-table full-scan joins."""
    executor = ReadOnlySQLiteExecutor(timeout_seconds=timeout_seconds, max_rows=64)
    try:
        preview = executor.execute(database, f"EXPLAIN QUERY PLAN {sql}")
    except (sqlite3.Error, ValueError):
        return ExplainReport(safe=True, estimated_work=0)

    full_scans: list[str] = []
    for row in preview.rows:
        detail = str(row[-1]) if row else ""
        if detail.startswith("SCAN ") and "USING" not in detail and "SUBQUERY" not in detail:
            full_scans.append(detail.removeprefix("SCAN ").strip())

    if len(full_scans) >= 4:
        return ExplainReport(
            safe=False,
            estimated_work=len(full_scans),
            full_scan_tables=tuple(full_scans),
            warning=(
                f"EXPLAIN QUERY PLAN shows {len(full_scans)} unindexed full table scans "
                f"({', '.join(full_scans[:5])}); verify join predicates and pre-aggregate CTEs."
            ),
        )
    return ExplainReport(
        safe=True, estimated_work=len(full_scans), full_scan_tables=tuple(full_scans)
    )
