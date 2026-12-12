"""Deterministic, policy-safe MySQL 8 AST sanitizer for common cross-dialect SQL slips."""

from __future__ import annotations

import re

from sqlglot import exp
from sqlglot.errors import SqlglotError

from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read

_MYSQL8_RESERVED_ALIASES = frozenset(
    {
        "array",
        "cube",
        "cume_dist",
        "dense_rank",
        "empty",
        "first_value",
        "function",
        "grouping",
        "groups",
        "json_table",
        "lag",
        "last_value",
        "lateral",
        "lead",
        "member",
        "nth_value",
        "ntile",
        "of",
        "over",
        "percent_rank",
        "rank",
        "recursive",
        "row_number",
        "rows",
        "system",
        "window",
    }
)
_BOOL_PREDICATE_NODES = (
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Like,
    exp.ILike,
    exp.In,
    exp.Is,
    exp.Between,
    exp.Exists,
    exp.Not,
)


def _needs_mysql_rewrite(tree: exp.Query) -> bool:
    """Return True if the parsed MySQL AST contains dialect hazards worth rewriting."""
    for grp in tree.find_all(exp.Group):
        if any(getattr(r, "expressions", None) for r in grp.args.get("rollup") or ()):
            return True
    for ident in tree.find_all(exp.Identifier):
        if not ident.quoted and ident.name.casefold() in _MYSQL8_RESERVED_ALIASES:
            return True
    if any(isinstance(node, (exp.ILike, exp.DPipe)) for node in tree.walk()):
        return True
    for cast in tree.find_all(exp.Cast):
        dtype = cast.args.get("to")
        if isinstance(dtype, exp.DataType) and dtype.this in {
            exp.DataType.Type.INT,
            exp.DataType.Type.BIGINT,
            exp.DataType.Type.SMALLINT,
            exp.DataType.Type.TINYINT,
            exp.DataType.Type.VARCHAR,
            exp.DataType.Type.TEXT,
        }:
            return True
    for sel in tree.find_all(exp.Select):
        for proj in sel.selects:
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            if _looks_like_pipe_concat(inner):
                return True
    return False


def _looks_like_pipe_concat(expr: exp.Expression) -> bool:
    """Detect SELECT projections where `||` was parsed as OR without boolean predicates."""
    if not isinstance(expr, exp.Or):
        return False
    # Never touch explicit boolean predicates (`a = 1 OR b = 2`, `EXISTS`, `IN`, etc.).
    return expr.find(*_BOOL_PREDICATE_NODES) is None


def _flatten_or_to_concat(expr: exp.Or) -> exp.Concat:
    parts: list[exp.Expression] = []

    def _collect(node: exp.Expression) -> None:
        if isinstance(node, exp.Or):
            _collect(node.this)
            _collect(node.expression)
        else:
            parts.append(node)

    _collect(expr)
    return exp.Concat(expressions=parts, safe=False)


def sanitize_mysql_sql(sql: str) -> tuple[str, tuple[str, ...]]:
    """Deterministically rewrite valid cross-dialect SQL into strict MySQL 8 SQL.

    Preserves query semantics while eliminating common 1064/dialect failures:
    - `GROUP BY ROLLUP(a, b)` -> `GROUP BY a, b WITH ROLLUP`
    - Unquoted MySQL 8 reserved words as aliases (`AS rank`) -> ``AS `rank` ``
    - `||` string concatenation in SELECT projections -> `CONCAT(...)`
    - `ILIKE` / `CAST(... AS INT)` -> MySQL 8 equivalents via sqlglot
    """
    text = sql.strip()
    if not text:
        return sql, ()
    try:
        tree = parse_mysql_read(text)
    except (ValueError, PermissionError, SqlglotError):
        return sql, ()
    if not _needs_mysql_rewrite(tree):
        return sql, ()

    rewritten = tree.copy()
    applied: list[str] = []

    # 1. Rewrite GROUP BY ROLLUP(a, b, ...) -> GROUP BY a, b, ... WITH ROLLUP.
    for grp in rewritten.find_all(exp.Group):
        rollups = list(grp.args.get("rollup") or ())
        extra_exprs: list[exp.Expression] = []
        changed_rollup = False
        for r in rollups:
            r_exprs = list(getattr(r, "expressions", None) or ())
            if r_exprs:
                extra_exprs.extend(e.copy() for e in r_exprs)
                changed_rollup = True
        if changed_rollup:
            base_exprs = list(grp.expressions or ())
            grp.set("expressions", [*base_exprs, *extra_exprs])
            grp.set("rollup", [exp.Rollup()])
            applied.append("mysql_with_rollup")

    # 2. Convert `||` parsed as `exp.Or` inside non-predicate SELECT projections to CONCAT().
    has_raw_dpipe_token = "||" in text
    if has_raw_dpipe_token:
        for sel in rewritten.find_all(exp.Select):
            new_exprs: list[exp.Expression] = []
            proj_changed = False
            for proj in sel.expressions:
                if isinstance(proj, exp.Alias) and _looks_like_pipe_concat(proj.this):
                    assert isinstance(proj.this, exp.Or)
                    proj.set("this", _flatten_or_to_concat(proj.this))
                    proj_changed = True
                elif _looks_like_pipe_concat(proj):
                    assert isinstance(proj, exp.Or)
                    proj = _flatten_or_to_concat(proj)
                    proj_changed = True
                new_exprs.append(proj)
            if proj_changed:
                sel.set("expressions", new_exprs)
                applied.append("mysql_pipe_to_concat")

    # 3. Quote unquoted MySQL 8 reserved identifiers/aliases (`rank`, `grouping`, `system`, ...).
    quoted_reserved = False
    for ident in rewritten.find_all(exp.Identifier):
        if not ident.quoted and ident.name.casefold() in _MYSQL8_RESERVED_ALIASES:
            ident.set("quoted", True)
            quoted_reserved = True
    if quoted_reserved:
        applied.append("quote_reserved_identifier")

    # 4. Also note dialect casts/ILIKE if present (rendered automatically by dialect="mysql").
    if any(isinstance(n, exp.ILike) for n in rewritten.walk()):
        applied.append("mysql_ilike")
    if any(
        isinstance(n, exp.Cast)
        and isinstance(n.args.get("to"), exp.DataType)
        and n.args["to"].this
        in {
            exp.DataType.Type.INT,
            exp.DataType.Type.BIGINT,
            exp.DataType.Type.SMALLINT,
            exp.DataType.Type.TINYINT,
            exp.DataType.Type.VARCHAR,
            exp.DataType.Type.TEXT,
        }
        for n in rewritten.walk()
    ):
        applied.append("mysql_cast")

    candidate_sql = rewritten.sql(dialect="mysql")
    # Preserve clean readability and re-verify parseability before accepting.
    candidate_sql = re.sub(r"\s+\n", "\n", candidate_sql).strip()
    try:
        parse_mysql_read(candidate_sql)
    except (ValueError, PermissionError, SqlglotError):
        return sql, ()
    if candidate_sql == text:
        return sql, ()
    return candidate_sql, tuple(dict.fromkeys(applied))
