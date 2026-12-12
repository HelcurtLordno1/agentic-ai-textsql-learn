"""Offline reference-dependency coverage; not a semantic equivalence oracle."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlglot import exp, parse, parse_one
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope

from agentic_text2sql.contracts.catalog import CatalogSnapshot


class SchemaItems(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    tables: frozenset[str] = frozenset()
    columns: frozenset[str] = frozenset()
    joins: frozenset[tuple[str, str]] = frozenset()


class Coverage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    observable: bool
    table_hits: int = 0
    table_required: int = 0
    column_hits: int = 0
    column_required: int = 0
    join_hits: int = 0
    join_required: int = 0
    table_recall: float | None = None
    column_recall: float | None = None
    join_recall: float | None = None
    all_tables: bool | None = None
    all_columns: bool | None = None
    all_dependencies: bool | None = None
    reference_overlap_precision: float | None = None
    missing_tables: tuple[str, ...] = ()
    missing_columns: tuple[str, ...] = ()


def reference_dependencies(sql: str, catalog: CatalogSnapshot) -> SchemaItems:
    """Resolve physical references by scope; views remain catalog relations."""
    expressions = parse(sql, read="sqlite")
    if len(expressions) != 1 or not isinstance(expressions[0], exp.Query):
        raise ValueError("Reference must contain exactly one SQL query")
    tree: exp.Expression = expressions[0]
    schema = {
        table.name: {column.name: column.data_type or "TEXT" for column in table.columns}
        for table in catalog.tables
    }
    names = {name.casefold() for columns in schema.values() for name in columns}
    aliases = {alias.alias.casefold() for alias in tree.find_all(exp.Alias)}
    # SQLite's legacy double-quoted string literals occur in the pinned Spider SQL.
    for column in list(tree.find_all(exp.Column)):
        if (
            not column.table
            and column.this.args.get("quoted")
            and column.name.casefold() not in names | aliases
        ):
            column.replace(exp.Literal.string(column.name))
    tree = qualify(tree, dialect="sqlite", schema=schema, identify=False)
    tables: set[str] = set()
    columns: set[str] = set()
    joins: set[tuple[str, str]] = set()

    def physical(scope: Scope, column: exp.Column) -> str | None:
        current: Scope | None = scope
        while current is not None:
            source = current.sources.get(column.table)
            if isinstance(source, exp.Table):
                return f"{source.name.casefold()}.{column.name.casefold()}"
            if source is not None:
                return None  # Derived projections are covered in their own source scope.
            current = current.parent
        raise ValueError(f"Unresolved physical source: {column.sql()}")

    for scope in traverse_scope(tree):
        for source in scope.sources.values():
            if isinstance(source, exp.Table):
                if source.name.casefold() not in {name.casefold() for name in schema}:
                    raise ValueError(f"Unknown reference relation: {source.name}")
                tables.add(source.name.casefold())
        for column in scope.columns:
            if not isinstance(column.this, exp.Star):
                value = physical(scope, column)
                if value:
                    columns.add(value)
        for equality in scope.expression.find_all(exp.EQ):
            if equality.find_ancestor(exp.Select) is not scope.expression:
                continue
            if isinstance(equality.left, exp.Column) and isinstance(equality.right, exp.Column):
                left, right = physical(scope, equality.left), physical(scope, equality.right)
                if left and right and left.split(".")[0] != right.split(".")[0]:
                    pair = sorted((left, right))
                    joins.add((pair[0], pair[1]))
    return SchemaItems(tables=frozenset(tables), columns=frozenset(columns), joins=frozenset(joins))


def context_items(context: dict[str, Any] | None) -> SchemaItems | None:
    if context is None:
        return None
    joins: set[tuple[str, str]] = set()
    for conjunction in context.get("joins", []):
        for pair in conjunction.split(" AND "):
            sides = [part.strip().casefold() for part in pair.split("=")]
            if len(sides) != 2:
                raise ValueError("Malformed saved join evidence")
            pair = sorted(sides)
            joins.add((pair[0], pair[1]))
    return SchemaItems(
        tables=frozenset(value.casefold() for value in context["selected_tables"]),
        columns=frozenset(value.casefold() for value in context["selected_columns"]),
        joins=frozenset(joins),
    )


def prompt_items(prompt: str | None, evidence: list[dict[str, Any]]) -> SchemaItems | None:
    """Parse the actual JSON evidence inside a saved prompt, not a reconstructed prompt."""
    if prompt is None:
        return None
    marker = '[{"evidence_id"'
    if marker not in prompt:
        raise ValueError("Unsupported prompt serialization; do not invent observability")
    embedded, _ = json.JSONDecoder().raw_decode(prompt[prompt.index(marker) :])
    if embedded != evidence:
        raise ValueError("Prompt and saved evidence disagree")
    tables: set[str] = set()
    columns: set[str] = set()
    joins: set[tuple[str, str]] = set()
    for item in embedded:
        if item["kind"] != "catalog":
            continue
        text = item["text"]
        if text.startswith("VIEW "):
            text = "CREATE TABLE " + text[len("VIEW ") :]
        tree = parse_one(text, read="sqlite")
        if not isinstance(tree, exp.Create) or not isinstance(tree.this, exp.Schema):
            raise ValueError("Unsupported catalog evidence declaration")
        table = tree.this.this.name.casefold()
        tables.add(table)
        for field in tree.this.expressions:
            if isinstance(field, exp.ColumnDef | exp.Identifier):
                columns.add(f"{table}.{field.name.casefold()}")
            elif isinstance(field, exp.ForeignKey):
                target = field.args.get("reference")
                if not isinstance(target, exp.Reference) or not isinstance(target.this, exp.Schema):
                    raise ValueError("Unresolved foreign key declaration")
                remote = target.this.this.name.casefold()
                for left, right in zip(field.expressions, target.this.expressions, strict=True):
                    pair = sorted(
                        (f"{table}.{left.name.casefold()}", f"{remote}.{right.name.casefold()}")
                    )
                    joins.add((pair[0], pair[1]))
    return SchemaItems(tables=frozenset(tables), columns=frozenset(columns), joins=frozenset(joins))


def coverage(reference: SchemaItems, observed: SchemaItems | None) -> Coverage:
    if observed is None:
        return Coverage(observable=False)
    th = len(reference.tables & observed.tables)
    ch = len(reference.columns & observed.columns)
    jh = len(reference.joins & observed.joins)
    count = len(observed.tables) + len(observed.columns)
    return Coverage(
        observable=True,
        table_hits=th,
        table_required=len(reference.tables),
        column_hits=ch,
        column_required=len(reference.columns),
        join_hits=jh,
        join_required=len(reference.joins),
        table_recall=th / len(reference.tables) if reference.tables else None,
        column_recall=ch / len(reference.columns) if reference.columns else None,
        join_recall=jh / len(reference.joins) if reference.joins else None,
        all_tables=reference.tables <= observed.tables,
        all_columns=reference.columns <= observed.columns,
        all_dependencies=reference.tables <= observed.tables
        and reference.columns <= observed.columns,
        reference_overlap_precision=(th + ch) / count if count else None,
        missing_tables=tuple(sorted(reference.tables - observed.tables)),
        missing_columns=tuple(sorted(reference.columns - observed.columns)),
    )


def wilson(successes: int, total: int) -> tuple[float, float] | None:
    if not 0 <= successes <= total:
        raise ValueError("Invalid binomial counts")
    if total == 0:
        return None
    z = 1.959963984540054
    p = successes / total
    center = (p + z * z / (2 * total)) / (1 + z * z / total)
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return max(0, center - half), min(1, center + half)


def aggregate(rows: Sequence[Coverage]) -> dict[str, Any]:
    observed = [row for row in rows if row.observable]
    result: dict[str, Any] = {
        "N": len(rows),
        "observable": len(observed),
        "missing": len(rows) - len(observed),
    }
    for kind in ("table", "column", "join"):
        vals = [getattr(row, f"{kind}_recall") for row in observed]
        available = [value for value in vals if value is not None]
        hits = sum(getattr(row, f"{kind}_hits") for row in observed)
        required = sum(getattr(row, f"{kind}_required") for row in observed)
        result[kind] = {
            "macro": sum(available) / len(available) if available else None,
            "micro": hits / required if required else None,
            "hits": hits,
            "required": required,
            "applicable": len(available),
        }
    for key in ("all_tables", "all_columns", "all_dependencies"):
        hits = sum(getattr(row, key) is True for row in observed)
        result[key] = {
            "successes": hits,
            "total": len(observed),
            "rate": hits / len(observed) if observed else None,
            "wilson95": wilson(hits, len(observed)),
        }
    return result
