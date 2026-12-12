from pathlib import Path

import pytest

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLRows, MySQLTarget
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, IndexInfo, TableInfo
from agentic_text2sql.contracts.sql import DirectStatus
from agentic_text2sql.contracts.validation import ResultPreview
from agentic_text2sql.layer2_grounding.warehouse_context import WarehouseContext
from agentic_text2sql.layer2_grounding.warehouse_evidence import (
    DomainTerm,
    ValueDomain,
    WarehouseEvidence,
    _alias_candidates,
    profile_warehouse,
)
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship
from agentic_text2sql.layer6_application.warehouse_service import (
    WarehouseAnswer,
    WarehouseQueryService,
    evidence_prompt,
)
from agentic_text2sql.settings import Settings


def shop_catalog():
    def table(name, columns, index=()):
        return TableInfo(
            name=name,
            columns=tuple(ColumnInfo(name=x, data_type="varchar(24)") for x in columns),
            indexes=(IndexInfo(name="lookup", unique=False, columns=index),) if index else (),
        )

    return CatalogSnapshot(
        db_id="factory",
        dialect="mysql",
        catalog_hash="source-fixture",
        tables=(
            table("devices", ("device_id", "runtime_hours"), ("device_id",)),
            table("inspections", ("device_id", "quality_status", "status_name")),
            table("archive_grid", ("metric", "site")),
        ),
    )


def fixture_evidence():
    c = shop_catalog()
    return WarehouseEvidence(
        catalog_hash=c.catalog_hash,
        snapshot_id="fixture-v1",
        relationships=(),
        domains=(
            ValueDomain(
                table="inspections", column="quality_status", values=("pass quality", "failed")
            ),
        ),
        dictionary=(
            DomainTerm(
                phrase=" uptime ",
                table="devices",
                column="runtime_hours",
                definition="Runtime in hours",
                source="factory data dictionary",
            ),
        ),
        relation_probes=0,
        value_probes=1,
        failed_probes=0,
    )


def test_metadata_is_matched_by_phrase_and_bound_to_the_snapshot():
    c = shop_catalog()
    b = fixture_evidence()
    with pytest.raises(ValueError, match="different catalog or snapshot"):
        WarehouseContext(c, b, "fixture-v2")
    grounder = WarehouseContext(c, b, b.snapshot_id)
    context, prompt = evidence_prompt(
        grounder,
        "What is uptime for inspections that pass quality?",
        1400,
    )
    assert {"data_value", "owner_dictionary"} <= {e.kind for e in context.evidence}
    assert "factory data dictionary" not in prompt
    assert "Runtime in hours" in prompt and "failed" not in prompt
    assert '"other_tables"' in prompt
    assert (
        "pass quality" not in grounder.ground("Show unpassed quality inspections").rendered_context
    )


def test_path_ranking_favors_requested_entity_relationship_and_keeps_key_operands():
    catalog = shop_catalog()
    direct = Relationship(
        source_table="inspections",
        target_table="devices",
        pairs=(("device_id", "device_id"),),
        evidence="observed_overlap",
        samples=128,
        matched=120,
        target_unique=False,
    )
    distractor = Relationship(
        source_table="devices",
        target_table="archive_grid",
        pairs=(("device_id", "site"),),
        evidence="profiled_candidate",
        samples=128,
        matched=128,
        target_unique=True,
    )
    bundle = fixture_evidence().model_copy(
        update={"relationships": (distractor, direct), "relation_probes": 2}
    )
    grounder = WarehouseContext(
        catalog, bundle, bundle.snapshot_id, wide=True, recall=True, bound=True, rank_paths=True
    )
    question = "Show device runtime hours and inspections quality status"
    assert grounder.rank_relationships(question)[0] == direct
    base = grounder.ground(question)
    expanded = grounder.add_ranked_paths(base, question, spare_tokens=170)
    assert direct.text() not in base.joins
    assert direct.text() in expanded.joins
    assert set(base.selected_tables) <= set(expanded.selected_tables)
    assert set(base.selected_columns) <= set(expanded.selected_columns)
    assert set(base.joins) <= set(expanded.joins)
    context, prompt = evidence_prompt(grounder, question, 2800, sql_text=True)
    assert direct.text() in context.joins
    assert {"inspections.device_id", "devices.device_id"} <= set(context.selected_columns)
    assert "target repeats" in prompt


