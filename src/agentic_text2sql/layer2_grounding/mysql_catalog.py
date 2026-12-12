"""Catalog-only MySQL introspection through the same native query adapter."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict

from agentic_text2sql.adapters.mysql import MySQLClient
from agentic_text2sql.contracts.catalog import (
    CatalogSnapshot,
    ColumnInfo,
    ForeignKeyInfo,
    IndexInfo,
    TableInfo,
)


def inspect_mysql(client: MySQLClient) -> CatalogSnapshot:
    columns: dict[str, list[ColumnInfo]] = defaultdict(list)
    kinds: dict[str, str] = {}
    pk: dict[tuple[str, str], int] = {}
    indexes: dict[str, list[IndexInfo]] = defaultdict(list)
    foreign: dict[str, list[ForeignKeyInfo]] = defaultdict(list)
    raw_index: dict[tuple[str, str], list[tuple[str | None, bool, int, bool]]] = defaultdict(list)
    for table, name, col, non_unique, position, prefix in client.fetch(
        "SELECT TABLE_NAME, INDEX_NAME, COLUMN_NAME, NON_UNIQUE, SEQ_IN_INDEX, SUB_PART "
        "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
        "ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"
    ).rows:
        assert table and name and non_unique is not None and position
        raw_index[table, name].append((col, non_unique == "0", int(position), prefix is None))
        if name == "PRIMARY" and col is not None:
            pk[table, col] = int(position)
    for (table, name), parts in raw_index.items():
        if all(col is not None and whole for col, _, _, whole in parts):
            indexes[table].append(
                IndexInfo(
                    name=name,
                    unique=all(unique for _, unique, _, _ in parts),
                    columns=tuple(col for col, _, _, _ in parts if col is not None),
                )
            )
    for table, kind, col, dtype, nullable in client.fetch(
        "SELECT c.TABLE_NAME, t.TABLE_TYPE, c.COLUMN_NAME, c.COLUMN_TYPE, c.IS_NULLABLE "
        "FROM information_schema.COLUMNS c JOIN information_schema.TABLES t "
        "ON c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME "
        "WHERE c.TABLE_SCHEMA = DATABASE() ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION"
    ).rows:
        assert table and col and dtype
        kinds[table] = "view" if kind == "VIEW" else "table"
        columns[table].append(
            ColumnInfo(
                name=col,
                data_type=dtype,
                nullable=nullable == "YES",
                primary_key_position=pk.get((table, col), 0),
            )
        )
    grouped: dict[tuple[str, str, str], list[tuple[str, str]]] = defaultdict(list)
    for table, constraint, target, col, target_col in client.fetch(
        "SELECT TABLE_NAME, CONSTRAINT_NAME, REFERENCED_TABLE_NAME, COLUMN_NAME, "
        "REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
        "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_SCHEMA = DATABASE() "
        "ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION"
    ).rows:
        if table in columns and target in columns and constraint and col and target_col:
            assert table and target
            grouped[table, constraint, target].append((col, target_col))
    for (table, _, target), pairs in grouped.items():
        foreign[table].append(
            ForeignKeyInfo(
                from_columns=tuple(a for a, _ in pairs),
                target_table=target,
                target_columns=tuple(b for _, b in pairs),
            )
        )
    tables = tuple(
        TableInfo(
            name=table,
            kind=kinds[table],
            columns=tuple(columns[table]),
            indexes=tuple(indexes[table]),
            foreign_keys=tuple(foreign[table]),
        )
        for table in sorted(columns)
    )
    if not tables:
        raise ValueError("MySQL account sees no tables in the selected catalog")
    fingerprint = json.dumps(
        ["mysql", client.target.schema, [table.model_dump(mode="json") for table in tables]],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return CatalogSnapshot(
        db_id=client.target.schema,
        dialect="mysql",
        tables=tables,
        catalog_hash=hashlib.sha256(fingerprint.encode()).hexdigest(),
    )
