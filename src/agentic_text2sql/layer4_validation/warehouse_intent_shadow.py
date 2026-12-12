"""Observe grounded filter and entity-count coverage without changing SQL or selection."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer2_grounding.value_index import ValueHit, extract_quoted_literals
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship

_NAMED = re.compile(r"\b(?:named|called|about)\s+([\w -]{2,60}?)(?=[,.;?!]|$)", re.I)
_ENTITY_COUNT = re.compile(
    r"\b(?:number of|count(?: of)?|how many)\s+(?:distinct\s+|unique\s+)?"
    r"(people|persons?|students?|customers?|users?|members?|employees?|activities|orders?)\b",
    re.I,
)


@dataclass(frozen=True)
class NamedValue:
    phrase: str
    binding: ValueHit | None
    owner_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntentChecks:
    named_values: tuple[NamedValue, ...]
    counted_entities: tuple[str, ...]


@dataclass(frozen=True)
class IntentObservation:
    kind: Literal["named_filter", "entity_count"]
    status: Literal["observed", "review", "unknown"]
    reason: str
    evidence: str | None = None


@dataclass(frozen=True)
class IntentRepair:
    kind: Literal["named_filter", "entity_count"]
    sql: str


def question_checks(question: str, hits: tuple[ValueHit, ...]) -> IntentChecks:
    owners = {
        match[1].strip().strip("'").strip('"'): tuple(
            re.findall(r"[a-z]+", question[: match.start()].casefold())[-2:]
        )
        for match in _NAMED.finditer(question)
    }
    phrases = extract_quoted_literals(question)
    if not phrases:
        phrases = tuple(owners)[:4]
    named = []
    for phrase in phrases:
        exact = {
            (hit.table.casefold(), hit.column.casefold()): hit
            for hit in hits
            if hit.support > 0 and hit.value.casefold() == phrase.casefold()
        }
        named.append(
            NamedValue(
                phrase,
                next(iter(exact.values())) if len(exact) == 1 else None,
                owners.get(phrase, ()),
            )
        )
    entities = tuple(
        dict.fromkeys(
            {"people": "person", "activities": "activity"}.get(
                m[1].lower(), m[1].lower().rstrip("s")
            )
            for m in _ENTITY_COUNT.finditer(question)
        )
    )
    return IntentChecks(tuple(named), entities)


def _relational_scopes(root: Scope) -> list[Scope]:
    pending = [root]
    visited: set[int] = set()
    scopes = []
    while pending:
        scope = pending.pop()
        if id(scope) in visited:
            continue
        visited.add(id(scope))
        scopes.append(scope)
        pending.extend(
            source for _, source in scope.selected_sources.values() if isinstance(source, Scope)
        )
    return scopes


def _projection_expression(item: exp.Expression) -> exp.Expression:
    return item.this if isinstance(item, exp.Alias) else item


def _bound_column(
    scope: Scope, column: exp.Column, catalog: dict[str, set[str]], *, depth: int = 0
) -> tuple[str, str] | None:
    if depth == 8:
        return None
    owners = set()
    name = column.name.casefold()
    for alias, (_, source) in scope.selected_sources.items():
        if column.table and alias.casefold() != column.table.casefold():
            continue
        if isinstance(source, exp.Table):
            table = source.name.casefold()
            if name in catalog.get(table, ()):
                owners.add((table, name))
        elif isinstance(source, Scope) and isinstance(source.expression, exp.Select):
            if source.outer_columns:
                continue
            projections = [
                _projection_expression(item)
                for item in source.expression.selects
                if item.alias_or_name.casefold() == name
            ]
            if len(projections) == 1 and isinstance(projections[0], exp.Column):
                owner = _bound_column(source, projections[0], catalog, depth=depth + 1)
                if owner is not None:
                    owners.add(owner)
    # Multiple unqualified sources may expose the same underlying field via aliases.
    if not column.table and len(scope.selected_sources) != 1:
        return None
    return next(iter(owners)) if len(owners) == 1 else None


def _conjuncts(node: exp.Expression) -> tuple[exp.Expression, ...]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return (*_conjuncts(node.this), *_conjuncts(node.expression))
    return (node,)


def _filter_observation(
    named: NamedValue, scopes: list[Scope], catalog: dict[str, set[str]]
) -> IntentObservation:
    hit = named.binding
    if hit is None:
        return IntentObservation("named_filter", "unknown", "value_binding_unresolved")
    binding = (hit.table.casefold(), hit.column.casefold())
    location = f"{hit.table}.{hit.column}"
    for scope in scopes:
        where = scope.expression.args.get("where")
        if not isinstance(where, exp.Where):
            continue
        for predicate in _conjuncts(where.this):
            if not isinstance(predicate, exp.EQ):
                continue
            for left, right in (
                (predicate.this, predicate.expression),
                (predicate.expression, predicate.this),
            ):
                if (
                    isinstance(left, exp.Column)
                    and isinstance(right, exp.Literal)
                    and right.is_string
                    and right.this == hit.value
                    and _bound_column(scope, left, catalog) == binding
                ):
                    return IntentObservation(
                        "named_filter", "observed", "bound_where_equality", location
                    )
    root = scopes[0].expression
    if (
        len(scopes) == 1
        and isinstance(root, exp.Select)
        and not (
            root.args.get("where")
            or root.args.get("having")
            or root.args.get("qualify")
            or root.find(exp.Subquery, exp.Exists)
        )
        and (
            not root.args.get("joins")
            or (
                binding[0]
                in {
                    source.name.casefold()
                    for _, source in scopes[0].selected_sources.values()
                    if isinstance(source, exp.Table)
                }
                and all(
                    not join.args.get("side")
                    and isinstance(join.args.get("on"), exp.Expression)
                    and all(
                        isinstance(test, exp.EQ)
                        and test.this.find(exp.Column) is not None
                        and test.expression.find(exp.Column) is not None
                        for test in _conjuncts(join.args["on"])
                    )
                    for join in root.args["joins"]
                )
            )
        )
        and not any(
            literal.is_string and literal.this.casefold() == hit.value.casefold()
            for literal in root.find_all(exp.Literal)
        )
    ):
        return IntentObservation("named_filter", "review", "grounded_literal_not_found", location)
    return IntentObservation("named_filter", "unknown", "predicate_coverage_unresolved", location)


def _count_sites(
    entity: str,
    scopes: list[Scope],
    catalog: dict[str, set[str]],
    relationships: tuple[Relationship, ...],
) -> Iterator[tuple[exp.Count, exp.Column, str]]:
    for scope in scopes:
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        counts = [
            item
            for item in map(_projection_expression, select.selects)
            if isinstance(item, exp.Count) and isinstance(item.this, exp.Star)
        ]
        if len(counts) != 1:
            continue
        for join in select.args.get("joins", ()):
            on = join.args.get("on")
            if not isinstance(on, exp.EQ):
                continue
            left, right = on.this, on.expression
            if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                continue
            if left.table.casefold() == join.this.alias_or_name.casefold():
                left, right = right, left
            if right.table.casefold() != join.this.alias_or_name.casefold():
                continue
            source = _bound_column(scope, left, catalog)
            target = _bound_column(scope, right, catalog)
            if source is None or target is None:
                continue
            tokens = re.findall(r"[a-z0-9]+", source[1])
            if entity not in tokens or not {"id", "key"}.intersection(tokens):
                continue
            if any(
                rel.target_unique is False
                and rel.matched > 0
                and rel.source_table.casefold() == source[0]
                and rel.target_table.casefold() == target[0]
                and tuple((a.casefold(), b.casefold()) for a, b in rel.pairs)
                == ((source[1], target[1]),)
                for rel in relationships
            ):
                yield (
                    counts[0],
                    left,
                    f"{source[0]}.{source[1]} -> {target[0]}.{target[1]}",
                )


def _count_observation(
    entity: str,
    scopes: list[Scope],
    catalog: dict[str, set[str]],
    relationships: tuple[Relationship, ...],
) -> IntentObservation:
    match = next(_count_sites(entity, scopes, catalog, relationships), None)
    if match is not None:
        return IntentObservation(
            "entity_count", "review", "count_star_after_profiled_to_many_join", match[2]
        )
    return IntentObservation("entity_count", "unknown", "entity_count_coverage_unresolved")


def inspect_candidate_intent(
    tree: exp.Query,
    catalog: CatalogSnapshot,
    checks: IntentChecks,
    relationships: tuple[Relationship, ...] = (),
) -> tuple[IntentObservation, ...]:
    if not (checks.named_values or checks.counted_entities):
        return ()
    root = build_scope(tree)
    if root is None:
        return ()
    try:
        scopes = _relational_scopes(root)
        columns = {
            t.name.casefold(): {c.name.casefold() for c in t.columns} for t in catalog.tables
        }
        return (
            *(_filter_observation(named, scopes, columns) for named in checks.named_values),
            *(
                _count_observation(entity, scopes, columns, relationships)
                for entity in checks.counted_entities
            ),
        )
    except SqlglotError:
        return ()


def propose_intent_repairs(
    tree: exp.Query,
    catalog: CatalogSnapshot,
    checks: IntentChecks,
    relationships: tuple[Relationship, ...] = (),
) -> tuple[IntentRepair, ...]:
    """Build single edits for replay. The caller still owns policy and execution."""
    if not (checks.named_values or checks.counted_entities):
        return ()
    if not isinstance(tree, exp.Select) or tree.find(
        exp.SetOperation, exp.Subquery, exp.Window, exp.Limit, exp.Offset, exp.Having
    ):
        return ()
    # Use an independent AST for each edit. Never chain evidence from proposed SQL.
    copy = tree.copy()
    try:
        root = build_scope(copy)
        if root is None:
            return ()
        scopes = _relational_scopes(root)
        columns = {
            t.name.casefold(): {c.name.casefold() for c in t.columns} for t in catalog.tables
        }
        if any(
            join.args.get("side") or join.args.get("kind") not in {None, "INNER"}
            for scope in scopes
            for join in scope.expression.args.get("joins", ())
        ):
            return ()
        repairs = []
        if len(checks.named_values) == 1:
            named = checks.named_values[0]
            hit = named.binding
            if (
                hit is not None
                and re.fullmatch(r"[A-Za-z0-9 _-]{2,100}", hit.value)
                and _filter_observation(named, scopes, columns).status == "review"
            ):
                aliases = [
                    alias
                    for alias, (_, source) in root.selected_sources.items()
                    if isinstance(source, exp.Table)
                    and source.name.casefold() == hit.table.casefold()
                    and hit.column.casefold() in columns.get(source.name.casefold(), ())
                ]
                if len(aliases) == 1 and isinstance(copy, exp.Select):
                    filtered = copy.where(
                        exp.EQ(
                            this=exp.column(hit.column, table=aliases[0], quoted=True),
                            expression=exp.Literal.string(hit.value),
                        )
                    )
                    repairs.append(IntentRepair("named_filter", filtered.sql(dialect="mysql")))
        if len(checks.counted_entities) == 1:
            sites = {
                (id(count), key.sql(dialect="mysql")): (count, key)
                for count, key, _ in _count_sites(
                    checks.counted_entities[0], scopes, columns, relationships
                )
            }
            if len(sites) == 1 and sum(1 for _ in copy.find_all(exp.Count)) == 1:
                count, key = next(iter(sites.values()))
                count.set("this", exp.Distinct(expressions=[key.copy()]))
                repairs.append(IntentRepair("entity_count", copy.sql(dialect="mysql")))
        return tuple(repairs)
    except SqlglotError:
        return ()
