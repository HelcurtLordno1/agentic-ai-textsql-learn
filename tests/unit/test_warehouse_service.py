import sqlite3
from pathlib import Path

import pytest

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, MySQLTarget
from agentic_text2sql.contracts.catalog import (
    CatalogSnapshot,
    ColumnInfo,
    ForeignKeyInfo,
    TableInfo,
)
from agentic_text2sql.contracts.sql import DirectStatus
from agentic_text2sql.contracts.validation import ErrorClass, ResultPreview
from agentic_text2sql.layer2_grounding.warehouse_context import WarehouseContext
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_grounding import WarehouseGrounder
from agentic_text2sql.layer2_grounding.warehouse_relations import (
    Relationship,
    RelationshipProfile,
    admitted_profile,
)
from agentic_text2sql.layer4_validation.mysql_binding import check_mysql_bindings
from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read
from agentic_text2sql.layer6_application.warehouse_service import (
    WarehouseAnswer,
    WarehousePlan,
    WarehouseQueryService,
)
from agentic_text2sql.settings import Settings


def fixture_catalog():
    def column(name, pk=0):
        return ColumnInfo(name=name, data_type="int", primary_key_position=pk)

    return CatalogSnapshot(
        db_id="factory",
        dialect="mysql",
        catalog_hash="warehouse-fixture",
        tables=(
            TableInfo(
                name="assembly",
                columns=(column("region_id", 1), column("line_id", 2), column("hours_spent")),
            ),
            TableInfo(
                name="cross_reference",
                columns=(column("a"), column("b"), column("c")),
                foreign_keys=(
                    ForeignKeyInfo(
                        from_columns=("a", "b"),
                        target_table="assembly",
                        target_columns=("region_id", "line_id"),
                    ),
                    ForeignKeyInfo(
                        from_columns=("c",), target_table="inspection", target_columns=("id",)
                    ),
                ),
            ),
            TableInfo(name="inspection", columns=(column("id", 1), column("defects"))),
        ),
    )


def test_bridge_table_and_composite_key_survive_renaming():
    c = fixture_catalog()
    context = WarehouseGrounder(
        c,
        max_tables=3,
        descriptions={
            "assembly": "production time",
            "inspection": "quality outcomes",
            "inspection.defects": "faults",
        },
    ).ground("Compare production time with quality faults")
    assert context.selected_tables == ["assembly", "cross_reference", "inspection"]
    assert {
        "cross_reference.a",
        "cross_reference.b",
        "assembly.region_id",
        "assembly.line_id",
    } <= set(context.selected_columns)
    assert len(context.joins) == 2 and any(" AND " in join for join in context.joins)
    assert context.estimated_tokens <= 1000


def test_relationship_profile_rejects_stale_or_low_support_edges():
    c = fixture_catalog()
    relationship = Relationship(
        source_table="cross_reference",
        target_table="inspection",
        pairs=(("c", "id"),),
        evidence="profiled_candidate",
        samples=100,
        matched=90,
    )
    profile = RelationshipProfile(
        catalog_hash=c.catalog_hash,
        snapshot_id="fixture",
        relationships=(relationship,),
        attempted=1,
        failed=0,
    )
    with pytest.raises(ValueError, match="insufficient evidence"):
        admitted_profile(c, profile)
    with pytest.raises(ValueError, match="different catalog"):
        admitted_profile(c, profile.model_copy(update={"catalog_hash": "old-source"}))


class ReplayProvider:
    def __init__(self, answers):
        self.answers = iter(answers)
        self.prompts = []

    def generate_structured(self, *, prompt, response_model, model=None):
        self.prompts.append(prompt)
        return next(self.answers)


class PreviewClient(MySQLClient):
    def __init__(self, outcomes):
        super().__init__(MySQLTarget(Path("mysql"), "factory", "reader", "/tmp/fixture.socket"))
        self.outcomes = iter(outcomes)
        self.queries = []

    def preview(self, sql, *, timeout_seconds=10, max_rows=200):
        self.queries.append(sql)
        result = next(self.outcomes)
        if isinstance(result, Exception):
            raise result
        return result


