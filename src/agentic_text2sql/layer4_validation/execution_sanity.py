"""Gold-blind execution sanity diagnostics and result-fingerprint clustering."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.contracts.validation import ResultPreview
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    declared_relationships,
)
from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read
from agentic_text2sql.layer4_validation.parser import parse_one

_GENERIC_KEY_WORDS = {"id", "key", "code", "num", "number", "pk", "fk"}
_KEY_SUFFIXES = ("_id", "_key", "_code", "_num", "_number")
_LABEL_SUFFIXES = ("_name", "_title", "_desc", "_description", "_label", "_text")
_DISTINCT_ENTITY_QUALIFIERS = {
    "owner",
    "member",
    "parent",
    "child",
    "manager",
    "supervisor",
    "department",
    "dept",
    "building",
    "room",
    "floor",
    "school",
    "subject",
    "course",
    "student",
    "faculty",
    "person",
    "employee",
    "org",
    "organization",
    "vendor",
    "customer",
    "order",
    "item",
    "list",
    "use",
    "group",
    "type",
}
_ZERO_VALUES = {"0", "0.0", "0.00", "0.000", "0.0000"}
_SUPERLATIVE_SELECTION_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:with|has|have|having|had)\s+the\s+"
    r"(?:highest|lowest|most|least|largest|smallest|maximum|minimum|fewest|greatest)\b"
    r"|\b(?:which|what|who|identify\s+the|find\s+the|show\s+the|get\s+the)\s+"
    r"(?:\w+\s+){0,4}(?:highest|lowest|most|least|largest|smallest|maximum|minimum|fewest|greatest)\b"
    r"|\b(?:top|bottom)\s+\d+\b"
    r")"
)
_SUPERLATIVE_TIE_RE = re.compile(
    r"(?i)(?:"
    r"\btie(?:s|d)?\b"
    r"|\bsame\s+(?:highest|lowest|maximum|minimum|count|number|value|total)\b"
    r"|\bmultiple\s+\w+(?:\s+\w+)?\s+have\s+the\s+same\b"
    r"|\blist\s+each\s+one\s+separately\b"
    r")"
)
_PER_GROUP_GUARD_RE = re.compile(
    r"(?i)\b(?:for\s+each|per\s+\w+|each\s+\w+'s\s+(?:highest|lowest|max|min))\b"
)
_WINDOW_RANK_FUNCS = {"rank", "dense_rank", "row_number", "percent_rank", "ntile"}
_NUMERIC_STR_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_STRING_DATA_TYPE_RE = re.compile(r"(?i)\b(?:varchar|char|text|tinytext|mediumtext|longtext)\b")
_NUMERIC_EXTREMUM_Q_RE = re.compile(
    r"(?i)\b(?:highest|lowest|maximum|minimum|max|min|largest|smallest|number)\b"
)


def _ident_tokens(name: str) -> set[str]:
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return {
        tok
        for tok in re.findall(r"[a-z0-9]+", separated.casefold())
        if tok not in _GENERIC_KEY_WORDS
    }


def _is_zero_or_null(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, (int, float)):
        return value == 0
    text = str(value).strip()
    return text == "" or text in _ZERO_VALUES


@dataclass(frozen=True)
class SanityFinding:
    code: str
    severity: Literal["warning", "error"]
    message: str


@dataclass(frozen=True)
class SanityReport:
    findings: tuple[SanityFinding, ...] = ()

    @property
    def has_issues(self) -> bool:
        return bool(self.findings)

    @property
    def is_empty(self) -> bool:
        return any(f.code == "SUSPICIOUS_EMPTY_RESULT" for f in self.findings)

    @property
    def has_all_zero_aggregate(self) -> bool:
        return any(f.code == "SUSPICIOUS_ALL_ZERO_COLUMN" for f in self.findings)

    @property
    def summary(self) -> str:
        return " ".join(f"[{f.code}] {f.message}" for f in self.findings)


def _known_join_pairs(
    catalog: CatalogSnapshot, relationships: tuple[Relationship, ...] = ()
) -> set[frozenset[tuple[str, str]]]:
    known: set[frozenset[tuple[str, str]]] = set()
    for edge in (*declared_relationships(catalog), *relationships):
        for left, right in edge.pairs:
            known.add(
                frozenset(
                    {
                        (edge.source_table.casefold(), left.casefold()),
                        (edge.target_table.casefold(), right.casefold()),
                    }
                )
            )
    return known


def _format_edge_eq(edge: Relationship) -> str:
    return " AND ".join(
        f"{edge.source_table}.{left} = {edge.target_table}.{right}" for left, right in edge.pairs
    )


def _suggest_verified_join_path(
    left_table: str,
    right_table: str,
    all_edges: tuple[Relationship, ...],
    query_tables: set[str],
) -> str | None:
    """Find a verified 1-hop or 2-hop catalog/evidence join path between two tables."""
    lt, rt = left_table.casefold(), right_table.casefold()
    if lt == rt:
        return None
    # 1-hop direct verified edge (prefer declared_fk / target_unique / higher matched count).
    direct = [
        edge
        for edge in all_edges
        if edge.pairs and {edge.source_table.casefold(), edge.target_table.casefold()} == {lt, rt}
    ]
    if direct:
        direct.sort(
            key=lambda e: (
                0 if e.evidence == "declared_fk" else 1,
                0 if e.target_unique else 1,
                -e.matched,
            )
        )
        return _format_edge_eq(direct[0])

    # 2-hop bridge path (prefer bridge tables already referenced in the query).
    adj: dict[str, list[tuple[str, Relationship]]] = {}
    for edge in all_edges:
        if not edge.pairs:
            continue
        s, t = edge.source_table.casefold(), edge.target_table.casefold()
        if s == t:
            continue
        adj.setdefault(s, []).append((t, edge))
        adj.setdefault(t, []).append((s, edge))

    two_hop: list[tuple[int, int, str]] = []
    for mid, e1 in adj.get(lt, ()):
        if mid == rt:
            continue
        for end, e2 in adj.get(mid, ()):
            if end != rt:
                continue
            in_query = 0 if mid in query_tables else 1
            score = -(e1.matched + e2.matched)
            two_hop.append((in_query, score, f"{_format_edge_eq(e1)} AND {_format_edge_eq(e2)}"))
    if two_hop:
        two_hop.sort()
        return two_hop[0][2]
    return None


def check_join_key_plausibility(
    tree: exp.Query,
    catalog: CatalogSnapshot,
    relationships: tuple[Relationship, ...] = (),
) -> tuple[SanityFinding, ...]:
    """Flag cross-table/CTE joins on unrelated keys, asymmetric role keys, or name=code pairs."""
    all_edges = (*declared_relationships(catalog), *relationships)
    known = _known_join_pairs(catalog, relationships)
    query_tables = {tbl.name.casefold() for tbl in tree.find_all(exp.Table)}
    findings: list[SanityFinding] = []
    seen: set[str] = set()
    for scope in traverse_scope(tree):
        if not isinstance(scope.expression, exp.Select):
            continue
        aliases = {
            alias.casefold(): (
                source.name.casefold() if isinstance(source, exp.Table) else alias.casefold()
            )
            for alias, (_, source) in scope.selected_sources.items()
        }
        for join in scope.expression.args.get("joins", ()):
            on = join.args.get("on")
            if on is None:
                continue
            for eq in on.find_all(exp.EQ):
                left, right = eq.this, eq.expression
                if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                    continue
                la, ra = left.table.casefold(), right.table.casefold()
                if not la or not ra or la == ra or la not in aliases or ra not in aliases:
                    continue
                lt, rt = aliases[la], aliases[ra]
                lc, rc = left.name.casefold(), right.name.casefold()
                if frozenset({(lt, lc), (rt, rc)}) in known:
                    continue
                ltoks = _ident_tokens(left.name)
                rtoks = _ident_tokens(right.name)

                # 1. Label/name column equated directly to an ID/key/code column (e.g. name = code).
                name_vs_key = (lc.endswith(_LABEL_SUFFIXES) and rc.endswith(_KEY_SUFFIXES)) or (
                    rc.endswith(_LABEL_SUFFIXES) and lc.endswith(_KEY_SUFFIXES)
                )
                both_strict_keys = lc.endswith(("_id", "_key", "_code")) and rc.endswith(
                    ("_id", "_key", "_code")
                )
                # 2. Both carry specific entity words yet share nothing.
                disjoint_keys = (
                    both_strict_keys and len(ltoks) >= 1 and len(rtoks) >= 1 and not (ltoks & rtoks)
                )
                # 3. Unverified asymmetric role key (e.g. LIST_KEY = LIST_OWNER_KEY).
                asymmetric_role_keys = (
                    both_strict_keys
                    and ltoks != rtoks
                    and bool((ltoks ^ rtoks) & _DISTINCT_ENTITY_QUALIFIERS)
                )
                if name_vs_key or disjoint_keys or asymmetric_role_keys:
                    pair_label = f"{lt}.{left.name} = {rt}.{right.name}"
                    if pair_label not in seen:
                        seen.add(pair_label)
                        reason = (
                            "equates a text name/label column to an ID/code/key column"
                            if name_vs_key
                            else "equates differently named key domains with no catalog "
                            "FK/overlap evidence"
                        )
                        suggested = _suggest_verified_join_path(lt, rt, all_edges, query_tables)
                        guidance = (
                            f" Replace it with the verified catalog join path: `{suggested}`."
                            if suggested
                            else " Check the verified join hints and align matching key columns."
                        )
                        findings.append(
                            SanityFinding(
                                code="SUSPICIOUS_JOIN_KEY_MISMATCH",
                                severity="warning",
                                message=f"Join {pair_label} {reason}.{guidance}",
                            )
                        )
    return tuple(findings)


def check_projection_metrics(tree: exp.Query) -> tuple[SanityFinding, ...]:
    """Flag duplicate outer projection expressions or identical-column COUNT/COUNT DISTINCT."""
    if not isinstance(tree, exp.Select):
        return ()
    findings: list[SanityFinding] = []
    seen_exprs: list[exp.Expression] = []
    count_cols: dict[str, list[str]] = {}
    for proj in tree.selects:
        inner = proj.this if isinstance(proj, exp.Alias) else proj
        if any(inner == prev for prev in seen_exprs):
            findings.append(
                SanityFinding(
                    code="DUPLICATE_PROJECTION_EXPRESSION",
                    severity="warning",
                    message=(f"Outer SELECT duplicates `{inner.sql()}` across multiple columns."),
                )
            )
        seen_exprs.append(inner)
        if isinstance(inner, exp.Count):
            cols = [c.name.casefold() for c in inner.find_all(exp.Column)]
            if len(cols) == 1:
                label = proj.alias_or_name or inner.sql()
                count_cols.setdefault(cols[0], []).append(label)
    for col_name, labels in count_cols.items():
        if len(labels) >= 2:
            findings.append(
                SanityFinding(
                    code="DUPLICATE_COUNT_TARGET",
                    severity="warning",
                    message=(
                        f"Multiple COUNT outputs ({', '.join(labels)}) count the exact same "
                        f"column `{col_name}`; verify if one should count a different entity key."
                    ),
                )
            )
    return tuple(findings)


def _has_non_distinct_count_in_select(select: exp.Select) -> bool:
    """Return True if this SELECT directly computes a non-distinct COUNT."""

    def _walk(node: exp.Expression | None) -> bool:
        if node is None or isinstance(node, exp.Subquery):
            return False
        if isinstance(node, exp.Count):
            return not isinstance(node.this, exp.Distinct)
        return any(_walk(child) for child in node.iter_expressions())

    if any(_walk(proj) for proj in select.selects):
        return True
    return _walk(select.args.get("having"))


def check_mn_join_fanout(
    tree: exp.Query,
    relationships: tuple[Relationship, ...] = (),
    catalog: CatalogSnapshot | None = None,
) -> tuple[SanityFinding, ...]:
    """Flag non-distinct COUNT over true M:N joins (neither direction unique/FK)."""
    all_edges = (
        (*declared_relationships(catalog), *relationships) if catalog is not None else relationships
    )
    safe_undirected: set[frozenset[str]] = {
        frozenset({edge.source_table.casefold(), edge.target_table.casefold()})
        for edge in all_edges
        if edge.target_unique is True or edge.evidence == "declared_fk"
    }
    mn_edges = [
        edge
        for edge in relationships
        if edge.target_unique is False
        and edge.pairs
        and frozenset({edge.source_table.casefold(), edge.target_table.casefold()})
        not in safe_undirected
    ]
    if not mn_edges:
        return ()

    cte_names: set[str] = set()
    un_deduped_mn_ctes: dict[str, Relationship] = {}
    for cte in tree.find_all(exp.CTE):
        alias = cte.alias_or_name.casefold()
        if not alias:
            continue
        cte_names.add(alias)
        body = cte.this
        if not isinstance(body, exp.Select):
            continue
        if body.args.get("distinct") is not None or body.args.get("group") is not None:
            continue
        cte_raw = {
            tbl.name.casefold()
            for tbl in body.find_all(exp.Table)
            if tbl.name.casefold() not in cte_names
        }
        for edge in mn_edges:
            if edge.source_table.casefold() in cte_raw and edge.target_table.casefold() in cte_raw:
                un_deduped_mn_ctes[alias] = edge
                break

    findings: list[SanityFinding] = []
    seen_edges: set[frozenset[str]] = set()
    for scope in traverse_scope(tree):
        if not isinstance(scope.expression, exp.Select):
            continue
        if not _has_non_distinct_count_in_select(scope.expression):
            continue
        source_names = {
            source.name.casefold()
            for _, (_, source) in scope.selected_sources.items()
            if isinstance(source, exp.Table)
        }
        raw_tables = source_names - cte_names
        matched_edges: list[Relationship] = []
        for edge in mn_edges:
            if (
                edge.source_table.casefold() in raw_tables
                and edge.target_table.casefold() in raw_tables
            ):
                matched_edges.append(edge)
        for src in source_names:
            if src in un_deduped_mn_ctes:
                matched_edges.append(un_deduped_mn_ctes[src])
        for edge in matched_edges:
            key = frozenset({edge.source_table.casefold(), edge.target_table.casefold()})
            if key in seen_edges:
                continue
            seen_edges.add(key)
            src_col, tgt_col = edge.pairs[0]
            findings.append(
                SanityFinding(
                    code="MN_JOIN_COUNT_FANOUT",
                    severity="warning",
                    message=(
                        f"Non-distinct COUNT over M:N / repeated-target join "
                        f"({edge.source_table}.{src_col} = {edge.target_table}.{tgt_col}) "
                        f"can multiply row counts when duplicate keys exist. Deduplicate "
                        f"`{edge.target_table}` in a CTE (SELECT DISTINCT ...) before joining "
                        f"or use COUNT(DISTINCT <entity_key>)."
                    ),
                )
            )
    return tuple(findings)


def _extract_limit_int(select: exp.Select) -> int | None:
    limit = select.args.get("limit")
    if limit is None:
        return None
    expr = limit.expression if hasattr(limit, "expression") else None
    if isinstance(expr, exp.Literal) and expr.is_int:
        return int(expr.this)
    return None


def _has_window_ranking(tree: exp.Query) -> bool:
    for node in tree.walk():
        cls_name = type(node).__name__.casefold()
        if cls_name in {"rank", "denserank", "rownumber", "percentrank", "ntile"}:
            return True
        if isinstance(node, exp.Anonymous) and node.name.casefold() in _WINDOW_RANK_FUNCS:
            return True
    return False


def _has_extremum_row_filter(tree: exp.Query) -> bool:
    for clause in (*tree.find_all(exp.Where), *tree.find_all(exp.Having)):
        if clause.find(exp.Max) is not None or clause.find(exp.Min) is not None:
            return True
    # Also recognize CTE/subquery pattern: CTE computes MAX/MIN and outer query joins/filters on it.
    extremum_ctes: set[str] = set()
    for cte in tree.find_all(exp.CTE):
        alias = cte.alias_or_name.casefold()
        body = cte.this
        if alias and isinstance(body, exp.Select):
            if any(
                proj.find(exp.Max) is not None or proj.find(exp.Min) is not None
                for proj in body.selects
            ):
                extremum_ctes.add(alias)
    if extremum_ctes and isinstance(tree, exp.Select):
        referenced = {tbl.name.casefold() for tbl in tree.find_all(exp.Table)}
        if referenced & extremum_ctes:
            return True
    return False


def check_superlative_filter(
    tree: exp.Query,
    question: str,
    preview: ResultPreview,
) -> tuple[SanityFinding, ...]:
    """Flag superlative (highest/lowest/top-N) questions missing an extremum filter or tie logic."""
    if not question or not _SUPERLATIVE_SELECTION_RE.search(question):
        return ()
    wants_ties = bool(_SUPERLATIVE_TIE_RE.search(question))
    if _PER_GROUP_GUARD_RE.search(question) and not wants_ties:
        return ()

    selects = list(tree.find_all(exp.Select))
    has_any_limit = any(sel.args.get("limit") is not None for sel in selects)
    outer_limit = _extract_limit_int(tree) if isinstance(tree, exp.Select) else None
    has_rank = _has_window_ranking(tree)
    has_extremum = _has_extremum_row_filter(tree)

    if len(preview.rows) > 1 and not has_any_limit and not has_rank and not has_extremum:
        if wants_ties:
            msg = (
                f"Question asks for the highest/lowest entity (including ties), but the query "
                f"returned {len(preview.rows)} rows with no top-k/extremum filter. Filter to the "
                "winning extremum while preserving ties using a CTE with "
                "`DENSE_RANK() OVER (ORDER BY metric DESC/ASC) = 1` or "
                "`WHERE metric = (SELECT MAX/MIN(metric) FROM ...)`."
            )
        else:
            msg = (
                f"Question asks for a superlative (highest/lowest/top-N), but the query returned "
                f"{len(preview.rows)} rows with no LIMIT, RANK/DENSE_RANK, or MAX/MIN filter."
            )
        return (
            SanityFinding(
                code="MISSING_SUPERLATIVE_FILTER",
                severity="warning",
                message=msg,
            ),
        )

    if wants_ties and outer_limit == 1 and not has_rank and not has_extremum:
        return (
            SanityFinding(
                code="SUPERLATIVE_LIMIT_DROPS_TIES",
                severity="warning",
                message=(
                    "Question explicitly asks to return all tied highest/lowest results, but "
                    "LIMIT 1 drops ties. Replace LIMIT 1 with a CTE using "
                    "`DENSE_RANK() OVER (ORDER BY metric DESC/ASC) = 1` or "
                    "`WHERE metric = (SELECT MAX/MIN(metric) FROM ...)`."
                ),
            ),
        )

    return ()


def check_varchar_numeric_minmax(
    tree: exp.Query,
    catalog: CatalogSnapshot,
    preview: ResultPreview,
    question: str,
) -> tuple[SanityFinding, ...]:
    """Flag uncast MIN/MAX on VARCHAR columns whose preview outputs are pure numeric strings."""
    if not question or not _NUMERIC_EXTREMUM_Q_RE.search(question) or len(preview.rows) < 2:
        return ()

    string_cols: dict[tuple[str, str], str] = {}
    unique_string_cols: dict[str, list[tuple[str, str]]] = {}
    for tbl in catalog.tables:
        for col in tbl.columns:
            if _STRING_DATA_TYPE_RE.search(col.data_type or ""):
                string_cols[(tbl.name.casefold(), col.name.casefold())] = col.data_type
                unique_string_cols.setdefault(col.name.casefold(), []).append((tbl.name, col.name))

    if not string_cols:
        return ()

    # Find uncast MIN(col) / MAX(col) over string-typed catalog columns in any SELECT scope.
    uncast_varchar_aggs: list[tuple[str, str]] = []
    for scope in traverse_scope(tree):
        if not isinstance(scope.expression, exp.Select):
            continue
        aliases = {
            alias.casefold(): source.name.casefold()
            for alias, (_, source) in scope.selected_sources.items()
            if isinstance(source, exp.Table)
        }
        for agg in (*scope.expression.find_all(exp.Min), *scope.expression.find_all(exp.Max)):
            arg = agg.this
            if not isinstance(arg, exp.Column):
                continue
            cname = arg.name.casefold()
            tname: str | None = None
            if arg.table and arg.table.casefold() in aliases:
                tname = aliases[arg.table.casefold()]
            elif len(aliases) == 1:
                tname = next(iter(aliases.values()))
            elif len(unique_string_cols.get(cname, ())) == 1:
                tname = unique_string_cols[cname][0][0].casefold()
            if tname and (tname, cname) in string_cols:
                uncast_varchar_aggs.append((tname, arg.name))

    if not uncast_varchar_aggs:
        return ()

    # Confirm at least one preview column actually holds >=2 distinct pure-numeric strings.
    has_numeric_preview = False
    for col_idx in range(len(preview.columns)):
        vals = [
            str(row[col_idx]).strip()
            for row in preview.rows
            if col_idx < len(row) and row[col_idx] is not None and str(row[col_idx]).strip()
        ]
        if len(set(vals)) >= 2 and all(_NUMERIC_STR_RE.match(v) for v in vals):
            has_numeric_preview = True
            break
    if not has_numeric_preview:
        return ()

    sample_col = f"{uncast_varchar_aggs[0][0]}.{uncast_varchar_aggs[0][1]}"
    return (
        SanityFinding(
            code="LEXICOGRAPHIC_MIN_MAX_ON_VARCHAR",
            severity="warning",
            message=(
                f"MIN/MAX on VARCHAR column `{sample_col}` compares text lexicographically "
                "('9' > '10'). If numeric ordering is intended, cast numeric values safely "
                "(e.g. `CAST(col AS SIGNED)` or `CAST(col AS DECIMAL)` after filtering numeric "
                "strings if mixed codes exist)."
            ),
        ),
    )


_INTERNAL_RANK_ALIASES = {"rn", "rnk", "row_num", "helper", "sort_key", "rank_num", "_rn", "_rank"}
_EXPLICIT_ID_KEY_RE = re.compile(r"\b(?:id|ids|key|keys|code|codes|identifier|identifiers)\b", re.I)
_DESC_ORDER_CUE_RE = re.compile(
    r"\b(?:descending|desc\s+order|highest\s+to\s+lowest|largest\s+to\s+smallest|"
    r"most\s+to\s+least|greatest\s+to\s+least|newest\s+to\s+oldest|latest\s+to\s+earliest|"
    r"reverse\s+alphabetical(?:ly)?)\b",
    re.I,
)
_ASC_ORDER_CUE_RE = re.compile(
    r"\b(?:ascending|asc\s+order|lowest\s+to\s+highest|smallest\s+to\s+largest|"
    r"least\s+to\s+greatest|oldest\s+to\s+newest|earliest\s+to\s+latest|"
    r"alphabetical(?:ly|\s+order)|chronological(?:ly|\s+order))\b",
    re.I,
)


def _projection_output_name(expr_node: exp.Expression) -> str:
    if isinstance(expr_node, exp.Alias):
        return expr_node.alias.casefold()
    if isinstance(expr_node, exp.Column):
        return expr_node.name.casefold()
    return ""


def check_output_alignment(
    tree: exp.Query,
    catalog: CatalogSnapshot,
    question: str,
    preview: ResultPreview,
) -> tuple[SanityFinding, ...]:
    """Detect leaked helper aliases or unrequested companion key/ID columns in outer SELECT."""
    del catalog
    if not isinstance(tree, exp.Select) or not preview.rows:
        return ()
    findings: list[SanityFinding] = []
    q_lower = question.casefold()
    proj_names = [_projection_output_name(s) for s in tree.selects if _projection_output_name(s)]

    leaked = [
        name
        for name in proj_names
        if name in _INTERNAL_RANK_ALIASES and not re.search(rf"\b{re.escape(name)}\b", q_lower)
    ]
    if leaked:
        findings.append(
            SanityFinding(
                code="LEAKED_INTERNAL_ALIAS",
                severity="warning",
                message=(
                    f"Outer SELECT includes internal ranking/helper alias `{leaked[0]}` not "
                    "requested in the question; filter/order in a CTE or subquery and project "
                    "only the requested output columns."
                ),
            )
        )

    if len(proj_names) >= 2 and not _EXPLICIT_ID_KEY_RE.search(question):
        key_cols: dict[str, str] = {}
        label_stems: set[str] = set()
        for name in proj_names:
            for ksuf in ("_key", "_id", "_code"):
                if name.endswith(ksuf) and len(name) > len(ksuf):
                    key_cols[name[: -len(ksuf)]] = name
            for lsuf in ("_name", "_title", "_description", "_desc", "_label"):
                if name.endswith(lsuf) and len(name) > len(lsuf):
                    label_stems.add(name[: -len(lsuf)])
        redundant = [key_cols[stem] for stem in label_stems if stem in key_cols]
        if redundant:
            findings.append(
                SanityFinding(
                    code="EXTRA_OUTPUT_COLUMN",
                    severity="warning",
                    message=(
                        f"Outer SELECT projects unrequested key/ID column `{redundant[0]}` "
                        "alongside its corresponding name/label column while the question does not "
                        "ask for IDs/keys/codes. Keep only the explicitly requested column(s)."
                    ),
                )
            )
    return tuple(findings)


def check_output_ordering(
    tree: exp.Query,
    question: str,
    preview: ResultPreview,
) -> tuple[SanityFinding, ...]:
    """Check explicit ascending/descending/alphabetical cues against outermost ORDER BY."""
    if not question.strip() or len(preview.rows) < 2:
        return ()
    wants_desc = bool(_DESC_ORDER_CUE_RE.search(question))
    wants_asc = bool(_ASC_ORDER_CUE_RE.search(question)) and not wants_desc
    if not wants_desc and not wants_asc:
        return ()

    order_node = tree.args.get("order")
    if not isinstance(order_node, exp.Order) or not order_node.expressions:
        direction = "DESC" if wants_desc else "ASC"
        return (
            SanityFinding(
                code="MISSING_ORDER_BY",
                severity="warning",
                message=(
                    f"Question explicitly requests sorted output ({direction}), but the outermost "
                    "query has no ORDER BY clause."
                ),
            ),
        )

    first_ordered = order_node.expressions[0]
    is_desc = isinstance(first_ordered, exp.Ordered) and bool(first_ordered.args.get("desc"))
    if wants_desc and not is_desc:
        return (
            SanityFinding(
                code="WRONG_ORDER_DIRECTION",
                severity="warning",
                message=(
                    "Question explicitly requests descending order, but outermost ORDER BY is ASC."
                ),
            ),
        )
    if wants_asc and is_desc:
        return (
            SanityFinding(
                code="WRONG_ORDER_DIRECTION",
                severity="warning",
                message=(
                    "Question explicitly requests ascending order, but outermost ORDER BY is DESC."
                ),
            ),
        )
    return ()


def analyze_execution_sanity(
    sql: str,
    preview: ResultPreview,
    catalog: CatalogSnapshot,
    *,
    dialect: Literal["mysql", "sqlite"] = "mysql",
    relationships: tuple[Relationship, ...] = (),
    question: str = "",
) -> SanityReport:
    """Run deterministic post-execution checks to detect likely semantic/join failures."""
    findings: list[SanityFinding] = []
    try:
        tree = parse_mysql_read(sql) if dialect == "mysql" else parse_one(sql)
    except (ValueError, PermissionError, SqlglotError):
        tree = None

    if not preview.rows:
        findings.append(
            SanityFinding(
                code="SUSPICIOUS_EMPTY_RESULT",
                severity="warning",
                message=(
                    "Query returned 0 rows. Verify literal filter strings using SELECT DISTINCT "
                    "probes and check whether an INNER JOIN dropped unmatched rows."
                ),
            )
        )
    else:
        for col_idx, col_name in enumerate(preview.columns):
            if col_idx >= len(preview.rows[0]):
                continue
            values = [row[col_idx] for row in preview.rows if col_idx < len(row)]
            if values and all(_is_zero_or_null(v) for v in values):
                findings.append(
                    SanityFinding(
                        code="SUSPICIOUS_ALL_ZERO_COLUMN",
                        severity="warning",
                        message=(
                            f"Output column `{col_name}` is 0 or NULL across all "
                            f"{len(values)} preview rows; verify its join key or filter."
                        ),
                    )
                )

    if isinstance(tree, exp.Query):
        findings.extend(check_join_key_plausibility(tree, catalog, relationships))
        findings.extend(check_projection_metrics(tree))
        findings.extend(check_mn_join_fanout(tree, relationships, catalog=catalog))
        findings.extend(check_superlative_filter(tree, question, preview))
        findings.extend(check_varchar_numeric_minmax(tree, catalog, preview, question))
        findings.extend(check_output_alignment(tree, catalog, question, preview))
        findings.extend(check_output_ordering(tree, question, preview))
        if dialect == "mysql" and isinstance(tree, exp.Select):
            has_pipe_concat = "||" in sql or any(
                node.find(exp.DPipe) is not None
                or (
                    isinstance(
                        inner := (node.this if isinstance(node, exp.Alias) else node), exp.Or
                    )
                    and any(lit.is_string for lit in inner.find_all(exp.Literal))
                )
                for node in tree.selects
            )
            if has_pipe_concat:
                findings.append(
                    SanityFinding(
                        code="MYSQL_PIPE_CONCAT",
                        severity="warning",
                        message=(
                            "MySQL treats `||` as logical OR, not string concatenation; "
                            "replace `||` in SELECT projections with CONCAT(...) or CONCAT_WS(...)."
                        ),
                    )
                )

    return SanityReport(findings=tuple(findings))


def _norm_cell(cell: object) -> str:
    if cell is None:
        return "<NULL>"
    text = str(cell).strip()
    try:
        num = float(text)
        if num.is_integer():
            return str(int(num))
        return f"{num:.6g}"
    except ValueError:
        return text


def result_fingerprint(
    sql: str, preview: ResultPreview, *, dialect: Literal["mysql", "sqlite"] = "mysql"
) -> str:
    """Compute a canonical execution fingerprint for self-consistency voting."""
    ordered = False
    try:
        tree = parse_mysql_read(sql) if dialect == "mysql" else parse_one(sql)
        ordered = tree.args.get("order") is not None
    except (ValueError, PermissionError, SqlglotError):
        ordered = False
    rows = [tuple(_norm_cell(c) for c in row) for row in preview.rows]
    if not ordered:
        rows.sort()
    payload = {
        "cols": len(preview.columns),
        "rows": rows,
        "truncated": preview.truncated,
    }
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()
