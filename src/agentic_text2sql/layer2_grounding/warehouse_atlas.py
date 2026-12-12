"""Offline Enterprise Semantic Atlas, Empirical Join Graph & Bidirectional Schema Linking.

Grounded in BEAVER (MIT 2024/2025), RSL-SQL (Alibaba 2025), and LinkAlign (EMNLP 2025):
- Builds a read-only, zero-gold semantic atlas per MySQL catalog snapshot (`catalog_hash`-pinned):
  column null rates, semantic roles (PK/KEY/CODE/LABEL/MEASURE/TEMPORAL/AUDIT), numeric-in-VARCHAR
  flags, safe sample values, table non-null density, and empirical value-overlap join edges.
- Provides `backward_recall_missing_tables()` to perform bidirectional concept-coverage checking so
  missing domain tables or sparse/empty mirror columns are repaired BEFORE SQL generation.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, MySQLRows, quote_mysql
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship

ColumnRole = Literal["PK", "KEY", "CODE", "LABEL", "MEASURE", "TEMPORAL", "AUDIT", "TEXT"]
ScaleBand = Literal["DIM", "MED", "FACT"]
CardinalityTag = Literal["1:1", "N:1 SAFE", "M:N FANOUT"]

_PRIVATE_TOKENS = (
    "password",
    "secret",
    "ssn",
    "token",
    "kerberos",
    "email",
    "phone",
    "address",
    "birth",
)
_STOP_CONCEPTS = frozenset(
    {
        "what",
        "which",
        "who",
        "where",
        "when",
        "how",
        "many",
        "much",
        "list",
        "show",
        "find",
        "give",
        "get",
        "return",
        "display",
        "select",
        "retrieve",
        "calculate",
        "compute",
        "count",
        "total",
        "average",
        "avg",
        "sum",
        "max",
        "min",
        "highest",
        "lowest",
        "most",
        "least",
        "largest",
        "smallest",
        "top",
        "bottom",
        "each",
        "every",
        "all",
        "any",
        "with",
        "without",
        "from",
        "for",
        "the",
        "and",
        "that",
        "this",
        "these",
        "those",
        "their",
        "there",
        "have",
        "has",
        "had",
        "are",
        "were",
        "was",
        "been",
        "being",
        "into",
        "onto",
        "over",
        "under",
        "more",
        "less",
        "than",
        "greater",
        "between",
        "order",
        "sorted",
        "descending",
        "ascending",
        "alphabetically",
        "number",
        "numbers",
        "value",
        "values",
        "name",
        "names",
        "code",
        "codes",
        "data",
        "table",
        "record",
        "records",
        "rows",
        "only",
        "also",
        "both",
        "per",
        "across",
        "include",
        "including",
        "exclude",
        "excluding",
        "based",
        "along",
        "corresponding",
        "associated",
        "related",
        "distinct",
        "unique",
    }
)


def _is_private_col(name: str) -> bool:
    low = name.casefold()
    return any(tok in low for tok in _PRIVATE_TOKENS)


def _ident_tokens(text: str) -> set[str]:
    raw = re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", text.casefold())
    out: set[str] = set()
    for tok in raw:
        if tok in _STOP_CONCEPTS:
            continue
        out.add(tok)
        if tok.endswith("ies") and len(tok) > 4:
            out.add(tok[:-3] + "y")
        elif tok.endswith("s") and not tok.endswith("ss") and len(tok) > 3:
            out.add(tok[:-1])
    return out


def classify_column_role(col: ColumnInfo) -> ColumnRole:
    """Classify a catalog column's semantic role from schema metadata alone (zero-gold)."""
    low = col.name.casefold()
    dtype = (col.data_type or "").casefold()
    if col.primary_key_position:
        return "PK"
    if low.endswith("_load_date") or low.startswith(("warehouse_", "etl_", "audit_")):
        return "AUDIT"
    if low.endswith(("_key", "_id", "_fk", "_pk")):
        return "KEY"
    if low.endswith(("_code", "_cd", "_num", "_number", "_nbr")):
        return "CODE"
    if low.endswith(("_name", "_title", "_desc", "_description", "_label")):
        return "LABEL"
    if any(tok in dtype for tok in ("date", "time", "year")) or low.endswith(
        ("_date", "_dt", "_year", "_yr", "_term", "_period")
    ):
        return "TEMPORAL"
    if any(tok in dtype for tok in ("int", "dec", "num", "float", "double", "real")) or any(
        tok in low for tok in ("amount", "amt", "area", "sqft", "count", "total", "units", "cost")
    ):
        return "MEASURE"
    return "TEXT"