class ProbeClient(MySQLClient):
    def __init__(self):
        super().__init__(MySQLTarget(Path("mysql"), "factory", "reader", "/tmp/mysql-test"))
        self.queries = []

    def fetch(self, sql, **kwargs):
        self.queries.append(sql)
        if "HAVING" in sql:
            return MySQLRows([], [])
        if "UNION DISTINCT" in sql:
            return MySQLRows([], [["120", "119"]])
        return MySQLRows([], [["pass", "10"], ["fail", "3"]])


def test_profiling_checks_unique_target_and_two_key_slices_before_admission():
    client = ProbeClient()
    c = shop_catalog()
    b = profile_warehouse(client, c, "fixture-v1")
    assert len(b.relationships) == 1
    edge = b.relationships[0]
    assert edge.source_table == "inspections" and edge.target_table == "devices"
    assert (edge.samples, edge.matched) == (120, 119)
    assert "ORDER BY k DESC" in client.queries[1]
    assert b.domains[0].column == "quality_status"
    assert not any("status_name" in query for query in client.queries)


@pytest.mark.parametrize("matched, admitted", [(119, True), (35, False)])
def test_repeat_target_overlap_uses_membership_and_has_no_fk_closure(matched, admitted):
    class RepeatedTargetClient(ProbeClient):
        def fetch(self, sql, **kwargs):
            if "HAVING" in sql:
                return MySQLRows([], [["1"]])
            if "SUM(EXISTS(" in sql:
                self.queries.append(sql)
                return MySQLRows([], [["120", str(matched)]])
            return super().fetch(sql, **kwargs)

    client = RepeatedTargetClient()
    c = shop_catalog()
    default = profile_warehouse(client, c, "fixture-v1", value_budget=0)
    assert not default.relationships
    evidence = profile_warehouse(
        client, c, "fixture-v1", value_budget=0, observe_repeated_targets=True
    )
    assert all(edge.target_unique is False for edge in evidence.relationships)
    assert bool(evidence.relationships) is admitted
    if admitted:
        context = WarehouseContext(c, evidence, "fixture-v1", wide=True, recall=True)
        assert not context.grounder.adjacent["devices"]
        base, _ = evidence_prompt(context, "Count devices and inspections", 2800, sql_text=True)
        assert "Sampled overlap (repeated target, verify grain)" in base.rendered_context
        assert any(item.kind == "repeat_target_overlap" for item in base.evidence)


def test_indexed_prefixed_key_aliases_are_proposed_without_generic_key_collisions():
    tables = tuple(
        TableInfo(
            name=table,
            columns=(ColumnInfo(name=column, data_type=dtype),),
            indexes=(IndexInfo(name="lookup", unique=False, columns=(column,)),),
        )
        for table, column, dtype in (
            ("areas", "AREA_KEY", "varchar(24)"),
            ("space_assignment", "FACILITY_AREA_KEY", "varchar(24)"),
            ("grades", "GRADE_KEY", "varchar(24)"),
            ("scores", "AREA_KEY", "int"),
        )
    )
    catalog = shop_catalog().model_copy(update={"tables": tables})
    expected = {("areas", "space_assignment"), ("space_assignment", "areas")}
    assert {(a.table, b.table) for a, b in _alias_candidates(catalog, 8)} == expected
    assert _alias_candidates(catalog, 8) == _alias_candidates(
        catalog.model_copy(update={"tables": tuple(reversed(tables))}), 8
    )


def test_bridge_requires_distinct_roles_and_preserves_probed_operands():
    tables = tuple(
        TableInfo(
            name=table,
            columns=tuple(ColumnInfo(name=column, data_type="int") for column in cols),
        )
        for table, cols in (
            ("accounts", ("account_id", "balance")),
            ("inventory", ("storage_id", "stock")),
            ("allocation", ("account_id", "storage_id")),
        )
    )
    catalog = shop_catalog().model_copy(update={"tables": tables})
    routes = tuple(
        Relationship(
            source_table="allocation",
            target_table=target,
            pairs=((key, key),),
            evidence="profiled_candidate",
            samples=16,
            matched=16,
            target_unique=True,
        )
        for target, key in (("accounts", "account_id"), ("inventory", "storage_id"))
    )
    bundle = fixture_evidence().model_copy(
        update={"dictionary": (), "domains": (), "relationships": routes}
    )
    context = WarehouseContext(catalog, bundle, bundle.snapshot_id, wide=True, recall=True)
    assert context.bridge_for("Show balance and stock", {"accounts", "inventory"}) == routes
    assert context.bridge_for("Show balance", {"accounts", "inventory"}) is None
    result, _ = evidence_prompt(context, "Show balance and stock", 2800, sql_text=True)
    assert set(result.selected_columns) >= {
        "allocation.account_id",
        "allocation.storage_id",
        "accounts.balance",
        "inventory.stock",
    }


