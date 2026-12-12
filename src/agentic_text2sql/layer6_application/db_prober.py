"""Strictly read-only bounded DB exploration, literal lookup, sampling, and join overlap probes."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, quote_mysql
from agentic_text2sql.adapters.sqlite_text import decode_sqlite_text
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.layer2_grounding.value_index import ValueHit, extract_quoted_literals
from agentic_text2sql.layer2_grounding.warehouse_cards import is_historical_table
from agentic_text2sql.layer2_grounding.warehouse_grounding import _terms
from agentic_text2sql.layer2_grounding.warehouse_ontology import _cluster_stem
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship
from agentic_text2sql.layer4_validation.executor import ReadOnlySQLiteExecutor
from agentic_text2sql.layer4_validation.mysql_policy import MySQLSafetyPolicy, parse_mysql_read
from agentic_text2sql.layer4_validation.parser import SQLParseError, parse_one
from agentic_text2sql.layer4_validation.policy import SQLSafetyPolicy
from agentic_text2sql.layer4_validation.warehouse_intent_shadow import IntentChecks

_PRIVATE_COL_WORDS = {"password", "passwd", "secret", "ssn", "token", "salt", "hash"}
_SKIP_JOIN_TOKENS = {"", "(null)", "null", "n/a", "na", "none", "nan", "y", "n", "0", "1", "-"}
_JOIN_COL_SUFFIXES = (
    "_id",
    "_key",
    "_code",
    "_name",
    "_member",
    "_email",
    "_address",
    "_user",
    "_login",
    "_department",
    "_dept",
    "_number",
    "_room",
    "_building",
)
_NON_JOIN_SUFFIXES = ("_date", "_time", "_timestamp", "_counter", "_count", "_flag", "_load_date")


@dataclass(frozen=True)
class ProbeOutcome:
    sql: str
    ok: bool
    columns: list[str]
    rows: list[list[Any]]
    error: str | None = None

    def format_compact(self, *, max_rows: int = 3, max_cell_chars: int = 32) -> str:
        if not self.ok:
            return f"PROBE `{self.sql}` -> ERROR: {self.error}"
        if not self.rows:
            return f"PROBE `{self.sql}` -> 0 rows (cols={self.columns})"
        trimmed = [
            [None if cell is None else str(cell)[:max_cell_chars] for cell in row[:8]]
            for row in self.rows[:max_rows]
        ]
        return (
            f"PROBE `{self.sql}` -> cols={self.columns[:8]} "
            f"rows={json.dumps(trimmed, ensure_ascii=False)}"
        )


def _escape_mysql_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "''")


def _is_text_column(col: ColumnInfo) -> bool:
    dtype = col.data_type.casefold()
    if not any(tok in dtype for tok in ("char", "text", "enum", "str", "clob")):
        return False
    col_words = set(re.findall(r"[a-z]+", col.name.casefold()))
    return not bool(col_words & _PRIVATE_COL_WORDS)


def _is_join_candidate_column(col: ColumnInfo) -> bool:
    lname = col.name.casefold()
    col_words = set(re.findall(r"[a-z]+", lname))
    if col_words & _PRIVATE_COL_WORDS:
        return False
    if lname.endswith(_NON_JOIN_SUFFIXES) or lname.startswith("is_"):
        return False
    if col.primary_key_position:
        return True
    return lname.endswith(_JOIN_COL_SUFFIXES) or lname in {
        "department",
        "owner",
        "email",
        "full_name",
        "member",
        "username",
        "mit_id",
    }


def _cap_probe_sql(sql: str, *, dialect: str, max_rows: int = 15) -> str:
    tree = parse_mysql_read(sql) if dialect == "mysql" else parse_one(sql)
    if isinstance(tree, exp.Select):
        existing = tree.args.get("limit")
        if existing is None:
            tree = tree.limit(max_rows)
        elif isinstance(existing.expression, exp.Literal) and existing.expression.is_int:
            val = int(existing.expression.this)
            if val > max_rows:
                tree = tree.limit(max_rows)
    return tree.sql(dialect=dialect)


def run_mysql_probe(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    sql: str,
    *,
    max_rows: int = 15,
    timeout_seconds: float = 3.0,
) -> ProbeOutcome:
    """Validate and execute one strictly read-only bounded probe on MySQL."""
    decision = MySQLSafetyPolicy().evaluate(sql, catalog, require_source=True)
    if not decision.allowed or decision.normalized_sql is None:
        return ProbeOutcome(sql=sql, ok=False, columns=[], rows=[], error=decision.safe_message)
    try:
        bounded = _cap_probe_sql(decision.normalized_sql, dialect="mysql", max_rows=max_rows)
        res = client.fetch(bounded, timeout_seconds=timeout_seconds, max_bytes=128_000)
        return ProbeOutcome(
            sql=bounded,
            ok=True,
            columns=res.columns,
            rows=[list(row) for row in res.rows[:max_rows]],
        )
    except (MySQLQueryError, ValueError, PermissionError) as exc:
        return ProbeOutcome(sql=sql, ok=False, columns=[], rows=[], error=str(exc))


def run_sqlite_probe(
    database: Path,
    catalog: CatalogSnapshot,
    sql: str,
    *,
    max_rows: int = 15,
    timeout_seconds: float = 3.0,
) -> ProbeOutcome:
    """Validate and execute one strictly read-only bounded probe on SQLite."""
    policy = SQLSafetyPolicy(default_limit=max_rows, resolve_derived_columns=True)
    decision = policy.evaluate(sql, catalog)
    if not decision.allowed or decision.normalized_sql is None:
        return ProbeOutcome(sql=sql, ok=False, columns=[], rows=[], error=decision.safe_message)
    try:
        bounded = _cap_probe_sql(decision.normalized_sql, dialect="sqlite", max_rows=max_rows)
        executor = ReadOnlySQLiteExecutor(timeout_seconds=timeout_seconds, max_rows=max_rows)
        preview = executor.execute(database, bounded)
        return ProbeOutcome(
            sql=bounded,
            ok=True,
            columns=preview.columns,
            rows=preview.rows[:max_rows],
        )
    except (SQLParseError, ValueError, PermissionError, sqlite3.Error) as exc:
        return ProbeOutcome(sql=sql, ok=False, columns=[], rows=[], error=str(exc))


def _rank_literal_columns(
    catalog: CatalogSnapshot,
    question: str,
    *,
    max_per_table: int = 2,
    allowed_tables: set[str] | None = None,
    table_rows: dict[str, int] | None = None,
) -> list[tuple[TableInfo, ColumnInfo]]:
    q_terms = _terms(question)
    rows_map = table_rows or {}
    allowed_cf = {t.casefold() for t in allowed_tables} if allowed_tables is not None else None
    scored: list[tuple[float, str, str, TableInfo, ColumnInfo]] = []
    for table in catalog.tables:
        if table.kind != "table" or is_historical_table(table.name):
            continue
        if allowed_cf is not None and table.name.casefold() not in allowed_cf:
            continue
        cluster_terms = _terms(_cluster_stem(table.name))
        table_terms = _terms(table.name)
        table_score = len(q_terms & cluster_terms) * 5.0 + len(q_terms & table_terms) * 3.5
        # Scale-aware priority: prefer DIM/MED tables over mega-FACT tables during literal lookup.
        approx = rows_map.get(table.name, 0)
        scale_bonus = 2.0 if 0 < approx <= 5_000 else (-2.0 if approx > 100_000 else 0.0)
        table_cols: list[tuple[float, str, str, TableInfo, ColumnInfo]] = []
        for col in table.columns:
            if not _is_text_column(col):
                continue
            cname = col.name.casefold()
            col_terms = _terms(col.name)
            col_score = len(q_terms & col_terms) * 3.0
            if cname.endswith(("_name", "_title")):
                col_score += 2.5
            elif cname.endswith(("_code", "_key", "_id")):
                col_score += 1.5
            elif cname.endswith(("_desc", "_description", "_label", "_number")):
                col_score += 0.8
            total = table_score + col_score + scale_bonus
            if total > 0:
                table_cols.append((-total, table.name, col.name, table, col))
        table_cols.sort(key=lambda item: (item[0], item[1], item[2]))
        scored.extend(table_cols[:max_per_table])
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [(t, c) for _, _, _, t, c in scored]


def probe_mysql_literals(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    question: str,
    *,
    existing_hits: tuple[ValueHit, ...] = (),
    allowed_tables: set[str] | None = None,
    table_rows: dict[str, int] | None = None,
    max_columns: int = 24,
    timeout_seconds: float = 1.5,
) -> tuple[ValueHit, ...]:
    """Deterministically locate quoted literals in MySQL when offline FTS5 missed long-tail rows."""
    literals = extract_quoted_literals(question)
    if not literals:
        return ()
    covered = {hit.value.casefold() for hit in existing_hits}
    missing = [lit for lit in literals if lit.casefold() not in covered]
    if not missing:
        return ()
    ranked_cols = _rank_literal_columns(
        catalog, question, allowed_tables=allowed_tables, table_rows=table_rows
    )[:max_columns]
    # RSL-SQL recall hedge: if domain-scoped candidates are sparse, append remaining catalog cols.
    if allowed_tables is not None and len(ranked_cols) < max_columns:
        seen = {(t.name, c.name) for t, c in ranked_cols}
        for t, c in _rank_literal_columns(catalog, question, table_rows=table_rows):
            if (t.name, c.name) not in seen:
                ranked_cols.append((t, c))
                seen.add((t.name, c.name))
                if len(ranked_cols) >= max_columns:
                    break
    found: list[ValueHit] = []
    for lit in missing:
        escaped = _escape_mysql_literal(lit)
        matched_tables: set[str] = set()
        for table, col in ranked_cols:
            if len(matched_tables) >= 2:
                break
            qt = quote_mysql(table.name)
            qc = quote_mysql(col.name)
            sql = (
                f"SELECT {qc}, COUNT(*) AS cnt FROM {qt} "
                f"WHERE {qc} = '{escaped}' GROUP BY {qc} LIMIT 3"
            )
            try:
                res = client.fetch(sql, timeout_seconds=timeout_seconds, max_bytes=32_000)
            except MySQLQueryError:
                continue
            for raw_val, raw_cnt in res.rows:
                if raw_val is None:
                    continue
                found.append(
                    ValueHit(
                        table=table.name,
                        column=col.name,
                        value=str(raw_val),
                        support=int(raw_cnt or "1"),
                        score=40.0,
                        matched_phrase=lit,
                    )
                )
                matched_tables.add(table.name)
    return tuple(found)


def resolve_mysql_named_values(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    question: str,
    checks: IntentChecks,
    *,
    allowed_tables: set[str],
    table_rows: dict[str, int],
) -> IntentChecks:
    """Find long-tail names on a scoped label column, for shadow observations only."""
    if not any(named.binding is None for named in checks.named_values):
        return checks
    eligible = {table for table in allowed_tables if 0 < table_rows.get(table, 0) <= 125_000}
    resolved = list(checks.named_values)
    unresolved = [idx for idx, name in enumerate(resolved) if name.binding is None][:2]
    for idx in unresolved:
        named = resolved[idx]
        tokens = re.findall(r"[a-z0-9]+", named.phrase.casefold())
        if (
            not named.owner_terms
            or not 2 <= len(tokens) <= 6
            or any(len(word) < 2 for word in tokens)
        ):
            continue
        owner_terms = set(named.owner_terms)
        owner_tables = {
            table
            for table in eligible
            if owner_terms.intersection(re.findall(r"[a-z]+", table.casefold()))
        }
        labels = [
            (table, column)
            for table, column in _rank_literal_columns(
                catalog, question, allowed_tables=owner_tables, table_rows=table_rows
            )
            if column.name.casefold().split("_")[-1] in {"name", "title", "label"}
        ][:2]
        matches: list[ValueHit] = []
        for table, column in labels:
            qt, qc = quote_mysql(table.name), quote_mysql(column.name)
            pattern = "%".join(tokens)
            sql = f"SELECT DISTINCT {qc} FROM {qt} WHERE LOWER({qc}) LIKE '%{pattern}%' LIMIT 2"
            try:
                result = client.fetch(sql, timeout_seconds=1.0, max_bytes=4096)
            except MySQLQueryError:
                break
            if len(result.rows) > 1:
                break
            if result.rows and (value := result.rows[0][0]) is not None:
                normalized = " ".join(re.findall(r"[a-z0-9]+", value.casefold()))
                if f" {' '.join(tokens)} " in f" {normalized} ":
                    matches.append(ValueHit(table.name, column.name, value, 1, 0, named.phrase))
        else:
            if len(matches) == 1:
                resolved[idx] = replace(named, binding=matches[0])
    return replace(checks, named_values=tuple(resolved))


def probe_sqlite_literals(
    database: Path,
    catalog: CatalogSnapshot,
    question: str,
    *,
    existing_hits: tuple[ValueHit, ...] = (),
    max_columns: int = 20,
) -> tuple[ValueHit, ...]:
    """Locate quoted literals in SQLite when offline FTS5 missed long-tail rows."""
    literals = extract_quoted_literals(question)
    if not literals:
        return ()
    covered = {hit.value.casefold() for hit in existing_hits}
    missing = [lit for lit in literals if lit.casefold() not in covered]
    if not missing:
        return ()
    ranked_cols = _rank_literal_columns(catalog, question)[:max_columns]
    uri = f"file:{database.resolve().as_uri().removeprefix('file:')}?mode=ro"
    found: list[ValueHit] = []
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.text_factory = decode_sqlite_text
        conn.execute("PRAGMA query_only=ON")
        for lit in missing:
            matched_tables: set[str] = set()
            for table, col in ranked_cols:
                if len(matched_tables) >= 2:
                    break
                qt = '"' + table.name.replace('"', '""') + '"'
                qc = '"' + col.name.replace('"', '""') + '"'
                try:
                    rows = conn.execute(
                        f"SELECT {qc}, COUNT(*) FROM {qt} "
                        f"WHERE LOWER({qc}) = LOWER(?) GROUP BY {qc} LIMIT 3",
                        (lit,),
                    ).fetchall()
                except sqlite3.Error:
                    continue
                for raw_val, raw_cnt in rows:
                    if raw_val is None:
                        continue
                    found.append(
                        ValueHit(
                            table=table.name,
                            column=col.name,
                            value=str(raw_val),
                            support=int(raw_cnt or 1),
                            score=40.0,
                            matched_phrase=lit,
                        )
                    )
                    matched_tables.add(table.name)
    return tuple(found)


def sample_mysql_tables(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    tables: tuple[str, ...],
    *,
    question: str = "",
    value_hits: tuple[ValueHit, ...] = (),
    max_rows: int = 2,
    max_cols: int = 10,
    max_cell_chars: int = 36,
    timeout_seconds: float = 1.5,
) -> tuple[str, ...]:
    """Fetch tiny compact sample rows for selected MySQL tables without LLM calls."""
    by_name = {t.name: t for t in catalog.tables}
    q_terms = _terms(question)
    hits_by_table: dict[str, ValueHit] = {}
    for hit in value_hits:
        hits_by_table.setdefault(hit.table, hit)

    notes: list[str] = []
    for tname in tables[:8]:
        table = by_name.get(tname)
        if table is None:
            continue
        pks = [c.name for c in table.columns if c.primary_key_position]
        matched = [c.name for c in table.columns if q_terms & _terms(c.name) and c.name not in pks]
        keys = [
            c.name
            for c in table.columns
            if c.name not in pks and c.name not in matched and _is_join_candidate_column(c)
        ]
        rest = [
            c.name
            for c in table.columns
            if c.name not in pks and c.name not in matched and c.name not in keys
        ]
        chosen_cols = (pks + matched + keys + rest)[:max_cols]
        table_hit = hits_by_table.get(tname)
        if table_hit is not None and table_hit.column not in chosen_cols:
            chosen_cols = [table_hit.column, *chosen_cols[: max_cols - 1]]
        if not chosen_cols:
            continue
        col_sql = ", ".join(quote_mysql(c) for c in chosen_cols)
        qt = quote_mysql(tname)
        rows_out: list[list[str | None]] = []
        cols_out: list[str] = []
        if table_hit is not None:
            escaped = _escape_mysql_literal(table_hit.value)
            try:
                res = client.fetch(
                    f"SELECT {col_sql} FROM {qt} "
                    f"WHERE {quote_mysql(table_hit.column)} = '{escaped}' LIMIT {max_rows}",
                    timeout_seconds=timeout_seconds,
                    max_bytes=64_000,
                )
                cols_out = res.columns
                rows_out = list(res.rows[:max_rows])
            except MySQLQueryError:
                pass
        if not rows_out:
            try:
                res = client.fetch(
                    f"SELECT {col_sql} FROM {qt} LIMIT {max_rows}",
                    timeout_seconds=timeout_seconds,
                    max_bytes=64_000,
                )
                cols_out = res.columns
                rows_out = list(res.rows[:max_rows])
            except MySQLQueryError:
                continue
        if not rows_out:
            continue
        rendered_rows: list[str] = []
        for row in rows_out:
            pairs = [
                f"{col}={str(val)[:max_cell_chars]!r}"
                for col, val in zip(cols_out, row, strict=False)
                if val is not None and str(val).strip() != ""
            ]
            if pairs:
                rendered_rows.append(", ".join(pairs[:6]))
        if rendered_rows:
            line = f"SAMPLE {tname}: " + " | ".join(rendered_rows)
            notes.append(line[:240])
    return tuple(notes)


def _connected_components(
    tables: tuple[str, ...], edges: tuple[Relationship, ...]
) -> list[set[str]]:
    table_set = set(tables)
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        if edge.source_table in table_set and edge.target_table in table_set:
            adj[edge.source_table].add(edge.target_table)
            adj[edge.target_table].add(edge.source_table)
    visited: set[str] = set()
    components: list[set[str]] = []
    for tname in tables:
        if tname in visited:
            continue
        comp: set[str] = set()
        stack = [tname]
        while stack:
            cur = stack.pop()
            if cur in comp:
                continue
            comp.add(cur)
            visited.add(cur)
            stack.extend(adj[cur] - comp)
        components.append(comp)
    return components


def _value_shape(values: list[str]) -> str:
    if not values:
        return "empty"
    if all("@" in v for v in values):
        return "email"
    if all(v.isdigit() for v in values):
        return "digits"
    if any(" " in v or "," in v for v in values):
        return "multiword"
    return "token"


def probe_mysql_join_overlaps(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    tables: tuple[str, ...],
    known_edges: tuple[Relationship, ...],
    *,
    value_hits: tuple[ValueHit, ...] = (),
    anchor_filters: dict[str, tuple[str, tuple[str, ...]]] | None = None,
    exclude_columns: set[tuple[str, str]] | None = None,
    max_checks: int = 40,
    timeout_seconds: float = 1.5,
) -> tuple[str, ...]:
    """Discover the single best verified join-key value overlap per disconnected table pair."""
    components = _connected_components(tables, known_edges)
    if len(components) <= 1:
        return ()
    by_name = {t.name: t for t in catalog.tables}
    excluded = exclude_columns or set()
    anchors = anchor_filters or {}
    hits_by_table: dict[str, ValueHit] = {}
    for hit in value_hits:
        hits_by_table.setdefault(hit.table, hit)

    def _col_priority(col: ColumnInfo) -> tuple[int, str]:
        lname = col.name.casefold()
        if any(k in lname for k in ("email", "member", "full_name", "user", "login")):
            return (0, lname)
        if any(k in lname for k in ("_id", "_key", "_code")):
            return (1, lname)
        if any(k in lname for k in ("first_name", "middle_name", "last_name")):
            return (3, lname)
        return (2, lname)

    # Fetch up to 40 clean sample values per join-candidate column in each selected table.
    col_samples: dict[tuple[str, str], list[str]] = {}
    for tname in tables[:8]:
        table = by_name.get(tname)
        if table is None:
            continue
        candidates = sorted(
            (
                c
                for c in table.columns
                if _is_join_candidate_column(c) and (tname, c.name) not in excluded
            ),
            key=_col_priority,
        )[:6]
        qt = quote_mysql(tname)
        table_hit = hits_by_table.get(tname)
        where_filter = ""
        if tname in anchors:
            anchor_col, anchor_vals = anchors[tname]
            if anchor_vals:
                in_vals = ", ".join(f"'{_escape_mysql_literal(v)}'" for v in anchor_vals[:10])
                where_filter = f"{quote_mysql(anchor_col)} IN ({in_vals}) AND "
        elif table_hit is not None:
            where_filter = (
                f"{quote_mysql(table_hit.column)} = '{_escape_mysql_literal(table_hit.value)}' AND "
            )
        for col in candidates:
            qc = quote_mysql(col.name)
            vals: list[str] = []
            for active_where in (where_filter, "") if where_filter else ("",):
                try:
                    res = client.fetch(
                        f"SELECT DISTINCT {qc} FROM {qt} "
                        f"WHERE {active_where}{qc} IS NOT NULL AND {qc} <> '' LIMIT 40",
                        timeout_seconds=timeout_seconds,
                        max_bytes=32_000,
                    )
                except MySQLQueryError:
                    continue
                vals = [
                    str(row[0]).strip()
                    for row in res.rows
                    if row
                    and row[0] is not None
                    and str(row[0]).strip().casefold() not in _SKIP_JOIN_TOKENS
                ]
                if vals:
                    break
            if vals:
                col_samples[(tname, col.name)] = vals

    # Keep only the single highest-matched verified join per undirected table pair so the model
    # never ANDs two competing join predicates on the same pair (which can over-filter to 0 rows).
    best_by_pair: dict[frozenset[str], tuple[int, str]] = {}
    checks = 0
    for idx_a in range(len(components)):
        for idx_b in range(idx_a + 1, len(components)):
            comp_a = sorted(components[idx_a])
            comp_b = sorted(components[idx_b])
            for ta in comp_a:
                for tb in comp_b:
                    pair_key = frozenset((ta, tb))
                    cols_a = [c for (t, c) in col_samples if t == ta]
                    cols_b = [c for (t, c) in col_samples if t == tb]
                    for ca in cols_a:
                        va = col_samples[(ta, ca)]
                        sa = _value_shape(va)
                        for cb in cols_b:
                            if checks >= max_checks:
                                break
                            vb = col_samples[(tb, cb)]
                            sb = _value_shape(vb)
                            email_pair = (sa == "email" and sb == "token") or (
                                sb == "email" and sa == "token"
                            )
                            if sa != sb and not email_pair:
                                continue
                            checks += 1
                            if email_pair:
                                if sa == "token":
                                    toks = list(dict.fromkeys(v.casefold() for v in va))[:40]
                                    in_list = ", ".join(
                                        f"'{_escape_mysql_literal(v)}'" for v in toks
                                    )
                                    sql = (
                                        f"SELECT COUNT(DISTINCT {quote_mysql(cb)}) FROM "
                                        f"{quote_mysql(tb)} WHERE "
                                        f"LOWER(SUBSTRING_INDEX({quote_mysql(cb)}, '@', 1)) "
                                        f"IN ({in_list})"
                                    )
                                    expr_text = (
                                        f"LOWER({ta}.{ca}) = "
                                        f"LOWER(SUBSTRING_INDEX({tb}.{cb}, '@', 1))"
                                    )
                                else:
                                    toks = list(
                                        dict.fromkeys(v.split("@", 1)[0].casefold() for v in va)
                                    )[:40]
                                    in_list = ", ".join(
                                        f"'{_escape_mysql_literal(v)}'" for v in toks
                                    )
                                    sql = (
                                        f"SELECT COUNT(DISTINCT {quote_mysql(cb)}) FROM "
                                        f"{quote_mysql(tb)} WHERE LOWER({quote_mysql(cb)}) "
                                        f"IN ({in_list})"
                                    )
                                    expr_text = (
                                        f"LOWER(SUBSTRING_INDEX({ta}.{ca}, '@', 1)) = "
                                        f"LOWER({tb}.{cb})"
                                    )
                                try:
                                    res = client.fetch(
                                        sql, timeout_seconds=timeout_seconds, max_bytes=8_000
                                    )
                                    matched = int(res.rows[0][0] or "0") if res.rows else 0
                                except (MySQLQueryError, ValueError, IndexError):
                                    matched = 0
                                min_hits = 1 if len(toks) <= 4 else 2
                                if matched >= min_hits:
                                    hint_text = (
                                        f"[VERIFIED VALUE JOIN {matched}/{len(toks)}] {expr_text}"
                                    )
                                    prev = best_by_pair.get(pair_key)
                                    if prev is None or matched > prev[0]:
                                        best_by_pair[pair_key] = (matched, hint_text)
                                continue

                            sample_va = va[:40]
                            in_list = ", ".join(f"'{_escape_mysql_literal(v)}'" for v in sample_va)
                            sql = (
                                f"SELECT COUNT(DISTINCT {quote_mysql(cb)}) FROM "
                                f"{quote_mysql(tb)} WHERE {quote_mysql(cb)} IN ({in_list})"
                            )
                            try:
                                res = client.fetch(
                                    sql, timeout_seconds=timeout_seconds, max_bytes=8_000
                                )
                                matched = int(res.rows[0][0] or "0") if res.rows else 0
                            except (MySQLQueryError, ValueError, IndexError):
                                matched = 0
                            min_hits = 1 if len(sample_va) <= 4 else 2
                            if matched >= min_hits:
                                hint_text = (
                                    f"[VERIFIED VALUE JOIN {matched}/{len(sample_va)}] "
                                    f"{ta}.{ca} = {tb}.{cb}"
                                )
                                prev = best_by_pair.get(pair_key)
                                if prev is None or matched > prev[0]:
                                    best_by_pair[pair_key] = (matched, hint_text)
    ranked = sorted(best_by_pair.values(), key=lambda item: (-item[0], item[1]))
    return tuple(text for _, text in ranked)[:4]


_OVERLAP_COUNT_RE = re.compile(r"\[VERIFIED VALUE JOIN (\d+)/(\d+)\]")
_HINT_TBL_COL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.[A-Za-z_][A-Za-z0-9_]*\b")


def components_connected_with_hints(
    tables: tuple[str, ...],
    known_edges: tuple[Relationship, ...],
    value_join_hints: tuple[str, ...],
) -> bool:
    """Return True when all `tables` form one connected component using edges + verified hints."""
    if len(tables) <= 1:
        return True
    table_set = set(tables)
    by_cf = {t.casefold(): t for t in tables}
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in known_edges:
        if edge.source_table in table_set and edge.target_table in table_set:
            adj[edge.source_table].add(edge.target_table)
            adj[edge.target_table].add(edge.source_table)
    for hint in value_join_hints:
        found = list(
            dict.fromkeys(
                by_cf[m.casefold()] for m in _HINT_TBL_COL_RE.findall(hint) if m.casefold() in by_cf
            )
        )
        for i in range(len(found)):
            for j in range(i + 1, len(found)):
                adj[found[i]].add(found[j])
                adj[found[j]].add(found[i])
    visited: set[str] = set()
    stack = [tables[0]]
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        stack.extend(adj[cur] - visited)
    return visited == table_set


def discover_bridge_tables_via_overlap(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    tables: tuple[str, ...],
    known_edges: tuple[Relationship, ...],
    all_edges: tuple[Relationship, ...],
    *,
    value_hits: tuple[ValueHit, ...] = (),
    allowed_bridges: set[str] | None = None,
    max_candidates: int = 4,
    max_bridges: int = 2,
    timeout_seconds: float = 1.5,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Promote 1-hop neighbor tables that bridge disconnected components via real value overlap."""
    components = _connected_components(tables, known_edges)
    if len(components) <= 1:
        return (), ()
    selected_set = set(tables)
    valid_names = {t.name for t in catalog.tables}
    allowed_cf = {t.casefold() for t in allowed_bridges} if allowed_bridges is not None else None

    # Build undirected 1-hop adjacency from all catalog + evidence relationships.
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in all_edges:
        if edge.source_table in valid_names and edge.target_table in valid_names:
            adj[edge.source_table].add(edge.target_table)
            adj[edge.target_table].add(edge.source_table)

    # Order components smallest-first so isolated filter tables (e.g. moira_list) expand first.
    # Strictly respect Stage 0 domain isolation when allowed_bridges is provided.
    ordered_comps = sorted(components, key=lambda c: (len(c), sorted(c)[0]))
    cand_bridges: list[tuple[int, str, set[str]]] = []
    seen_cands: set[str] = set()
    for comp_idx, comp in enumerate(ordered_comps):
        other_tables = [t for idx, c in enumerate(ordered_comps) if idx != comp_idx for t in c]
        if not other_tables:
            continue
        neighbors: set[str] = set()
        for t in comp:
            neighbors.update(adj.get(t, ()))
        for nb in sorted(neighbors - selected_set):
            if nb in seen_cands or is_historical_table(nb):
                continue
            seen_cands.add(nb)
            if allowed_cf is None or nb.casefold() in allowed_cf:
                cand_bridges.append((len(comp), nb, comp))

    promoted: list[str] = []
    collected_hints: list[str] = []
    for _, bridge, home_comp in cand_bridges[:max_candidates]:
        if len(promoted) >= max_bridges:
            break
        target_tables = tuple(t for t in tables if t not in home_comp)
        if not target_tables:
            continue
        # Treat bridge + home_comp as one side and target_tables as the other side by passing
        # edges connecting bridge to home_comp only.
        bridge_edges = tuple(
            e
            for e in all_edges
            if (e.source_table == bridge and e.target_table in home_comp)
            or (e.target_table == bridge and e.source_table in home_comp)
            or (e.source_table in target_tables and e.target_table in target_tables)
        )
        # Probe only bridge against target_tables so checks stay bounded and fast.
        probe_tables = (bridge, *target_tables)
        probe_edges = tuple(
            e
            for e in bridge_edges
            if e.source_table in probe_tables and e.target_table in probe_tables
        )
        # Propagate literal anchor keys from home_comp into bridge so we sample the exact entity
        # slice needed by the query rather than arbitrary rows of a large fact table.
        anchor_filters: dict[str, tuple[str, tuple[str, ...]]] = {}
        hits_by_home = {h.table: h for h in value_hits if h.table in home_comp}
        for e in bridge_edges:
            if len(e.pairs) != 1:
                continue
            src_col, tgt_col = e.pairs[0]
            if e.source_table == bridge and e.target_table in hits_by_home:
                h = hits_by_home[e.target_table]
                bridge_col, home_tbl, home_col = src_col, e.target_table, tgt_col
            elif e.target_table == bridge and e.source_table in hits_by_home:
                h = hits_by_home[e.source_table]
                bridge_col, home_tbl, home_col = tgt_col, e.source_table, src_col
            else:
                continue
            try:
                anc = client.fetch(
                    f"SELECT DISTINCT {quote_mysql(home_col)} FROM {quote_mysql(home_tbl)} "
                    f"WHERE {quote_mysql(h.column)} = '{_escape_mysql_literal(h.value)}' LIMIT 10",
                    timeout_seconds=timeout_seconds,
                    max_bytes=8_000,
                )
                anc_vals = tuple(
                    str(r[0]).strip()
                    for r in anc.rows
                    if r and r[0] is not None and str(r[0]).strip()
                )
                if anc_vals:
                    anchor_filters[bridge] = (bridge_col, anc_vals)
                    break
            except MySQLQueryError:
                continue

        # Exclude bridge columns already serving as the FK back to home_comp so we focus on
        # cross-component join keys (e.g., member/email/full_name rather than list_key).
        already_linked: set[tuple[str, str]] = set()
        for e in bridge_edges:
            for left_col, right_col in e.pairs:
                if e.source_table == bridge:
                    already_linked.add((bridge, left_col))
                if e.target_table == bridge:
                    already_linked.add((bridge, right_col))
        hits = probe_mysql_join_overlaps(
            client,
            catalog,
            probe_tables,
            probe_edges,
            value_hits=value_hits,
            anchor_filters=anchor_filters,
            exclude_columns=already_linked,
            max_checks=32,
            timeout_seconds=timeout_seconds,
        )
        strong: list[str] = []
        for hint in hits:
            m = _OVERLAP_COUNT_RE.search(hint)
            if not m:
                continue
            matched, total = int(m.group(1)), int(m.group(2))
            if matched >= 5 or (total <= 10 and matched >= 2):
                strong.append(hint)
        if strong:
            promoted.append(bridge)
            collected_hints.extend(strong)
    return tuple(promoted), tuple(dict.fromkeys(collected_hints))[:4]


