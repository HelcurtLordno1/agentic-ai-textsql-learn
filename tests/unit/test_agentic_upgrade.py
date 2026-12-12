"""Deterministic tests for agentic DB probing, anti-pollution cards, sanity checks, and voting."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from agentic_text2sql.adapters.llm.ollama_provider import OllamaProvider
from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, MySQLRows, MySQLTarget
from agentic_text2sql.contracts.catalog import (
    CatalogSnapshot,
    ColumnInfo,
    TableInfo,
)
from agentic_text2sql.contracts.sql import DirectStatus
from agentic_text2sql.contracts.validation import ErrorClass, ResultPreview
from agentic_text2sql.layer2_grounding.warehouse_cards import (
    find_bridge_tables,
    rank_catalog_tables,
    render_focused_warehouse_schema,
    render_table_directory_cards,
)
from agentic_text2sql.layer2_grounding.warehouse_context import WarehouseContext
from agentic_text2sql.layer2_grounding.warehouse_evidence import ValueDomain, WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship
from agentic_text2sql.layer3_generation.candidate_ensemble import (
    distinct_non_empty_clusters,
    make_executed_candidate,
    parse_exploration_response,
    parse_tiebreak_choice,
    select_majority_candidate,
)
from agentic_text2sql.layer4_validation.execution_sanity import analyze_execution_sanity
from agentic_text2sql.layer6_application.a1_service import A1QueryService
from agentic_text2sql.layer6_application.db_prober import run_sqlite_probe
from agentic_text2sql.layer6_application.warehouse_service import WarehouseQueryService
from agentic_text2sql.settings import Settings
from agentic_text2sql.workflow.budgets import RequestBudget, request_scope


def _dw_catalog() -> CatalogSnapshot:
    def col(name: str, dtype: str = "varchar(64)", pk: int = 0) -> ColumnInfo:
        return ColumnInfo(name=name, data_type=dtype, primary_key_position=pk)

    return CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="dw-test-hash",
        tables=(
            TableInfo(
                name="fclt_building",
                columns=(
                    col("BUILDING_KEY", "int", 1),
                    col("BUILDING_NAME"),
                    col("BUILDING_HEIGHT", "int"),
                ),
            ),
            TableInfo(
                name="fclt_building_hist",
                columns=(
                    col("BUILDING_KEY", "int", 1),
                    col("BUILDING_NAME"),
                    col("BUILDING_HEIGHT", "int"),
                ),
            ),
            TableInfo(
                name="fclt_rooms",
                columns=(
                    col("ROOM_KEY", "int", 1),
                    col("BUILDING_KEY", "int"),
                    col("AREA", "int"),
                ),
            ),
            TableInfo(
                name="moira_list_owner",
                columns=(col("MOIRA_LIST_OWNER_KEY", "int", 1), col("OWNER_TYPE")),
            ),
            TableInfo(
                name="cis_course_catalog",
                columns=(col("SUBJECT_ID", "varchar(16)", 1), col("HASS_ATTRIBUTE")),
            ),
            TableInfo(
                name="hr_org_unit",
                columns=(col("HR_ORG_UNIT_ID", "varchar(16)", 1), col("HR_ORG_UNIT_LEVEL")),
            ),
            TableInfo(
                name="iap_subject_detail",
                columns=(col("IAP_SUBJECT_SESSION_KEY", "int", 1), col("SUBJECT_ID")),
            ),
            TableInfo(
                name="subject_offered_summary",
                columns=(col("SUBJECT_SUMMARY_KEY", "int", 1), col("SUBJECT_ID")),
            ),
        ),
    )


def test_anti_pollution_blocks_leading_list_verb_and_null_domains() -> None:
    catalog = _dw_catalog()
    evidence = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id="snap-1",
        relationships=(),
        domains=(
            ValueDomain(table="moira_list_owner", column="OWNER_TYPE", values=("LIST", "USER")),
            ValueDomain(table="fclt_building", column="BUILDING_NAME", values=("(NULL)", "Lobby")),
        ),
        relation_probes=0,
        value_probes=0,
        failed_probes=0,
    )
    ctx = WarehouseContext(catalog, evidence, "snap-1")
    building_ctx = ctx.ground("List building names and their building height")
    assert "OWNER_TYPE has value 'LIST'" not in building_ctx.rendered_context
    assert "'(NULL)'" not in building_ctx.rendered_context

    mailing_ctx = ctx.ground("For the 'ocean-apple' mailing list, find moira owner type")
    assert "OWNER_TYPE has value 'LIST'" in mailing_ctx.rendered_context


def test_directory_cards_deprioritize_hist_tables_unless_requested() -> None:
    catalog = _dw_catalog()
    ranked_live = [t.name for t in rank_catalog_tables(catalog, "List building names and height")]
    assert ranked_live.index("fclt_building") < ranked_live.index("fclt_building_hist")

    ranked_hist = [
        t.name for t in rank_catalog_tables(catalog, "Historical archive of building height")
    ]
    assert ranked_hist[0] in {"fclt_building", "fclt_building_hist"}

    cards = render_table_directory_cards(
        catalog, "List building names and height", token_budget=600
    )
    assert "fclt_building(" in cards
    assert "BUILDING_HEIGHT" in cards


def test_bridge_discovery_and_focused_schema_packing() -> None:
    catalog = _dw_catalog()
    edge = Relationship(
        source_table="fclt_rooms",
        target_table="fclt_building",
        pairs=(("BUILDING_KEY", "BUILDING_KEY"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=True,
    )
    evidence = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id="snap-1",
        relationships=(edge,),
        domains=(),
        relation_probes=1,
        value_probes=0,
        failed_probes=0,
    )
    bridges = find_bridge_tables(
        catalog,
        {"fclt_rooms"},
        evidence=evidence,
    )
    assert isinstance(bridges, tuple)
    tables, rendered = render_focused_warehouse_schema(
        catalog,
        ("fclt_building", "fclt_rooms"),
        "List building names and total room area",
        evidence=evidence,
        probed_notes=("PROBE `SELECT ...` -> rows=[['Main', 100]]",),
        token_budget=900,
    )
    assert tables == ("fclt_building", "fclt_rooms")
    assert "Sampled join" in rendered
    assert "PROBE" in rendered


def test_execution_sanity_catches_empty_all_zero_bad_join_and_duplicate_count() -> None:
    catalog = _dw_catalog()
    bad_sql = (
        "SELECT c.HASS_ATTRIBUTE, "
        "COUNT(DISTINCT h.HR_ORG_UNIT_ID) AS depts, "
        "COUNT(i.IAP_SUBJECT_SESSION_KEY) AS sessions, "
        "COUNT(DISTINCT i.IAP_SUBJECT_SESSION_KEY) AS unique_subjects "
        "FROM cis_course_catalog c "
        "LEFT JOIN hr_org_unit h ON c.SUBJECT_ID = h.HR_ORG_UNIT_ID "
        "LEFT JOIN iap_subject_detail i ON i.IAP_SUBJECT_SESSION_KEY = 1 "
        "GROUP BY c.HASS_ATTRIBUTE"
    )
    preview = ResultPreview(
        columns=["HASS_ATTRIBUTE", "depts", "sessions", "unique_subjects"],
        rows=[["HA", "0", "3", "3"]],
    )
    report = analyze_execution_sanity(bad_sql, preview, catalog, dialect="mysql")
    codes = {f.code for f in report.findings}
    assert "SUSPICIOUS_ALL_ZERO_COLUMN" in codes
    assert "SUSPICIOUS_JOIN_KEY_MISMATCH" in codes
    assert "DUPLICATE_COUNT_TARGET" in codes

    empty_report = analyze_execution_sanity(
        "SELECT BUILDING_NAME FROM fclt_building",
        ResultPreview(columns=["BUILDING_NAME"], rows=[]),
        catalog,
        dialect="mysql",
    )
    assert empty_report.is_empty


def test_sqlite_probe_enforces_limit_and_read_only(tmp_path: Path) -> None:
    db_path = tmp_path / "sample.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE orders(id INT PRIMARY KEY, status TEXT)")
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?)",
            [(i, "canceled" if i % 2 == 0 else "delivered") for i in range(1, 31)],
        )
    catalog = CatalogSnapshot(
        db_id="sample",
        dialect="sqlite",
        catalog_hash="sample-hash",
        tables=(
            TableInfo(
                name="orders",
                columns=(
                    ColumnInfo(name="id", data_type="INT", primary_key_position=1),
                    ColumnInfo(name="status", data_type="TEXT"),
                ),
            ),
        ),
    )
    ok = run_sqlite_probe(db_path, catalog, "SELECT DISTINCT status FROM orders")
    assert ok.ok and {"canceled", "delivered"} == {r[0] for r in ok.rows}
    bounded = run_sqlite_probe(db_path, catalog, "SELECT id FROM orders LIMIT 100", max_rows=5)
    assert bounded.ok and len(bounded.rows) == 5
    blocked = run_sqlite_probe(db_path, catalog, "DROP TABLE orders")
    assert not blocked.ok


def test_ensemble_voting_prefers_clean_majority_cluster() -> None:
    catalog = _dw_catalog()
    clean_prev = ResultPreview(columns=["name"], rows=[["B1"], ["B2"]])
    other_prev = ResultPreview(columns=["name"], rows=[["B9"]])
    empty_prev = ResultPreview(columns=["name"], rows=[])

    c0 = make_executed_candidate(
        0,
        "SELECT BUILDING_NAME FROM fclt_building WHERE BUILDING_HEIGHT > 999",
        empty_prev,
        analyze_execution_sanity("SELECT BUILDING_NAME FROM fclt_building", empty_prev, catalog),
    )
    c1 = make_executed_candidate(
        1,
        "SELECT BUILDING_NAME FROM fclt_building",
        clean_prev,
        analyze_execution_sanity("SELECT BUILDING_NAME FROM fclt_building", clean_prev, catalog),
    )
    c2 = make_executed_candidate(
        2,
        "SELECT BUILDING_NAME FROM fclt_building ORDER BY BUILDING_KEY",
        clean_prev,
        analyze_execution_sanity(
            "SELECT BUILDING_NAME FROM fclt_building ORDER BY BUILDING_KEY", clean_prev, catalog
        ),
    )
    c3 = make_executed_candidate(
        3,
        "SELECT BUILDING_NAME FROM fclt_building WHERE BUILDING_KEY = 1",
        other_prev,
        analyze_execution_sanity("SELECT BUILDING_NAME FROM fclt_building", other_prev, catalog),
    )
    winner = select_majority_candidate([c0, c1, c2, c3])
    assert winner.index in {1, 2}
    clusters = distinct_non_empty_clusters([c0, c1, c2, c3])
    assert len(clusters) == 2
    assert parse_tiebreak_choice("CHOICE: 2", len(clusters)) == 1


class _FakeSQLTextProvider:
    def __init__(self, responses: list[str]) -> None:
        self._responses = iter(responses)
        self.calls: list[dict[str, object]] = []

    def generate_structured(self, *, prompt: str, response_model: object, model: str | None = None):
        raise AssertionError("Agentic SQL text mode should not call generate_structured")

    def generate_sql_text(
        self,
        *,
        prompt: str,
        model: str | None = None,
        think: bool | None = None,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> str:
        self.calls.append({"prompt": prompt, "temperature": temperature, "seed": seed})
        return next(self._responses)


class _FakeMySQLClient(MySQLClient):
    def __init__(self) -> None:
        super().__init__(MySQLTarget(Path("mysql"), "dw", "reader", "/tmp/dw.socket"))
        self.probes: list[str] = []
        self.previews: list[str] = []

    def fetch(
        self,
        sql: str,
        *,
        timeout_seconds: float = 10,
        max_bytes: int = 2_000_000,
        preview_limit: int | None = None,
    ) -> MySQLRows:
        self.probes.append(sql)
        return MySQLRows(columns=["BUILDING_NAME", "BUILDING_HEIGHT"], rows=[["MacGregor", "120"]])

    def preview(
        self, sql: str, *, timeout_seconds: float = 10, max_rows: int = 200
    ) -> ResultPreview:
        self.previews.append(sql)
        if "BAD_SLOW_JOIN" in sql or "fclt_building_hist" in sql:
            raise MySQLQueryError(
                "MySQL query failed (3024)", code=3024, category=ErrorClass.TIMEOUT
            )
        if "SUM(0)" in sql:
            return ResultPreview(columns=["BUILDING_NAME", "total_area"], rows=[["MacGregor", "0"]])
        return ResultPreview(columns=["BUILDING_NAME", "total_area"], rows=[["MacGregor", "450"]])


def test_warehouse_agentic_probes_repairs_timeout_and_votes() -> None:
    catalog = _dw_catalog()
    provider = _FakeSQLTextProvider(
        [
            # Probe turn
            "TABLES: fclt_building, fclt_rooms\n"
            "PROBE: SELECT BUILDING_NAME, BUILDING_HEIGHT FROM fclt_building LIMIT 5",
            # Candidate 0 hits MySQL 3024 timeout (via fclt_building_hist) -> repaired!
            "```sql\nSELECT b.BUILDING_NAME, SUM(r.AREA) AS total_area "
            "FROM fclt_building_hist b JOIN fclt_rooms r ON b.BUILDING_KEY = r.BUILDING_KEY "
            "GROUP BY b.BUILDING_NAME\n```",
            # Repair for Candidate 0 succeeds
            "```sql\nSELECT b.BUILDING_NAME, SUM(r.AREA) AS total_area "
            "FROM fclt_building b JOIN fclt_rooms r ON b.BUILDING_KEY = r.BUILDING_KEY "
            "GROUP BY b.BUILDING_NAME\n```",
            # Candidate 1 succeeds directly with identical rows
            "```sql\nSELECT b.BUILDING_NAME, SUM(r.AREA) AS total_area "
            "FROM fclt_building b INNER JOIN fclt_rooms r ON b.BUILDING_KEY = r.BUILDING_KEY "
            "GROUP BY b.BUILDING_NAME\n```",
            # Candidate 2 returns an all-zero aggregate column, repaired or outvoted
            "```sql\nSELECT b.BUILDING_NAME, SUM(0) AS total_area "
            "FROM fclt_building b GROUP BY b.BUILDING_NAME\n```",
            "```sql\nSELECT b.BUILDING_NAME, SUM(0) AS total_area "
            "FROM fclt_building b GROUP BY b.BUILDING_NAME\n```",
            # Tie-breaker picks option 1
            "CHOICE: 1",
        ]
    )
    client = _FakeMySQLClient()
    settings = Settings(
        _env_file=None,
        TEXT2SQL_AGENTIC_MODE=True,
        TEXT2SQL_AGENTIC_PROBE_ROUNDS=1,
        TEXT2SQL_AGENTIC_NUM_CANDIDATES=3,
        TEXT2SQL_AGENTIC_MAX_REQUESTS=10,
    )
    evidence = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id="snap-1",
        relationships=(),
        domains=(),
        relation_probes=0,
        value_probes=0,
        failed_probes=0,
    )
    service = WarehouseQueryService(
        provider,  # type: ignore[arg-type]
        settings,
        client,
        catalog,
        WarehouseContext(catalog, evidence, "snap-1"),
        arm="native-agentic",
    )
    run = service.run("List building names and total room area")
    assert run.status is DirectStatus.SUCCEEDED
    assert client.probes
    assert run.preview is not None and run.preview.rows == [["MacGregor", "450"]]
    assert any(a.error_class is ErrorClass.TIMEOUT for a in run.attempts)


def test_a1_agentic_sqlite_probes_and_votes(tmp_path: Path) -> None:
    db_path = tmp_path / "olist_mini.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE orders(order_id TEXT PRIMARY KEY, order_status TEXT)")
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?)",
            [("o1", "canceled"), ("o2", "canceled"), ("o3", "delivered")],
        )
    catalog = CatalogSnapshot(
        db_id="olist_mini",
        dialect="sqlite",
        catalog_hash="olist-mini-hash",
        tables=(
            TableInfo(
                name="orders",
                columns=(
                    ColumnInfo(name="order_id", data_type="TEXT", primary_key_position=1),
                    ColumnInfo(name="order_status", data_type="TEXT"),
                ),
                foreign_keys=(),
            ),
        ),
    )
    provider = _FakeSQLTextProvider(
        [
            "PROBE: SELECT DISTINCT order_status FROM orders LIMIT 10",
            # Candidate 0 returns wrong literal -> 0 rows -> repaired to 'canceled'
            "```sql\nSELECT COUNT(*) AS cnt FROM orders WHERE order_status = 'cancelled'\n```",
            "```sql\nSELECT COUNT(*) AS cnt FROM orders WHERE order_status = 'canceled'\n```",
            # Candidate 1 succeeds immediately with 2
            "```sql\nSELECT COUNT(order_id) AS cnt FROM orders "
            "WHERE order_status = 'canceled'\n```",
        ]
    )
    settings = Settings(
        _env_file=None,
        TEXT2SQL_AGENTIC_MODE=True,
        TEXT2SQL_AGENTIC_PROBE_ROUNDS=1,
        TEXT2SQL_AGENTIC_NUM_CANDIDATES=2,
        TEXT2SQL_AGENTIC_MAX_REQUESTS=8,
    )
    service = A1QueryService(provider, settings)  # type: ignore[arg-type]
    result = service.run("How many canceled orders are there?", db_path, catalog)
    assert result.status is DirectStatus.SUCCEEDED
    assert result.result_rows == [[2]]
    assert result.assessment is not None
    assert result.assessment["trace_version"] == "a1-agentic-v2"


def test_ollama_provider_supports_sampling_temperature_and_seed() -> None:
    seen: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "```sql\nSELECT 1\n```"}})

    client = httpx.Client(transport=httpx.MockTransport(respond), base_url="http://test")
    provider = OllamaProvider(
        Settings(TEXT2SQL_OLLAMA_NUM_GPU=0, TEXT2SQL_GUARDED_RUN=True), client=client
    )
    budget = RequestBudget(max_requests=4, deadline_seconds=60, allow_extended=True)
    with request_scope(budget, "draft_1", 1024):
        out = provider.generate_sql_text(prompt="test", think=False, temperature=0.35, seed=43)
    assert "SELECT 1" in out
    opts = seen[0]["options"]
    assert isinstance(opts, dict)
    assert opts["temperature"] == 0.35
    assert opts["seed"] == 43
    assert opts["num_predict"] == 1024


def test_parse_exploration_handles_insufficient_and_fenced_probes() -> None:
    assert parse_exploration_response("INSUFFICIENT_EVIDENCE.").insufficient_evidence
    parsed = parse_exploration_response(
        "TABLES: fclt_building, `fclt_rooms`\n```sql\nSELECT * FROM fclt_building LIMIT 2;\n```"
    )
    assert parsed.tables == ("fclt_building", "fclt_rooms")
    assert parsed.probes == ("SELECT * FROM fclt_building LIMIT 2",)
    with pytest.raises(ValueError):
        RequestBudget(max_requests=4, deadline_seconds=60, allow_extended=False)