class Provider:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.prompts = []

    def generate_structured(self, *, prompt, **kwargs):
        self.prompts.append(prompt)
        return next(self.answers)


class Preview(MySQLClient):
    def __init__(self):
        super().__init__(MySQLTarget(Path("mysql"), "factory", "reader", "/tmp/mysql-test"))
        self.sql = []

    def preview(self, sql, **kwargs):
        self.sql.append(sql)
        return ResultPreview(columns=["metric"], rows=[["97"]])


def test_catalog_expansion_happens_once_and_against_real_catalog_only():
    catalog = shop_catalog()
    b = fixture_evidence()
    grounder = WarehouseContext(catalog, b, b.snapshot_id)
    answer = "SELECT metric FROM archive_grid"
    provider = Provider(
        WarehouseAnswer(status="need_schema", tables=["ARCHIVE_GRID"]),
        WarehouseAnswer(status="answer", sql=answer),
    )
    client = Preview()
    runtime = WarehouseQueryService(
        provider,
        Settings(),
        client,
        catalog,
        grounder,
        arm="native-evidence",
    )
    result = runtime.run("Report uptime for devices")
    assert result.status == DirectStatus.SUCCEEDED and result.sql == answer
    assert result.requests == 2 and result.requested_tables == ("archive_grid",)
    assert [a.stage for a in result.attempts] == ["draft", "expand"]
    assert "`archive_grid`" in provider.prompts[1] and client.sql == [answer]


def test_hallucinated_table_request_cannot_trigger_a_model_call_or_sql():
    catalog = shop_catalog()
    b = fixture_evidence()
    provider = Provider(WarehouseAnswer(status="need_schema", tables=["invented"]))
    client = Preview()
    result = WarehouseQueryService(
        provider,
        Settings(),
        client,
        catalog,
        WarehouseContext(catalog, b, b.snapshot_id),
        arm="native-evidence",
    ).run("Report uptime for devices")
    assert result.status == DirectStatus.CLARIFY and result.requests == 1
    assert not client.sql


def test_full_run_gate_pins_prefix_and_rejects_promoted_summary(tmp_path, monkeypatch):
    import hashlib
    import json

    from scripts import run_guarded_beaver_dw as runner

    manifest = [{"case_id": str(i), "question": f"Question {i}"} for i in range(121)]
    cohort = runner.order_evidence_cohort(manifest)
    assert {x["case_id"] for x in cohort} == {x["case_id"] for x in manifest}
    assert runner.order_evidence_cohort(list(reversed(manifest))) == cohort
    paths = {
        key: tmp_path / key.lower() for key in ("QUESTIONS", "PREDICTIONS", "DIAGNOSTIC_SCORES")
    }
    for key, path in paths.items():
        monkeypatch.setattr(runner, key, path)
    paths["QUESTIONS"].write_text(json.dumps(cohort))
    predictions = "".join(json.dumps(x) + "\n" for x in cohort[:40]).encode()
    paths["PREDICTIONS"].write_bytes(predictions)
    result = {
        "prediction_sha256": hashlib.sha256(predictions).hexdigest(),
        "cohort_manifest_sha256": "frozen-questions",
        "snapshot_id": "frozen-db",
        "arm": "native-evidence",
        "epoch_utc": runner.WAREHOUSE_EPOCH,
        "reference_self_matches": 40,
        "counts": {"match": 17},
        "results": [
            {
                "case_id": row["case_id"],
                "reference_self_match": True,
                "outcome": "match" if i < 16 else "mismatch",
            }
            for i, row in enumerate(cohort[:40])
        ],
    }
    plan = {"questions_sha256": "frozen-questions", "mysql_dump_sha256": "frozen-db"}
    paths["DIAGNOSTIC_SCORES"].write_text(json.dumps(result))
    with pytest.raises(ValueError, match="17/40"):
        runner.verify_diagnostic_gate(40, plan)
    result["results"][16]["outcome"] = "match"
    paths["DIAGNOSTIC_SCORES"].write_text(json.dumps(result))
    runner.verify_diagnostic_gate(40, plan)
    paths["PREDICTIONS"].write_bytes(predictions.replace(b"Question", b"Changed", 1))
    with pytest.raises(ValueError, match="17/40"):
        runner.verify_diagnostic_gate(40, plan)


