"""Opt-in question-bound projection review; no model, IDs or reference answers.

Only an explicit, completely bound field list licenses removing extra outputs.
The function does not decide whether the rest of a query is semantically correct.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp

from agentic_text2sql.contracts.assessment import RepairContract
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer4_validation.parser import SQLParseError, parse_one

VERSION = "semantic-projection-v1"


class ProjectionInput(BaseModel):
    """The complete runtime boundary. Evaluator metadata is deliberately forbidden."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    question: str = Field(max_length=12000)
    sql: str = Field(max_length=24000)
    catalog: CatalogSnapshot


class FieldBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    span: str
    table: str
    column: str


class ProjectionReview(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    contract: RepairContract
    bindings: tuple[FieldBinding, ...] = ()
    # Absence of a contradiction is UNKNOWN, never a correctness certificate.
    semantic_status: Literal["UNVERIFIED", "CONTRADICTION"] = "UNVERIFIED"


def _terms(text: str) -> frozenset[str]:
    # Catalog spelling variations, not a benchmark-specific alias dictionary.
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    tokens = re.findall(r"[^\W_]+", text.casefold())
    return frozenset(
        token[:-3] + "y"
        if len(token) > 4 and token.endswith("ies")
        else token[:-1]
        if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us"))
        else token
        for token in tokens
        if token not in {"the", "a", "an", "s"}
    )


def _requested_fields(question: str) -> tuple[str, tuple[str, ...]] | None:
    instructions = list(
        re.finditer(r"\b(?:list|return|show|give|find|sort)\s+(?:me\s+)?([^.!?]+)", question, re.I)
    )
    if len(instructions) > 1:
        return None
    if re.search(r"\bwith\b", question, re.I) and not re.search(
        r"\bwith\s+(?:the\s+)?(?:most|least|highest|lowest|greatest|smallest|largest)\b",
        question,
        re.I,
    ):
        return None
    if instructions:
        if question[instructions[-1].end() :].strip(" .!?\r\n\t"):
            return None
        text = instructions[-1].group(1)
    else:
        match = re.match(r"\s*what\s+(?:is|are)\s+([^.!?]+)", question, re.I)
        if match is None:
            return None
        if question[match.end() :].strip(" .!?\r\n\t"):
            return None
        text = match.group(1)
    text = re.sub(r"^\s*(?:all\s+of\s+the|the|all)\s+", "", text, flags=re.I)
    text = re.sub(r"^most\s+common\s+", "", text, flags=re.I)
    parts = re.split(
        r"\b(?:of|that|who|whose|with|from|for|which|having|ordered|sorted|by)\b",
        text,
        maxsplit=1,
        flags=re.I,
    )
    head = parts[0].strip()
    # A secondary requested field after a relative clause cannot be silently lost.
    # A trailing instruction to order existing results does not request an output.
    if len(parts) == 2:
        tail = re.sub(r",?\s+and\s+order\s+the\s+results\b.*$", "", parts[1], flags=re.I)
        if re.search(r"\band\b|,|\balong with\b", tail, re.I):
            return None
    if re.search(
        r"\b(?:count|number|many|much|average|mean|sum|total|minimum|maximum|both|all|"
        r"including|include|plus|along|only)\b",
        head,
        re.I,
    ):
        return None
    fields = tuple(part.strip() for part in re.split(r",|\band\b", head, flags=re.I))
    if not fields or any(not field or not _terms(field) for field in fields):
        return None
    return head, fields


def _bind(head: str, fields: tuple[str, ...], catalog: CatalogSnapshot) -> tuple[FieldBinding, ...]:
    context = _terms(head)
    bindings: list[FieldBinding] = []
    for field in fields:
        requested = _terms(field)
        options: list[tuple[int, str, str]] = []
        for table in catalog.tables:
            owner = _terms(table.name)
            for column in table.columns:
                terms = _terms(column.name)
                # Every word must be accounted for; never use substring similarity.
                if terms == requested or terms | owner == requested:
                    explicit_owner = bool(owner and owner.issubset(context))
                    options.append((int(explicit_owner), table.name, column.name))
        if not options:
            return ()
        best = max(option[0] for option in options)
        winners = [option for option in options if option[0] == best]
        if len(winners) != 1:
            return ()
        _, owner_name, column_name = winners[0]
        bindings.append(FieldBinding(span=field, table=owner_name, column=column_name))
    if len({(item.table, item.column) for item in bindings}) != len(bindings):
        return ()
    return tuple(bindings)


def _projection(
    tree: exp.Select, bindings: tuple[FieldBinding, ...], catalog: CatalogSnapshot
) -> exp.Select | None:
    if any(tree.find(kind) is not None for kind in (exp.Subquery, exp.CTE, exp.Window)):
        return None
    if any(tree.args.get(key) is not None for key in ("distinct", "offset", "into")):
        return None
    if any(item.is_star for item in tree.selects):
        return None
    if tree.find(exp.AggFunc) is not None and tree.args.get("group") is None:
        return None
    sources = list(tree.find_all(exp.Table))
    if len({source.name.casefold() for source in sources}) != len(sources):
        return None  # Self joins require role binding, not just owner binding.
    tables = {table.name.casefold(): table for table in catalog.tables}
    if any(source.name.casefold() not in tables for source in sources):
        return None
    aliases = {source.alias_or_name.casefold(): source.name.casefold() for source in sources}
    if len(aliases) != len(sources):
        return None
    wanted = {(item.table.casefold(), item.column.casefold()) for item in bindings}
    keep: list[exp.Expression] = []
    dropped: list[exp.Expression] = []
    matched: set[tuple[str, str]] = set()
    for item in tree.selects:
        value = item.this if isinstance(item, exp.Alias) else item
        key = None
        if isinstance(value, exp.Column):
            if value.table:
                owner = aliases.get(value.table.casefold())
                owners = [owner] if owner is not None else []
            else:
                owners = [
                    name
                    for name in aliases.values()
                    if any(c.name.casefold() == value.name.casefold() for c in tables[name].columns)
                ]
            if len(owners) != 1:
                return None
            key = (owners[0], value.name.casefold())
        if key in wanted:
            keep.append(item.copy())
            matched.add(key)
        else:
            dropped.append(item)
    if not dropped or matched != wanted or len(keep) != len(wanted):
        return None
    repaired = tree.copy()
    for clause_key in ("order", "group"):
        clause = tree.args.get(clause_key)
        if clause is not None and any(
            isinstance(node, exp.Literal) and node.is_int for node in clause.walk()
        ):
            return None
    for item in dropped:
        if not isinstance(item, exp.Alias):
            continue
        alias = item.alias.casefold()
        if sum(output.alias.casefold() == alias for output in tree.selects) != 1:
            return None
        if any(c.name.casefold() == alias for table in tables.values() for c in table.columns):
            return None
        for clause_key in ("order", "group", "having"):
            clause = repaired.args.get(clause_key)
            if clause is not None:
                repaired.set(
                    clause_key,
                    clause.transform(
                        lambda node, output=item: (
                            output.this.copy()
                            if isinstance(node, exp.Column)
                            and not node.table
                            and node.name.casefold() == output.alias.casefold()
                            else node
                        )
                    ),
                )
    repaired.set("expressions", keep)
    return repaired


def review_projection(request: ProjectionInput) -> ProjectionReview:
    unknown = RepairContract(version=VERSION, eligible=False, reason="No licensed projection edit")
    try:
        tree = parse_one(request.sql)
    except SQLParseError:
        return ProjectionReview(contract=unknown)
    requested = _requested_fields(request.question)
    if requested is None or not isinstance(tree, exp.Select):
        return ProjectionReview(contract=unknown)
    head, fields = requested
    bindings = _bind(head, fields, request.catalog)
    if not bindings:
        return ProjectionReview(contract=unknown)
    repaired = _projection(tree, bindings, request.catalog)
    if repaired is None:
        return ProjectionReview(contract=unknown, bindings=bindings)
    return ProjectionReview(
        contract=RepairContract(
            version=VERSION,
            eligible=True,
            reason="Explicit field list independently bound to unique catalog owners",
            evidence_ids=("question", "catalog:" + request.catalog.catalog_hash),
            question_spans=(head[:200],),
            allowed_fields=("select",),
            target_codes=("EXPLICIT_OUTPUT_EXTRA_COLUMNS",),
            planned_sql=repaired.sql(dialect="sqlite"),
        ),
        bindings=bindings,
        semantic_status="CONTRADICTION",
    )