@dataclass(frozen=True)
class ColumnSemanticProfile:
    name: str
    role: ColumnRole
    null_rate: float
    distinct_count: int
    is_numeric_text: bool = False
    sample_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class TableSemanticProfile:
    name: str
    row_estimate: int
    scale_band: ScaleBand
    non_null_density: float
    columns: tuple[ColumnSemanticProfile, ...] = ()


@dataclass(frozen=True)
class EmpiricalJoinEdge:
    source_table: str
    source_column: str
    target_table: str
    target_column: str
    samples: int
    matched: int
    target_unique: bool
    cardinality_tag: CardinalityTag

    def to_relationship(self) -> Relationship:
        return Relationship(
            source_table=self.source_table,
            target_table=self.target_table,
            pairs=((self.source_column, self.target_column),),
            evidence="observed_overlap",
            samples=self.samples,
            matched=self.matched,
            target_unique=self.target_unique,
        )


@dataclass(frozen=True)
class WarehouseSemanticAtlas:
    """Catalog-pinned offline semantic layer & empirical join graph (100% read-only, zero-gold)."""

    db_id: str
    catalog_hash: str
    tables: tuple[TableSemanticProfile, ...] = ()
    joins: tuple[EmpiricalJoinEdge, ...] = ()

    def table_map(self) -> dict[str, TableSemanticProfile]:
        return {t.name.casefold(): t for t in self.tables}

    def to_relationships(self) -> tuple[Relationship, ...]:
        return tuple(edge.to_relationship() for edge in self.joins)

    def sparse_columns_by_table(self, threshold: float = 0.90) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for tbl in self.tables:
            sparse = {c.name.casefold() for c in tbl.columns if c.null_rate >= threshold}
            if sparse:
                out[tbl.name.casefold()] = sparse
        return out

    def render_table_semantic_hints(
        self, tables: tuple[str, ...], question: str = "", *, max_items: int = 8
    ) -> tuple[str, ...]:
        """Emit compact precomputed SPARSE_NULL_COLS and NUMERIC_TEXT_COLS hints in O(1)."""
        tmap = self.table_map()
        q_terms = _ident_tokens(question)
        sparse: list[str] = []
        num_text: list[str] = []
        for tname in tables:
            prof = tmap.get(tname.casefold())
            if prof is None:
                continue
            for col in prof.columns:
                if col.null_rate >= 0.90:
                    if (
                        not q_terms
                        or bool(q_terms & _ident_tokens(col.name))
                        or col.role == "LABEL"
                    ):
                        sparse.append(f"{prof.name}.{col.name}({round(col.null_rate * 100)}% NULL)")
                elif col.is_numeric_text:
                    num_text.append(f"{prof.name}.{col.name}")
        notes: list[str] = []
        if sparse:
            notes.append(
                "SPARSE_NULL_COLS (avoid if populated sibling exists): "
                + ", ".join(list(dict.fromkeys(sparse))[:max_items])
            )
        if num_text:
            notes.append(
                "NUMERIC_TEXT_COLS (CAST AS SIGNED/DECIMAL for MIN/MAX/ORDER BY): "
                + ", ".join(list(dict.fromkeys(num_text))[:max_items])
            )
        return tuple(notes)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "db_id": self.db_id,
            "catalog_hash": self.catalog_hash,
            "tables": [asdict(t) for t in self.tables],
            "joins": [asdict(j) for j in self.joins],
        }
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path, catalog: CatalogSnapshot) -> WarehouseSemanticAtlas:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("catalog_hash") != catalog.catalog_hash:
            raise ValueError(
                f"Atlas catalog_hash mismatch: expected {catalog.catalog_hash}, "
                f"got {raw.get('catalog_hash')}"
            )
        tables = tuple(
            TableSemanticProfile(
                name=t["name"],
                row_estimate=int(t.get("row_estimate", 0)),
                scale_band=t.get("scale_band", "DIM"),
                non_null_density=float(t.get("non_null_density", 1.0)),
                columns=tuple(
                    ColumnSemanticProfile(
                        name=c["name"],
                        role=c.get("role", "TEXT"),
                        null_rate=float(c.get("null_rate", 0.0)),
                        distinct_count=int(c.get("distinct_count", 0)),
                        is_numeric_text=bool(c.get("is_numeric_text", False)),
                        sample_values=tuple(str(v) for v in c.get("sample_values", ())),
                    )
                    for c in t.get("columns", ())
                ),
            )
            for t in raw.get("tables", ())
        )
        joins = tuple(
            EmpiricalJoinEdge(
                source_table=j["source_table"],
                source_column=j["source_column"],
                target_table=j["target_table"],
                target_column=j["target_column"],
                samples=int(j.get("samples", 0)),
                matched=int(j.get("matched", 0)),
                target_unique=bool(j.get("target_unique", False)),
                cardinality_tag=j.get("cardinality_tag", "M:N FANOUT"),
            )
            for j in raw.get("joins", ())
        )
        return cls(
            db_id=str(raw.get("db_id", catalog.db_id)),
            catalog_hash=str(raw["catalog_hash"]),
            tables=tables,
            joins=joins,
        )