def _unwrap_column(node: exp.Expression) -> exp.Column | None:
    """Extract an underlying Column wrapped inside LOWER/UPPER/TRIM."""
    cur: exp.Expression | None = node
    for _ in range(3):
        if isinstance(cur, exp.Column):
            return cur
        if isinstance(cur, (exp.Lower, exp.Upper, exp.Trim)):
            cur = cur.this
        else:
            return None
    return None


def _is_private_column(col_name: str) -> bool:
    low = col_name.casefold()
    return any(word in low for word in _PRIVATE_COL_WORDS)


def diagnose_empty_mysql_query(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    sql: str,
    *,
    max_literal_checks: int = 4,
    max_cte_checks: int = 4,
    timeout_seconds: float = 1.5,
) -> tuple[str, ...]:
    """Deterministically diagnose 0-row MySQL queries via WHERE literal & CTE row-count probes."""
    try:
        tree = parse_mysql_read(sql)
    except (ValueError, PermissionError, SqlglotError):
        return ()

    table_by_cf = {t.name.casefold(): t for t in catalog.tables}
    col_by_tbl_cf = {
        (t.name.casefold(), c.name.casefold()): (t.name, c.name)
        for t in catalog.tables
        for c in t.columns
    }
    unique_col_map: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for t in catalog.tables:
        for c in t.columns:
            unique_col_map[c.name.casefold()].append((t.name, c.name))

    notes: list[str] = []

    # Part A: Inspect string equality predicates in WHERE/HAVING and report actual DB values.
    checked_filters: set[tuple[str, str, str]] = set()
    for scope in traverse_scope(tree):
        if not isinstance(scope.expression, exp.Select):
            continue
        aliases = {
            alias.casefold(): source.name.casefold()
            for alias, (_, source) in scope.selected_sources.items()
            if isinstance(source, exp.Table) and source.name.casefold() in table_by_cf
        }
        for clause_key in ("where", "having"):
            clause = scope.expression.args.get(clause_key)
            if clause is None:
                continue
            for eq in clause.find_all(exp.EQ):
                if len(checked_filters) >= max_literal_checks:
                    break
                left, right = eq.this, eq.expression
                col_node = _unwrap_column(left)
                lit_node = right if isinstance(right, exp.Literal) and right.is_string else None
                if col_node is None or lit_node is None:
                    col_node = _unwrap_column(right)
                    lit_node = left if isinstance(left, exp.Literal) and left.is_string else None
                if col_node is None or lit_node is None:
                    continue
                val = str(lit_node.this).strip()
                if len(val) < 2:
                    continue
                resolved: tuple[str, str] | None = None
                if col_node.table and col_node.table.casefold() in aliases:
                    resolved = col_by_tbl_cf.get(
                        (aliases[col_node.table.casefold()], col_node.name.casefold())
                    )
                elif len(aliases) == 1:
                    only_tbl = next(iter(aliases.values()))
                    resolved = col_by_tbl_cf.get((only_tbl, col_node.name.casefold()))
                else:
                    cands = [
                        pair
                        for pair in unique_col_map.get(col_node.name.casefold(), ())
                        if pair[0].casefold() in set(aliases.values())
                    ]
                    if len(cands) == 1:
                        resolved = cands[0]
                if resolved is None or _is_private_column(resolved[1]):
                    continue
                tname, cname = resolved
                key = (tname.casefold(), cname.casefold(), val.casefold())
                if key in checked_filters:
                    continue
                checked_filters.add(key)

                qt, qc = quote_mysql(tname), quote_mysql(cname)
                esc = _escape_mysql_literal(val)
                try:
                    cnt_res = client.fetch(
                        f"SELECT COUNT(*) AS c FROM {qt} WHERE LOWER({qc}) = LOWER('{esc}')",
                        timeout_seconds=timeout_seconds,
                        max_bytes=8_000,
                    )
                    exact_cnt = int(cnt_res.rows[0][0] or 0) if cnt_res.rows else 0
                except (MySQLQueryError, ValueError):
                    continue
                if exact_cnt > 0:
                    continue

                # 0 exact matches! Search for close partial matches using informative tokens.
                words = [w for w in re.findall(r"[A-Za-z0-9]{3,}", val.casefold())]
                words.sort(key=len, reverse=True)
                found_vals: list[str] = []
                for word in words[:2]:
                    esc_w = _escape_mysql_literal(word)
                    try:
                        sim = client.fetch(
                            f"SELECT {qc}, COUNT(*) AS c FROM {qt} "
                            f"WHERE LOWER({qc}) LIKE '%{esc_w}%' "
                            f"GROUP BY {qc} ORDER BY c DESC LIMIT 6",
                            timeout_seconds=timeout_seconds,
                            max_bytes=16_000,
                        )
                        for row in sim.rows:
                            if row and row[0] is not None:
                                found_vals.append(f"{str(row[0])[:48]!r}({row[1]})")
                    except MySQLQueryError:
                        continue
                    if found_vals:
                        break
                if not found_vals:
                    try:
                        top = client.fetch(
                            f"SELECT {qc}, COUNT(*) AS c FROM {qt} "
                            f"WHERE {qc} IS NOT NULL GROUP BY {qc} ORDER BY c DESC LIMIT 6",
                            timeout_seconds=timeout_seconds,
                            max_bytes=16_000,
                        )
                        for row in top.rows:
                            if row and row[0] is not None:
                                found_vals.append(f"{str(row[0])[:48]!r}({row[1]})")
                    except MySQLQueryError:
                        pass
                sample_str = ", ".join(found_vals[:6]) if found_vals else "none found"
                notes.append(
                    f"DIAGNOSTIC EMPTY FILTER: `{tname}.{cname} = {val!r}` matched 0 rows! "
                    f"Actual DB values in `{tname}.{cname}`: {sample_str}."
                )

    # Part B: Measure row counts across CTE steps to pinpoint which CTE/JOIN dropped to 0 rows.
    with_clause = tree.args.get("with_")
    if isinstance(with_clause, exp.With) and with_clause.expressions:
        cte_counts: list[str] = []
        prior_ctes: list[str] = []
        for cte in with_clause.expressions[:max_cte_checks]:
            alias = cte.alias_or_name
            if not alias:
                continue
            prior_ctes.append(cte.sql(dialect="mysql"))
            probe_sql = (
                f"WITH {', '.join(prior_ctes)} SELECT COUNT(*) AS c FROM {quote_mysql(alias)}"
            )
            try:
                res = client.fetch(probe_sql, timeout_seconds=timeout_seconds, max_bytes=8_000)
                cnt = int(res.rows[0][0] or 0) if res.rows else 0
                cte_counts.append(f"{alias}={cnt}")
            except (MySQLQueryError, ValueError):
                cte_counts.append(f"{alias}=err")
        if cte_counts:
            notes.append(
                f"DIAGNOSTIC CTE ROW COUNTS: {', '.join(cte_counts)} "
                "(inspect the JOIN or WHERE in the first 0-row CTE or final SELECT)."
            )

    return tuple(notes[:5])


