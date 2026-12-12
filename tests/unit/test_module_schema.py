"""Hand-derived diagnostic contracts, including negatives and scope counterexamples."""

from __future__ import annotations

import json

import pytest
from sqlglot.errors import OptimizeError, ParseError

from agentic_text2sql.contracts.catalog import (
    CatalogSnapshot,
    ColumnInfo,
    ForeignKeyInfo,
    TableInfo,
)
from agentic_text2sql.contracts.retrieval import SchemaContext
from agentic_text2sql.layer3_generation.a1_prompt import build_a1_prompt, build_evidence
from agentic_text2sql_eval.module_schema import (
    SchemaItems,
    aggregate,
    context_items,
    coverage,
    prompt_items,
    reference_dependencies,
    wilson,
)


def catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        db_id="tiny",
        catalog_hash="abcdefgh",
        tables=(
            TableInfo(
                name="people",
                columns=(
                    ColumnInfo(name="id", data_type="INT", primary_key_position=1),
                    ColumnInfo(name="state", data_type="TEXT"),
                ),
            ),
            TableInfo(
                name="orders",
                columns=(
                    ColumnInfo(name="id", data_type="INT", primary_key_position=1),
                    ColumnInfo(name="person_id", data_type="INT"),
                    ColumnInfo(name="amount", data_type="INT"),
                ),
                foreign_keys=(
                    ForeignKeyInfo(
                        from_columns=("person_id",), target_table="people", target_columns=("id",)
                    ),
                ),
            ),
            TableInfo(
                name="totals",
                kind="view",
                columns=(
                    ColumnInfo(name="person_id", data_type="INT"),
                    ColumnInfo(name="total", data_type=""),
                ),
            ),
        ),
    )


@pytest.mark.parametrize(
    ("sql", "tables", "columns"),
    [
        ("SELECT state FROM people", {"people"}, {"people.state"}),
        ("SELECT x.state FROM people x", {"people"}, {"people.state"}),
        ("SELECT z.state FROM people z", {"people"}, {"people.state"}),
        ("SELECT COUNT(*) FROM orders", {"orders"}, set()),
        ("SELECT * FROM people", {"people"}, {"people.id", "people.state"}),
        ("SELECT p.* FROM people p", {"people"}, {"people.id", "people.state"}),
        ("SELECT DISTINCT state FROM people ORDER BY state", {"people"}, {"people.state"}),
        ("SELECT SUM(amount) AS total FROM orders ORDER BY total", {"orders"}, {"orders.amount"}),
        ("WITH x AS (SELECT state FROM people) SELECT state FROM x", {"people"}, {"people.state"}),
        ("SELECT x.state FROM (SELECT state FROM people) x", {"people"}, {"people.state"}),
        (
            "SELECT id FROM people WHERE id IN (SELECT person_id FROM orders)",
            {"people", "orders"},
            {"people.id", "orders.person_id"},
        ),
        (
            "SELECT p.state FROM people p WHERE EXISTS "
            "(SELECT 1 FROM orders o WHERE o.person_id=p.id)",
            {"people", "orders"},
            {"people.state", "people.id", "orders.person_id"},
        ),
        ("SELECT state FROM people UNION SELECT state FROM people", {"people"}, {"people.state"}),
        ("SELECT total FROM totals", {"totals"}, {"totals.total"}),
        ('SELECT state FROM people WHERE state="Aberdeen"', {"people"}, {"people.state"}),
        ('SELECT "state" FROM people', {"people"}, {"people.state"}),
        ("SELECT 1", set(), set()),
        (
            "SELECT o.id FROM orders o WHERE o.person_id IN (SELECT o.id FROM people o)",
            {"people", "orders"},
            {"orders.id", "orders.person_id", "people.id"},
        ),
    ],
)
def test_hand_derived_scope_dependencies(sql: str, tables: set[str], columns: set[str]) -> None:
    result = reference_dependencies(sql, catalog())
    assert result.tables == tables
    assert result.columns == columns


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT absent FROM people",
        "SELECT missing.state FROM people",
        "SELECT * FROM absent",
        "SELECT state FROM people; SELECT amount FROM orders",
        "DELETE FROM orders",
        "SELECT id FROM people JOIN orders ON people.id=orders.person_id",
    ],
)
def test_unknown_ambiguous_and_nonquery_references_fail(sql: str) -> None:
    with pytest.raises((ValueError, OptimizeError, ParseError)):
        reference_dependencies(sql, catalog())


