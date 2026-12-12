"""Chain-of-CTEs (CoCTE) step-by-step execution debugger & sibling-column value matcher.

Inspired by ReFoRCE (ICLR-W 2025) and CoCTE / AV-SQL (2025), this read-only diagnostic module
executes intermediate CTEs and pairwise join prefixes independently when a query returns 0 rows
or exhibits join collapse, reporting exact empirical row counts and mismatched key/filter values.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from sqlglot import exp
from sqlglot.errors import SqlglotError

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, quote_mysql
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read

_PRIVATE_COL_TOKENS = ("password", "secret", "ssn", "token", "kerberos", "email", "phone", "addr")


def _is_safe_sample_col(name: str) -> bool:
    low = name.casefold()
    return not any(tok in low for tok in _PRIVATE_COL_TOKENS)


def _format_sample_vals(rows: Sequence[Sequence[object]], max_items: int = 4) -> str:
    vals: list[str] = []
    for row in rows:
        if not row or row[0] is None:
            continue
        s = str(row[0]).strip()
        if s and s not in vals:
            vals.append(s[:36])
        if len(vals) >= max_items:
            break
    return ", ".join(repr(v) for v in vals) if vals else "(all NULL/empty)"


def _debug_ctes(
    client: MySQLClient,
    tree: exp.Query,
    *,
    max_ctes: int = 4,
    timeout_seconds: float = 2.0,
) -> list[str]:
    """Execute each CTE prefix independently to pinpoint where row count drops to 0."""
    with_clause = tree.args.get("with_")
    if not isinstance(with_clause, exp.With) or not with_clause.expressions:
        return []
    notes: list[str] = []
    ctes = list(with_clause.expressions)[:max_ctes]
    prev_nonzero: str | None = None

    for idx, cte in enumerate(ctes):
        alias = cte.alias
        if not alias:
            continue
        prefix_with = exp.With(
            expressions=[c.copy() for c in ctes[: idx + 1]],
            recursive=bool(with_clause.args.get("recursive")),
        )
        probe = exp.select(exp.Count(this=exp.Star()).as_("n")).from_(exp.to_table(alias))
        probe.set("with_", prefix_with)
        sql = probe.sql(dialect="mysql")
        try:
            res = client.fetch(sql, timeout_seconds=timeout_seconds, max_bytes=16_000)
        except MySQLQueryError:
            notes.append(f"CTE_DEBUG `{alias}`: timed out or failed (> {timeout_seconds:.0f}s)")
            continue
        if not res.rows:
            continue
        try:
            cnt = int(res.rows[0][0] or 0)
        except (ValueError, TypeError):
            continue
        if cnt == 0:
            if prev_nonzero:
                notes.append(
                    f"CTE_COLLAPSE: `{alias}` dropped to 0 rows right after non-empty "
                    f"`{prev_nonzero}` — inspect WHERE filters and JOIN keys inside `{alias}`."
                )
            else:
                notes.append(
                    f"CTE_COLLAPSE: first CTE `{alias}` returned 0 rows — inspect its WHERE "
                    "literals or JOIN condition."
                )
            break
        notes.append(f"CTE_OK `{alias}`: {cnt} rows")
        prev_nonzero = f"{alias}({cnt} rows)"
    return notes


def _debug_join_key_mismatch(
    client: MySQLClient,
    tree: exp.Query,
    catalog: CatalogSnapshot,
    *,
    timeout_seconds: float = 1.5,
) -> list[str]:
    """Inspect sample values on both sides of equi-join predicates when a multi-join returns 0."""
    by_name = {t.name.casefold(): t for t in catalog.tables}
    alias_to_table: dict[str, str] = {}
    for tbl in tree.find_all(exp.Table):
        tlow = tbl.name.casefold()
        if tlow in by_name:
            alias_to_table[tbl.alias_or_name.casefold()] = by_name[tlow].name

    notes: list[str] = []
    seen_pairs: set[tuple[str, str, str, str]] = set()
    for join in tree.find_all(exp.Join):
        on_expr = join.args.get("on")
        if on_expr is None:
            continue
        for eq in on_expr.find_all(exp.EQ):
            left, right = eq.this, eq.expression
            if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                continue
            if not (left.table and right.table):
                continue
            lt = alias_to_table.get(left.table.casefold())
            rt = alias_to_table.get(right.table.casefold())
            if not lt or not rt or lt == rt:
                continue
            if not (_is_safe_sample_col(left.name) and _is_safe_sample_col(right.name)):
                continue
            key = (lt, left.name, rt, right.name)
            if key in seen_pairs or len(seen_pairs) >= 3:
                continue
            seen_pairs.add(key)

            ql, qcl = quote_mysql(lt), quote_mysql(left.name)
            qr, qcr = quote_mysql(rt), quote_mysql(right.name)
            overlap_sql = (
                f"SELECT COUNT(*) FROM (SELECT DISTINCT {qcl} AS k FROM {ql} "
                f"WHERE {qcl} IS NOT NULL LIMIT 100) a "
                f"JOIN (SELECT DISTINCT {qcr} AS k FROM {qr} "
                f"WHERE {qcr} IS NOT NULL LIMIT 100) b ON a.k = b.k"
            )
            try:
                ov = client.fetch(overlap_sql, timeout_seconds=timeout_seconds, max_bytes=16_000)
                ov_cnt = int(ov.rows[0][0] or 0) if ov.rows else 0
            except (MySQLQueryError, ValueError, TypeError):
                continue
            if ov_cnt == 0:
                try:
                    ls = client.fetch(
                        f"SELECT DISTINCT {qcl} FROM {ql} WHERE {qcl} IS NOT NULL LIMIT 4",
                        timeout_seconds=timeout_seconds,
                        max_bytes=16_000,
                    )
                    rs = client.fetch(
                        f"SELECT DISTINCT {qcr} FROM {qr} WHERE {qcr} IS NOT NULL LIMIT 4",
                        timeout_seconds=timeout_seconds,
                        max_bytes=16_000,
                    )
                    notes.append(
                        f"ZERO_OVERLAP_JOIN: `{lt}.{left.name}` ({_format_sample_vals(ls.rows)}) "
                        f"!= `{rt}.{right.name}` ({_format_sample_vals(rs.rows)}). "
                        "Keys have incompatible formats/domains — switch to a verified join path."
                    )
                except MySQLQueryError:
                    notes.append(
                        f"ZERO_OVERLAP_JOIN: `{lt}.{left.name} = {rt}.{right.name}` matched 0 "
                        "sampled keys — switch to a verified join path."
                    )
    return notes


def _debug_sibling_column_literals(
    client: MySQLClient,
    tree: exp.Query,
    catalog: CatalogSnapshot,
    *,
    timeout_seconds: float = 1.5,
) -> list[str]:
    """When WHERE alias.col = 'lit' matches 0 rows, search sibling string columns in same table."""
    by_name = {t.name.casefold(): t for t in catalog.tables}
    alias_to_table: dict[str, str] = {}
    for tbl in tree.find_all(exp.Table):
        tlow = tbl.name.casefold()
        if tlow in by_name:
            alias_to_table[tbl.alias_or_name.casefold()] = by_name[tlow].name

    notes: list[str] = []
    checked = 0
    for eq in tree.find_all(exp.EQ):
        if checked >= 3:
            break
        col, lit = (
            (eq.this, eq.expression)
            if isinstance(eq.this, exp.Column) and isinstance(eq.expression, exp.Literal)
            else (eq.expression, eq.this)
            if isinstance(eq.expression, exp.Column) and isinstance(eq.this, exp.Literal)
            else (None, None)
        )
        if col is None or lit is None or not lit.is_string:
            continue
        raw_val = str(lit.this).strip()
        if len(raw_val) < 2 or len(raw_val) > 64:
            continue
        tname = (
            alias_to_table.get(col.table.casefold())
            if col.table
            else (next(iter(alias_to_table.values())) if len(alias_to_table) == 1 else None)
        )
        if not tname or tname.casefold() not in by_name:
            continue
        table_info = by_name[tname.casefold()]
        checked += 1
        token = max(re.findall(r"[A-Za-z0-9]{2,}", raw_val), key=len, default=raw_val)
        safe_pat = token.replace("\\", "\\\\").replace("'", "''").replace("%", "\\%")
        qt = quote_mysql(tname)

        # Check up to 4 sibling descriptive/code columns in the same table for the value.
        sib_cols = [
            c.name
            for c in table_info.columns
            if c.name.casefold() != col.name.casefold()
            and _is_safe_sample_col(c.name)
            and any(tok in (c.data_type or "").casefold() for tok in ("char", "text"))
            and any(
                suf in c.name.casefold()
                for suf in ("name", "code", "title", "desc", "type", "status", "dept", "term")
            )
        ][:4]
        for sib in sib_cols:
            qs = quote_mysql(sib)
            try:
                hit = client.fetch(
                    f"SELECT DISTINCT {qs} FROM {qt} WHERE {qs} LIKE '%{safe_pat}%' LIMIT 3",
                    timeout_seconds=timeout_seconds,
                    max_bytes=16_000,
                )
            except MySQLQueryError:
                continue
            if hit.rows:
                notes.append(
                    f"SIBLING_VALUE_MATCH: '{raw_val}' matched `{tname}.{sib}` values "
                    f"({_format_sample_vals(hit.rows, 3)}) instead of `{col.name}`."
                )
                break
    return notes


def debug_cte_pipeline(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    sql: str,
    *,
    timeout_seconds: float = 2.0,
) -> tuple[str, ...]:
    """Run read-only CoCTE, zero-overlap join, and sibling-column probes on an empty/broken SQL."""
    try:
        tree = parse_mysql_read(sql)
    except (ValueError, PermissionError, SqlglotError):
        return ()

    findings: list[str] = []
    findings.extend(_debug_ctes(client, tree, timeout_seconds=timeout_seconds))
    findings.extend(
        _debug_join_key_mismatch(client, tree, catalog, timeout_seconds=min(1.5, timeout_seconds))
    )
    findings.extend(
        _debug_sibling_column_literals(
            client, tree, catalog, timeout_seconds=min(1.5, timeout_seconds)
        )
    )
    return tuple(dict.fromkeys(findings))[:6]