def diagnose_null_columns_mysql(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    sql: str,
    null_output_cols: tuple[str, ...],
    selected_tables: tuple[str, ...],
    *,
    max_probes: int = 3,
    timeout_seconds: float = 1.5,
) -> tuple[str, ...]:
    """When an output column is 100% NULL/0, probe non-NULL sibling columns on selected tables."""
    if not null_output_cols:
        return ()
    by_name = {t.name: t for t in catalog.tables}
    table_by_cf = {t.name.casefold(): t.name for t in catalog.tables}

    # Collect terms from the NULL output column names + their source column names in the SQL AST.
    target_terms: set[str] = set()
    sql_tables: list[str] = []
    for col in null_output_cols:
        target_terms.update(_cluster_stem(w) for w in _terms(col))

    try:
        tree = parse_mysql_read(sql)
        for tbl in tree.find_all(exp.Table):
            canonical = table_by_cf.get(tbl.name.casefold())
            if canonical and canonical not in sql_tables:
                sql_tables.append(canonical)
        if isinstance(tree, exp.Select):
            null_cf = {c.casefold() for c in null_output_cols}
            for proj in tree.selects:
                alias = (proj.alias_or_name or "").casefold()
                if alias in null_cf:
                    for col_ref in proj.find_all(exp.Column):
                        target_terms.update(_cluster_stem(w) for w in _terms(col_ref.name))
    except (ValueError, PermissionError, SqlglotError):
        pass

    candidate_tables = list(dict.fromkeys([*sql_tables, *selected_tables]))
    if not candidate_tables:
        return ()

    # Rank sibling columns across selected tables that share semantic stems with the NULL column.
    scored_cols: list[tuple[int, str, str]] = []
    null_col_cf = {c.casefold() for c in null_output_cols}
    for tname in candidate_tables:
        table_info = by_name.get(tname)
        if table_info is None:
            continue
        for col_info in table_info.columns:
            if _is_private_column(col_info.name):
                continue
            col_stems = {_cluster_stem(w) for w in _terms(col_info.name)}
            overlap = len(target_terms & col_stems)
            if overlap == 0:
                continue
            # Slightly deprioritize the exact already-NULL column name on tables used in the SQL,
            # while keeping same-named columns on OTHER selected tables (e.g. space_detail).
            same_name_penalty = (
                1 if (col_info.name.casefold() in null_col_cf and tname in sql_tables) else 0
            )
            scored_cols.append((-(overlap * 10 - same_name_penalty), tname, col_info.name))

    scored_cols.sort()
    # Group top candidate columns by table (up to max_probes tables).
    cols_by_table: dict[str, list[str]] = defaultdict(list)
    for _, tname, cname in scored_cols:
        if len(cols_by_table) >= max_probes and tname not in cols_by_table:
            continue
        if len(cols_by_table[tname]) < 5:
            cols_by_table[tname].append(cname)

    alternatives: list[str] = []
    for tname, cnames in cols_by_table.items():
        qt = quote_mysql(tname)
        for cname in cnames:
            qc = quote_mysql(cname)
            try:
                res = client.fetch(
                    f"SELECT DISTINCT {qc} FROM {qt} "
                    f"WHERE {qc} IS NOT NULL AND CAST({qc} AS CHAR) != '' LIMIT 3",
                    timeout_seconds=timeout_seconds,
                    max_bytes=8_000,
                )
            except MySQLQueryError:
                continue
            vals = [
                str(r[0])[:32] for r in res.rows if r and r[0] is not None and str(r[0]).strip()
            ]
            if vals:
                alternatives.append(f"{tname}.{cname}={vals}")
            if len(alternatives) >= 8:
                break
        if len(alternatives) >= 8:
            break

    if not alternatives:
        return ()
    return (
        f"DIAGNOSTIC NON-NULL COLUMN ALTERNATIVES for NULL/0 output "
        f"{list(null_output_cols)}: {'; '.join(alternatives)}. "
        "Switch to a populated column or table that holds non-NULL values for this entity.",
    )


