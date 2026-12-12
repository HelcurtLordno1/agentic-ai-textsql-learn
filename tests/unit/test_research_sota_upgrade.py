"""Deterministic tests for SOTA upgrades: FTS5 index, ontology/Steiner, EXPLAIN, pairwise, eval."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from agentic_text2sql.adapters.llm.ollama_provider import OllamaProvider
from agentic_text2sql.adapters.mysql import MySQLClient, MySQLRows, MySQLTarget
from agentic_text2sql.contracts.catalog import (
    CatalogSnapshot,
    ColumnInfo,
    ForeignKeyInfo,
    TableInfo,
)
from agentic_text2sql.contracts.sql import DirectStatus
from agentic_text2sql.contracts.validation import ResultPreview
from agentic_text2sql.layer2_grounding.value_index import (
    CellValueIndex,
    ValueHit,
    build_sqlite_value_index,
)
from agentic_text2sql.layer2_grounding.warehouse_cards import (
    find_missing_concept_tables,
    render_table_directory_cards,
)
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_ontology import (
    build_domain_clusters,
    render_cluster_overview,
    render_view_grain_cards,
    steiner_join_subgraph,
)
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship
from agentic_text2sql.layer3_generation.candidate_ensemble import (
    DIVERSE_GENERATION_STRATEGIES,
    extract_sql_candidate,
    parse_exploration_response,
    parse_pairwise_winner,
)
from agentic_text2sql.layer4_validation.explain_guard import (
    check_mysql_explain,
    check_sqlite_explain,
)
from agentic_text2sql.layer4_validation.mysql_policy import MySQLSafetyPolicy
from agentic_text2sql.layer6_application.db_prober import (
    discover_bridge_tables_via_overlap,
    probe_mysql_join_overlaps,
    probe_mysql_literals,
    probe_sqlite_literals,
)
from agentic_text2sql.layer6_application.warehouse_agentic import WarehouseAgenticService
from agentic_text2sql.settings import Settings
from agentic_text2sql.workflow.budgets import RequestBudget, request_scope
from agentic_text2sql_eval.mysql_results import compare_diagnostics, result_digest, result_outcome


def test_fts5_value_index_retrieves_literals_and_skips_private_and_nulls(tmp_path: Path) -> None:
    db_path = tmp_path / "dw_sample.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE departments(dept_id INT PRIMARY KEY, dept_name TEXT, user_password TEXT)"
        )
        conn.execute(
            "CREATE TABLE moira_lists(list_id INT PRIMARY KEY, list_name TEXT, owner_type TEXT)"
        )
        conn.executemany(
            "INSERT INTO departments VALUES (?, ?, ?)",
            [
                (1, "Political Science", "supersecret123"),
                (2, "Computer Science", "secret456"),
                (3, "(NULL)", "secret789"),
            ],
        )
        conn.executemany(
            "INSERT INTO moira_lists VALUES (?, ?, ?)",
            [(10, "ocean-apple", "LIST"), (11, "robotics-club", "USER")],
        )

    catalog = CatalogSnapshot(
        db_id="dw_sample",
        dialect="sqlite",
        catalog_hash="fts-test-hash",
        tables=(
            TableInfo(
                name="departments",
                columns=(
                    ColumnInfo(name="dept_id", data_type="INT", primary_key_position=1),
                    ColumnInfo(name="dept_name", data_type="TEXT"),
                    ColumnInfo(name="user_password", data_type="TEXT"),
                ),
            ),
            TableInfo(
                name="moira_lists",
                columns=(
                    ColumnInfo(name="list_id", data_type="INT", primary_key_position=1),
                    ColumnInfo(name="list_name", data_type="TEXT"),
                    ColumnInfo(name="owner_type", data_type="TEXT"),
                ),
            ),
        ),
    )
    idx_path = tmp_path / "values.fts.sqlite"
    stats = build_sqlite_value_index(db_path, catalog, idx_path)
    assert stats["values"] >= 4

    index = CellValueIndex(idx_path, catalog)
    ps_hits = index.search("For Political Science courses, count total units")
    assert any(h.table == "departments" and h.value == "Political Science" for h in ps_hits)

    moira_hits = index.search("For the 'ocean-apple' mailing list, find the owner")
    assert any(h.table == "moira_lists" and h.value == "ocean-apple" for h in moira_hits)

    # Private passwords and (NULL) must never be indexed or returned.
    assert not index.search("Find supersecret123 in departments")
    assert not any(h.value == "(NULL)" for h in index.search("Find NULL departments"))

    # Stale catalog hash must fail closed.
    wrong = catalog.model_copy(update={"catalog_hash": "other-hash"})
    with pytest.raises(ValueError, match="different catalog"):
        CellValueIndex(idx_path, wrong)


def test_auto_ontology_clusters_steiner_bridge_and_view_grain_cards() -> None:
    def col(name: str, pk: int = 0) -> ColumnInfo:
        return ColumnInfo(name=name, data_type="int", primary_key_position=pk)

    catalog = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="onto-hash",
        tables=(
            TableInfo(name="fclt_building", columns=(col("BUILDING_KEY", 1), col("NAME"))),
            TableInfo(name="fclt_building_hist", columns=(col("BUILDING_KEY", 1), col("NAME"))),
            TableInfo(
                name="fclt_floor",
                columns=(col("FLOOR_KEY", 1), col("BUILDING_KEY")),
                foreign_keys=(
                    ForeignKeyInfo(
                        from_columns=("BUILDING_KEY",),
                        target_table="fclt_building",
                        target_columns=("BUILDING_KEY",),
                    ),
                ),
            ),
            TableInfo(
                name="fclt_rooms",
                columns=(col("ROOM_KEY", 1), col("FLOOR_KEY")),
                foreign_keys=(
                    ForeignKeyInfo(
                        from_columns=("FLOOR_KEY",),
                        target_table="fclt_floor",
                        target_columns=("FLOOR_KEY",),
                    ),
                ),
            ),
            TableInfo(
                name="order_review_summary",
                kind="view",
                columns=(col("order_id"), col("average_review_score"), col("review_count")),
            ),
        ),
    )
    clusters = build_domain_clusters(catalog)
    assert any(c.name == "building_space" and "fclt_building" in c.tables for c in clusters)
    overview = render_cluster_overview(catalog, "List building rooms")
    assert "fclt_building_hist" not in overview

    plan = steiner_join_subgraph(catalog, ("fclt_building", "fclt_rooms"), "rooms per building")
    assert "fclt_floor" in plan.added_bridges
    assert len(plan.edges) == 2
    hints = plan.render_join_hints()
    assert all("[FK N:1 SAFE]" in h for h in hints)

    # Repeated target profiled edge gets explicit M:N warning tag.
    mn_edge = Relationship(
        source_table="fclt_rooms",
        target_table="fclt_building",
        pairs=(("ROOM_KEY", "BUILDING_KEY"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=False,
    )
    ev = WarehouseEvidence(
        catalog_hash="onto-hash",
        snapshot_id="s1",
        relationships=(mn_edge,),
        domains=(),
        relation_probes=1,
        value_probes=0,
        failed_probes=0,
    )
    mn_plan = steiner_join_subgraph(
        catalog.model_copy(
            update={
                "tables": tuple(t.model_copy(update={"foreign_keys": ()}) for t in catalog.tables)
            }
        ),
        ("fclt_building", "fclt_rooms"),
        evidence=ev,
    )
    assert any("M:N REPEATED TARGET" in h for h in mn_plan.render_join_hints())

    view_cards = render_view_grain_cards(catalog)
    assert "VIEW_GRAIN order_review_summary: grain=order_id" in view_cards
    assert "average_review_score" in view_cards


class _ExplainMySQLClient(MySQLClient):
    def __init__(self, explain_rows: list[list[str | None]]) -> None:
        super().__init__(MySQLTarget(Path("mysql"), "dw", "reader", "/tmp/dw.socket"))
        self.explain_rows = explain_rows

    def fetch(
        self,
        sql: str,
        *,
        timeout_seconds: float = 10,
        max_bytes: int = 2_000_000,
        preview_limit: int | None = None,
    ) -> MySQLRows:
        if sql.startswith("EXPLAIN "):
            return MySQLRows(
                columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                rows=self.explain_rows,
            )
        return MySQLRows(columns=["x"], rows=[["1"]])


def test_explain_guards_catch_runaway_cartesian_and_allow_indexed(tmp_path: Path) -> None:
    bad_client = _ExplainMySQLClient(
        [
            ["1", "SIMPLE", "big_a", "ALL", None, "20000", ""],
            ["1", "SIMPLE", "big_b", "ALL", None, "10000", "Using join buffer"],
        ]
    )
    report = check_mysql_explain(bad_client, "SELECT * FROM big_a JOIN big_b ON big_a.x = big_b.x")
    assert not report.safe
    assert report.estimated_work == 200_000_000
    assert report.warning and "EXPLAIN predicts a runaway join" in report.warning

    good_client = _ExplainMySQLClient(
        [
            ["1", "SIMPLE", "big_a", "ALL", None, "20000", ""],
            ["1", "SIMPLE", "big_b", "ref", "idx_x", "2", ""],
        ]
    )
    assert check_mysql_explain(
        good_client, "SELECT * FROM big_a JOIN big_b ON big_a.x = big_b.x"
    ).safe

    db_path = tmp_path / "eqp.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE t1(id INT PRIMARY KEY, v INT)")
    assert check_sqlite_explain(db_path, "SELECT * FROM t1").safe


def test_ollama_intra_case_keep_alive_and_explicit_unload() -> None:
    requests_seen: list[tuple[str, dict[str, object]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests_seen.append((request.url.path, body))
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        return httpx.Response(200, json={"message": {"content": "```sql\nSELECT 1\n```"}})

    client = httpx.Client(transport=httpx.MockTransport(respond), base_url="http://test")
    provider = OllamaProvider(
        Settings(TEXT2SQL_OLLAMA_NUM_GPU=0, TEXT2SQL_GUARDED_RUN=True), client=client
    )
    budget = RequestBudget(max_requests=4, deadline_seconds=60, allow_extended=True)
    with request_scope(budget, "draft", 512):
        provider.generate_sql_text(prompt="q", think=False, keep_alive="5m")
    provider.unload_model()

    assert requests_seen[0][0] == "/api/chat"
    assert requests_seen[0][1]["keep_alive"] == "5m"
    assert requests_seen[1][0] == "/api/generate"
    assert requests_seen[1][1]["keep_alive"] == 0


class _PairwiseProvider:
    def __init__(self, responses: list[str]) -> None:
        self._iter = iter(responses)
        self.keep_alives: list[object] = []
        self.unloaded = False

    def generate_sql_text(
        self,
        *,
        prompt: str,
        model: str | None = None,
        think: bool | None = None,
        temperature: float | None = None,
        seed: int | None = None,
        keep_alive: int | str | None = None,
    ) -> str:
        self.keep_alives.append(keep_alive)
        return next(self._iter)

    def unload_model(self, *, model: str | None = None) -> None:
        self.unloaded = True


class _PairwiseMySQLClient(MySQLClient):
    def __init__(self) -> None:
        super().__init__(MySQLTarget(Path("mysql"), "dw", "reader", "/tmp/dw.socket"))

    def fetch(
        self,
        sql: str,
        *,
        timeout_seconds: float = 10,
        max_bytes: int = 2_000_000,
        preview_limit: int | None = None,
    ) -> MySQLRows:
        if sql.startswith("EXPLAIN "):
            if "CARTESIAN_TRAP" in sql:
                return MySQLRows(
                    columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                    rows=[
                        ["1", "SIMPLE", "b", "ALL", None, "20000", ""],
                        ["1", "SIMPLE", "r", "ALL", None, "10000", "Using join buffer"],
                    ],
                )
            return MySQLRows(
                columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                rows=[["1", "SIMPLE", "b", "ref", "PRIMARY", "10", ""]],
            )
        return MySQLRows(columns=["BUILDING_NAME"], rows=[["MacGregor"]])

    def preview(
        self, sql: str, *, timeout_seconds: float = 10, max_rows: int = 200
    ) -> ResultPreview:
        if "EXTRA_COL" in sql:
            return ResultPreview(columns=["BUILDING_NAME", "EXTRA_COL"], rows=[["MacGregor", "1"]])
        return ResultPreview(columns=["BUILDING_NAME"], rows=[["MacGregor"]])


def test_warehouse_agentic_steps_trace_explain_repair_pairwise_and_unload(tmp_path: Path) -> None:
    catalog = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="pw-hash-01",
        tables=(
            TableInfo(
                name="fclt_building",
                columns=(
                    ColumnInfo(name="BUILDING_KEY", data_type="int", primary_key_position=1),
                    ColumnInfo(name="BUILDING_NAME", data_type="varchar(64)"),
                ),
            ),
        ),
    )
    provider = _PairwiseProvider(
        [
            "TABLES: fclt_building\nPROBE: SELECT BUILDING_NAME FROM fclt_building LIMIT 5",
            # Candidate 0 blocked by EXPLAIN -> repaired into extra-col SQL
            "```sql\nSELECT BUILDING_NAME AS CARTESIAN_TRAP FROM fclt_building\n```",
            "```sql\nSELECT BUILDING_NAME, BUILDING_KEY AS EXTRA_COL FROM fclt_building\n```",
            # Candidate 1 produces clean exact column
            "```sql\nSELECT BUILDING_NAME FROM fclt_building\n```",
            # Pairwise judge picks B (Candidate 1)
            "WINNER: B",
        ]
    )
    trace_path = tmp_path / "dw-064" / "steps.jsonl"
    settings = Settings(
        _env_file=None,
        TEXT2SQL_AGENTIC_MODE=True,
        TEXT2SQL_AGENTIC_PROBE_ROUNDS=1,
        TEXT2SQL_AGENTIC_NUM_CANDIDATES=2,
        TEXT2SQL_AGENTIC_MAX_REQUESTS=8,
        TEXT2SQL_AGENTIC_KEEP_ALIVE="5m",
        TEXT2SQL_AGENTIC_PAIRWISE_SELECTION=True,
        TEXT2SQL_AGENTIC_USE_EXPLAIN_GUARD=True,
        TEXT2SQL_AGENTIC_STEP_TRACE_PATH=trace_path,
    )
    service = WarehouseAgenticService(
        provider,
        settings,
        _PairwiseMySQLClient(),
        catalog,
    )
    run = service.run("List building names")
    assert run.status is DirectStatus.SUCCEEDED
    assert run.preview is not None and run.preview.columns == ["BUILDING_NAME"]
    assert provider.unloaded is True
    assert all(ka == "5m" for ka in provider.keep_alives)
    assert trace_path.is_file()
    events = [json.loads(line)["event"] for line in trace_path.read_text().splitlines()]
    assert "explain_blocked" in events and "case_finished" in events
    assert (trace_path.with_name("best_so_far.json")).is_file()
    assert parse_pairwise_winner("WINNER: B") == "B"


def test_multilayer_evaluator_separates_strict_ex_from_relaxed_and_subtask_recalls() -> None:
    ref = MySQLRows(columns=["dept", "avg_price"], rows=[["CS", "12.00"], ["Bio", "8.50"]])
    # Same numbers with slightly different rounding & reversed column order
    cand = MySQLRows(columns=["avg_price", "dept"], rows=[["12.001", "CS"], ["8.5", "Bio"]])

    strict = result_outcome(result_digest(cand, ordered=False), result_digest(ref, ordered=False))
    assert strict == "mismatch"

    diag = compare_diagnostics(
        cand,
        ref,
        ordered=False,
        candidate_sql=(
            "SELECT AVG(m.price), d.name FROM materials m JOIN dept d ON m.dept_id = d.dept_id "
            "GROUP BY d.name"
        ),
        reference_sql=(
            "SELECT d.name, ROUND(AVG(m.price), 2) FROM dept d JOIN materials m "
            "ON d.dept_id = m.dept_id GROUP BY d.name"
        ),
    )
    assert diag.relaxed_match is True
    assert diag.row_f1 == 1.0
    assert diag.column_count_diff == 0
    assert diag.table_f1 == 1.0
    assert diag.join_recall == 1.0


def test_comment_stripping_preserves_literals_and_blocks_pseudo_functions() -> None:
    for _, text in DIVERSE_GENERATION_STRATEGIES:
        assert "Add brief --" not in text
        assert "NO SQL comments" in text

    raw = (
        "Plan: filter by mailing list.\n"
        "```sql\n"
        "-- Grain: department\n"
        "SELECT name FROM moira_list WHERE list_name = 'ocean--apple' -- inline note\n"
        "```"
    )
    cleaned = extract_sql_candidate(raw)
    assert cleaned == "SELECT name FROM moira_list WHERE list_name = 'ocean--apple'"

    hit = ValueHit("moira_list", "MOIRA_LIST_NAME", "ocean-apple", 1, 40.0, "ocean-apple")
    assert "VALUE_HIT" not in hit.format_note()
    assert "moira_list.MOIRA_LIST_NAME = 'ocean-apple'" in hit.format_note()

    # Block comments remain intact so MySQLSafetyPolicy still rejects them.
    with_block = extract_sql_candidate("```sql\nSELECT /*+ HINT */ 1 FROM moira_list\n```")
    assert with_block is not None and "/*" in with_block
    catalog = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="pol-hash-01",
        tables=(
            TableInfo(
                name="moira_list",
                columns=(ColumnInfo(name="list_name", data_type="varchar(64)"),),
            ),
        ),
    )
    assert not MySQLSafetyPolicy().evaluate(with_block, catalog).allowed


class _LiteralAndJoinMySQLClient(MySQLClient):
    def __init__(self) -> None:
        super().__init__(MySQLTarget(Path("mysql"), "dw", "reader", "/tmp/dw.socket"))

    def fetch(
        self,
        sql: str,
        *,
        timeout_seconds: float = 10,
        max_bytes: int = 2_000_000,
        preview_limit: int | None = None,
    ) -> MySQLRows:
        if "FROM `moira_list`" in sql and "'ocean-apple'" in sql:
            return MySQLRows(columns=["MOIRA_LIST_NAME", "cnt"], rows=[["ocean-apple", "1"]])
        if "SELECT DISTINCT `MOIRA_LIST_MEMBER_FULL_NAME` FROM `moira_list_detail`" in sql:
            return MySQLRows(
                columns=["MOIRA_LIST_MEMBER_FULL_NAME"],
                rows=[["Doe, Jane"], ["Smith, John"]],
            )
        if "SELECT DISTINCT `FULL_NAME` FROM `mit_student_directory`" in sql:
            return MySQLRows(columns=["FULL_NAME"], rows=[["Doe, Jane"], ["Lin, Alex"]])
        if "SELECT COUNT(DISTINCT `FULL_NAME`) FROM `mit_student_directory`" in sql:
            return MySQLRows(columns=["cnt"], rows=[["2"]])
        if "SELECT DISTINCT `MOIRA_LIST_MEMBER` FROM `moira_list_detail`" in sql:
            return MySQLRows(columns=["MOIRA_LIST_MEMBER"], rows=[["jdoe"], ["jsmith"]])
        if "SELECT DISTINCT `EMAIL_ADDRESS` FROM `mit_student_directory`" in sql:
            return MySQLRows(columns=["EMAIL_ADDRESS"], rows=[["jdoe@MIT.EDU"], ["alin@MIT.EDU"]])
        if "SUBSTRING_INDEX(`EMAIL_ADDRESS`, '@', 1)" in sql:
            return MySQLRows(columns=["cnt"], rows=[["2"]])
        if sql.startswith("EXPLAIN "):
            return MySQLRows(
                columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                rows=[["1", "SIMPLE", "moira_list", "ref", "PRIMARY", "1", ""]],
            )
        return MySQLRows(columns=[], rows=[])

    def preview(
        self, sql: str, *, timeout_seconds: float = 10, max_rows: int = 200
    ) -> ResultPreview:
        return ResultPreview(columns=["DEPARTMENT_NAME", "phone", "cnt"], rows=[["CS", "253", "4"]])


def test_live_literal_missing_concept_join_overlap_and_policy_repair(tmp_path: Path) -> None:
    def col(name: str, dtype: str = "varchar(64)", pk: int = 0) -> ColumnInfo:
        return ColumnInfo(name=name, data_type=dtype, primary_key_position=pk)

    catalog = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="r4-hash-01",
        tables=(
            TableInfo(
                name="moira_list",
                columns=(col("MOIRA_LIST_KEY", "varchar(64)", 1), col("MOIRA_LIST_NAME")),
            ),
            TableInfo(
                name="moira_list_detail",
                columns=(
                    col("MOIRA_LIST_KEY"),
                    col("MOIRA_LIST_MEMBER"),
                    col("MOIRA_LIST_MEMBER_FULL_NAME"),
                ),
            ),
            TableInfo(
                name="mit_student_directory",
                columns=(col("FULL_NAME"), col("EMAIL_ADDRESS"), col("DEPARTMENT")),
            ),
            TableInfo(
                name="sis_admin_department",
                columns=(
                    col("SIS_ADMIN_DEPARTMENT_CODE", "varchar(16)", 1),
                    col("SIS_ADMIN_DEPARTMENT_NAME"),
                    col("DEPARTMENT_PHONE_NUMBER"),
                ),
            ),
            TableInfo(
                name="student_department",
                columns=(col("DEPARTMENT_CODE", "varchar(16)", 1), col("DEPARTMENT_NAME")),
            ),
        ),
    )
    rel_moira = Relationship(
        source_table="moira_list_detail",
        target_table="moira_list",
        pairs=(("MOIRA_LIST_KEY", "MOIRA_LIST_KEY"),),
        evidence="observed_overlap",
        samples=50,
        matched=50,
        target_unique=True,
    )
    rel_dept = Relationship(
        source_table="student_department",
        target_table="sis_admin_department",
        pairs=(("DEPARTMENT_CODE", "SIS_ADMIN_DEPARTMENT_CODE"),),
        evidence="observed_overlap",
        samples=50,
        matched=50,
        target_unique=True,
    )
    rel_student = Relationship(
        source_table="mit_student_directory",
        target_table="student_department",
        pairs=(("DEPARTMENT", "DEPARTMENT_CODE"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=True,
    )
    ev = WarehouseEvidence(
        catalog_hash="r4-hash-01",
        snapshot_id="snap-r4",
        relationships=(rel_moira, rel_dept, rel_student),
        domains=(),
        relation_probes=3,
        value_probes=0,
        failed_probes=0,
    )
    question = (
        "For the 'ocean-apple' mailing list, find the department name, phone number, "
        "and student count."
    )
    client = _LiteralAndJoinMySQLClient()

    live = probe_mysql_literals(client, catalog, question)
    assert any(h.table == "moira_list" and h.value == "ocean-apple" for h in live)

    cards = render_table_directory_cards(
        catalog, question, evidence=ev, priority_tables=("moira_list",), token_budget=600
    )
    assert cards.startswith("moira_list(")

    missing = find_missing_concept_tables(
        catalog, {"moira_list", "moira_list_detail", "student_department"}, question, evidence=ev
    )
    assert "sis_admin_department" in missing

    join_hints = probe_mysql_join_overlaps(
        client,
        catalog,
        ("moira_list", "moira_list_detail", "mit_student_directory", "sis_admin_department"),
        (rel_moira, rel_dept, rel_student),
        value_hits=live,
    )
    detail_hints = [h for h in join_hints if "moira_list_detail." in h]
    assert len(detail_hints) == 1
    assert any(
        "SUBSTRING_INDEX(mit_student_directory.EMAIL_ADDRESS" in h
        or "MOIRA_LIST_MEMBER_FULL_NAME = mit_student_directory.FULL_NAME" in h
        for h in detail_hints
    )

    # SQLite live literal probe works too.
    sq_path = tmp_path / "lit.sqlite"
    with sqlite3.connect(sq_path) as conn:
        conn.execute("CREATE TABLE moira_list(MOIRA_LIST_KEY TEXT, MOIRA_LIST_NAME TEXT)")
        conn.execute("INSERT INTO moira_list VALUES ('k1', 'ocean-apple')")
    sq_cat = catalog.model_copy(update={"dialect": "sqlite", "tables": (catalog.tables[0],)})
    sq_hits = probe_sqlite_literals(sq_path, sq_cat, question)
    assert len(sq_hits) == 1 and sq_hits[0].value == "ocean-apple"

    # WarehouseAgenticService repairs unresolved custom function VALUE_HIT(...) instead of failing.
    provider = _PairwiseProvider(
        [
            "TABLES: moira_list, moira_list_detail, mit_student_directory, student_department",
            "```sql\nSELECT s.DEPARTMENT_NAME, a.DEPARTMENT_PHONE_NUMBER, COUNT(*) "
            "FROM moira_list m JOIN moira_list_detail d ON m.MOIRA_LIST_KEY = d.MOIRA_LIST_KEY "
            "JOIN mit_student_directory u ON d.MOIRA_LIST_MEMBER_FULL_NAME = u.FULL_NAME "
            "JOIN student_department s ON u.DEPARTMENT = s.DEPARTMENT_CODE "
            "JOIN sis_admin_department a ON s.DEPARTMENT_CODE = a.SIS_ADMIN_DEPARTMENT_CODE "
            "WHERE m.MOIRA_LIST_NAME = VALUE_HIT('ocean-apple') "
            "GROUP BY s.DEPARTMENT_NAME, a.DEPARTMENT_PHONE_NUMBER\n```",
            "```sql\nSELECT s.DEPARTMENT_NAME, a.DEPARTMENT_PHONE_NUMBER, COUNT(*) "
            "FROM moira_list m JOIN moira_list_detail d ON m.MOIRA_LIST_KEY = d.MOIRA_LIST_KEY "
            "JOIN mit_student_directory u ON d.MOIRA_LIST_MEMBER_FULL_NAME = u.FULL_NAME "
            "JOIN student_department s ON u.DEPARTMENT = s.DEPARTMENT_CODE "
            "JOIN sis_admin_department a ON s.DEPARTMENT_CODE = a.SIS_ADMIN_DEPARTMENT_CODE "
            "WHERE m.MOIRA_LIST_NAME = 'ocean-apple' "
            "GROUP BY s.DEPARTMENT_NAME, a.DEPARTMENT_PHONE_NUMBER\n```",
        ]
    )
    settings = Settings(
        _env_file=None,
        TEXT2SQL_AGENTIC_MODE=True,
        TEXT2SQL_AGENTIC_PROBE_ROUNDS=2,
        TEXT2SQL_AGENTIC_NUM_CANDIDATES=1,
        TEXT2SQL_AGENTIC_MAX_REQUESTS=6,
    )
    run = WarehouseAgenticService(provider, settings, client, catalog, evidence=ev).run(question)
    assert run.status is DirectStatus.SUCCEEDED
    assert run.sql is not None and "VALUE_HIT" not in run.sql
    assert "'ocean-apple'" in run.sql


def test_plural_stemming_focused_budget_cap_and_disconnected_steiner_components() -> None:
    def col(name: str, dtype: str = "varchar(64)", pk: int = 0) -> ColumnInfo:
        return ColumnInfo(name=name, data_type=dtype, primary_key_position=pk)

    catalog = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="r5-hash-01",
        tables=(
            TableInfo(
                name="moira_list_detail",
                columns=(col("MOIRA_LIST_KEY"), col("MOIRA_LIST_MEMBER")),
            ),
            TableInfo(
                name="mit_student_directory",
                columns=(
                    col("FIRST_NAME"),
                    col("EMAIL_ADDRESS"),
                    col("DEPARTMENT"),
                    col("STUDENT_YEAR"),
                ),
            ),
            TableInfo(
                name="sis_admin_department",
                columns=(
                    col("SIS_ADMIN_DEPARTMENT_CODE", "varchar(16)", 1),
                    col("DEPARTMENT_PHONE_NUMBER"),
                ),
            ),
            TableInfo(
                name="subject_offered",
                columns=(col("SUBJECT_KEY", "varchar(16)", 1), col("NUM_ENROLLED_STUDENTS")),
            ),
        ),
    )
    rel_dept = Relationship(
        source_table="mit_student_directory",
        target_table="sis_admin_department",
        pairs=(("DEPARTMENT", "SIS_ADMIN_DEPARTMENT_CODE"),),
        evidence="observed_overlap",
        samples=50,
        matched=38,
        target_unique=True,
    )
    ev = WarehouseEvidence(
        catalog_hash="r5-hash-01",
        snapshot_id="snap-r5",
        relationships=(rel_dept,),
        domains=(),
        relation_probes=1,
        value_probes=0,
        failed_probes=0,
    )
    # Plural "students" is covered by mit_student_directory; must NOT pull subject_offered.
    missing = find_missing_concept_tables(
        catalog,
        {"moira_list_detail", "mit_student_directory", "sis_admin_department"},
        "Find department phone number and count of students in mailing list",
        evidence=ev,
    )
    assert "subject_offered" not in missing

    # Even when terminal 0 (moira_list_detail) is disconnected, the other two still link up.
    plan = steiner_join_subgraph(
        catalog,
        ("moira_list_detail", "mit_student_directory", "sis_admin_department"),
        evidence=ev,
    )
    assert len(plan.edges) == 1
    assert plan.edges[0].target_table == "sis_admin_department"

    # Focused schema pins columns from VERIFIED VALUE JOIN hints and respects token_budget.
    from agentic_text2sql.layer2_grounding.context_packer import estimate_tokens
    from agentic_text2sql.layer2_grounding.warehouse_cards import render_focused_warehouse_schema

    huge_notes = (
        "[VERIFIED VALUE JOIN 36/40] "
        "LOWER(SUBSTRING_INDEX(mit_student_directory.EMAIL_ADDRESS, '@', 1)) = "
        "LOWER(moira_list_detail.MOIRA_LIST_MEMBER)",
        "SAMPLE x: " + ("longvalue " * 250),
    )
    _, focused = render_focused_warehouse_schema(
        catalog,
        ("moira_list_detail", "mit_student_directory", "sis_admin_department"),
        "count students and phone",
        evidence=ev,
        probed_notes=huge_notes,
        token_budget=600,
    )
    assert "EMAIL_ADDRESS" in focused
    assert estimate_tokens(focused) <= 600


def test_multistatement_probe_split_bridge_promotion_and_compound_attribute() -> None:
    plan = parse_exploration_response(
        "TABLES: moira_list, mit_student_directory\n"
        "PROBE: SELECT * FROM moira_list WHERE MOIRA_LIST_NAME = 'a;b' LIMIT 5; "
        "SELECT * FROM moira_list_detail LIMIT 5"
    )
    assert len(plan.probes) == 2
    assert "'a;b'" in plan.probes[0]
    assert "moira_list_detail" in plan.tables

    def col(name: str, dtype: str = "varchar(64)", pk: int = 0) -> ColumnInfo:
        return ColumnInfo(name=name, data_type=dtype, primary_key_position=pk)

    catalog = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="r6-hash-01",
        tables=(
            TableInfo(
                name="moira_list",
                columns=(col("MOIRA_LIST_KEY", "varchar(64)", 1), col("MOIRA_LIST_NAME")),
            ),
            TableInfo(
                name="moira_list_detail",
                columns=(
                    col("MOIRA_LIST_KEY"),
                    col("MOIRA_LIST_MEMBER"),
                    col("MOIRA_LIST_MEMBER_FULL_NAME"),
                ),
            ),
            TableInfo(
                name="mit_student_directory",
                columns=(
                    col("FULL_NAME"),
                    col("EMAIL_ADDRESS"),
                    col("OFFICE_PHONE"),
                    col("DEPARTMENT"),
                ),
            ),
            TableInfo(
                name="student_department",
                columns=(col("DEPARTMENT_CODE", "varchar(16)", 1), col("DEPARTMENT_NAME")),
            ),
            TableInfo(
                name="sis_admin_department",
                columns=(
                    col("SIS_ADMIN_DEPARTMENT_CODE", "varchar(16)", 1),
                    col("DEPARTMENT_PHONE_NUMBER"),
                ),
            ),
        ),
    )
    rel_moira = Relationship(
        source_table="moira_list_detail",
        target_table="moira_list",
        pairs=(("MOIRA_LIST_KEY", "MOIRA_LIST_KEY"),),
        evidence="observed_overlap",
        samples=50,
        matched=50,
        target_unique=False,
    )
    rel_student = Relationship(
        source_table="mit_student_directory",
        target_table="student_department",
        pairs=(("DEPARTMENT", "DEPARTMENT_CODE"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=True,
    )
    rel_admin = Relationship(
        source_table="student_department",
        target_table="sis_admin_department",
        pairs=(("DEPARTMENT_CODE", "SIS_ADMIN_DEPARTMENT_CODE"),),
        evidence="observed_overlap",
        samples=50,
        matched=50,
        target_unique=True,
    )
    ev = WarehouseEvidence(
        catalog_hash="r6-hash-01",
        snapshot_id="snap-r6",
        relationships=(rel_moira, rel_student, rel_admin),
        domains=(),
        relation_probes=3,
        value_probes=0,
        failed_probes=0,
    )

    # Compound attribute ("department" + "phone") discovers sis_admin_department even though
    # mit_student_directory already has OFFICE_PHONE.
    missing = find_missing_concept_tables(
        catalog,
        {"moira_list", "mit_student_directory", "student_department"},
        "Provide the department name, phone number, and total students in the mailing list",
        evidence=ev,
    )
    assert "sis_admin_department" in missing

    # 1-hop bridge discovery promotes moira_list_detail when moira_list & mit_student_directory
    # are disconnected.
    client = _LiteralAndJoinMySQLClient()
    bridges, hints = discover_bridge_tables_via_overlap(
        client,
        catalog,
        ("moira_list", "mit_student_directory", "student_department"),
        (rel_student,),
        (rel_moira, rel_student, rel_admin),
    )
    assert "moira_list_detail" in bridges
    assert any("EMAIL_ADDRESS" in h for h in hints)

    # MySQL `||` in SELECT projection triggers MYSQL_PIPE_CONCAT warning.
    from agentic_text2sql.layer4_validation.execution_sanity import analyze_execution_sanity

    pipe_sql = (
        "SELECT SIS_ADMIN_DEPARTMENT_CODE, "
        "DEPARTMENT_PHONE_NUMBER || '-' || SIS_ADMIN_DEPARTMENT_CODE AS phone "
        "FROM sis_admin_department"
    )
    pipe_report = analyze_execution_sanity(
        pipe_sql,
        ResultPreview(columns=["SIS_ADMIN_DEPARTMENT_CODE", "phone"], rows=[["6", "1"]]),
        catalog,
        dialect="mysql",
    )
    assert any(f.code == "MYSQL_PIPE_CONCAT" for f in pipe_report.findings)
