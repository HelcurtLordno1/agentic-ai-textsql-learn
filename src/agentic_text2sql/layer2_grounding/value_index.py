"""Fast offline SQLite FTS5 cell-value index for MySQL and SQLite catalogs (CHESS-inspired)."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, quote_mysql
from agentic_text2sql.adapters.sqlite_text import decode_sqlite_text
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.layer2_grounding.warehouse_cards import is_historical_table
from agentic_text2sql.layer2_grounding.warehouse_grounding import _terms

_PRIVATE_COL_WORDS = {"password", "passwd", "secret", "ssn", "token", "salt", "hash"}
_SKIP_VALUES = {"", "(NULL)", "NULL", "N/A", "NA", "NONE", "NAN", "UNKNOWN", "-", "--"}
_QUOTED_ANY = re.compile(r"""'([^'\n]{2,64})'|"([^"\n]{2,64})""" + '"')
_CAP_PHRASE = re.compile(r"\b([A-Z][a-zA-Z0-9_-]{1,24}(?:\s+[A-Z][a-zA-Z0-9_-]{1,24}){0,3})\b")
_GENERIC_SINGLE = {
    "all",
    "and",
    "are",
    "code",
    "count",
    "date",
    "each",
    "for",
    "from",
    "have",
    "how",
    "list",
    "many",
    "name",
    "names",
    "number",
    "per",
    "return",
    "show",
    "status",
    "the",
    "their",
    "total",
    "type",
    "what",
    "where",
    "which",
    "with",
    "year",
}
_FTS_TOKEN = re.compile(r"[A-Za-z0-9]+")


@dataclass(frozen=True)
class ValueHit:
    table: str
    column: str
    value: str
    support: int
    score: float
    matched_phrase: str

    def format_note(self) -> str:
        return (
            f"Observed DB value: {self.table}.{self.column} = {self.value!r} (rows={self.support})"
        )


def extract_quoted_literals(question: str) -> tuple[str, ...]:
    """Return distinct quoted string literals from a natural-language question."""
    found: list[str] = []
    for match in _QUOTED_ANY.finditer(question):
        lit = (match.group(1) or match.group(2) or "").strip()
        if len(lit) >= 2 and lit not in found:
            found.append(lit)
    return tuple(found[:6])


def _is_indexable_column(col: ColumnInfo) -> bool:
    dtype = col.data_type.casefold()
    if not any(tok in dtype for tok in ("char", "text", "enum", "str", "clob")):
        return False
    col_words = set(re.findall(r"[a-z]+", col.name.casefold()))
    return not bool(col_words & _PRIVATE_COL_WORDS)


