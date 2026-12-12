"""Opt-in, finite-language output evidence; no evaluator or model dependencies.

Separate from the historical parser because role/completeness is an independent
contract. The historical tokenizer and all default callers remain unchanged.
"""

from __future__ import annotations

import re
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp

from agentic_text2sql.contracts.assessment import RepairContract
from agentic_text2sql.contracts.catalog import CatalogSnapshot
from agentic_text2sql.layer4_validation.parser import SQLParseError, parse_one
from agentic_text2sql.layer4_validation.semantic_projection import (
    FieldBinding,
    ProjectionInput,
    _projection,
    _terms,
)

VERSION = "output-evidence-20261114-v1"


class OutputRequirement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    span: str
    table: str | None = None
    column: str | None = None
    expression: Literal["column", "count", "sum", "average", "other", "unknown"] = "unknown"
    role: Literal["return", "filter_only", "rank_only", "group_key", "unknown"] = "unknown"
    position: int | None = None


class OutputEvidenceContract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    complete: bool = False
    requirements: tuple[OutputRequirement, ...] = ()
    reason: str


class ProjectionEditPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: Literal["drop_columns", "keep"] = "keep"
    kept: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()


class RepairDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    evidence: OutputEvidenceContract
    contract: RepairContract
    plan: ProjectionEditPlan = ProjectionEditPlan()
    stage_seconds: dict[str, float] = Field(default_factory=dict)