def make_service(responses, outcomes):
    c = fixture_catalog()
    provider = ReplayProvider(responses)
    client = PreviewClient(outcomes)
    return WarehouseQueryService(provider, Settings(), client, c, WarehouseGrounder(c)), client


def make_bound_service(responses, outcomes):
    catalog = fixture_catalog()
    provider = ReplayProvider(responses)
    client = PreviewClient(outcomes)
    evidence = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id="fixture",
        relationships=(),
        domains=(),
        relation_probes=0,
        value_probes=0,
        failed_probes=0,
    )
    context = WarehouseContext(catalog, evidence, "fixture", wide=True, recall=True, bound=True)
    service = WarehouseQueryService(
        provider, Settings(), client, catalog, context, arm="native-evidence"
    )
    return service, provider, client


def test_bound_missing_cte_output_is_reported_before_sql_and_repeated_repair_is_skipped():
    bad = "WITH totals AS (SELECT line_id FROM assembly) SELECT t.hours_spent FROM totals t"
    service, provider, client = make_bound_service([answer(bad), answer(bad)], [])
    result = service.run("List hours spent in assembly")
    assert result.error_class == ErrorClass.UNKNOWN_COLUMN
    assert result.attempts[0].missing_identifier == "t.hours_spent"
    assert "Columns in t: line_id" in provider.prompts[1]
    assert result.repair_error == "The repair repeated the same failed draft."
    assert client.queries == []


@pytest.mark.parametrize(
    "sql",
    [
        "WITH totals(line) AS (SELECT line_id FROM assembly) SELECT t.line FROM totals t",
        "SELECT a.line_id FROM assembly a WHERE EXISTS "
        "(SELECT 1 FROM inspection i WHERE i.id = a.line_id)",
        "WITH totals AS (SELECT * FROM assembly) SELECT t.line_id FROM totals t",
    ],
)
def test_bound_valid_derived_and_correlated_columns(sql):
    assert not check_mysql_bindings(parse_mysql_read(sql), fixture_catalog())


def test_bound_checks_unknown_unqualified_columns_and_ctes_outside_from():
    sql = (
        "WITH c AS (SELECT line_id FROM assembly) "
        "SELECT c.line_id, school_name FROM assembly ORDER BY region_id"
    )
    findings = check_mysql_bindings(parse_mysql_read(sql), fixture_catalog())
    assert {item.identifier for item in findings} == {"c.line_id", "school_name"}
    assert findings[0].unknown_alias


def test_bound_gives_explicit_dialect_feedback_before_native_preview():
    draft = "SELECT a.line_id FROM assembly a FULL OUTER JOIN inspection i ON a.line_id = i.id"
    service, provider, client = make_bound_service([answer(draft), answer(draft)], [])
    result = service.run("List assembly lines and inspection IDs")
    assert result.error_class == ErrorClass.DIALECT_ERROR
    assert "right-only rows with UNION ALL" in provider.prompts[1]
    assert not client.queries


def test_bound_compiles_explicit_single_grain_and_aggregates_the_right_rows():
    draft = "SELECT region_id, SUM(hours_spent) FROM assembly GROUP BY region_id, line_id"
    service, _, client = make_bound_service(
        [answer(draft)], [ResultPreview(columns=["region_id", "total"], rows=[["1", "5"]])]
    )
    result = service.run("Show total hours spent in assembly with exactly one row per region id.")
    assert result.status is DirectStatus.SUCCEEDED and len(client.queries) == 1
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE assembly(region_id INT, line_id INT, hours_spent INT)")
        db.executemany("INSERT INTO assembly VALUES (?, ?, ?)", [(1, 1, 2), (1, 2, 3), (2, 1, 9)])
        assert sorted(db.execute(draft).fetchall()) == [(1, 2), (1, 3), (2, 9)]
        assert sorted(db.execute(client.queries[0]).fetchall()) == [(1, 5), (2, 9)]


