"""Local MySQL column diagnostics over physical and derived SQL scopes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from agentic_text2sql.contracts.catalog import CatalogSnapshot


def _col_tokens(name: str) -> set[str]:
    return {tok for tok in re.findall(r"[a-z0-9]+", name.casefold()) if len(tok) >= 2}


def _similar_columns(
    target: str, candidates: tuple[str, ...], *, limit: int = 4
) -> tuple[str, ...]:
    t_cf = target.casefold()
    t_toks = _col_tokens(target)
    scored: list[tuple[float, str]] = []
    for cand in candidates:
        c_toks = _col_tokens(cand)
        jacc = len(t_toks & c_toks) / max(1, len(t_toks | c_toks)) if (t_toks or c_toks) else 0.0
        ratio = SequenceMatcher(None, t_cf, cand.casefold()).ratio()
        score = jacc * 0.65 + ratio * 0.35
        if score >= 0.38:
            scored.append((-score, cand))
    scored.sort()
    return tuple(cand for _, cand in scored[:limit])


@dataclass(frozen=True)
class BindingIssue:
    alias: str
    column: str
    source_columns: tuple[str, ...]
    alternate_owners: tuple[str, ...]
    unknown_alias: bool = False
    catalog_owners: tuple[str, ...] = ()
    similar_columns: tuple[str, ...] = ()

    @property
    def identifier(self) -> str:
        return f"{self.alias}.{self.column}" if self.alias else self.column

    @property
    def message(self) -> str:
        columns = ", ".join(self.source_columns[:24]) or "(none)"
        alternatives = ", ".join(self.alternate_owners[:8]) or "(none)"
        if self.unknown_alias:
            return (
                f"{self.identifier} uses a source absent from this SELECT. "
                f"Visible aliases: {columns}."
            )
        scope = f"Columns in {self.alias}" if self.alias else "Columns in this SELECT"
        parts = [
            f"{self.identifier} is absent from the selected scope.",
            f"{scope}: {columns}.",
            f"Other exact-name owners in that scope: {alternatives}.",
        ]
        if self.similar_columns:
            parts.append(
                f"Similar columns in {self.alias or 'scope'}: {', '.join(self.similar_columns)}."
            )
        if self.catalog_owners:
            parts.append(
                f"Catalog tables owning `{self.column}`: {', '.join(self.catalog_owners[:6])}."
            )
        return " ".join(parts)


def source_columns(
    source: Scope | exp.Expression, catalog: CatalogSnapshot
) -> tuple[str, ...] | None:
    if isinstance(source, exp.Table):
        return next(
            (
                tuple(col.name for col in table.columns)
                for table in catalog.tables
                if table.name.casefold() == source.name.casefold()
            ),
            None,
        )
    if not isinstance(source, Scope):
        return None
    if source.outer_columns:
        return tuple(source.outer_columns)
    if not isinstance(source.expression, (exp.Select, exp.Union)):
        return None
    projections = source.expression.selects
    if any(item.is_star or not item.alias_or_name for item in projections):
        return None
    return tuple(item.alias_or_name for item in projections)


def check_mysql_bindings(tree: exp.Query, catalog: CatalogSnapshot) -> tuple[BindingIssue, ...]:
    """Report definite local binding errors with catalog-wide & similar-column repair hints."""
    catalog_col_owners: dict[str, tuple[str, ...]] = {}
    for table in catalog.tables:
        for col in table.columns:
            key = col.name.casefold()
            existing = catalog_col_owners.get(key, ())
            if table.name not in existing:
                catalog_col_owners[key] = (*existing, f"{table.name}.{col.name}")

    findings: dict[str, BindingIssue] = {}
    for scope in traverse_scope(tree):
        if not isinstance(scope.expression, exp.Select):
            continue
        sources = {
            alias.casefold(): (alias, source_columns(source, catalog))
            for alias, (_, source) in scope.selected_sources.items()
        }
        projection_aliases = {
            item.alias.casefold() for item in scope.expression.selects if item.alias
        }
        complete = bool(sources) and all(columns is not None for _, columns in sources.values())
        columns_in_scope: list[exp.Column] = scope.columns
        for column in columns_in_scope:
            if column.is_star:
                continue
            name = column.name.casefold()
            if not column.table:
                if not scope.can_be_correlated and complete and name not in projection_aliases:
                    available = tuple(
                        dict.fromkeys(
                            field for _, fields in sources.values() for field in fields or ()
                        )
                    )
                    if not any(name == field.casefold() for field in available):
                        issue = BindingIssue(
                            "",
                            column.name,
                            available,
                            (),
                            catalog_owners=catalog_col_owners.get(name, ()),
                            similar_columns=_similar_columns(column.name, available),
                        )
                        findings.setdefault(name, issue)
                continue
            entry = sources.get(column.table.casefold())
            # An outer alias may be a valid correlated reference.
            if entry is None:
                if not scope.can_be_correlated:
                    visible = tuple(alias for alias, _ in sources.values())
                    issue = BindingIssue(column.table, column.name, visible, (), unknown_alias=True)
                    findings.setdefault(issue.identifier.casefold(), issue)
                continue
            alias, columns = entry
            if columns is None or any(name == field.casefold() for field in columns):
                continue
            alternatives = tuple(
                owner
                for owner, available in sources.values()
                if available and any(name == field.casefold() for field in available)
            )
            issue = BindingIssue(
                alias,
                column.name,
                columns,
                alternatives,
                catalog_owners=catalog_col_owners.get(name, ()),
                similar_columns=_similar_columns(column.name, columns),
            )
            findings.setdefault(issue.identifier.casefold(), issue)
    return tuple(findings.values())[:4]