def backward_recall_missing_tables(
    catalog: CatalogSnapshot,
    question: str,
    selected_tables: tuple[str, ...],
    *,
    atlas: WarehouseSemanticAtlas | None = None,
    allowed_tables: set[str] | None = None,
    max_add: int = 2,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Bidirectional RSL-SQL/LinkAlign check: pull tables for question concepts absent/sparse.

    Returns `(added_tables, diagnostic_notes)` without touching any gold information.
    """
    q_concepts = _ident_tokens(question)
    if not q_concepts or max_add <= 0:
        return (), ()

    by_name = {t.name.casefold(): t for t in catalog.tables}
    selected_low = {t.casefold() for t in selected_tables}
    sparse_map = atlas.sparse_columns_by_table() if atlas is not None else {}
    tprof_map = atlas.table_map() if atlas is not None else {}

    # Compute concept tokens already covered by populated columns / table names in selected_tables.
    covered: set[str] = set()
    for tname in selected_tables:
        tlow = tname.casefold()
        tinfo = by_name.get(tlow)
        if tinfo is None:
            continue
        covered |= _ident_tokens(tinfo.name)
        t_sparse = sparse_map.get(tlow, set())
        for col in tinfo.columns:
            if col.name.casefold() not in t_sparse:
                covered |= _ident_tokens(col.name)

    missing = q_concepts - covered
    if not missing:
        return (), ()

    # Score unselected tables (within allowed_tables if provided) on missing populated concepts.
    scored: list[tuple[float, str, tuple[str, ...]]] = []
    allowed_low = {t.casefold() for t in allowed_tables} if allowed_tables else None
    for tbl in catalog.tables:
        tlow = tbl.name.casefold()
        if tlow in selected_low or tbl.kind != "table":
            continue
        if allowed_low is not None and tlow not in allowed_low:
            continue
        t_sparse = sparse_map.get(tlow, set())
        matched_terms: set[str] = set()
        col_hits = 0
        for col in tbl.columns:
            if col.name.casefold() in t_sparse:
                continue
            ov = missing & _ident_tokens(col.name)
            if ov:
                matched_terms |= ov
                col_hits += len(ov)
        name_ov = missing & _ident_tokens(tbl.name)
        matched_terms |= name_ov
        if not matched_terms:
            continue
        density = tprof_map[tlow].non_null_density if tlow in tprof_map else 0.75
        row_est = tprof_map[tlow].row_estimate if tlow in tprof_map else 100
        if row_est == 0:
            continue
        score = (len(matched_terms) * 4.0 + len(name_ov) * 2.5 + col_hits * 0.5) * max(
            0.25, density
        )
        scored.append((score, tbl.name, tuple(sorted(matched_terms))))

    scored.sort(key=lambda item: (-item[0], item[1]))
    added: list[str] = []
    notes: list[str] = []
    still_missing = set(missing)
    for _, tname, terms in scored:
        if len(added) >= max_add:
            break
        useful = [term for term in terms if term in still_missing]
        if not useful:
            continue
        added.append(tname)
        still_missing -= set(useful)
        notes.append(f"BACKWARD_RECALL: added `{tname}` for missing concept(s) {', '.join(useful)}")
    return tuple(added), tuple(notes)


def build_warehouse_atlas(
    client: MySQLClient,
    catalog: CatalogSnapshot,
    *,
    sample_rows: int = 200,
    max_cols_per_table: int = 24,
    max_join_probes: int = 120,
    timeout_seconds: float = 2.0,
) -> WarehouseSemanticAtlas:
    """Offline read-only MySQL catalog profiler producing a cached WarehouseSemanticAtlas."""
    # 1. Fetch table row estimates from INFORMATION_SCHEMA.TABLES.
    row_estimates: dict[str, int] = {}
    try:
        esc_schema = catalog.db_id.replace("'", "''")
        res = client.fetch(
            "SELECT TABLE_NAME, COALESCE(TABLE_ROWS, 0) AS est "
            f"FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = '{esc_schema}'",
            timeout_seconds=timeout_seconds * 2,
            max_bytes=128_000,
        )
        for row in res.rows:
            if len(row) >= 2 and row[0]:
                try:
                    row_estimates[str(row[0]).casefold()] = int(row[1] or 0)
                except (ValueError, TypeError):
                    pass
    except MySQLQueryError:
        pass

    table_profiles: list[TableSemanticProfile] = []
    key_index: dict[str, list[tuple[str, str, int]]] = defaultdict(list)

    # 2. Profile column null rates, cardinality, numeric-in-VARCHAR, and table density.
    for tbl in catalog.tables:
        if tbl.kind != "table":
            continue
        est = row_estimates.get(tbl.name.casefold(), 0)
        band: ScaleBand = "FACT" if est >= 50_000 else ("MED" if est >= 2_000 else "DIM")
        cols = list(tbl.columns[:max_cols_per_table])
        col_profiles: list[ColumnSemanticProfile] = []
        non_null_ratios: list[float] = []

        if cols:
            select_items = ["COUNT(*) AS n"]
            str_flags: dict[int, bool] = {}
            for idx, col in enumerate(cols):
                qc = quote_mysql(col.name)
                select_items.append(
                    f"SUM(CASE WHEN {qc} IS NOT NULL AND CAST({qc} AS CHAR) != '' "
                    f"THEN 1 ELSE 0 END) AS p{idx}"
                )
                select_items.append(f"COUNT(DISTINCT {qc}) AS u{idx}")
                dtype = (col.data_type or "").casefold()
                is_str = any(tok in dtype for tok in ("char", "text"))
                str_flags[idx] = is_str
                if is_str:
                    select_items.append(
                        f"SUM(CASE WHEN CAST({qc} AS CHAR) REGEXP '^-?[0-9]+(\\\\.[0-9]+)?$' "
                        f"THEN 1 ELSE 0 END) AS d{idx}"
                    )
            inner_cols = ", ".join(quote_mysql(c.name) for c in cols)
            qt = quote_mysql(tbl.name)
            sql = (
                f"SELECT {', '.join(select_items)} "
                f"FROM (SELECT {inner_cols} FROM {qt} LIMIT {sample_rows}) s"
            )
            prof_res: MySQLRows | None
            try:
                prof_res = client.fetch(sql, timeout_seconds=timeout_seconds, max_bytes=64_000)
            except MySQLQueryError:
                prof_res = None

            if prof_res and prof_res.rows:
                cmap = {name: i for i, name in enumerate(prof_res.columns)}
                row = prof_res.rows[0]
                try:
                    total = int(row[cmap["n"]] or 0)
                except (KeyError, ValueError, TypeError):
                    total = 0
                if total > 0 and est == 0:
                    est = total
                for idx, col in enumerate(cols):
                    role = classify_column_role(col)
                    try:
                        pop = int(row[cmap[f"p{idx}"]] or 0)
                        uniq = int(row[cmap[f"u{idx}"]] or 0)
                    except (KeyError, ValueError, TypeError):
                        pop, uniq = 0, 0
                    null_rate = round(1.0 - (pop / total), 3) if total > 0 else 1.0
                    non_null_ratios.append(1.0 - null_rate)
                    is_num_text = False
                    if str_flags.get(idx) and pop >= 5:
                        try:
                            num_cnt = int(row[cmap[f"d{idx}"]] or 0)
                            is_num_text = num_cnt * 10 >= pop * 9
                        except (KeyError, ValueError, TypeError):
                            pass
                    col_profiles.append(
                        ColumnSemanticProfile(
                            name=col.name,
                            role=role,
                            null_rate=null_rate,
                            distinct_count=uniq,
                            is_numeric_text=is_num_text,
                        )
                    )
                    if role in {"PK", "KEY", "CODE"} and pop >= 3 and uniq >= 2:
                        key_index[col.name.casefold()].append((tbl.name, col.name, uniq))
            else:
                for col in cols:
                    col_profiles.append(
                        ColumnSemanticProfile(
                            name=col.name,
                            role=classify_column_role(col),
                            null_rate=0.0,
                            distinct_count=0,
                        )
                    )

        density = round(sum(non_null_ratios) / len(non_null_ratios), 3) if non_null_ratios else 0.5
        table_profiles.append(
            TableSemanticProfile(
                name=tbl.name,
                row_estimate=est,
                scale_band=band,
                non_null_density=density,
                columns=tuple(col_profiles),
            )
        )

    # 3. Probe empirical value overlaps across candidate shared key/code columns (bounded).
    empirical_joins: list[EmpiricalJoinEdge] = []
    seen_pairs: set[frozenset[str]] = set()
    probes_done = 0
    for _, owners in sorted(key_index.items(), key=lambda kv: len(kv[1])):
        if len(owners) < 2 or len(owners) > 12:
            continue
        # Order smaller/higher-uniqueness tables as target dimensions.
        ordered = sorted(owners, key=lambda x: (row_estimates.get(x[0].casefold(), 0), x[0]))
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                if probes_done >= max_join_probes:
                    break
                tgt_tbl, tgt_col, _ = ordered[i]
                src_tbl, src_col, _ = ordered[j]
                pair = frozenset({src_tbl.casefold(), tgt_tbl.casefold()})
                if pair in seen_pairs:
                    continue
                probes_done += 1
                qs, qsc = quote_mysql(src_tbl), quote_mysql(src_col)
                qt, qtc = quote_mysql(tgt_tbl), quote_mysql(tgt_col)
                ov_sql = (
                    f"SELECT COUNT(*) AS samples, SUM(CASE WHEN b.k IS NOT NULL THEN 1 ELSE 0 END) "
                    f"AS matched, (SELECT COUNT(*) = COUNT(DISTINCT {qtc}) FROM "
                    f"(SELECT {qtc} FROM {qt} WHERE {qtc} IS NOT NULL LIMIT 200) u) AS tgt_uniq "
                    f"FROM (SELECT DISTINCT {qsc} AS k FROM {qs} "
                    f"WHERE {qsc} IS NOT NULL LIMIT 50) a "
                    f"LEFT JOIN (SELECT DISTINCT {qtc} AS k FROM {qt} "
                    f"WHERE {qtc} IS NOT NULL LIMIT 500) b ON a.k = b.k"
                )
                try:
                    ov = client.fetch(ov_sql, timeout_seconds=timeout_seconds, max_bytes=16_000)
                except MySQLQueryError:
                    continue
                if not ov.rows:
                    continue
                try:
                    samples = int(ov.rows[0][0] or 0)
                    matched = int(ov.rows[0][1] or 0)
                    tgt_uniq = bool(int(ov.rows[0][2] or 0))
                except (ValueError, TypeError, IndexError):
                    continue
                if samples >= 3 and matched * 2 >= samples:
                    seen_pairs.add(pair)
                    tag: CardinalityTag = "N:1 SAFE" if tgt_uniq else "M:N FANOUT"
                    empirical_joins.append(
                        EmpiricalJoinEdge(
                            source_table=src_tbl,
                            source_column=src_col,
                            target_table=tgt_tbl,
                            target_column=tgt_col,
                            samples=samples,
                            matched=matched,
                            target_unique=tgt_uniq,
                            cardinality_tag=tag,
                        )
                    )

    return WarehouseSemanticAtlas(
        db_id=catalog.db_id,
        catalog_hash=catalog.catalog_hash,
        tables=tuple(table_profiles),
        joins=tuple(empirical_joins),
    )
