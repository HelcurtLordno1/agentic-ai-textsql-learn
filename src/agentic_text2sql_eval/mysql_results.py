"""Strict full-result comparison plus multi-layer diagnostic metrics for native MySQL runs."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from agentic_text2sql.adapters.mysql import MySQLRows


@dataclass(frozen=True)
class ResultDigest:
    rows: int
    columns: int | None
    sha256: str


@dataclass(frozen=True)
class DiagnosticComparison:
    relaxed_match: bool
    row_f1: float
    column_count_diff: int | None
    row_count_ratio: float | None
    table_f1: float | None = None
    column_recall: float | None = None
    join_recall: float | None = None


def result_digest(result: MySQLRows, *, ordered: bool) -> ResultDigest:
    encoded: Iterable[str] = (
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in result.rows
    )
    if not ordered:
        encoded = sorted(encoded)
    fingerprint = hashlib.sha256()
    for row in encoded:
        fingerprint.update(row.encode())
        fingerprint.update(b"\n")
    return ResultDigest(
        len(result.rows), len(result.columns) if result.rows else None, fingerprint.hexdigest()
    )


def result_outcome(
    candidate: ResultDigest, reference: ResultDigest
) -> Literal["match", "mismatch", "empty_agreement"]:
    if candidate != reference:
        return "mismatch"
    return "match" if candidate.rows else "empty_agreement"


def _relaxed_cell(value: str | None) -> str:
    if value is None:
        return "<NULL>"
    text = value.strip()
    if not text:
        return "<NULL>"
    try:
        num = float(text)
        return str(round(num, 2))
    except ValueError:
        return text.casefold()


def _normalized_row_signature(
    row: list[str | None], *, ignore_column_order: bool
) -> tuple[str, ...]:
    cells = [_relaxed_cell(c) for c in row]
    return tuple(sorted(cells)) if ignore_column_order else tuple(cells)


def _extract_sql_components(
    sql: str,
) -> tuple[set[str], set[str], set[frozenset[tuple[str, str]]]] | None:
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
    except SqlglotError:
        return None
    if not isinstance(tree, exp.Query):
        return None
    tables: set[str] = set()
    columns: set[str] = set()
    joins: set[frozenset[tuple[str, str]]] = set()
    for scope in traverse_scope(tree):
        aliases = {
            alias.casefold(): source.name.casefold()
            for alias, (_, source) in scope.selected_sources.items()
            if isinstance(source, exp.Table)
        }
        tables.update(aliases.values())
        for col in scope.columns:
            if col.is_star:
                continue
            columns.add(col.name.casefold())
        if isinstance(scope.expression, exp.Select):
            for join in scope.expression.args.get("joins", ()):
                on = join.args.get("on")
                if on is None:
                    continue
                for eq in on.find_all(exp.EQ):
                    left, right = eq.this, eq.expression
                    if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                        continue
                    lt = aliases.get(left.table.casefold(), left.table.casefold())
                    rt = aliases.get(right.table.casefold(), right.table.casefold())
                    if lt and rt and lt != rt:
                        joins.add(
                            frozenset({(lt, left.name.casefold()), (rt, right.name.casefold())})
                        )
    return tables, columns, joins


def compare_diagnostics(
    candidate: MySQLRows,
    reference: MySQLRows,
    *,
    ordered: bool,
    candidate_sql: str | None = None,
    reference_sql: str | None = None,
    max_rows_for_f1: int = 10_000,
) -> DiagnosticComparison:
    """Compute diagnostic relaxed EX, row F1, shape diff, and BEAVER subtask recalls."""
    cand_rows = candidate.rows[:max_rows_for_f1]
    ref_rows = reference.rows[:max_rows_for_f1]

    cand_cols = len(candidate.columns) if candidate.rows else None
    ref_cols = len(reference.columns) if reference.rows else None
    col_diff = (cand_cols - ref_cols) if (cand_cols is not None and ref_cols is not None) else None
    ratio = (
        round(len(candidate.rows) / len(reference.rows), 4)
        if reference.rows
        else (1.0 if not candidate.rows else None)
    )

    cand_sigs = Counter(_normalized_row_signature(r, ignore_column_order=True) for r in cand_rows)
    ref_sigs = Counter(_normalized_row_signature(r, ignore_column_order=True) for r in ref_rows)
    overlap = sum((cand_sigs & ref_sigs).values())
    total_cand = sum(cand_sigs.values())
    total_ref = sum(ref_sigs.values())
    if total_cand == 0 and total_ref == 0:
        row_f1 = 1.0
    elif overlap == 0:
        row_f1 = 0.0
    else:
        precision = overlap / total_cand
        recall = overlap / total_ref
        row_f1 = round(2 * precision * recall / (precision + recall), 4)

    if len(candidate.rows) == len(reference.rows) and col_diff in {0, None}:
        if ordered:
            c_ord = [_normalized_row_signature(r, ignore_column_order=True) for r in cand_rows]
            r_ord = [_normalized_row_signature(r, ignore_column_order=True) for r in ref_rows]
            relaxed_match = c_ord == r_ord and len(candidate.rows) <= max_rows_for_f1
        else:
            relaxed_match = cand_sigs == ref_sigs and len(candidate.rows) <= max_rows_for_f1
    else:
        relaxed_match = False

    table_f1 = col_recall = join_recall = None
    if candidate_sql and reference_sql:
        c_comp = _extract_sql_components(candidate_sql)
        r_comp = _extract_sql_components(reference_sql)
        if c_comp is not None and r_comp is not None:
            ct, cc, cj = c_comp
            rt, rc, rj = r_comp
            if rt:
                t_hit = len(ct & rt)
                tp = t_hit / len(ct) if ct else 0.0
                tr = t_hit / len(rt)
                table_f1 = round(2 * tp * tr / (tp + tr), 4) if (tp + tr) > 0 else 0.0
            if rc:
                col_recall = round(len(cc & rc) / len(rc), 4)
            if rj:
                join_recall = round(len(cj & rj) / len(rj), 4)

    return DiagnosticComparison(
        relaxed_match=relaxed_match,
        row_f1=row_f1,
        column_count_diff=col_diff,
        row_count_ratio=ratio,
        table_f1=table_f1,
        column_recall=col_recall,
        join_recall=join_recall,
    )
