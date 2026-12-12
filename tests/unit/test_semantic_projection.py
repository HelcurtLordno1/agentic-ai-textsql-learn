from __future__ import annotations

import ast
import inspect
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlglot import exp

from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.layer4_validation import semantic_projection
from agentic_text2sql.layer4_validation.parser import parse_one
from agentic_text2sql.layer4_validation.semantic_projection import (
    ProjectionInput,
    review_projection,
)


def catalog(relation: str = "inventors", name: str = "DisplayName") -> CatalogSnapshot:
    return CatalogSnapshot(
        db_id="synthetic",
        catalog_hash="synthetic-projection-v1",
        tables=(
            TableInfo(
                name=relation,
                columns=tuple(
                    ColumnInfo(name=value, data_type="TEXT") for value in ("id", name, "age")
                ),
            ),
        ),
    )


@pytest.mark.parametrize("relation", ["inventors", "craftspeople", "arbitrary_renamed_records"])
@pytest.mark.parametrize(
    "column,phrase", [("DisplayName", "display name"), ("display_name", "display names")]
)
@pytest.mark.parametrize("prefix", ["Find", "List", "Show", "What are"])
def test_renamed_projection_executes_and_preserves_clauses(
    relation: str, column: str, phrase: str, prefix: str
) -> None:
    cat = catalog(relation, column)
    sql = (
        f'SELECT "{column}",COUNT(*) AS n FROM "{relation}" WHERE age>20 '
        f'GROUP BY "{column}" HAVING n>1 ORDER BY n DESC LIMIT 3'
    )
    result = review_projection(
        ProjectionInput(question=f"{prefix} the {phrase}.", sql=sql, catalog=cat)
    )
    assert result.contract.eligible and result.contract.planned_sql
    assert result.semantic_status == "CONTRADICTION"
    repaired = parse_one(result.contract.planned_sql)
    original = parse_one(sql)
    for key in ("from_", "joins", "where", "limit"):
        assert repaired.args.get(key) == original.args.get(key)
    with sqlite3.connect(":memory:") as db:
        db.execute(f'CREATE TABLE "{relation}" (id INT,"{column}" TEXT,age INT)')
        db.executemany(
            f'INSERT INTO "{relation}" VALUES(?,?,?)', [(1, "x", 23), (2, "x", 24), (3, "y", 12)]
        )
        assert db.execute(result.contract.planned_sql).fetchall() == [("x",)]
    assert not review_projection(
        ProjectionInput(
            question=f"{prefix} the {phrase}.", sql=result.contract.planned_sql, catalog=cat
        )
    ).contract.eligible


@pytest.mark.parametrize(
    "question,sql",
    [
        ("Return display name and age.", "SELECT DisplayName,age FROM inventors"),
        (
            "Return the display name and number of records.",
            "SELECT DisplayName,COUNT(*) FROM inventors GROUP BY DisplayName",
        ),
        ("Return display name with age.", "SELECT DisplayName,age FROM inventors"),
        ("Return display name. Also return age.", "SELECT DisplayName,age FROM inventors"),
        ("Return display name. Also age.", "SELECT DisplayName,age FROM inventors"),
        (
            "Return display name of inventors and their age.",
            "SELECT DisplayName,age FROM inventors",
        ),
        ("Return all details.", "SELECT DisplayName,age FROM inventors"),
        ("Return display name.", "SELECT DISTINCT DisplayName,age FROM inventors"),
        ("Return display name.", "SELECT DisplayName,COUNT(*) FROM inventors"),
        ("Return display name.", "SELECT DisplayName,age FROM inventors ORDER BY 2"),
        ("Return display name.", "SELECT DisplayName,age FROM inventors GROUP BY 1"),
        ("Return display name.", "SELECT DisplayName,age FROM inventors LIMIT 2 OFFSET 1"),
        ("Return display name.", "SELECT * FROM inventors"),
        ("Return display name.", "SELECT DisplayName,(SELECT 1) FROM inventors"),
        ("Return display name.", "SELECT DisplayName,ROW_NUMBER() OVER() FROM inventors"),
        (
            "Return display name.",
            "WITH x AS(SELECT * FROM inventors) SELECT DisplayName,age FROM x",
        ),
        (
            "Return display name.",
            "SELECT DisplayName,age FROM inventors UNION SELECT DisplayName,age FROM inventors",
        ),
        (
            "Return display name.",
            "SELECT x.DisplayName,y.age FROM inventors x JOIN inventors y ON x.id=y.id",
        ),
        (
            "Return display name.",
            "SELECT DisplayName,COUNT(*) AS age FROM inventors GROUP BY DisplayName ORDER BY age",
        ),
        ("Return display name.", "DROP TABLE inventors"),
        ("Return display name.", "SELECT DisplayName,age FROM inventors;SELECT 1"),
        ("Return display name.", "SELECT /* comment */ DisplayName,age FROM inventors"),
        ("Return display name.", "SELECT name,age FROM missing"),
        ("Return display name.", "SELECT"),
    ],
)
def test_correct_ambiguous_unsupported_and_unsafe_abstain(question: str, sql: str) -> None:
    assert not review_projection(
        ProjectionInput(question=question, sql=sql, catalog=catalog())
    ).contract.eligible