def _init_index_db(conn: sqlite3.Connection, catalog_hash: str) -> None:
    conn.execute("DROP TABLE IF EXISTS meta")
    conn.execute("DROP TABLE IF EXISTS cell_values")
    conn.execute("DROP TABLE IF EXISTS cell_values_fts")
    conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES ('catalog_hash', ?)", (catalog_hash,))
    conn.execute(
        """
        CREATE TABLE cell_values(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_name TEXT NOT NULL,
            column_name TEXT NOT NULL,
            value TEXT NOT NULL,
            value_lower TEXT NOT NULL,
            support INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX idx_cell_values_lower ON cell_values(value_lower)")
    conn.execute(
        """
        CREATE VIRTUAL TABLE cell_values_fts USING fts5(
            value,
            table_name UNINDEXED,
            column_name UNINDEXED,
            content='cell_values',
            content_rowid='id',
            tokenize='unicode61 remove_diacritics 2'
        )
        """
    )


def _insert_values(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
    rows: list[tuple[str, int]],
) -> int:
    inserted = 0
    for raw_value, support in rows:
        cleaned = raw_value.strip()
        if (
            not cleaned
            or len(cleaned) > 72
            or not cleaned.isprintable()
            or cleaned.upper() in _SKIP_VALUES
            or not any(ch.isalpha() for ch in cleaned)
        ):
            continue
        conn.execute(
            "INSERT INTO cell_values(table_name, column_name, value, value_lower, support) "
            "VALUES (?, ?, ?, ?, ?)",
            (table_name, column_name, cleaned, cleaned.casefold(), support),
        )
        inserted += 1
    return inserted


def _finalize_fts(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO cell_values_fts(cell_values_fts) VALUES('rebuild')")
    conn.commit()


def build_sqlite_value_index(
    database: Path,
    catalog: CatalogSnapshot,
    output_path: Path,
    *,
    max_values_per_column: int = 200,
    min_support: int = 1,
) -> dict[str, int]:
    """Build an offline FTS5 index of distinct categorical/entity values from SQLite."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    src_uri = f"file:{database.resolve().as_uri().removeprefix('file:')}?mode=ro"
    indexed_cols = 0
    indexed_vals = 0
    with (
        closing(sqlite3.connect(src_uri, uri=True)) as src,
        closing(sqlite3.connect(tmp_path)) as dst,
    ):
        src.text_factory = decode_sqlite_text
        src.execute("PRAGMA query_only=ON")
        _init_index_db(dst, catalog.catalog_hash)
        for table in catalog.tables:
            if table.kind != "table":
                continue
            qt = '"' + table.name.replace('"', '""') + '"'
            for col in table.columns:
                if not _is_indexable_column(col):
                    continue
                qc = '"' + col.name.replace('"', '""') + '"'
                try:
                    cur = src.execute(
                        f"SELECT {qc}, COUNT(*) AS cnt FROM {qt} "
                        f"WHERE {qc} IS NOT NULL AND TRIM({qc}) != '' "
                        f"GROUP BY {qc} HAVING COUNT(*) >= ? "
                        f"ORDER BY cnt DESC LIMIT ?",
                        (min_support, max_values_per_column),
                    )
                    rows = [(str(v), int(c)) for v, c in cur.fetchall() if v is not None]
                except sqlite3.Error:
                    continue
                count = _insert_values(dst, table.name, col.name, rows)
                if count:
                    indexed_cols += 1
                    indexed_vals += count
        _finalize_fts(dst)
    tmp_path.replace(output_path)
    return {"columns": indexed_cols, "values": indexed_vals}


def build_mysql_value_index(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    output_path: Path,
    *,
    max_values_per_column: int = 150,
    min_support: int = 1,
    timeout_per_column: float = 2.0,
) -> dict[str, int]:
    """Build an offline FTS5 value index from a read-only MySQL catalog snapshot."""
    if client.target.schema != catalog.db_id:
        raise ValueError("MySQL target schema differs from catalog")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    indexed_cols = 0
    indexed_vals = 0
    failed = 0
    with closing(sqlite3.connect(tmp_path)) as dst:
        _init_index_db(dst, catalog.catalog_hash)
        for table in catalog.tables:
            if table.kind != "table" or is_historical_table(table.name):
                continue
            qt = quote_mysql(table.name)
            for col in table.columns:
                if not _is_indexable_column(col):
                    continue
                qc = quote_mysql(col.name)
                try:
                    res = client.fetch(
                        f"SELECT {qc}, COUNT(*) AS cnt FROM {qt} "
                        f"WHERE {qc} IS NOT NULL AND {qc} <> '' "
                        f"GROUP BY {qc} HAVING COUNT(*) >= {min_support} "
                        f"ORDER BY cnt DESC LIMIT {max_values_per_column}",
                        timeout_seconds=timeout_per_column,
                        max_bytes=128_000,
                    )
                except MySQLQueryError:
                    failed += 1
                    continue
                rows = [
                    (val, int(cnt or "0"))
                    for val, cnt in res.rows
                    if val is not None and cnt is not None
                ]
                count = _insert_values(dst, table.name, col.name, rows)
                if count:
                    indexed_cols += 1
                    indexed_vals += count
        _finalize_fts(dst)
    tmp_path.replace(output_path)
    return {"columns": indexed_cols, "values": indexed_vals, "failed_columns": failed}


def _extract_query_probes(question: str) -> list[tuple[str, float]]:
    """Extract high-signal literal phrases from the question (quoted, capitalized, n-grams)."""
    probes: dict[str, float] = {}
    for match in _QUOTED_ANY.finditer(question):
        lit = (match.group(1) or match.group(2) or "").strip()
        if len(lit) >= 2:
            probes[lit] = max(probes.get(lit, 0.0), 10.0)
    for match in _CAP_PHRASE.finditer(question):
        phrase = match.group(1).strip()
        if phrase.casefold() in _GENERIC_SINGLE:
            continue
        if len(phrase) >= 3:
            boost = 6.0 if " " in phrase else 3.5
            probes[phrase] = max(probes.get(phrase, 0.0), boost)
    words = [w for w in re.findall(r"[A-Za-z0-9_-]+", question) if len(w) >= 3]
    for size in (3, 2):
        for idx in range(len(words) - size + 1):
            chunk = words[idx : idx + size]
            if all(w.casefold() in _GENERIC_SINGLE for w in chunk):
                continue
            phrase = " ".join(chunk)
            probes[phrase] = max(probes.get(phrase, 0.0), 3.0 if size == 2 else 4.0)
    for w in words:
        lw = w.casefold()
        if lw not in _GENERIC_SINGLE and len(lw) >= 4:
            probes[w] = max(probes.get(w, 0.0), 1.5)
    return sorted(probes.items(), key=lambda pair: (-pair[1], -len(pair[0]), pair[0]))[:24]


def _fts_phrase_query(phrase: str) -> str | None:
    tokens = _FTS_TOKEN.findall(phrase)
    if not tokens:
        return None
    if len(tokens) == 1:
        return f'"{tokens[0]}"'
    return '"' + " ".join(tokens) + '"'


class CellValueIndex:
    """Read-only fast FTS5 value retriever for runtime grounding without LLM calls."""

    def __init__(self, index_path: Path, catalog: CatalogSnapshot) -> None:
        self.index_path = index_path
        self.catalog = catalog
        self.tables: dict[str, TableInfo] = {t.name: t for t in catalog.tables}
        with closing(sqlite3.connect(self._ro_uri(), uri=True)) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'catalog_hash'").fetchone()
            if row is None or row[0] != catalog.catalog_hash:
                raise ValueError("Cell value index belongs to a different catalog snapshot")

    def _ro_uri(self) -> str:
        return f"file:{self.index_path.resolve().as_uri().removeprefix('file:')}?mode=ro"

    def search(self, question: str, *, limit: int = 8) -> tuple[ValueHit, ...]:
        probes = _extract_query_probes(question)
        if not probes:
            return ()
        q_terms = _terms(question)
        best: dict[tuple[str, str, str], ValueHit] = {}
        with closing(sqlite3.connect(self._ro_uri(), uri=True)) as conn:
            for phrase, weight in probes:
                lower = phrase.casefold()
                exact_rows = conn.execute(
                    "SELECT table_name, column_name, value, support FROM cell_values "
                    "WHERE value_lower = ? ORDER BY support DESC LIMIT 6",
                    (lower,),
                ).fetchall()
                for tname, cname, val, support in exact_rows:
                    if tname not in self.tables:
                        continue
                    score = weight * 3.0 + (2.0 if q_terms & _terms(f"{tname} {cname}") else 0.0)
                    hit = ValueHit(tname, cname, val, int(support), score, phrase)
                    prev = best.get((tname, cname, val))
                    if prev is None or hit.score > prev.score:
                        best[(tname, cname, val)] = hit

                fts_q = _fts_phrase_query(phrase)
                if fts_q is None:
                    continue
                try:
                    fts_rows = conn.execute(
                        """
                        SELECT cv.table_name, cv.column_name, cv.value, cv.support
                        FROM cell_values_fts f
                        JOIN cell_values cv ON cv.id = f.rowid
                        WHERE cell_values_fts MATCH ?
                        ORDER BY cv.support DESC
                        LIMIT 6
                        """,
                        (fts_q,),
                    ).fetchall()
                except sqlite3.Error:
                    continue
                for tname, cname, val, support in fts_rows:
                    if tname not in self.tables:
                        continue
                    if len(phrase.split()) == 1 and lower in _GENERIC_SINGLE:
                        continue
                    overlap_bonus = 2.0 if q_terms & _terms(f"{tname} {cname}") else 0.0
                    exact_bonus = 2.5 if val.casefold() == lower else 0.0
                    score = weight + overlap_bonus + exact_bonus
                    hit = ValueHit(tname, cname, val, int(support), score, phrase)
                    prev = best.get((tname, cname, val))
                    if prev is None or hit.score > prev.score:
                        best[(tname, cname, val)] = hit

        ranked = sorted(
            best.values(),
            key=lambda h: (-h.score, -h.support, h.table, h.column, h.value),
        )
        return tuple(ranked[:limit])