def test_bound_soft_grain_repair_retains_runnable_sql_when_model_repeats_draft():
    draft = "SELECT region_id, SUM(hours_spent) FROM assembly GROUP BY region_id, line_id"
    service, provider, client = make_bound_service(
        [answer(draft), answer(draft)],
        [ResultPreview(columns=["region_id", "total"], rows=[["1", "2"]])],
    )
    result = service.run("Show total hours spent for each region id.")
    assert result.status is DirectStatus.SUCCEEDED and result.sql == draft
    assert "Grouping also by line_id" in provider.prompts[1]
    assert len(client.queries) == 1


def answer(sql, outputs=None):
    return WarehouseAnswer(
        status="answer",
        sql=sql,
        plan=WarehousePlan(
            row_grain="one row per assembly",
            sources=["assembly"],
            outputs=outputs or ["hours"],
            metrics=[],
            join_keys=[],
            filters=[],
        ),
    )


def test_presentation_intent_and_native_failure_get_one_repair():
    draft = "SELECT hours FROM assembly"
    repaired = "SELECT hours_spent FROM assembly ORDER BY hours_spent"
    service, client = make_service(
        [answer(draft), answer(repaired)],
        [
            MySQLQueryError(
                "MySQL query failed (1054)", code=1054, category=ErrorClass.UNKNOWN_COLUMN
            ),
            ResultPreview(columns=["hours_spent"], rows=[[2], [7]]),
        ],
    )
    result = service.run("Show hours spent in assembly and create a separate entry for each row.")
    assert result.status == DirectStatus.SUCCEEDED and result.sql == repaired
    assert client.queries == [draft, repaired]
    assert result.requests == 2 and result.attempts[0].mysql_code == 1054
    assert "Correct the mechanical error once" in result.prompts["repair"].rendered_prompt


def test_declared_projection_mismatch_never_runs_sql():
    service, client = make_service(
        [answer("SELECT a.* FROM assembly a"), answer("SELECT hours_spent, line_id FROM assembly")],
        [],
    )
    result = service.run("Show hours spent in assembly")
    assert result.error_class == ErrorClass.RESULT_SHAPE_MISMATCH
    assert result.sql is None and client.queries == [] and result.requests == 2


def test_abstention_and_explicit_write_never_run_sql():
    service, client = make_service([WarehouseAnswer(status="insufficient_evidence")], [])
    blocked = service.run("Please create table copy of assembly")
    assert blocked.status == DirectStatus.WRITE_BLOCKED and blocked.requests == 0
    result = service.run("Show profitability from assembly")
    assert result.status == DirectStatus.CLARIFY and result.sql is None
    assert result.error_class == ErrorClass.MISSING_EVIDENCE and client.queries == []


def test_timeout_is_preserved_without_repair():
    sql = "SELECT hours_spent FROM assembly"
    service, _ = make_service(
        [answer(sql)], [MySQLQueryError("time elapsed", category=ErrorClass.TIMEOUT)]
    )
    result = service.run("Show hours spent in assembly")
    assert result.error_class == ErrorClass.TIMEOUT and result.requests == 1


def test_partial_composite_join_is_an_advisory_signal():
    from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read
    from agentic_text2sql.layer4_validation.warehouse_grain import composite_key_warnings

    partial = "SELECT a.hours_spent FROM assembly a JOIN cross_reference x ON x.b=a.line_id"
    full = partial + " AND x.a=a.region_id"
    assert composite_key_warnings(parse_mysql_read(partial), fixture_catalog()) == [
        "PARTIAL_COMPOSITE_FK:cross_reference->assembly"
    ]
    assert composite_key_warnings(parse_mysql_read(full), fixture_catalog()) == []
