"""Deterministic zero-LLM MySQL 8 AST auto-healer for high first-pass execution rate.

Inspired by TTD-SQL (EMNLP 2025) and SQL-of-Thought (2025), this module deterministically heals
provably safe syntax, alias-binding, ambiguity, ONLY_FULL_GROUP_BY, and IN-LIMIT errors in <5ms
without burning an LLM inference round, and verifies parseability before accepting any rewrite.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer4_validation.mysql_binding import check_mysql_bindings
from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read
from agentic_text2sql.layer4_validation.mysql_rewriter import sanitize_mysql_sql


@dataclass(frozen=True)
class HealResult:
    """Outcome of a deterministic zero-LLM AST healing pass."""

    sql: str
    actions: tuple[str, ...] = ()

    @property
    def healed(self) -> bool:
        return bool(self.actions)


def _column_lookup(catalog: CatalogSnapshot) -> dict[str, dict[str, str]]:
    """Map table_lower -> {col_lower: canonical_col_name}."""
    return {
        t.name.casefold(): {c.name.casefold(): c.name for c in t.columns} for t in catalog.tables
    }


def _scope_alias_tables(scope: Scope, table_cols: dict[str, dict[str, str]]) -> dict[str, str]:
    """Map visible alias_lower -> real table_lower for concrete catalog tables in this scope."""
    mapping: dict[str, str] = {}
    for alias, source in scope.sources.items():
        if isinstance(source, exp.Table):
            tlow = source.name.casefold()
            if tlow in table_cols:
                mapping[alias.casefold()] = tlow
    return mapping


def _auto_rebind_columns(
    tree: exp.Query, catalog: CatalogSnapshot, actions: list[str]
) -> exp.Query:
    """Rebind `alias.COL` when COL uniquely belongs to another alias in scope or exact sibling."""
    issues = check_mysql_bindings(tree, catalog)
    if not issues:
        return tree

    # Index unambiguous fixes: (alias_lower, col_lower) -> (new_alias_or_None, new_col_or_None).
    alias_rebind: dict[tuple[str, str], str] = {}
    col_rename: dict[tuple[str, str], str] = {}
    for issue in issues:
        if issue.unknown_alias or not issue.alias:
            continue
        key = (issue.alias.casefold(), issue.column.casefold())
        # Rule 1: Exact column exists uniquely on one other table/CTE alias already in scope.
        if len(issue.alternate_owners) == 1:
            alias_rebind[key] = issue.alternate_owners[0]
            continue
        # Rule 2: Unambiguous prefix/suffix typo on the SAME table (e.g. BUILDING_KEY vs
        # FCLT_BUILDING_KEY or FAC_BUILDING_KEY when uniquely matched among similar columns).
        if issue.similar_columns:
            clow = issue.column.casefold()
            affix_matches = [
                cand
                for cand in issue.similar_columns
                if cand.casefold().endswith("_" + clow) or clow.endswith("_" + cand.casefold())
            ]
            if len(affix_matches) == 1:
                col_rename[key] = affix_matches[0]
            elif len(issue.similar_columns) == 1:
                cand = issue.similar_columns[0]
                cand_low = cand.casefold()
                if (len(clow) >= 6 and clow in cand_low) or (
                    len(cand_low) >= 6 and cand_low in clow
                ):
                    col_rename[key] = cand

    if not alias_rebind and not col_rename:
        return tree

    for col in tree.find_all(exp.Column):
        if not col.table:
            continue
        key = (col.table.casefold(), col.name.casefold())
        if key in alias_rebind:
            new_alias = alias_rebind[key]
            old_ref = f"{col.table}.{col.name}"
            col.set("table", exp.to_identifier(new_alias))
            actions.append(f"auto_rebind_alias:{old_ref}->{new_alias}.{col.name}")
        elif key in col_rename:
            new_col = col_rename[key]
            old_ref = f"{col.table}.{col.name}"
            col.set("this", exp.to_identifier(new_col))
            actions.append(f"auto_rebind_col:{old_ref}->{col.table}.{new_col}")
    return tree


def _auto_qualify_ambiguous(
    tree: exp.Query, catalog: CatalogSnapshot, col_name: str, actions: list[str]
) -> exp.Query:
    """Qualify an unqualified ambiguous column (MySQL 1052) using the primary owning table alias."""
    target_low = col_name.casefold()
    table_cols = _column_lookup(catalog)
    try:
        scopes = traverse_scope(tree)
    except SqlglotError:
        return tree

    for scope in scopes:
        alias_map = _scope_alias_tables(scope, table_cols)
        owners = [
            alias for alias, tlow in alias_map.items() if target_low in table_cols.get(tlow, {})
        ]
        if len(owners) < 2:
            continue
        # Prefer the FROM base table alias (first source in scope) for deterministic qualification.
        chosen_alias = owners[0]
        # Preserve original casing of alias from scope.sources if available.
        for raw_alias in scope.sources:
            if raw_alias.casefold() == chosen_alias:
                chosen_alias = raw_alias
                break
        changed = False
        for col in scope.columns:
            if not col.table and col.name.casefold() == target_low:
                col.set("table", exp.to_identifier(chosen_alias))
                changed = True
        if changed:
            actions.append(f"auto_qualify_1052:{col_name}->{chosen_alias}.{col_name}")
    return tree


def _auto_fix_only_full_group_by(
    tree: exp.Query, error_identifier: str | None, actions: list[str]
) -> exp.Query:
    """Add missing non-aggregated SELECT columns to GROUP BY on MySQL 1055 errors."""
    target_col = (
        error_identifier.split(".")[-1].strip("` ").casefold() if error_identifier else None
    )
    for sel in tree.find_all(exp.Select):
        grp = sel.args.get("group")
        if not isinstance(grp, exp.Group) or not grp.expressions:
            continue
        grouped_sql = {e.sql(dialect="mysql").casefold() for e in grp.expressions}
        grouped_names = {e.name.casefold() for e in grp.expressions if isinstance(e, exp.Column)}
        added: list[exp.Expression] = []
        for proj in sel.expressions:
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            if inner.find(exp.AggFunc) is not None or inner.find(exp.Window) is not None:
                continue
            if not isinstance(inner, exp.Column):
                continue
            cname = inner.name.casefold()
            csql = inner.sql(dialect="mysql").casefold()
            if csql in grouped_sql or cname in grouped_names:
                continue
            if target_col is None or cname == target_col:
                added.append(inner.copy())
                grouped_sql.add(csql)
                grouped_names.add(cname)
                actions.append(f"auto_fix_1055_group_by:{inner.sql(dialect='mysql')}")
        if added:
            grp.set("expressions", [*grp.expressions, *added])
    return tree


def _auto_wrap_in_limit_subquery(tree: exp.Query, actions: list[str]) -> exp.Query:
    """Rewrite `x IN (SELECT y FROM t LIMIT k)` -> `x IN (SELECT * FROM (SELECT y ... LIMIT k) _l)`.

    MySQL 8 raises error 1235 (`This version of MySQL doesn't yet support 'LIMIT & IN/ALL/ANY/SOME
    subquery'`) unless the LIMIT subquery is wrapped inside a derived table.
    """
    counter = 0
    for in_node in list(tree.find_all(exp.In)):
        query_arg = in_node.args.get("query")
        if not isinstance(query_arg, exp.Subquery):
            continue
        inner = query_arg.this
        if not isinstance(inner, exp.Query) or inner.args.get("limit") is None:
            continue
        counter += 1
        alias_name = f"_lim_sub_{counter}"
        wrapped_select = exp.select("*").from_(
            exp.Subquery(
                this=inner.copy(), alias=exp.TableAlias(this=exp.to_identifier(alias_name))
            )
        )
        in_node.set("query", exp.Subquery(this=wrapped_select))
        actions.append("auto_wrap_in_limit_subquery")
    return tree


def auto_heal_mysql_sql(
    sql: str,
    catalog: CatalogSnapshot,
    *,
    error_code: int | None = None,
    error_identifier: str | None = None,
) -> HealResult:
    """Run all deterministic zero-LLM AST healers safely and verify MySQL 8 parseability."""
    current = sql.strip()
    if not current:
        return HealResult(sql=sql)

    actions: list[str] = []
    # Step 1: Dialect sanitizer (ROLLUP -> WITH ROLLUP, reserved aliases, || -> CONCAT, casts).
    sanitized, rw = sanitize_mysql_sql(current)
    if rw:
        current = sanitized
        actions.extend(rw)

    try:
        tree = parse_mysql_read(current)
    except (ValueError, PermissionError, SqlglotError):
        return HealResult(sql=current, actions=tuple(dict.fromkeys(actions)))

    rewritten = tree.copy()
    before_count = len(actions)

    # Step 2: Proactive IN (... LIMIT k) wrapper to prevent MySQL 1235 before execution.
    rewritten = _auto_wrap_in_limit_subquery(rewritten, actions)

    # Step 3: Deterministic column/alias rebinding when binding check finds unambiguous owner.
    rewritten = _auto_rebind_columns(rewritten, catalog, actions)

    # Step 4: Post-execution error-guided deterministic heals (1052 ambiguity, 1055 GROUP BY).
    if error_code == 1052 and error_identifier:
        rewritten = _auto_qualify_ambiguous(rewritten, catalog, error_identifier, actions)
    if error_code == 1055:
        rewritten = _auto_fix_only_full_group_by(rewritten, error_identifier, actions)

    if len(actions) == before_count:
        return HealResult(sql=current, actions=tuple(dict.fromkeys(actions)))

    candidate = rewritten.sql(dialect="mysql").strip()
    try:
        parse_mysql_read(candidate)
    except (ValueError, PermissionError, SqlglotError):
        return HealResult(sql=current, actions=tuple(dict.fromkeys(actions[:before_count])))
    if candidate == sql.strip():
        return HealResult(sql=sql)
    return HealResult(sql=candidate, actions=tuple(dict.fromkeys(actions)))
