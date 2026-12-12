from __future__ import annotations

import pytest
from pydantic import ValidationError

from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.layer4_validation.semantic_requirements import (
    Requirements,
    licensed_projection,
    requirements_prompt,
)
from agentic_text2sql.workflow.budgets import BudgetExceededError, RequestBudget


def fixture():
    return CatalogSnapshot(
        db_id="synthetic",
        catalog_hash="synthetic-r1",
        tables=(
            TableInfo(
                name="artists",
                columns=tuple(ColumnInfo(name=n, data_type="TEXT") for n in ("name", "age", "id")),
            ),
        ),
    )


def req(**update):
    body = {
        "fields": [{"table": "artists", "column": "name", "span": "names"}],
        "entities": ["artists"],
        "skeleton": "rows",
        "explicit_complete_output": True,
    }
    body.update(update)
    return Requirements.model_validate(body)


def test_scoped_projection_preserves_filter_and_order():
    sql = licensed_projection(
        "Find artists names sorted by age.",
        "SELECT name,age FROM artists WHERE age>20 ORDER BY age",
        fixture(),
        req(),
    )
    # A sorting field explicitly named in the question prevents a model-only completeness claim.
    assert sql is None
    sql = licensed_projection(
        "Find artists names.",
        "SELECT name,age FROM artists WHERE age>20 ORDER BY age",
        fixture(),
        req(),
    )
    assert sql == "SELECT name FROM artists WHERE age > 20 ORDER BY age"


@pytest.mark.parametrize(
    "update",
    [
        {"explicit_complete_output": False},
        {"skeleton": "unknown"},
        {"fields": [{"table": "artists", "column": "name", "span": "invented"}]},
        {"fields": [{"table": "missing", "column": "name", "span": "names"}]},
        {"fields": [{"table": "artists", "column": "missing", "span": "names"}]},
    ],
)
def test_model_assertions_without_independent_binding_cannot_edit(update):
    assert (
        licensed_projection(
            "Find artists names.", "SELECT name,age FROM artists", fixture(), req(**update)
        )
        is None
    )


def test_multiple_requested_fields_cannot_be_dropped():
    assert (
        licensed_projection(
            "Find artists names and age.", "SELECT name,age FROM artists", fixture(), req()
        )
        is None
    )
    assert (
        licensed_projection("Find all artists.", "SELECT name,age FROM artists", fixture(), req())
        is None
    )


def test_requirements_prompt_has_no_candidate_or_evaluation_metadata():
    prompt = requirements_prompt("Find artists names.", fixture())
    assert "Find artists names." in prompt
    assert "SELECT name" not in prompt and "case_id" not in prompt and "gold_sql" not in prompt
    with pytest.raises(ValidationError):
        Requirements.model_validate({"gold_sql": "SELECT 1"})


def test_historical_attempts_consume_same_three_call_budget():
    budget = RequestBudget(
        max_requests=3, deadline_seconds=900, attempts=["historical", "historical"]
    )
    budget.consume("requirements")
    with pytest.raises(BudgetExceededError):
        budget.consume("retry")


def test_model_structural_disagreement_never_becomes_deterministic_fact():
    from agentic_text2sql.contracts.assessment import ClauseAssessment
    from agentic_text2sql.layer4_validation.semantic_requirements import requirement_findings

    findings = requirement_findings(
        "How many artists?", "SELECT name FROM artists", fixture(), Requirements(skeleton="scalar")
    )
    assert len(findings) == 1 and findings[0].source == "model"
    assert not ClauseAssessment(findings=findings).contradictions
    assert not requirement_findings(
        "How many artists?",
        "SELECT COUNT(*) FROM artists",
        fixture(),
        Requirements(skeleton="scalar"),
    )


def test_question_anchored_model_filter_is_only_a_signal():
    from agentic_text2sql.contracts.assessment import ClauseAssessment
    from agentic_text2sql.layer4_validation.semantic_requirements import (
        RequiredFilter,
        requirement_findings,
    )

    r = Requirements(
        filters=[
            RequiredFilter(table="artists", column="age", operator="gt", value="30", span="over 30")
        ]
    )
    f = requirement_findings("Find artists over 30.", "SELECT name FROM artists", fixture(), r)
    assert (
        len(f) == 1 and f[0].source == "model" and not ClauseAssessment(findings=f).contradictions
    )
    assert not requirement_findings(
        "Find artists over 30.", "SELECT name FROM artists WHERE age>30", fixture(), r
    )
    assert not requirement_findings("Find artists.", "SELECT name FROM artists", fixture(), r)


@pytest.mark.parametrize("relation", ["artists", "renamed_people"])
@pytest.mark.parametrize("operator,predicate", [("eq", "IS NULL"), ("neq", "IS NOT NULL")])
def test_null_equivalent_conditions_do_not_flag(relation, operator, predicate):
    from agentic_text2sql.layer4_validation.semantic_requirements import (
        RequiredFilter,
        requirement_findings,
    )

    cat = fixture().model_copy(
        update={"tables": (fixture().tables[0].model_copy(update={"name": relation}),)}
    )
    r = Requirements(
        filters=[
            RequiredFilter(
                table=relation,
                column="age",
                operator=operator,
                value="null",
                span="null age" if operator == "eq" else "non-null age",
            )
        ]
    )
    question = "Find people with " + ("null age." if operator == "eq" else "non-null age.")
    assert not requirement_findings(
        question, f"SELECT age FROM {relation} WHERE age {predicate}", cat, r
    )
    assert len(requirement_findings(question, f"SELECT age FROM {relation}", cat, r)) == 1


def test_literal_null_is_not_sql_null_and_wrong_null_test_is_flagged():
    from agentic_text2sql.layer4_validation.semantic_requirements import (
        RequiredFilter,
        requirement_findings,
    )

    r = Requirements(
        filters=[
            RequiredFilter(
                table="artists", column="name", operator="eq", value="null", span="'null'"
            )
        ]
    )
    question = "Find artists named 'null'."
    assert not requirement_findings(
        question, "SELECT name FROM artists WHERE name='null'", fixture(), r
    )
    assert requirement_findings(
        question, "SELECT name FROM artists WHERE name IS NULL", fixture(), r
    )


@pytest.mark.parametrize("predicate", ["age>30", "30<age", "NOT(age<=30)", "age>30.0", "(age>30)"])
def test_equivalent_numeric_comparisons_do_not_create_alarms(predicate):
    import sqlite3

    from agentic_text2sql.layer4_validation.semantic_requirements import (
        RequiredFilter,
        requirement_findings,
    )

    cat = fixture()
    table = cat.tables[0]
    cat = cat.model_copy(
        update={
            "tables": (
                table.model_copy(
                    update={
                        "columns": tuple(
                            c.model_copy(update={"data_type": "INTEGER"}) if c.name == "age" else c
                            for c in table.columns
                        )
                    }
                ),
            )
        }
    )
    r = Requirements(
        filters=[
            RequiredFilter(table="artists", column="age", operator="gt", value="30", span="over 30")
        ]
    )
    sql = f"SELECT age FROM artists WHERE {predicate}"
    with sqlite3.connect(":memory:") as db:
        db.executescript(
            "CREATE TABLE artists(age INTEGER);INSERT INTO artists VALUES(NULL),(29),(30),(31);"
        )
        assert db.execute(sql).fetchall() == [(31,)]
    assert not requirement_findings("Find artists over 30.", sql, cat, r)
    assert requirement_findings(
        "Find artists over 30.", "SELECT age FROM artists WHERE age>=30", cat, r
    )
