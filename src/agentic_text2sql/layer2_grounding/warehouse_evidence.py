"""Snapshot-bound catalog evidence constructed without questions or reference SQL."""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, quote_mysql
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship


def words(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", value.casefold()))


def contains_phrase(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    return bool(needle) and any(
        haystack[i : i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1)
    )


def _compatible(left: str, right: str) -> bool:
    a, b = left.partition("(")[0].lower(), right.partition("(")[0].lower()
    return a == b or {a, b} <= {"char", "varchar"}


class ValueDomain(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    table: str
    column: str
    values: tuple[str, ...] = Field(min_length=2, max_length=24)


class DomainTerm(BaseModel):
    """Catalog owner documentation with independently recorded provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    phrase: str = Field(min_length=2, max_length=80)
    table: str
    column: str | None = None
    definition: str = Field(min_length=2, max_length=280)
    source: str = Field(min_length=2, max_length=160)


class WarehouseEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    version: str = "warehouse-evidence-v1"
    catalog_hash: str
    snapshot_id: str = Field(min_length=1)
    relationships: tuple[Relationship, ...] = Field(max_length=1280)
    domains: tuple[ValueDomain, ...] = Field(max_length=120)
    dictionary: tuple[DomainTerm, ...] = Field(default=(), max_length=200)
    relation_probes: int = Field(ge=0, le=1024)
    value_probes: int = Field(ge=0, le=120)
    failed_probes: int = Field(ge=0, le=1264)

    def validate_catalog(self, catalog: CatalogSnapshot, snapshot_id: str) -> None:
        if self.catalog_hash != catalog.catalog_hash or self.snapshot_id != snapshot_id:
            raise ValueError("Warehouse evidence belongs to a different catalog or snapshot")
        inventory = {t.name: {c.name: c.data_type for c in t.columns} for t in catalog.tables}
        for edge in self.relationships:
            left = inventory.get(edge.source_table, {})
            right = inventory.get(edge.target_table, {})
            if (
                edge.evidence not in {"profiled_candidate", "observed_overlap"}
                or edge.source_table == edge.target_table
                or edge.matched < 8
                or edge.matched > edge.samples
                or (
                    (edge.target_unique is None or edge.matched * 2 <= edge.samples)
                    if edge.evidence == "observed_overlap"
                    else edge.matched * 100 < 98 * edge.samples
                )
                or any(
                    a not in left or b not in right or not _compatible(left[a], right[b])
                    for a, b in edge.pairs
                )
            ):
                raise ValueError("Invalid relationship evidence")
        for domain in self.domains:
            if domain.column not in inventory.get(domain.table, {}) or any(
                len(value) > 72 or not value.isprintable() for value in domain.values
            ):
                raise ValueError("Invalid catalog value domain")
        for term in self.dictionary:
            if term.table not in inventory or (
                term.column is not None and term.column not in inventory[term.table]
            ):
                raise ValueError("Unknown catalog target in data owner dictionary")


@dataclass(frozen=True)
class _Key:
    table: str
    column: str
    data_type: str
    roles: tuple[str, ...]
    indexed: bool
    primary: bool


_KEY_WORDS = {"id", "key", "code", "number", "num"}
_VALUE_WORDS = {"category", "class", "flag", "level", "mode", "status", "type"}
_PRIVATE_WORDS = {
    "address",
    "birth",
    "email",
    "identifier",
    "name",
    "password",
    "personal",
    "phone",
    "ssn",
    "text",
    "user",
}


def _keys(catalog: CatalogSnapshot) -> list[_Key]:
    result = []
    for table in catalog.tables:
        if table.kind != "table":
            continue
        indexed = {idx.columns[0] for idx in table.indexes if idx.columns}
        for col in table.columns:
            name = words(col.name)
            if name and name[-1] in _KEY_WORDS:
                result.append(
                    _Key(
                        table.name,
                        col.name,
                        col.data_type,
                        name,
                        col.name in indexed,
                        bool(col.primary_key_position),
                    )
                )
    return result


def _candidates(catalog: CatalogSnapshot, limit: int) -> list[tuple[_Key, _Key]]:
    keys = _keys(catalog)
    grouped: dict[tuple[str, ...], list[tuple[tuple[int, ...], _Key, _Key]]] = defaultdict(list)
    for right in keys:
        if not (right.indexed or right.primary):
            continue
        for left in keys:
            if left.table == right.table or not _compatible(left.data_type, right.data_type):
                continue
            exact = left.roles == right.roles and len(right.roles) >= 2
            leftness = len(left.roles)
            rightness = len(right.roles)
            short, long = sorted((left.roles, right.roles), key=len)
            suffix = min(leftness, rightness) >= 3 and long[-len(short) :] == short
            inferred_reference = (
                right.primary
                and len(right.roles) == 1
                and len(left.roles) >= 2
                and left.roles[-1] == right.roles[-1]
                and left.roles[:-1] == words(right.table)
            )
            if not (exact or suffix or inferred_reference):
                continue
            right_words = set(words(right.table))
            left_words = set(words(left.table))
            key_terms = set(right.roles[:-1])
            priority = (
                int(right.primary),
                int(exact),
                len(right_words & key_terms),
                len(right_words & left_words),
                int(left.indexed),
            )
            grouped[short].append((priority, left, right))
    queues = [
        deque(sorted(values, key=lambda v: (tuple(-p for p in v[0]), v[2].table, v[1].table)))
        for _, values in sorted(grouped.items())
    ]
    picked: list[tuple[_Key, _Key]] = []
    while queues and len(picked) < limit:
        remaining = []
        for queue in queues:
            _, left, right = queue.popleft()
            picked.append((left, right))
            if queue:
                remaining.append(queue)
            if len(picked) == limit:
                break
        queues = remaining
    return picked


def _alias_candidates(catalog: CatalogSnapshot, limit: int) -> list[tuple[_Key, _Key]]:
    """Propose compatible indexed keys with an independently recognizable role."""
    aliases = {"dept": "department", "num": "number"}
    groups: dict[str, list[tuple[tuple[str, ...], _Key]]] = defaultdict(list)
    for table in catalog.tables:
        if table.kind != "table":
            continue
        indexed = {idx.columns[0] for idx in table.indexes if idx.columns}
        for column in table.columns:
            if column.name not in indexed:
                continue
            names = tuple(aliases.get(word, word) for word in words(column.name))
            role = names[:-1] if names and names[-1] in _KEY_WORDS else names
            if not role or role[-1] in _VALUE_WORDS:
                continue
            key = _Key(
                table.name,
                column.name,
                column.data_type,
                names,
                True,
                bool(column.primary_key_position),
            )
            groups[role[-1]].append((role, key))

    queues = []
    for _, members in sorted(groups.items()):
        pairs = []
        for left_role, left in members:
            for right_role, right in members:
                if left.table == right.table or not _compatible(left.data_type, right.data_type):
                    continue
                short, long = sorted((left_role, right_role), key=len)
                exact_name = left.roles == right.roles and len(left.roles) > 1
                key_form = left.roles[-1] in _KEY_WORDS or right.roles[-1] in _KEY_WORDS
                if long[-len(short) :] != short or not (key_form or exact_name):
                    continue
                priority = (
                    -int(right.primary),
                    -len(short),
                    -len(set(words(left.table)) & set(words(right.table))),
                    left.table,
                    right.table,
                    left.column,
                    right.column,
                )
                pairs.append((priority, left, right))
        if pairs:
            queues.append(deque(sorted(pairs, key=lambda row: row[0])))
    output: list[tuple[_Key, _Key]] = []
    while queues and len(output) < limit:
        remaining = []
        for queue in queues:
            _, left, right = queue.popleft()
            output.append((left, right))
            if queue:
                remaining.append(queue)
            if len(output) == limit:
                break
        queues = remaining
    return output


def profile_warehouse(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    snapshot_id: str,
    *,
    relation_budget: int = 192,
    value_budget: int = 80,
    wall_seconds: float = 240,
    approved_value_fields: set[tuple[str, str]] | None = None,
    dictionary: tuple[DomainTerm, ...] = (),
    observe_repeated_targets: bool = False,
    discover_aliases: bool = False,
) -> WarehouseEvidence:
    if not (
        client.target.schema == catalog.db_id
        and 0 <= relation_budget <= (1024 if discover_aliases else 256)
        and 0 <= value_budget <= 120
        and 0 < wall_seconds <= 360
    ):
        raise ValueError("Warehouse profile budgets or schema are outside supported bounds")
    deadline = time.monotonic() + wall_seconds
    edges = []
    domains = []
    unique: dict[tuple[str, str], bool] = {}
    relation_probes = value_probes = failed = 0
    declared = {
        (t.name, fk.target_table, fk.from_columns, fk.target_columns)
        for t in catalog.tables
        for fk in t.foreign_keys
    }
    discover = _alias_candidates if discover_aliases else _candidates
    for left, right in discover(catalog, relation_budget) if relation_budget else ():
        if time.monotonic() >= deadline:
            break
        if (left.table, right.table, (left.column,), (right.column,)) in declared:
            continue
        ltable, lcol, rtable, rcol = map(
            quote_mysql, (left.table, left.column, right.table, right.column)
        )
        relation_probes += 1
        try:
            target = right.table, right.column
            if target not in unique:
                unique[target] = not client.fetch(
                    f"SELECT 1 FROM {rtable} WHERE {rcol} IS NOT NULL "
                    f"GROUP BY {rcol} HAVING COUNT(*)>1 LIMIT 1",
                    timeout_seconds=2,
                ).rows
            target_unique = unique[target]
            if time.monotonic() >= deadline or (
                not target_unique
                and (
                    not observe_repeated_targets
                    or (not discover_aliases and left.roles != right.roles)
                )
            ):
                continue
            sample = f"SELECT DISTINCT {lcol} AS k FROM {ltable} WHERE {lcol} IS NOT NULL"
            samples = (
                f"(({sample} ORDER BY k LIMIT 64) UNION DISTINCT "
                f" ({sample} ORDER BY k DESC LIMIT 64)) AS s"
            )
            query = (
                f"SELECT COUNT(*), COUNT(t.{rcol}) FROM {samples} "
                f"LEFT JOIN {rtable} AS t ON s.k=t.{rcol}"
                if target_unique
                else f"SELECT COUNT(*), SUM(EXISTS(SELECT 1 FROM {rtable} AS t "
                f"WHERE s.k=t.{rcol})) FROM {samples}"
            )
            result = client.fetch(query, timeout_seconds=2)
            sampled, matched = (int(x or "0") for x in result.rows[0])
        except MySQLQueryError:
            failed += 1
            continue
        high_coverage = matched * 100 >= 98 * sampled
        if 8 <= matched <= sampled <= 128 and (
            high_coverage
            or (discover_aliases and observe_repeated_targets and matched * 2 > sampled)
        ):
            edges.append(
                Relationship(
                    source_table=left.table,
                    target_table=right.table,
                    pairs=((left.column, right.column),),
                    evidence="profiled_candidate" if high_coverage else "observed_overlap",
                    samples=sampled,
                    matched=matched,
                    target_unique=target_unique if observe_repeated_targets else None,
                )
            )

    approved = approved_value_fields or set()
    fields = [
        (table.name, column.name)
        for table in catalog.tables
        if table.kind == "table"
        for column in table.columns
        if (table.name, column.name) in approved
        or (
            column.data_type.startswith(("varchar", "char", "enum"))
            and _VALUE_WORDS & set(words(column.name))
            and not ((_PRIVATE_WORDS | _KEY_WORDS) & set(words(column.name)))
        )
    ]
    fields.sort(key=lambda item: (item not in approved, item[1], item[0]))
    for table, column in fields[:value_budget]:
        if time.monotonic() >= deadline:
            break
        value_probes += 1
        t, c = map(quote_mysql, (table, column))
        try:
            result = client.fetch(
                f"SELECT MIN({c}), COUNT(*) FROM {t} WHERE {c} IS NOT NULL GROUP BY {c} LIMIT 25",
                timeout_seconds=2,
                max_bytes=64_000,
            )
        except MySQLQueryError:
            failed += 1
            continue
        if len(result.rows) > 24:
            continue
        values = tuple(
            sorted(
                value
                for value, support in result.rows
                if value is not None
                and len(value) <= 72
                and value.isprintable()
                and words(value)
                and int(support or "0") >= 3
            )
        )
        if len(values) >= 2:
            domains.append(ValueDomain(table=table, column=column, values=values))
    evidence = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id=snapshot_id,
        relationships=tuple(edges),
        domains=tuple(domains),
        dictionary=dictionary,
        relation_probes=relation_probes,
        value_probes=value_probes,
        failed_probes=failed,
    )
    evidence.validate_catalog(catalog, snapshot_id)
    return evidence