def test_correlated_join_does_not_bind_inner_alias_in_outer_scope() -> None:
    result = reference_dependencies(
        "SELECT p.id FROM people p WHERE EXISTS (SELECT 1 FROM orders o WHERE o.person_id=p.id)",
        catalog(),
    )
    assert result.joins == {("orders.person_id", "people.id")}


def test_actual_prompt_includes_catalog_pk_fk_beyond_selected_columns() -> None:
    context = SchemaContext(
        db_id="tiny",
        catalog_hash="abcdefgh",
        selected_tables=["people", "orders"],
        selected_columns=["people.state"],
        joins=[],
        evidence=[],
    )
    evidence = build_evidence("states", catalog(), context, "")
    prompt = build_a1_prompt(evidence)
    seen = prompt_items(prompt, [e.model_dump(mode="json") for e in evidence])
    assert seen is not None
    assert {"people.id", "orders.id", "orders.person_id"} <= seen.columns
    assert seen.joins == {("orders.person_id", "people.id")}
    selected = context_items(context.model_dump())
    assert selected is not None and "orders.person_id" not in selected.columns


def test_view_without_type_and_extra_non_catalog_evidence() -> None:
    evidence = [
        {"evidence_id": "catalog:totals", "kind": "catalog", "text": 'VIEW "totals" ("total" );'},
        {"evidence_id": "domain", "kind": "domain", "text": "orders.secret is irrelevant"},
    ]
    seen = prompt_items("prefix\n" + json.dumps(evidence), evidence)
    assert seen == SchemaItems(tables=frozenset({"totals"}), columns=frozenset({"totals.total"}))


def test_missing_prompt_and_context_are_not_zero_or_perfect_scores() -> None:
    assert prompt_items(None, []) is None and context_items(None) is None
    result = aggregate([coverage(SchemaItems(), None)])
    assert result["missing"] == 1 and result["all_dependencies"]["rate"] is None


def test_prompt_mismatch_and_unsupported_formats_fail_closed() -> None:
    with pytest.raises(ValueError):
        prompt_items('prefix [{"evidence_id":"x","kind":"question","text":"x"}]', [])
    with pytest.raises(ValueError):
        prompt_items("```sql\nSELECT 1\n```", [])


def test_count_star_columns_na_and_deduplication() -> None:
    reference = SchemaItems(tables=frozenset({"orders"}))
    seen = SchemaItems(tables=frozenset(["orders", "orders"]))
    row = coverage(reference, seen)
    assert row.column_recall is None and row.all_dependencies is True
    assert aggregate([row])["column"]["applicable"] == 0


def test_alternative_sets_are_scored_separately_never_union_to_fake_success() -> None:
    first = SchemaItems(tables=frozenset({"people"}), columns=frozenset({"people.state"}))
    second = SchemaItems(tables=frozenset({"totals"}), columns=frozenset({"totals.total"}))
    partial = SchemaItems(tables=frozenset({"people"}), columns=frozenset({"totals.total"}))
    assert not any(coverage(ref, partial).all_dependencies for ref in (first, second))


def test_micro_macro_missing_denominators_and_known_wilson() -> None:
    refs = [SchemaItems(tables=frozenset({"a"})), SchemaItems(tables=frozenset({"a", "b", "c"}))]
    rows = [coverage(ref, SchemaItems(tables=frozenset({"a"}))) for ref in refs]
    result = aggregate([*rows, coverage(refs[0], None)])
    assert result["table"]["macro"] == pytest.approx(2 / 3)
    assert result["table"]["micro"] == 0.5
    assert result["N"] == 3 and result["observable"] == 2
    interval = wilson(0, 20)
    assert interval is not None and interval[1] == pytest.approx(0.161125, abs=1e-5)
    assert wilson(0, 0) is None
    with pytest.raises(ValueError):
        wilson(21, 20)