def profile_mysql_table_semantics(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    tables: tuple[str, ...],
    *,
    question: str = "",
    max_tables: int = 6,
    max_cols_per_table: int = 8,
    timeout_seconds: float = 1.5,
) -> tuple[str, ...]:
    """Profile bounded (LIMIT 200) column population and numeric-VARCHAR traps before draft_0.

    Detects sparse/all-NULL columns (>90% empty) and string columns holding pure numbers so the
    model avoids empty attribute columns and lexicographic MIN/MAX/ORDER bugs on the first try.
    """
    by_name = {t.name: t for t in catalog.tables}
    q_terms = _terms(question)
    sparse_cols: list[str] = []
    numeric_varchar_cols: list[str] = []

    for tname in tables[:max_tables]:
        table = by_name.get(tname)
        if table is None or table.kind != "table":
            continue
        # Rank descriptive & question-matching columns (skip primary keys / internal audit dates).
        ranked: list[tuple[int, str, ColumnInfo]] = []
        for col in table.columns:
            low = col.name.casefold()
            if _is_private_column(col.name) or low.endswith("_load_date"):
                continue
            overlap = len(q_terms & _terms(col.name))
            is_attr = (
                1 if low.endswith(("_name", "_title", "_floor", "_number", "_area", "_use")) else 0
            )
            if overlap == 0 and is_attr == 0 and col.primary_key_position:
                continue
            ranked.append((-(overlap * 10 + is_attr * 3), col.name, col))
        ranked.sort()
        chosen = [col for _, _, col in ranked[:max_cols_per_table]]
        if not chosen:
            continue

        # Single bounded aggregate query over <=200 sampled rows: counts total, non-empty, numeric.
        select_items = ["COUNT(*) AS n"]
        str_indices: list[tuple[int, ColumnInfo]] = []
        for idx, col in enumerate(chosen):
            qc = quote_mysql(col.name)
            select_items.append(
                f"SUM(CASE WHEN {qc} IS NOT NULL AND CAST({qc} AS CHAR) != '' "
                f"THEN 1 ELSE 0 END) AS p{idx}"
            )
            dtype = (col.data_type or "").casefold()
            if any(tok in dtype for tok in ("char", "text")):
                str_indices.append((idx, col))
                select_items.append(
                    f"SUM(CASE WHEN CAST({qc} AS CHAR) REGEXP '^-?[0-9]+(\\\\.[0-9]+)?$' "
                    f"THEN 1 ELSE 0 END) AS d{idx}"
                )

        inner_cols = ", ".join(quote_mysql(col.name) for col in chosen)
        qt = quote_mysql(tname)
        sql = f"SELECT {', '.join(select_items)} FROM (SELECT {inner_cols} FROM {qt} LIMIT 200) s"
        try:
            res = client.fetch(sql, timeout_seconds=timeout_seconds, max_bytes=32_000)
        except MySQLQueryError:
            continue
        if not res.rows:
            continue
        col_idx_map = {name: i for i, name in enumerate(res.columns)}
        row = res.rows[0]
        try:
            total = int(row[col_idx_map["n"]] or 0)
        except (KeyError, ValueError, TypeError):
            continue
        if total < 5:
            continue

        for idx, col in enumerate(chosen):
            p_raw = row[col_idx_map.get(f"p{idx}", -1)] if f"p{idx}" in col_idx_map else None
            try:
                populated = int(p_raw or 0)
            except (ValueError, TypeError):
                continue
            if populated * 10 < total:
                pct_null = round(100 * (total - populated) / total)
                sparse_cols.append(f"{tname}.{col.name}({pct_null}% NULL)")
            elif any(s_idx == idx for s_idx, _ in str_indices):
                d_raw = row[col_idx_map.get(f"d{idx}", -1)] if f"d{idx}" in col_idx_map else None
                try:
                    num_cnt = int(d_raw or 0)
                except (ValueError, TypeError):
                    num_cnt = 0
                if populated >= 5 and num_cnt * 10 >= populated * 9:
                    numeric_varchar_cols.append(f"{tname}.{col.name}")

    notes: list[str] = []
    if sparse_cols:
        notes.append(
            "SPARSE_NULL_COLS (avoid if populated sibling column/table exists): "
            + ", ".join(sparse_cols[:8])
        )
    if numeric_varchar_cols:
        notes.append(
            "NUMERIC_TEXT_COLS (CAST AS SIGNED/DECIMAL for MIN/MAX/ORDER BY): "
            + ", ".join(numeric_varchar_cols[:8])
        )
    return tuple(notes)
