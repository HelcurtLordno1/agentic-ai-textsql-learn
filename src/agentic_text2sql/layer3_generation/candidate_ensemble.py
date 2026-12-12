"""Shared parsing, execution clustering, and majority voting for agentic SQL synthesis."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from agentic_text2sql.contracts.validation import ResultPreview
from agentic_text2sql.layer3_generation.sql_text_adapter import sql_text_candidate
from agentic_text2sql.layer4_validation.execution_sanity import SanityReport, result_fingerprint

_TABLES_LINE = re.compile(r"(?im)^TABLES\s*:\s*(.+)$")
_PROBE_LINE = re.compile(r"(?im)^PROBE\s*:\s*(.+)$")
_SQL_TABLE_REF = re.compile(r"(?i)\b(?:FROM|JOIN)\s+`?([A-Za-z_][A-Za-z0-9_]*)`?")
_CHOICE_LINE = re.compile(r"(?im)^CHOICE\s*:\s*(\d+)\b")
_WINNER_LINE = re.compile(r"(?im)^WINNER\s*:\s*([AB])\b")

DIVERSE_GENERATION_STRATEGIES: tuple[tuple[str, str], ...] = (
    (
        "divide_and_conquer_cte",
        "Strategy (Divide-and-Conquer CTE): Decompose the question into grain-safe CTEs. "
        "Aggregate each metric at its target entity grain BEFORE joining across 1:N/M:N edges "
        "so rows never multiply. Output pure executable SQL with NO SQL comments.",
    ),
    (
        "execution_plan_cot",
        "Strategy (Execution-Plan Reasoning): Briefly verify FROM/JOIN keys, WHERE literal values, "
        "GROUP BY/HAVING grain, WINDOW/ROLLUP, exact SELECT columns, and ORDER BY in plain text "
        "BEFORE the code fence, then put pure SQL inside the ```sql ... ``` block with NO SQL "
        "comments (-- or /* */).",
    ),
    (
        "minimalist_direct",
        "Strategy (Minimalist Direct SQL): Use the shortest verified join path and minimal "
        "subqueries/CTEs. Project ONLY the exact requested output columns in requested order. "
        "Output pure executable SQL with NO SQL comments.",
    ),
)


@dataclass(frozen=True)
class ExplorationPlan:
    tables: tuple[str, ...]
    probes: tuple[str, ...]
    insufficient_evidence: bool = False


@dataclass(frozen=True)
class ExecutedCandidate:
    index: int
    sql: str
    preview: ResultPreview
    fingerprint: str
    sanity: SanityReport
    warnings: tuple[str, ...] = ()
    full_exec_verified: bool = True
    verified_join_ratio: float = 1.0

    @property
    def is_clean(self) -> bool:
        return self.full_exec_verified and not self.sanity.has_issues and not self.warnings

    @property
    def penalty(self) -> int:
        return (
            (12 if not self.full_exec_verified else 0)
            + (10 if self.sanity.is_empty else 0)
            + (6 if self.sanity.has_all_zero_aggregate else 0)
            + len(self.sanity.findings) * 2
            + len(self.warnings)
        )


def _split_sql_statements(raw: str) -> list[str]:
    """Split semicolon-delimited SQL statements outside string/identifier quotes."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < n:
                buf.append(raw[i + 1])
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and raw[i + 1] == quote:
                    buf.append(raw[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                parts.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_exploration_response(content: str) -> ExplorationPlan:
    """Parse TABLES:, PROBE:, or INSUFFICIENT_EVIDENCE from an exploration turn."""
    text = content.strip()
    if text.removesuffix(".").upper() == "INSUFFICIENT_EVIDENCE":
        return ExplorationPlan(tables=(), probes=(), insufficient_evidence=True)
    tables: list[str] = []
    for match in _TABLES_LINE.finditer(text):
        raw = match.group(1).strip()
        for part in raw.split(","):
            cleaned = part.strip().strip("`\"'[]")
            if cleaned and cleaned.lower() != "none":
                tables.append(cleaned)
    probes: list[str] = []
    for match in _PROBE_LINE.finditer(text):
        raw_probe = match.group(1).strip().strip("`")
        for stmt in _split_sql_statements(raw_probe):
            cleaned_stmt = stmt.strip().rstrip(";").strip()
            if cleaned_stmt and cleaned_stmt.upper().startswith(("SELECT ", "WITH ")):
                probes.append(cleaned_stmt)
    # Also accept fenced SQL blocks inside a probe response if no PROBE: prefix was emitted.
    if not probes:
        for block in re.findall(r"```(?:sql)?\s*(.*?)```", text, re.IGNORECASE | re.DOTALL):
            for stmt in _split_sql_statements(block):
                candidate = stmt.strip().rstrip(";").strip()
                if candidate.upper().startswith(("SELECT ", "WITH ")):
                    probes.append(candidate)
    # Harvest any table identifiers referenced inside PROBE SQL (filtered later by catalog).
    for probe_sql in probes:
        for tbl_match in _SQL_TABLE_REF.finditer(probe_sql):
            tbl = tbl_match.group(1)
            if tbl and tbl not in tables:
                tables.append(tbl)
    return ExplorationPlan(
        tables=tuple(dict.fromkeys(tables))[:10],
        probes=tuple(dict.fromkeys(probes))[:4],
    )


def _strip_sql_line_comments(sql: str) -> str:
    """Remove `-- ...` line comments outside quotes/identifiers; preserve `/*` for policy."""
    out: list[str] = []
    i = 0
    n = len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < n:
                out.append(sql[i + 1])
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            # Skip to end of line while preserving newline separation.
            while i < n and sql[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    lines = [line.rstrip() for line in "".join(out).splitlines()]
    return "\n".join(line for line in lines if line).strip()


def extract_sql_candidate(content: str) -> str | None:
    """Extract SQL from a generation turn, returning None if model signals missing evidence."""
    text = content.strip()
    if text.removesuffix(".").upper() == "INSUFFICIENT_EVIDENCE":
        return None
    raw_sql = sql_text_candidate(text).sql
    cleaned = _strip_sql_line_comments(raw_sql)
    return cleaned or raw_sql


def select_majority_candidate(candidates: list[ExecutedCandidate]) -> ExecutedCandidate:
    """Rank executed candidates by full-exec safety, cleanliness, join quality, then votes."""
    if not candidates:
        raise ValueError("Cannot select from an empty candidate list")
    # Vote weights only among full-exec-verified, non-empty candidates when available.
    non_empty = [c for c in candidates if not c.sanity.is_empty]
    verified_non_empty = [c for c in non_empty if c.full_exec_verified]
    pool = verified_non_empty or non_empty or candidates
    votes = Counter(c.fingerprint for c in pool)
    return min(
        candidates,
        key=lambda c: (
            0 if c.full_exec_verified or not verified_non_empty else 1,
            1 if c.sanity.is_empty and non_empty else 0,
            1 if c.sanity.has_all_zero_aggregate else 0,
            0 if c.is_clean else 1,
            -round(c.verified_join_ratio, 2),
            -votes.get(c.fingerprint, 0),
            c.penalty,
            c.index,
        ),
    )


def distinct_non_empty_clusters(candidates: list[ExecutedCandidate]) -> list[ExecutedCandidate]:
    """Return one representative candidate per unique non-empty result fingerprint."""
    seen: dict[str, ExecutedCandidate] = {}
    for cand in sorted(candidates, key=lambda c: (c.penalty, c.index)):
        if cand.sanity.is_empty:
            continue
        seen.setdefault(cand.fingerprint, cand)
    return list(seen.values())


def build_tiebreak_prompt(
    question: str,
    schema_text: str,
    clusters: list[ExecutedCandidate],
    *,
    dialect: Literal["mysql", "sqlite"],
) -> str:
    """Build a compact prompt asking the model to pick the candidate matching question & grain."""
    options = [
        {
            "option": idx + 1,
            "sql": cand.sql,
            "columns": cand.preview.columns,
            "row_count_preview": len(cand.preview.rows),
            "truncated": cand.preview.truncated,
            "sample_rows": cand.preview.rows[:3],
            "warnings": [f.message for f in cand.sanity.findings] + list(cand.warnings),
        }
        for idx, cand in enumerate(clusters[:4])
    ]
    return (
        f"Select the single {dialect.upper()} SQL option whose output columns, row grain, "
        "filters, and values most faithfully answer the question. "
        "Reject options with extra unrequested columns, zeroed-out aggregates, or wrong joins. "
        "Reply ONLY with `CHOICE: <number>`.\n"
        + json.dumps(
            {"question": question, "schema": schema_text, "options": options},
            ensure_ascii=False,
        )
    )


def parse_tiebreak_choice(content: str, max_options: int) -> int | None:
    match = _CHOICE_LINE.search(content.strip())
    if not match:
        bare = re.fullmatch(r"\s*(\d+)\s*", content.strip())
        if not bare:
            return None
        choice = int(bare.group(1))
    else:
        choice = int(match.group(1))
    if 1 <= choice <= max_options:
        return choice - 1
    return None


def build_pairwise_prompt(
    question: str,
    schema_text: str,
    left: ExecutedCandidate,
    right: ExecutedCandidate,
    *,
    dialect: Literal["mysql", "sqlite"],
) -> str:
    """Build a CHASE-SQL style pairwise comparison prompt between two distinct result clusters."""
    payload = {
        "question": question,
        "schema": schema_text[:3500],
        "A": {
            "sql": left.sql,
            "columns": left.preview.columns,
            "row_count_preview": len(left.preview.rows),
            "truncated": left.preview.truncated,
            "sample_rows": left.preview.rows[:4],
            "warnings": [f.message for f in left.sanity.findings] + list(left.warnings),
        },
        "B": {
            "sql": right.sql,
            "columns": right.preview.columns,
            "row_count_preview": len(right.preview.rows),
            "truncated": right.preview.truncated,
            "sample_rows": right.preview.rows[:4],
            "warnings": [f.message for f in right.sanity.findings] + list(right.warnings),
        },
    }
    return (
        f"Compare {dialect.upper()} SQL candidates A and B for the question.\n"
        "Check: (1) exact requested output columns & order, (2) correct entity grain / no fan-out, "
        "(3) faithful WHERE filters / NULLs / ROLLUP / ties, (4) clean non-zero aggregate values.\n"
        "Reply ONLY with `WINNER: A` or `WINNER: B`.\n" + json.dumps(payload, ensure_ascii=False)
    )


def parse_pairwise_winner(content: str) -> Literal["A", "B"] | None:
    text = content.strip()
    if match := _WINNER_LINE.search(text):
        return "A" if match.group(1).upper() == "A" else "B"
    if bare := re.fullmatch(r"\s*([AB])\s*\.?\s*", text, re.IGNORECASE):
        return "A" if bare.group(1).upper() == "A" else "B"
    return None


def make_executed_candidate(
    index: int,
    sql: str,
    preview: ResultPreview,
    sanity: SanityReport,
    *,
    dialect: Literal["mysql", "sqlite"] = "mysql",
    warnings: tuple[str, ...] = (),
    full_exec_verified: bool = True,
    verified_join_ratio: float = 1.0,
) -> ExecutedCandidate:
    return ExecutedCandidate(
        index=index,
        sql=sql,
        preview=preview,
        fingerprint=result_fingerprint(sql, preview, dialect=dialect),
        sanity=sanity,
        warnings=warnings,
        full_exec_verified=full_exec_verified,
        verified_join_ratio=verified_join_ratio,
    )
