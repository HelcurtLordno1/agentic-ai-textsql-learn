from __future__ import annotations

from typing import cast

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLRows
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.layer2_grounding.value_index import ValueHit
from agentic_text2sql.layer2_grounding.warehouse_cards import adjacent_schema_tables
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship
from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read
from agentic_text2sql.layer4_validation.warehouse_intent_shadow import (
    inspect_candidate_intent,
    propose_intent_repairs,
    question_checks,
)
from agentic_text2sql.layer6_application.db_prober import resolve_mysql_named_values


def test_named_filter_distinguishes_evidence_from_a_projection_or_disjunction() -> None:
    table = TableInfo(name="product", columns=(ColumnInfo(name="label", data_type="VARCHAR"),))
    catalog = CatalogSnapshot(db_id="shop", catalog_hash="fixture1", tables=(table,))
    hit = ValueHit("product", "label", "Harbor Blue", 2, 20, "Harbor Blue")
    checks = question_checks('Show the product named "Harbor Blue".', (hit,))

    for sql, expected in (
        ("SELECT label FROM product WHERE label = 'Harbor Blue'", "observed"),
        ("SELECT label FROM product", "review"),
        ("SELECT 'Harbor Blue' AS label FROM product", "unknown"),
        ("SELECT label FROM product WHERE label = 'Harbor Blue' OR 1 = 1", "unknown"),
        ("SELECT p.label FROM product p WHERE p.label = 'Harbor Blue'", "observed"),
    ):
        result = inspect_candidate_intent(parse_mysql_read(sql), catalog, checks)
        assert [(item.kind, item.status) for item in result] == [("named_filter", expected)]

    weak = ValueHit("product", "label", "new Harbor Blue", 10, 30, "Harbor Blue")
    result = inspect_candidate_intent(
        parse_mysql_read("SELECT label FROM product"),
        catalog,
        question_checks('Show the product named "Harbor Blue".', (weak,)),
    )
    assert result[0].reason == "value_binding_unresolved"
    source = parse_mysql_read("SELECT label FROM product")
    repairs = propose_intent_repairs(source, catalog, checks)
    assert len(repairs) == 1 and repairs[0].kind == "named_filter"
    assert "WHERE `product`.`label` = 'Harbor Blue'" in repairs[0].sql
    assert source.args.get("where") is None
    assert not propose_intent_repairs(
        parse_mysql_read("SELECT label FROM product WHERE label LIKE '%Blue%'"), catalog, checks
    )


def test_entity_count_detects_directional_fanout_through_renamed_cte_key() -> None:
    catalog = CatalogSnapshot(
        db_id="training",
        catalog_hash="fixture2",
        tables=(
            TableInfo(name="roster", columns=(ColumnInfo(name="person_id", data_type="INT"),)),
            TableInfo(name="events", columns=(ColumnInfo(name="attendee_id", data_type="INT"),)),
        ),
    )
    relation = Relationship(
        source_table="roster",
        target_table="events",
        pairs=(("person_id", "attendee_id"),),
        evidence="observed_overlap",
        samples=12,
        matched=8,
        target_unique=False,
    )
    checks = question_checks("Show the number of people who attended.", ())
    prefix = "WITH r AS (SELECT DISTINCT person_id AS who FROM roster) "
    join = " FROM r JOIN events e ON e.attendee_id = r.who"
    row_count = parse_mysql_read(prefix + "SELECT COUNT(*)" + join)
    distinct_count = parse_mysql_read(prefix + "SELECT COUNT(DISTINCT r.who)" + join)
    assert inspect_candidate_intent(row_count, catalog, checks, (relation,))[0].status == "review"
    assert (
        inspect_candidate_intent(distinct_count, catalog, checks, (relation,))[0].status
        == "unknown"
    )
    unique = relation.model_copy(update={"target_unique": True})
    assert inspect_candidate_intent(row_count, catalog, checks, (unique,))[0].status == "unknown"
    assert not inspect_candidate_intent(
        row_count, catalog, question_checks("Count event rows.", ()), (relation,)
    )
    repairs = propose_intent_repairs(row_count, catalog, checks, (relation,))
    assert len(repairs) == 1 and "COUNT(DISTINCT r.who)" in repairs[0].sql
    assert "COUNT(*)" in row_count.sql(dialect="mysql")
    assert not propose_intent_repairs(row_count, catalog, checks, (unique,))
    outer = parse_mysql_read(prefix + "SELECT COUNT(*)" + join.replace(" JOIN ", " LEFT JOIN "))
    assert not propose_intent_repairs(outer, catalog, checks, (relation,))


def test_named_lookup_prioritizes_the_object_near_the_name_and_withholds_ambiguous_hits() -> None:
    class Client:
        def __init__(self) -> None:
            self.rows = [["team-harbor-blue"]]
            self.calls = 0

        def fetch(self, sql: str, *, timeout_seconds: float, max_bytes: int) -> MySQLRows:
            assert "FROM `project_team`" in sql
            assert "'%harbor%blue%'" in sql and sql.endswith("LIMIT 2")
            assert timeout_seconds == 1 and max_bytes == 4096
            self.calls += 1
            return MySQLRows(columns=["team_name"], rows=self.rows)

    catalog = CatalogSnapshot(
        db_id="fixture",
        catalog_hash="fixture3",
        tables=(
            TableInfo(
                name="project_team", columns=(ColumnInfo(name="team_name", data_type="TEXT"),)
            ),
            TableInfo(name="student", columns=(ColumnInfo(name="student_name", data_type="TEXT"),)),
        ),
    )
    question = "For the project team about Harbor Blue, show the number of students."
    checks = question_checks(question, ())
    client = Client()
    scope = {"project_team", "student"}
    sizes = dict.fromkeys(scope, 100)
    found = resolve_mysql_named_values(
        cast(MySQLClient, client), catalog, question, checks, allowed_tables=scope, table_rows=sizes
    )
    assert found.named_values[0].binding is not None
    assert client.calls == 1
    tree = parse_mysql_read(
        "SELECT COUNT(*) FROM project_team p JOIN student s ON p.team_name = s.student_name"
    )
    assert inspect_candidate_intent(tree, catalog, found)[0].reason == "grounded_literal_not_found"

    client.rows.append(["old-harbor-blue"])
    ambiguous = resolve_mysql_named_values(
        cast(MySQLClient, client), catalog, question, checks, allowed_tables=scope, table_rows=sizes
    )
    assert ambiguous.named_values[0].binding is None


def test_adjacent_schema_prefers_bridges_and_ignores_unconnected_tables() -> None:
    catalog = CatalogSnapshot(
        db_id="school",
        catalog_hash="fixture4",
        tables=tuple(
            TableInfo(name=table, columns=(ColumnInfo(name="student_id", data_type="INT"),))
            for table in ("person", "course", "enrollment", "student_club", "students_unconnected")
        ),
    )
    edges = tuple(
        Relationship(
            source_table=left,
            target_table=right,
            pairs=(("student_id", "student_id"),),
            evidence="observed_overlap",
            samples=12,
            matched=12,
        )
        for left, right in (
            ("person", "enrollment"),
            ("course", "enrollment"),
            ("person", "student_club"),
        )
    )
    evidence = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id="fixture",
        relationships=edges,
        domains=(),
        relation_probes=3,
        value_probes=0,
        failed_probes=0,
    )
    assert adjacent_schema_tables(
        catalog, "List students in clubs and their courses", ("person", "course"), evidence
    ) == ("enrollment", "student_club")