def test_text_evidence_protocol_explores_and_passes_sql_to_native_policy():
    class TextProvider:
        def __init__(self):
            self.replies = iter(("NEED_SCHEMA: archive_grid", "SELECT metric FROM archive_grid"))

        def generate_sql_text(self, *, prompt, model=None, think=None):
            assert think is False and "one SQL code block" in prompt
            return next(self.replies)

    catalog = shop_catalog()
    bundle = fixture_evidence()
    client = Preview()
    result = WarehouseQueryService(
        TextProvider(),
        Settings(),
        client,
        catalog,
        WarehouseContext(catalog, bundle, bundle.snapshot_id),
        arm="native-evidence",
        evidence_sql_text=True,
    ).run("Report uptime for devices")
    assert result.status == DirectStatus.SUCCEEDED
    assert client.sql == ["SELECT metric FROM archive_grid"]
    assert [a.stage for a in result.attempts] == ["draft", "expand"]


def test_wide_context_adds_two_relations_and_keeps_exact_identifiers():
    catalog = shop_catalog().model_copy(
        update={
            "tables": tuple(
                TableInfo(
                    name=f"readings_{i:02d}",
                    columns=(
                        ColumnInfo(name="reading_amount", data_type="decimal"),
                        ColumnInfo(name="reading status", data_type="text"),
                    ),
                )
                for i in range(18)
            )
        }
    )
    bundle = fixture_evidence().model_copy(update={"dictionary": (), "domains": ()})
    narrow = WarehouseContext(catalog, bundle, bundle.snapshot_id)
    wide = WarehouseContext(catalog, bundle, bundle.snapshot_id, wide=True)
    question = "Show reading amount and reading status"
    original, _ = evidence_prompt(narrow, question, 2800, sql_text=True)
    expanded, prompt = evidence_prompt(wide, question, 2800, sql_text=True)
    assert len(original.selected_tables) == 14
    assert len(expanded.selected_tables) == 16
    assert set(original.selected_tables) < set(expanded.selected_tables)
    assert "readings_00(reading_amount,`reading status`)" in prompt
    assert "readings_00.reading status" in expanded.selected_columns


def test_wide_schema_request_retains_advertised_names_in_mixed_request():
    catalog = shop_catalog()
    bundle = fixture_evidence()
    scope = WarehouseContext(catalog, bundle, bundle.snapshot_id, wide=True)
    question = "Summarize uptime"
    context = scope.ground(question)
    advertised = scope.directory(context, question)
    assert "archive_grid" in advertised
    assert scope.expand(context, ["ARCHIVE_GRID", "imagined"], question) == ("archive_grid",)
    assert scope.expand(context, ["imagined"], question) == ()


def test_recall_keeps_wide_columns_and_preserves_canonical_names():
    catalog = shop_catalog().model_copy(
        update={
            "tables": tuple(
                TableInfo(
                    name=f"meter_{i:02d}",
                    columns=tuple(
                        ColumnInfo(name=column, data_type="decimal")
                        for column in ("meter amount", *(f"reading_{j}" for j in range(9)))
                    ),
                )
                for i in range(18)
            )
        }
    )
    bundle = fixture_evidence().model_copy(update={"dictionary": (), "domains": ()})
    question = "Show meter amount and readings"
    wide = WarehouseContext(catalog, bundle, bundle.snapshot_id, wide=True)
    recall = WarehouseContext(catalog, bundle, bundle.snapshot_id, wide=True, recall=True)
    base, _ = evidence_prompt(wide, question, 2800, sql_text=True)
    actual, prompt = evidence_prompt(recall, question, 2800, sql_text=True)
    assert len(base.selected_tables) == 16 and len(actual.selected_tables) == 18
    assert set(base.selected_tables) < set(actual.selected_tables)
    assert set(base.selected_columns) <= set(actual.selected_columns)
    assert set(base.joins) <= set(actual.joins)
    assert "`meter amount`" in prompt
