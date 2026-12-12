"""Opt-in finite output/filter/rank language; reuse the existing SQL edit license.

No schema translation, evaluator data, candidate-based owner guessing or model
confidence. Failure to consume/bind any part leaves the entire SQL unchanged.
"""

from __future__ import annotations

import re
import time
from decimal import Decimal, InvalidOperation
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlglot import exp

from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer4_validation.output_evidence import (
    OutputEvidenceContract,
    OutputEvidenceReviewer,
    OutputRequirement,
    RepairDecision,
    _apply_output_evidence,
    _tokens,
)
from agentic_text2sql.layer4_validation.semantic_projection import FieldBinding, ProjectionInput

NUMBER = r"[+-]?\d{1,10}(?:\.\d{1,8})?"
FIELD = r"[\w ]{1,160}?"
EN = re.compile(
    rf"\s*(?P<head>(?:list|find|show|return|give)\s+.+?)\s+(?:whose|with)\s+"
    rf"(?P<filter>{FIELD})\s*(?P<comparison>is\s+(?:higher|greater|lower|less)\s+than|"
    rf"is\s+(?:at\s+least|at\s+most|equal\s+to)|>=|<=|!=|>|<|=)\s*"
    rf"(?P<number>{NUMBER})"
    rf"(?:(?:,\s*(?:and\s+)?|\s+and\s+|\s+)"
    rf"(?:order\s+(?:the\s+)?results\s+by|(?:ordered|sorted)\s+by)\s+"
    rf"(?P<rank>{FIELD})\s+(?P<direction>from\s+high\s+to\s+low|"
    rf"from\s+low\s+to\s+high|ascending|descending))?\s*[.!?]?\s*",
    re.I,
)
VI = re.compile(
    rf"\s*(?P<head>(?:liệt kê|hiển thị|trả về|cho biết)\s+.+?)\s+với\s+"
    rf"(?P<filter>{FIELD})\s+(?P<comparison>lớn hơn|nhỏ hơn|ít nhất|nhiều nhất|bằng)\s+"
    rf"(?P<number>{NUMBER})"
    rf"(?:,?\s+và\s+sắp xếp kết quả theo\s+(?P<rank>{FIELD})\s+"
    rf"(?P<direction>tăng dần|giảm dần))?\s*[.!?]?\s*",
    re.I,
)


class SourceSpan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    start: int
    end: int
    text: str
    role: Literal["owner", "return", "filter_only", "rank_only"]
    table: str
    column: str | None = None
    binding: Literal["exact_catalog", "connector_spelling", "definite_reference"]