def _tokens(text: str, morphology: bool) -> frozenset[str]:
    if not morphology:
        return _terms(text)
    tokens = re.findall(r"[^\W_]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).casefold())

    def singular(token: str) -> str:
        if not morphology or token in {"series", "species", "status"}:
            return token
        if len(token) > 4 and token.endswith("ies"):
            return token[:-3] + "y"
        if token.endswith(("shes", "ches", "xes", "zes", "sses", "statuses")):
            return token[:-2]
        if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us")):
            return token[:-1]
        return token

    return frozenset(singular(t) for t in tokens if t not in {"the", "a", "an"})


def _bind_field(
    text: str, owner: str | None, catalog: CatalogSnapshot, morphology: bool
) -> FieldBinding | None:
    requested = _tokens(text, morphology)
    owner_terms = _tokens(owner, morphology) if owner else None
    options = []
    for table in catalog.tables:
        terms = _tokens(table.name, morphology)
        if owner_terms is not None and owner_terms != terms:
            continue
        for column in table.columns:
            field = _tokens(column.name, morphology)
            if requested == field or requested == field | terms:
                options.append(FieldBinding(span=text, table=table.name, column=column.name))
    return options[0] if len(options) == 1 else None


def extract_output_evidence(
    question: str, catalog: CatalogSnapshot, *, morphology: bool = True, roles: bool = True
) -> OutputEvidenceContract:
    """Bind all requested outputs before inspecting any candidate SQL."""
    unknown = OutputEvidenceContract(reason="Unsupported or incomplete explicit output language")
    match = re.fullmatch(
        r"\s*(?:(?:list|return|show|give|find|sort)\s+(?:me\s+)?|what\s+(?:is|are)\s+)"
        r"([^.!?]+)[.!?]?\s*",
        question,
        re.I,
    )
    if not match:
        return unknown
    text = re.sub(r"^(?:the|all|only)\s+", "", match[1].strip(), flags=re.I)
    chunks = re.split(
        r"\s+(?=(?:with|who|whose|that|having|ordered|sorted|order|by|from)\b)",
        text,
        maxsplit=1,
        flags=re.I,
    )
    head, tail = chunks[0], chunks[1] if len(chunks) > 1 else None
    owner_parts = re.split(r"\s+(?:of|for)\s+", head, maxsplit=1, flags=re.I)
    fields = re.split(r"\s*,\s*|\s+and\s+", owner_parts[0], flags=re.I)
    owner = owner_parts[1] if len(owner_parts) > 1 else None
    requirements: list[OutputRequirement] = []
    shared_owner: str | None = None
    for field in fields:
        if re.search(r"\b(count|number|sum|total|average|mean)\b", field, re.I):
            kind: Literal["count", "sum", "average", "unknown"] = (
                "count"
                if re.search(r"\b(count|number)\b", field, re.I)
                else "average"
                if re.search(r"\b(average|mean)\b", field, re.I)
                else "sum"
            )
            return OutputEvidenceContract(
                requirements=(OutputRequirement(span=field, expression=kind, role="return"),),
                reason="Computed output recorded; aggregate editing unsupported",
            )
        binding = _bind_field(field, owner, catalog, morphology)
        if binding is None and owner is None and shared_owner is not None:
            binding = _bind_field(field, shared_owner, catalog, morphology)
        if binding is None:
            return OutputEvidenceContract(
                requirements=tuple(requirements), reason="Unbound or ambiguous output/owner"
            )
        requirements.append(
            OutputRequirement(
                span=f"{field} of {owner}" if owner else field,
                table=binding.table,
                column=binding.column,
                expression="column",
                role="return",
            )
        )
        # In "visitor name and age", a uniquely spelled owner modifier scopes
        # the coordinated list. A merely unique column does not imply an owner.
        if owner is None and not requirements[:-1]:
            table_terms = _tokens(binding.table, morphology)
            field_terms = _tokens(binding.column, morphology)
            if _tokens(field, morphology) == table_terms | field_terms and not (
                table_terms <= field_terms
            ):
                shared_owner = binding.table
    keys = {(r.table, r.column) for r in requirements}
    if not requirements or len(keys) != len(requirements):
        return unknown
    if tail:
        if not roles:
            return OutputEvidenceContract(
                requirements=tuple(requirements), reason="Role component disabled"
            )
        # Additional conjunctions might request another output: never discard them.
        if re.search(r"\band\b|,|\balso\b|\balong\b", tail, re.I):
            return unknown
        rank = re.fullmatch(
            r"(?:(?:ordered|sorted|order)\s+by|by|with\s+(?:the\s+)?"
            r"(?:highest|lowest|greatest|smallest|largest|most|least))\s+"
            r"([\w ]+?)(?:\s+(?:ascending|descending))?",
            tail,
            re.I,
        )
        filtering = re.fullmatch(
            r"with\s+([\w ]+?)\s*(?:>=|<=|!=|=|>|<|is)\s*"
            r"(?:-?\d+(?:\.\d+)?|'[^']*'|NULL)",
            tail,
            re.I,
        )
        role: Literal["rank_only", "filter_only"] = "rank_only" if rank else "filter_only"
        match_role = rank or filtering
        if match_role is None:
            return OutputEvidenceContract(
                requirements=tuple(requirements), reason="Unsupported trailing role clause"
            )
        output_owners = {r.table for r in requirements}
        role_owner = owner or (next(iter(output_owners)) if len(output_owners) == 1 else None)
        binding = _bind_field(match_role[1], role_owner, catalog, morphology)
        if binding is None:
            return OutputEvidenceContract(
                requirements=tuple(requirements), reason="Ambiguous filter/ranking field"
            )
        requirements.append(
            OutputRequirement(
                span=tail,
                table=binding.table,
                column=binding.column,
                expression="column",
                role="return" if (binding.table, binding.column) in keys else role,
            )
        )
    return OutputEvidenceContract(
        complete=True,
        requirements=tuple(requirements),
        reason="All output spans uniquely bound; trailing clause has a supported separate role",
    )


def _sql_guard(tree: exp.Select, catalog: CatalogSnapshot) -> str | None:
    # The legacy planner supplies nested/set/self-join/ordinal checks. These are
    # additional obligations before reusing it; never loosen guards by ablation.
    if any(node.is_star for node in tree.selects):
        return "Wildcard output"
    functions = tuple(tree.find_all(exp.Func))
    if any(
        not isinstance(node, (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)) for node in functions
    ):
        return "Function outside deterministic whitelist"
    aliases = [item.alias.casefold() for item in tree.selects if item.alias]
    column_names = {c.name.casefold() for t in catalog.tables for c in t.columns}
    if len(aliases) != len(set(aliases)) or set(aliases) & column_names:
        return "Output alias conflict"
    for key in ("where", "joins"):
        clause = tree.args.get(key)
        clauses = clause if isinstance(clause, list) else [clause] if clause else []
        if any(
            not c.table and c.name.casefold() in aliases
            for part in clauses
            for c in part.find_all(exp.Column)
        ):
            return "Output alias used outside supported ORDER/GROUP/HAVING dependencies"
    if any(
        isinstance(item, exp.Alias)
        and any(
            not c.table and c.name.casefold() in aliases for c in item.this.find_all(exp.Column)
        )
        for item in tree.selects
    ):
        return "Recursive or chained output alias"
    group = tree.args.get("group")
    if group is not None:
        group_columns = {c.sql(dialect="sqlite").casefold() for c in group.expressions}
        for item in tree.selects:
            value = item.this if isinstance(item, exp.Alias) else item
            if value.find(exp.AggFunc) is not None:
                if not isinstance(value, exp.AggFunc):
                    return "Composite aggregate outside supported scope"
            elif not isinstance(value, exp.Column) or value.sql(
                dialect="sqlite"
            ).casefold() not in (group_columns):
                return "Bare output not locked to a direct grouping key"
    return None


def _apply_output_evidence(
    request: ProjectionInput, evidence: OutputEvidenceContract, tree: exp.Expression | None
) -> RepairDecision:
    def unchanged(reason: str) -> RepairDecision:
        return RepairDecision(
            evidence=evidence,
            contract=RepairContract(version=VERSION, eligible=False, reason=reason),
        )

    if not evidence.complete:
        return unchanged(evidence.reason)
    if tree is None:
        return unchanged("SQL parsing refused")
    if not isinstance(tree, exp.Select):
        return unchanged("Only a simple SELECT is supported")
    guard = _sql_guard(tree, request.catalog)
    if guard:
        return unchanged(guard)
    bindings = tuple(
        FieldBinding(span=r.span, table=r.table, column=r.column)
        for r in evidence.requirements
        if r.role == "return" and r.table and r.column
    )
    # A role reference to an already returned field does not duplicate an output.
    bindings = tuple({(b.table, b.column): b for b in bindings}.values())
    repaired = _projection(tree, bindings, request.catalog)
    if repaired is None:
        return unchanged("No extra output, missing requested output, or unsupported SQL dependency")
    if bool(tree.find(exp.AggFunc)) != bool(repaired.find(exp.AggFunc)):
        # GROUP BY preserves grouped cardinality even if the aggregate was only
        # projected; without GROUP BY dropping the last aggregate changes class.
        if tree.args.get("group") is None:
            return unchanged("Edit would change aggregate query class")
    kept = tuple(item.sql(dialect="sqlite") for item in repaired.selects)
    dropped = tuple(
        item.sql(dialect="sqlite")
        for item in tree.selects
        if item.sql(dialect="sqlite") not in kept
    )
    dependencies = tuple(
        key for key in ("order", "group", "having") if repaired.args.get(key) != tree.args.get(key)
    )
    return RepairDecision(
        evidence=evidence,
        contract=RepairContract(
            version=VERSION,
            eligible=True,
            reason="Complete question/catalog evidence licenses surplus SELECT removal",
            question_spans=tuple(r.span for r in evidence.requirements),
            evidence_ids=("question", "catalog:" + request.catalog.catalog_hash),
            allowed_fields=("select",),
            target_codes=("EXPLICIT_OUTPUT_EXTRA_COLUMNS",),
            planned_sql=repaired.sql(dialect="sqlite"),
        ),
        plan=ProjectionEditPlan(
            operation="drop_columns", kept=kept, dropped=dropped, dependencies=dependencies
        ),
    )


class OutputEvidenceReviewer:
    """One strict runtime input and one immutable AST shared by opt-in components."""

    def __init__(self, request: ProjectionInput) -> None:
        self.request = request
        started = time.monotonic()
        self.tree: exp.Expression | None
        try:
            self.tree = parse_one(request.sql)
        except SQLParseError:
            self.tree = None
        self.parse_seconds = time.monotonic() - started

    def review(self, *, morphology: bool = True, roles: bool = True) -> RepairDecision:
        started = time.monotonic()
        evidence = extract_output_evidence(
            self.request.question, self.request.catalog, morphology=morphology, roles=roles
        )
        binding_seconds = time.monotonic() - started
        started = time.monotonic()
        decision = _apply_output_evidence(self.request, evidence, self.tree)
        planning_seconds = time.monotonic() - started
        return decision.model_copy(
            update={
                "stage_seconds": {
                    "sql_parse": self.parse_seconds,
                    "language_and_catalog_binding": binding_seconds,
                    "guards_and_projection_plan": planning_seconds,
                }
            }
        )


def review_output_evidence(
    request: ProjectionInput, *, morphology: bool = True, roles: bool = True
) -> RepairDecision:
    return OutputEvidenceReviewer(request).review(morphology=morphology, roles=roles)