def test_full_catalog_owner_ambiguity_is_not_resolved_using_candidate() -> None:
    base = catalog()
    cat = base.model_copy(
        update={"tables": (*base.tables, base.tables[0].model_copy(update={"name": "others"}))}
    )
    result = review_projection(
        ProjectionInput(
            question="List display name.", sql="SELECT DisplayName,age FROM inventors", catalog=cat
        )
    )
    assert not result.contract.eligible


def test_entity_qualified_request_resolves_owner_without_candidate_guess() -> None:
    cat = CatalogSnapshot(
        db_id="synthetic",
        catalog_hash="synthetic-owners",
        tables=tuple(
            TableInfo(
                name=name,
                columns=(
                    ColumnInfo(name="name", data_type="TEXT"),
                    ColumnInfo(name="id", data_type="INT"),
                ),
            )
            for name in ("artists", "venues")
        ),
    )
    result = review_projection(
        ProjectionInput(
            question="Sort artist names by id.",
            sql="SELECT a.name,a.id FROM artists a",
            catalog=cat,
        )
    )
    assert result.contract.eligible
    assert result.bindings[0].table == "artists"


def test_unknown_and_missing_fields_keep_original() -> None:
    for question in ("List salary.", "List display name and salary."):
        assert not review_projection(
            ProjectionInput(
                question=question, sql="SELECT DisplayName,age FROM inventors", catalog=catalog()
            )
        ).contract.eligible


def test_extra_field_metadata_cannot_enter_runtime_boundary() -> None:
    for field in ("case_id", "gold_sql", "expected_rows", "correct", "error_family"):
        with pytest.raises(ValidationError):
            ProjectionInput.model_validate(
                {
                    "question": "List display name.",
                    "sql": "SELECT DisplayName,age FROM inventors",
                    "catalog": catalog(),
                    field: "forbidden",
                }
            )


def test_runtime_module_has_no_evaluator_model_or_dataset_dependencies() -> None:
    tree = ast.parse(inspect.getsource(semantic_projection))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module and node.module.startswith(
                ("__future__", "typing", "pydantic", "sqlglot", "agentic_text2sql.")
            )
        elif isinstance(node, ast.Import):
            assert all(item.name == "re" for item in node.names)
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"open", "Path", "eval", "exec"}
        for node in ast.walk(tree)
    )
    assert Path(semantic_projection.__file__).is_file()


def test_qualified_and_case_equivalent_sql() -> None:
    result = review_projection(
        ProjectionInput(
            question="List display name.",
            sql='SELECT i."DisplayName",i.age FROM inventors AS i ORDER BY i.age DESC',
            catalog=catalog(),
        )
    )
    assert result.contract.eligible and result.contract.planned_sql
    tree = parse_one(result.contract.planned_sql)
    assert isinstance(tree, exp.Select) and len(tree.selects) == 1
    assert (
        tree.args["order"]
        == parse_one('SELECT i."DisplayName",i.age FROM inventors AS i ORDER BY i.age DESC').args[
            "order"
        ]
    )