class ClauseReview(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    decision: RepairDecision
    spans: tuple[SourceSpan, ...] = ()
    language: Literal["en", "vi", "unknown"] = "unknown"
    parse_complete: bool = False


def explicit_output_disjunction(question: str) -> bool:
    """A schema token match cannot turn an explicit alternative into an exhaustive list."""
    return bool(re.search(r"\b(?:or|either|hoặc|hay)\b", question, re.I))


def _words(text: str, canonical: bool) -> frozenset[str]:
    words = _tokens(text, True)
    return words - {"of", "của"} if canonical else words


def _bind(text: str, owner: str, catalog: CatalogSnapshot, canonical: bool) -> FieldBinding | None:
    wanted = _words(text, canonical)
    options = [
        FieldBinding(span=text, table=table.name, column=column.name)
        for table in catalog.tables
        if table.name == owner
        for column in table.columns
        if wanted and wanted == _words(column.name, canonical)
    ]
    return options[0] if len(options) == 1 else None


def _span(
    request: ProjectionInput,
    start: int,
    end: int,
    role: Literal["owner", "return", "filter_only", "rank_only"],
    table: str,
    column: str | None = None,
    binding: Literal["exact_catalog", "connector_spelling", "definite_reference"] = "exact_catalog",
) -> SourceSpan:
    return SourceSpan(
        start=start,
        end=end,
        text=request.question[start:end],
        role=role,
        table=table,
        column=column,
        binding=binding,
    )


def _outputs(
    request: ProjectionInput, match: re.Match[str], language: str, canonical: bool
) -> tuple[list[OutputRequirement], list[SourceSpan], str] | None:
    head = match["head"]
    prefix = re.match(
        r"(?:list|find|show|return|give)\s+(?:me\s+)?(?:the\s+)?"
        if language == "en"
        else r"(?:liệt kê|hiển thị|trả về|cho biết)\s+",
        head,
        re.I,
    )
    if prefix is None:
        return None
    body = head[prefix.end() :]
    candidates = []
    for separator in re.finditer(
        r"\s+(?:of|for)\s+" if language == "en" else r"\s+của\s+", body, re.I
    ):
        raw_owner = body[separator.end() :]
        owner_text = re.sub(r"^(?:các|những)\s+", "", raw_owner, flags=re.I)
        owners = [
            table.name
            for table in request.catalog.tables
            if _tokens(table.name, True) == _tokens(owner_text, True)
        ]
        if len(owners) == 1:
            candidates.append((separator, owners[0]))
    if len(candidates) != 1:
        return None
    separator, owner = candidates[0]
    fields_text = body[: separator.start()]
    if re.search(
        r"\b(count|number|sum|total|average|mean|đếm|tổng)\b|số lượng|trung bình", fields_text, re.I
    ):
        return None
    fields = re.split(
        r"\s*,\s*(?:and\s+)?|\s+and\s+" if language == "en" else r"\s*,\s*(?:và\s+)?|\s+và\s+",
        fields_text,
        flags=re.I,
    )
    requirements, spans = [], []
    cursor = 0
    body_start = match.start("head") + prefix.end()
    for field in fields:
        raw = field.strip()
        found = _bind(raw, owner, request.catalog, canonical)
        if found is None:
            return None
        start = fields_text.find(raw, cursor)
        cursor = start + len(raw)
        requirements.append(
            OutputRequirement(
                span=raw, table=owner, column=found.column, expression="column", role="return"
            )
        )
        spans.append(
            _span(
                request,
                body_start + start,
                body_start + cursor,
                "return",
                owner,
                found.column,
                "connector_spelling" if canonical else "exact_catalog",
            )
        )
    if len({r.column for r in requirements}) != len(requirements):
        return None
    spans.append(_span(request, body_start + separator.end(), match.end("head"), "owner", owner))
    return requirements, spans, owner


def extract_clause_evidence(
    request: ProjectionInput, *, canonical: bool = True, reference: bool = True
) -> tuple[OutputEvidenceContract, tuple[SourceSpan, ...], Literal["en", "vi", "unknown"]]:
    unknown = OutputEvidenceContract(
        reason="Unsupported or incomplete numeric output/filter/rank language"
    )
    if explicit_output_disjunction(request.question):
        return (
            OutputEvidenceContract(
                reason="Explicit alternatives do not license an exhaustive output list"
            ),
            (),
            "unknown",
        )
    match = EN.fullmatch(request.question)
    language: Literal["en", "vi", "unknown"] = "en"
    if match is None:
        match = VI.fullmatch(request.question)
        language = "vi"
    if match is None:
        return unknown, (), "unknown"
    outputs = _outputs(request, match, language, canonical)
    if outputs is None:
        return (
            OutputEvidenceContract(reason="Unbound, incomplete or ambiguous output/owner"),
            (),
            language,
        )
    requirements, spans, owner = outputs
    condition = _bind(match["filter"], owner, request.catalog, canonical)
    if condition is None:
        return (
            OutputEvidenceContract(reason="Filter field not independently bound"),
            tuple(spans),
            language,
        )
    returned = {r.column for r in requirements}
    requirements.append(
        OutputRequirement(
            span=match["filter"],
            table=owner,
            column=condition.column,
            expression="column",
            role="return" if condition.column in returned else "filter_only",
        )
    )
    spans.append(
        _span(
            request,
            *match.span("filter"),
            "filter_only",
            owner,
            condition.column,
            "connector_spelling" if canonical else "exact_catalog",
        )
    )
    if match["rank"] is not None:
        ranked = _bind(match["rank"], owner, request.catalog, canonical)
        how: Literal["exact_catalog", "connector_spelling", "definite_reference"] = (
            "connector_spelling" if canonical else "exact_catalog"
        )
        if ranked is None and reference:
            definite = (
                bool(re.match(r"the\s+", match["rank"], re.I))
                if language == "en"
                else bool(re.search(r"\s+này$", match["rank"], re.I))
            )
            raw = re.sub(r"\s+này$", "", match["rank"], flags=re.I)
            terms = _words(raw, canonical)
            possible = [
                column.name
                for table in request.catalog.tables
                if table.name == owner
                for column in table.columns
                if terms and terms <= _words(column.name, canonical)
            ]
            if definite and possible == [condition.column]:
                ranked = condition
                how = "definite_reference"
        if ranked is None:
            return (
                OutputEvidenceContract(reason="Ranking field/reference ambiguous or unbound"),
                tuple(spans),
                language,
            )
        requirements.append(
            OutputRequirement(
                span=match["rank"],
                table=owner,
                column=ranked.column,
                expression="column",
                role="return" if ranked.column in returned else "rank_only",
            )
        )
        spans.append(_span(request, *match.span("rank"), "rank_only", owner, ranked.column, how))
    return (
        OutputEvidenceContract(
            complete=True,
            requirements=tuple(requirements),
            reason="Complete finite output, numeric filter and optional rank independently bound",
        ),
        tuple(spans),
        language,
    )


def _role_guard(
    request: ProjectionInput,
    tree: exp.Expression | None,
    spans: tuple[SourceSpan, ...],
    language: str,
) -> str | None:
    """Refuse a known mismatch in the supported filter/rank footprint; never edit it."""
    if not isinstance(tree, exp.Select):
        return "Only a simple SELECT has a supported role footprint"
    match = (EN if language == "en" else VI).fullmatch(request.question)
    if match is None:
        return "No complete role match"
    aliases = {t.alias_or_name.casefold(): t.name.casefold() for t in tree.find_all(exp.Table)}

    def matches(column: exp.Expression, span: SourceSpan) -> bool:
        if (
            not isinstance(column, exp.Column)
            or column.name.casefold() != (span.column or "").casefold()
        ):
            return False
        if column.table:
            owners = [aliases.get(column.table.casefold())]
        else:
            owners = [
                t.name.casefold()
                for t in request.catalog.tables
                if t.name.casefold() in aliases.values()
                and any(c.name.casefold() == column.name.casefold() for c in t.columns)
            ]
        return owners == [span.table.casefold()]

    filter_span = next(s for s in spans if s.role == "filter_only")
    where = tree.args.get("where")
    predicate = where.this if isinstance(where, exp.Where) else None
    symbol = re.sub(r"\s+", " ", match["comparison"].casefold())
    operators = {
        ">": exp.GT,
        "is higher than": exp.GT,
        "is greater than": exp.GT,
        "lớn hơn": exp.GT,
        "<": exp.LT,
        "is lower than": exp.LT,
        "is less than": exp.LT,
        "nhỏ hơn": exp.LT,
        ">=": exp.GTE,
        "is at least": exp.GTE,
        "ít nhất": exp.GTE,
        "<=": exp.LTE,
        "is at most": exp.LTE,
        "nhiều nhất": exp.LTE,
        "=": exp.EQ,
        "is equal to": exp.EQ,
        "bằng": exp.EQ,
        "!=": exp.NEQ,
    }
    if not isinstance(predicate, operators[symbol]) or not matches(predicate.this, filter_span):
        return "Candidate numeric filter does not match the independently bound clause"
    value = predicate.expression
    if isinstance(value, exp.Neg):
        literal = value.this
    else:
        literal = value
    if not isinstance(literal, exp.Literal) or literal.is_string:
        return "Candidate filter value is outside numeric literal scope"
    try:
        if Decimal(value.sql(dialect="sqlite")) != Decimal(match["number"]):
            return "Candidate numeric threshold differs; projection edit withheld"
    except InvalidOperation:
        return "Unresolved numeric filter value"
    if match["rank"] is not None:
        rank_span = next(s for s in spans if s.role == "rank_only")
        order = tree.args.get("order")
        if order is None or len(order.expressions) != 1:
            return "Candidate has no uniquely supported ranking clause"
        ordered = order.expressions[0]
        column = ordered.this
        # Only a uniquely defined physical-column alias may stand for that field.
        if isinstance(column, exp.Column) and not column.table and not matches(column, rank_span):
            definitions = [
                s.this
                for s in tree.selects
                if isinstance(s, exp.Alias) and s.alias.casefold() == column.name.casefold()
            ]
            if len(definitions) == 1:
                column = definitions[0]
        descending = re.sub(r"\s+", " ", match["direction"].casefold()) in {
            "from high to low",
            "descending",
            "giảm dần",
        }
        if not matches(column, rank_span) or bool(ordered.args.get("desc")) != descending:
            return "Candidate ranking field/direction differs; projection edit withheld"
    return None


class OutputClauseReviewer:
    def __init__(self, request: ProjectionInput) -> None:
        self.request = request
        self.context = OutputEvidenceReviewer(request)

    def review(self, *, canonical: bool = True, reference: bool = True) -> ClauseReview:
        started = time.monotonic()
        evidence, spans, language = extract_clause_evidence(
            self.request, canonical=canonical, reference=reference
        )
        bound_seconds = time.monotonic() - started
        started = time.monotonic()
        complete = evidence.complete
        if evidence.complete:
            reason = _role_guard(self.request, self.context.tree, spans, language)
            if reason is not None:
                evidence = evidence.model_copy(update={"complete": False, "reason": reason})
        decision = _apply_output_evidence(self.request, evidence, self.context.tree)
        decision = decision.model_copy(
            update={
                "stage_seconds": {
                    "sql_parse": self.context.parse_seconds,
                    "language_and_catalog_binding": bound_seconds,
                    "guards_and_projection_plan": time.monotonic() - started,
                }
            }
        )
        return ClauseReview(
            decision=decision, spans=spans, language=language, parse_complete=complete
        )


def review_output_clauses(request: ProjectionInput) -> ClauseReview:
    return OutputClauseReviewer(request).review()
