"""Bounded warehouse join evidence from constraints and optional data probes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, quote_mysql
from agentic_text2sql.contracts.catalog import CatalogSnapshot, TableInfo


class Relationship(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    source_table: str
    target_table: str
    pairs: tuple[tuple[str, str], ...] = Field(min_length=1)
    evidence: Literal["declared_fk", "profiled_candidate", "observed_overlap"]
    samples: int = Field(default=0, ge=0, le=256)
    matched: int = Field(default=0, ge=0, le=256)
    target_unique: bool | None = None

    def text(self) -> str:
        return " AND ".join(
            f"{self.source_table}.{left} = {self.target_table}.{right}"
            for left, right in self.pairs
        )


class RelationshipProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    catalog_hash: str
    snapshot_id: str = Field(min_length=1)
    relationships: tuple[Relationship, ...] = Field(max_length=64)
    attempted: int = Field(ge=0, le=64)
    failed: int = Field(ge=0, le=64)


def declared_relationships(catalog: CatalogSnapshot) -> tuple[Relationship, ...]:
    tables = {t.name: {c.name for c in t.columns} for t in catalog.tables}
    return tuple(
        Relationship(
            source_table=t.name,
            target_table=fk.target_table,
            pairs=tuple(zip(fk.from_columns, fk.target_columns, strict=True)),
            evidence="declared_fk",
        )
        for t in catalog.tables
        for fk in t.foreign_keys
        if fk.from_columns
        and len(fk.from_columns) == len(fk.target_columns)
        and set(fk.from_columns) <= tables[t.name]
        and fk.target_table in tables
        and set(fk.target_columns) <= tables[fk.target_table]
    )


def admitted_profile(
    catalog: CatalogSnapshot, profile: RelationshipProfile
) -> tuple[Relationship, ...]:
    if catalog.catalog_hash != profile.catalog_hash:
        raise ValueError("Relationship profile belongs to a different catalog")
    tables = {t.name: {c.name: c.data_type for c in t.columns} for t in catalog.tables}
    for edge in profile.relationships:
        if (
            edge.evidence != "profiled_candidate"
            or edge.source_table == edge.target_table
            or not 8 <= edge.matched <= edge.samples
            or edge.matched * 100 < 98 * edge.samples
            or any(
                left not in tables.get(edge.source_table, {})
                or right not in tables.get(edge.target_table, {})
                or tables[edge.source_table][left] != tables[edge.target_table][right]
                for left, right in edge.pairs
            )
        ):
            raise ValueError("Relationship profile contains ungrounded or insufficient evidence")
    return profile.relationships


@dataclass(frozen=True)
class _Candidate:
    source: str
    target: str
    source_col: str
    target_col: str
    priority: int


def _indexed(table: TableInfo) -> set[str]:
    return {index.columns[0] for index in table.indexes if index.columns}


def _candidates(catalog: CatalogSnapshot) -> list[_Candidate]:
    groups: dict[tuple[str, str], list[tuple[TableInfo, str]]] = defaultdict(list)
    for table in catalog.tables:
        if table.kind == "table":
            for column in table.columns:
                name = column.name.casefold()
                if name.endswith(("_id", "_key")) and len(name) > 4:
                    groups[name, column.data_type].append((table, column.name))
    candidates = []
    for values in groups.values():
        if len(values) < 2 or len(values) > 12:
            continue
        for target, right in values:
            if right not in _indexed(target):
                continue
            for source, left in values:
                if source.name == target.name:
                    continue
                priority = int(left not in _indexed(source))
                candidates.append(_Candidate(source.name, target.name, left, right, priority))
    return sorted(candidates, key=lambda c: (c.priority, c.target_col, c.target, c.source))


def profile_mysql_relationships(
    client: MySQLClient, catalog: CatalogSnapshot, snapshot_id: str, *, max_probes: int = 32
) -> RelationshipProfile:
    """Test an indexed target for uniqueness and a bounded sample for inclusion."""
    if not 1 <= max_probes <= 64 or client.target.schema != catalog.db_id:
        raise ValueError("Invalid relationship probe budget or catalog")
    attempted = failed = 0
    edges: list[Relationship] = []
    unique: dict[tuple[str, str], bool] = {}
    for candidate in _candidates(catalog)[:max_probes]:
        attempted += 1
        source, target, left, right = map(
            quote_mysql,
            (candidate.source, candidate.target, candidate.source_col, candidate.target_col),
        )
        key = candidate.target, candidate.target_col
        try:
            if key not in unique:
                duplicate = client.fetch(
                    f"SELECT 1 FROM {target} WHERE {right} IS NOT NULL "
                    f"GROUP BY {right} HAVING COUNT(*) > 1 LIMIT 1",
                    timeout_seconds=3,
                )
                unique[key] = not duplicate.rows
            if not unique[key]:
                continue
            coverage = client.fetch(
                f"SELECT COUNT(*), COUNT(t.{right}) FROM "
                f"(SELECT DISTINCT {left} AS k FROM {source} WHERE {left} IS NOT NULL "
                f"ORDER BY {left} LIMIT 256) AS s LEFT JOIN {target} AS t ON s.k = t.{right}",
                timeout_seconds=3,
            )
            sampled, matched = (int(value or "0") for value in coverage.rows[0])
        except MySQLQueryError:
            failed += 1
            continue
        if 8 <= matched <= sampled <= 256 and matched * 100 >= 98 * sampled:
            edges.append(
                Relationship(
                    source_table=candidate.source,
                    target_table=candidate.target,
                    pairs=((candidate.source_col, candidate.target_col),),
                    evidence="profiled_candidate",
                    samples=sampled,
                    matched=matched,
                )
            )
    # Competing parent tables for one child key are ambiguous even when both
    # samples pass. Keep neither candidate for that source key.
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for edge in edges:
        counts[edge.source_table, edge.pairs[0][0]] += 1
    return RelationshipProfile(
        catalog_hash=catalog.catalog_hash,
        snapshot_id=snapshot_id,
        attempted=attempted,
        failed=failed,
        relationships=tuple(
            edge for edge in edges if counts[edge.source_table, edge.pairs[0][0]] == 1
        ),
    )
