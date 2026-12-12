"""Tests for Stage 0 Domain-First Router, Scale Profiler, Anchor Bridge, and Join Dedup."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentic_text2sql.adapters.mysql import MySQLClient, MySQLQueryError, MySQLRows, MySQLTarget
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.contracts.validation import ErrorClass, ResultPreview
from agentic_text2sql.hardware import PROFILES, ProfileName
from agentic_text2sql.layer2_grounding.domain_router import (
    TableScale,
    classify_row_scale,
    profile_mysql_table_scales,
    route_question_domains,
)
from agentic_text2sql.layer2_grounding.value_index import ValueHit
from agentic_text2sql.layer2_grounding.warehouse_cards import (
    deduplicate_mirror_table_families,
    render_focused_warehouse_schema,
    render_table_directory_cards,
)
from agentic_text2sql.layer2_grounding.warehouse_evidence import WarehouseEvidence
from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship
from agentic_text2sql.layer4_validation.execution_sanity import analyze_execution_sanity
from agentic_text2sql.layer4_validation.explain_guard import check_mysql_explain
from agentic_text2sql.layer6_application.db_prober import (
    components_connected_with_hints,
    diagnose_empty_mysql_query,
    diagnose_null_columns_mysql,
    discover_bridge_tables_via_overlap,
    probe_mysql_join_overlaps,
)
from agentic_text2sql.layer6_application.warehouse_agentic import (
    WarehouseAgenticService,
    _format_mysql_error_feedback,
)
from agentic_text2sql.settings import Settings
from scripts.ollama_gateway_proxy import bounded_idle_timeout


def _col(name: str, dtype: str = "varchar(64)", pk: int = 0) -> ColumnInfo:
    return ColumnInfo(name=name, data_type=dtype, primary_key_position=pk)


def _wide_enterprise_catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="domain-router-hash",
        tables=(
            # mailing_lists
            TableInfo(
                name="moira_list", columns=(_col("MOIRA_LIST_KEY", pk=1), _col("MOIRA_LIST_NAME"))
            ),
            TableInfo(
                name="moira_list_detail",
                columns=(
                    _col("MOIRA_LIST_KEY"),
                    _col("MOIRA_LIST_MEMBER"),
                    _col("MOIRA_LIST_MEMBER_FULL_NAME"),
                ),
            ),
            TableInfo(
                name="moira_list_owner", columns=(_col("MOIRA_LIST_OWNER_KEY", pk=1), _col("OWNER"))
            ),
            # department_student
            TableInfo(
                name="mit_student_directory",
                columns=(
                    _col("FULL_NAME"),
                    _col("EMAIL_ADDRESS"),
                    _col("DEPARTMENT"),
                    _col("OFFICE_PHONE"),
                ),
            ),
            TableInfo(
                name="student_department",
                columns=(_col("DEPARTMENT_CODE", pk=1), _col("DEPARTMENT_NAME")),
            ),
            TableInfo(
                name="sis_admin_department",
                columns=(_col("SIS_ADMIN_DEPARTMENT_CODE", pk=1), _col("DEPARTMENT_PHONE_NUMBER")),
            ),
            # building_space
            TableInfo(
                name="fclt_building", columns=(_col("BUILDING_KEY", pk=1), _col("BUILDING_NAME"))
            ),
            TableInfo(name="fclt_floor", columns=(_col("FLOOR_KEY", pk=1), _col("BUILDING_KEY"))),
            TableInfo(
                name="fclt_rooms",
                columns=(_col("ROOM_KEY", pk=1), _col("FLOOR_KEY"), _col("AREA", "int")),
            ),
            # course_subject
            TableInfo(
                name="cis_course_catalog", columns=(_col("SUBJECT_ID", pk=1), _col("SUBJECT_TITLE"))
            ),
            TableInfo(
                name="subject_offered", columns=(_col("SUBJECT_KEY", pk=1), _col("SUBJECT_ID"))
            ),
            TableInfo(
                name="drupal_course_catalog",
                columns=(_col("SUBJECT_ID", pk=1), _col("COURSE_DESC")),
            ),
            # library_reserves
            TableInfo(
                name="library_reserve_catalog", columns=(_col("MATERIAL_KEY", pk=1), _col("TITLE"))
            ),
            TableInfo(
                name="library_course_instructor",
                columns=(_col("INSTRUCTOR_KEY", pk=1), _col("INSTRUCTOR_NAME")),
            ),
            # organization_hr
            TableInfo(
                name="hr_org_unit",
                columns=(_col("HR_ORG_UNIT_ID", pk=1), _col("HR_ORG_UNIT_TITLE")),
            ),
            TableInfo(
                name="employee_directory", columns=(_col("MIT_ID", pk=1), _col("OFFICE_PHONE"))
            ),
            # cross-domain bridge candidate
            TableInfo(
                name="person_auth_area",
                columns=(_col("AUTH_KEY", pk=1), _col("MOIRA_LIST_KEY"), _col("DEPARTMENT_CODE")),
            ),
        ),
    )


def test_stage0_domain_router_isolates_relevant_domains_and_keeps_bridges() -> None:
    catalog = _wide_enterprise_catalog()
    bridge_edges = (
        Relationship(
            source_table="person_auth_area",
            target_table="moira_list",
            pairs=(("MOIRA_LIST_KEY", "MOIRA_LIST_KEY"),),
            evidence="profiled_candidate",
            samples=50,
            matched=50,
            target_unique=True,
        ),
        Relationship(
            source_table="person_auth_area",
            target_table="student_department",
            pairs=(("DEPARTMENT_CODE", "DEPARTMENT_CODE"),),
            evidence="profiled_candidate",
            samples=50,
            matched=50,
            target_unique=True,
        ),
    )
    ev = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id="snap-dr",
        relationships=bridge_edges,
        domains=(),
        relation_probes=2,
        value_probes=0,
        failed_probes=0,
    )
    lit_hits = (ValueHit("moira_list", "MOIRA_LIST_NAME", "ocean-apple", 5, 40.0, "ocean-apple"),)
    decision = route_question_domains(
        catalog,
        "For the 'ocean-apple' mailing list, find the department name, phone number, "
        "and student count.",
        evidence=ev,
        value_hits=lit_hits,
        max_domains=2,
    )
    domain_names = [d.name for d in decision.selected_domains]
    assert domain_names == ["mailing_lists", "department_student"]
    assert decision.pruned_table_count >= 9
    assert "fclt_building" not in decision.candidate_tables
    assert "cis_course_catalog" not in decision.candidate_tables
    assert "library_reserve_catalog" not in decision.candidate_tables
    assert "person_auth_area" in decision.bridge_tables

    cards = render_table_directory_cards(
        catalog,
        "mailing list department phone student",
        evidence=ev,
        priority_tables=("moira_list",),
        allowed_tables=set(decision.candidate_tables),
        scale_tags={"moira_list": "[DIM ~280r]", "moira_list_detail": "[FACT ~240Kr]"},
    )
    assert "moira_list[DIM ~280r](" in cards
    assert "fclt_building" not in cards
    assert "cis_course_catalog" not in cards


def test_scale_profiler_and_deduped_focused_schema() -> None:
    assert classify_row_scale(79) == "DIM"
    assert classify_row_scale(12_000) == "MED"
    assert classify_row_scale(240_000) == "FACT"
    assert TableScale("moira_list_detail", 240_000, "FACT").compact_tag() == "[FACT ~240Kr]"
    assert TableScale("huge_events", 1_500_000, "FACT").compact_tag() == "[FACT ~1.5Mr]"

    catalog = _wide_enterprise_catalog()

    class _ScaleClient(MySQLClient):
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
            assert "information_schema.TABLES" in sql
            return MySQLRows(
                columns=["TABLE_NAME", "approx_rows"],
                rows=[["moira_list", "280"], ["moira_list_detail", "240000"]],
            )

    scales = profile_mysql_table_scales(_ScaleClient(), catalog)
    assert scales["moira_list"].tier == "DIM"
    assert scales["moira_list_detail"].tier == "FACT"

    rel = Relationship(
        source_table="mit_student_directory",
        target_table="student_department",
        pairs=(("DEPARTMENT", "DEPARTMENT_CODE"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=True,
    )
    ev = WarehouseEvidence(
        catalog_hash=catalog.catalog_hash,
        snapshot_id="snap-s",
        relationships=(rel,),
        domains=(),
        relation_probes=1,
        value_probes=0,
        failed_probes=0,
    )
    _, focused = render_focused_warehouse_schema(
        catalog,
        ("mit_student_directory", "student_department"),
        "department student count",
        evidence=ev,
        probed_notes=(
            "[JOIN N:1 SAFE 50/50] "
            "mit_student_directory.DEPARTMENT = student_department.DEPARTMENT_CODE",
        ),
        scale_tags={"mit_student_directory": "[MED ~12Kr]", "student_department": "[DIM ~79r]"},
        include_rendered_edges=False,
    )
    # Zero duplication: Steiner join note is present, legacy "Sampled join" is NOT duplicated.
    assert "[JOIN N:1 SAFE 50/50]" in focused
    assert "Sampled join:" not in focused
    assert "TABLE_SCALES" in focused
    assert "student_department[DIM ~79r]" in focused


def test_single_best_join_per_pair_and_anchor_propagated_bridge() -> None:
    catalog = _wide_enterprise_catalog()
    seen_queries: list[str] = []

    class _AnchorClient(MySQLClient):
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
            seen_queries.append(sql)
            if "SELECT DISTINCT `MOIRA_LIST_KEY` FROM `moira_list`" in sql:
                return MySQLRows(columns=["MOIRA_LIST_KEY"], rows=[["ocean-apple"]])
            if "SELECT DISTINCT `MOIRA_LIST_MEMBER` FROM `moira_list_detail`" in sql:
                return MySQLRows(
                    columns=["MOIRA_LIST_MEMBER"], rows=[["jdoe"], ["jsmith"], ["alin"]]
                )
            if "SELECT DISTINCT `MOIRA_LIST_MEMBER_FULL_NAME` FROM `moira_list_detail`" in sql:
                return MySQLRows(
                    columns=["MOIRA_LIST_MEMBER_FULL_NAME"], rows=[["Doe, Jane"], ["Smith, John"]]
                )
            if "SELECT DISTINCT `EMAIL_ADDRESS` FROM `mit_student_directory`" in sql:
                return MySQLRows(
                    columns=["EMAIL_ADDRESS"], rows=[["jdoe@MIT.EDU"], ["jsmith@MIT.EDU"]]
                )
            if "SELECT DISTINCT `FULL_NAME` FROM `mit_student_directory`" in sql:
                return MySQLRows(columns=["FULL_NAME"], rows=[["Doe, Jane"], ["Lin, Alex"]])
            if "SUBSTRING_INDEX(`EMAIL_ADDRESS`, '@', 1)" in sql:
                return MySQLRows(columns=["cnt"], rows=[["9"]])
            if "SELECT COUNT(DISTINCT `FULL_NAME`) FROM `mit_student_directory`" in sql:
                return MySQLRows(columns=["cnt"], rows=[["3"]])
            return MySQLRows(columns=[], rows=[])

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
    hits = (ValueHit("moira_list", "MOIRA_LIST_NAME", "ocean-apple", 5, 40.0, "ocean-apple"),)
    client = _AnchorClient()
    bridges, join_hints = discover_bridge_tables_via_overlap(
        client,
        catalog,
        ("moira_list", "mit_student_directory", "student_department"),
        (rel_student,),
        (rel_moira, rel_student),
        value_hits=hits,
    )
    assert bridges == ("moira_list_detail",)
    # Single best join per table pair: keeps EMAIL_ADDRESS (9) and drops weaker FULL_NAME (3).
    assert len(join_hints) == 1
    assert "EMAIL_ADDRESS" in join_hints[0]
    assert "FULL_NAME" not in join_hints[0]
    # Anchor filter propagated into moira_list_detail!
    assert any("`MOIRA_LIST_KEY` IN ('ocean-apple')" in q for q in seen_queries)

    direct = probe_mysql_join_overlaps(
        client,
        catalog,
        ("moira_list_detail", "mit_student_directory"),
        (),
    )
    assert len(direct) == 1
    assert "EMAIL_ADDRESS" in direct[0]

    # Verify components_connected_with_hints detects that the direct value join already bridges
    # the two components, preventing redundant overlap-bridge expansion.
    assert not components_connected_with_hints(
        ("moira_list", "moira_list_detail", "mit_student_directory", "student_department"),
        (rel_moira, rel_student),
        (),
    )
    assert components_connected_with_hints(
        ("moira_list", "moira_list_detail", "mit_student_directory", "student_department"),
        (rel_moira, rel_student),
        direct,
    )

    # Verify allowed_bridges enforces Stage 0 domain isolation on bridge discovery.
    blocked_bridges, blocked_hints = discover_bridge_tables_via_overlap(
        client,
        catalog,
        ("moira_list", "mit_student_directory", "student_department"),
        (rel_student,),
        (rel_moira, rel_student),
        value_hits=hits,
        allowed_bridges={"moira_list", "mit_student_directory", "student_department"},
    )
    assert blocked_bridges == ()
    assert blocked_hints == ()


def test_agentic_hybrid450_profile_preserves_hardware_limits_and_bounds_timeouts() -> None:
    base = PROFILES[ProfileName.QWEN_HYBRID450_G8_B8]
    agentic = PROFILES[ProfileName.QWEN_HYBRID450_G8_B8_AGENTIC]

    # Hardware, thermal, power, clock, offload, and cooldown limits must remain identical.
    assert agentic.limits == base.limits
    assert agentic.ollama_num_gpu == base.ollama_num_gpu == 8
    assert agentic.cpu_cores == base.cpu_cores == 8
    assert agentic.prompt_batch_tokens == base.prompt_batch_tokens == 8
    assert agentic.batch_size == base.batch_size == 1
    assert agentic.cooldown_seconds == base.cooldown_seconds == 60
    assert agentic.request_timeout_seconds == 600
    assert agentic.run_deadline_seconds == 1800

    settings = Settings(_env_file=None, **agentic.ollama_environment())
    assert settings.request_timeout_seconds == 600
    assert settings.run_deadline_seconds == 1800

    # Deadlines > 900s must still be rejected on non-agentic profiles.
    with pytest.raises(ValueError, match="agentic hybrid profile"):
        Settings(
            _env_file=None,
            **{
                **base.ollama_environment(),
                "TEXT2SQL_RUN_DEADLINE_SECONDS": "1800",
            },
        )

    assert bounded_idle_timeout(600, agentic_extended=True) == 630.0
    with pytest.raises(ValueError, match=r"300\] seconds"):
        bounded_idle_timeout(600)


def test_mn_join_fanout_and_superlative_sanity_guards() -> None:
    catalog = _wide_enterprise_catalog()
    rel_mn = Relationship(
        source_table="moira_list_detail",
        target_table="moira_list",
        pairs=(("MOIRA_LIST_KEY", "MOIRA_LIST_KEY"),),
        evidence="observed_overlap",
        samples=50,
        matched=50,
        target_unique=False,
    )
    rel_safe = Relationship(
        source_table="mit_student_directory",
        target_table="student_department",
        pairs=(("DEPARTMENT", "DEPARTMENT_CODE"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=True,
    )
    preview_multi = ResultPreview(
        columns=["DEPARTMENT_NAME", "total_students"],
        rows=[["EECS", "15"], ["ME", "10"], ["Physics", "5"]],
    )
    preview_single = ResultPreview(
        columns=["DEPARTMENT_NAME", "total_students"],
        rows=[["EECS", "3"]],
    )
    tie_question = (
        "Identify the department with the highest student count. "
        "If multiple departments have the same highest count, list each one separately."
    )

    # 1. Raw M:N join + COUNT(*) + missing superlative filter triggers BOTH guards.
    bad_sql = (
        "SELECT sd.DEPARTMENT_NAME, COUNT(*) AS total_students "
        "FROM moira_list ml "
        "JOIN moira_list_detail mld ON ml.MOIRA_LIST_KEY = mld.MOIRA_LIST_KEY "
        "JOIN mit_student_directory msd "
        "ON LOWER(mld.MOIRA_LIST_MEMBER) = LOWER(SUBSTRING_INDEX(msd.EMAIL_ADDRESS, '@', 1)) "
        "JOIN student_department sd ON msd.DEPARTMENT = sd.DEPARTMENT_CODE "
        "WHERE ml.MOIRA_LIST_NAME = 'ocean-apple' "
        "GROUP BY sd.DEPARTMENT_NAME ORDER BY total_students DESC"
    )
    rep_bad = analyze_execution_sanity(
        bad_sql,
        preview_multi,
        catalog,
        dialect="mysql",
        relationships=(rel_mn, rel_safe),
        question=tie_question,
    )
    codes_bad = {f.code for f in rep_bad.findings}
    assert "MN_JOIN_COUNT_FANOUT" in codes_bad
    assert "MISSING_SUPERLATIVE_FILTER" in codes_bad

    # 2. Deduplicated CTE + DENSE_RANK() = 1 passes cleanly (0 issues).
    good_sql = (
        "WITH uniq_lists AS ("
        "  SELECT DISTINCT MOIRA_LIST_KEY FROM moira_list WHERE MOIRA_LIST_NAME = 'ocean-apple'"
        "), dept_counts AS ("
        "  SELECT sd.DEPARTMENT_NAME, COUNT(DISTINCT msd.EMAIL_ADDRESS) AS total_students "
        "  FROM uniq_lists ul "
        "  JOIN moira_list_detail mld ON ul.MOIRA_LIST_KEY = mld.MOIRA_LIST_KEY "
        "  JOIN mit_student_directory msd "
        "  ON LOWER(mld.MOIRA_LIST_MEMBER) = LOWER(SUBSTRING_INDEX(msd.EMAIL_ADDRESS, '@', 1)) "
        "  JOIN student_department sd ON msd.DEPARTMENT = sd.DEPARTMENT_CODE "
        "  GROUP BY sd.DEPARTMENT_NAME"
        "), ranked AS ("
        "  SELECT DEPARTMENT_NAME, total_students, "
        "         DENSE_RANK() OVER (ORDER BY total_students DESC) AS rnk "
        "  FROM dept_counts"
        ") "
        "SELECT DEPARTMENT_NAME, total_students FROM ranked WHERE rnk = 1"
    )
    rep_good = analyze_execution_sanity(
        good_sql,
        preview_multi,
        catalog,
        dialect="mysql",
        relationships=(rel_mn, rel_safe),
        question=tie_question,
    )
    assert not rep_good.has_issues

    # 3. LIMIT 1 on a tie-aware question flags SUPERLATIVE_LIMIT_DROPS_TIES.
    limit1_sql = (
        "WITH uniq_lists AS ("
        "  SELECT DISTINCT MOIRA_LIST_KEY FROM moira_list WHERE MOIRA_LIST_NAME = 'ocean-apple'"
        ") "
        "SELECT sd.DEPARTMENT_NAME, COUNT(DISTINCT msd.EMAIL_ADDRESS) AS total_students "
        "FROM uniq_lists ul "
        "JOIN moira_list_detail mld ON ul.MOIRA_LIST_KEY = mld.MOIRA_LIST_KEY "
        "JOIN mit_student_directory msd "
        "ON LOWER(mld.MOIRA_LIST_MEMBER) = LOWER(SUBSTRING_INDEX(msd.EMAIL_ADDRESS, '@', 1)) "
        "JOIN student_department sd ON msd.DEPARTMENT = sd.DEPARTMENT_CODE "
        "GROUP BY sd.DEPARTMENT_NAME ORDER BY total_students DESC LIMIT 1"
    )
    rep_lim = analyze_execution_sanity(
        limit1_sql,
        preview_single,
        catalog,
        dialect="mysql",
        relationships=(rel_mn, rel_safe),
        question=tie_question,
    )
    assert {f.code for f in rep_lim.findings} == {"SUPERLATIVE_LIMIT_DROPS_TIES"}

    # 4. Safe N:1 join + per-group question produces ZERO false positives.
    per_group_sql = (
        "SELECT sd.DEPARTMENT_NAME, COUNT(*) AS total_students "
        "FROM mit_student_directory msd "
        "JOIN student_department sd ON msd.DEPARTMENT = sd.DEPARTMENT_CODE "
        "GROUP BY sd.DEPARTMENT_NAME ORDER BY total_students DESC"
    )
    rep_pg = analyze_execution_sanity(
        per_group_sql,
        preview_multi,
        catalog,
        dialect="mysql",
        relationships=(rel_mn, rel_safe),
        question="For each department, show the highest student count.",
    )
    assert not rep_pg.has_issues

    # 5. Static prompt prefix stays byte-identical for KV-cache reuse across draft/repair.
    prefix = WarehouseAgenticService._build_static_prompt_prefix("Q?", "SCHEMA")
    assert "Question:\nQ?\n\nSchema & Verified Notes:\nSCHEMA\n\n" in prefix


def test_r11_mysql_error_feedback_and_hash_join_explain() -> None:
    err_1055 = MySQLQueryError(
        "MySQL query failed (1055)",
        code=1055,
        category=ErrorClass.AGGREGATION_ERROR,
        identifier="dw.fac_building.NUM_OF_ROOMS",
    )
    fb_1055 = _format_mysql_error_feedback(err_1055)
    assert "ONLY_FULL_GROUP_BY" in fb_1055 and "dw.fac_building.NUM_OF_ROOMS" in fb_1055

    err_1054 = MySQLQueryError(
        "MySQL query failed (1054)",
        code=1054,
        category=ErrorClass.UNKNOWN_COLUMN,
        identifier="sd.BAD_COL",
    )
    assert "Unknown column `sd.BAD_COL`" in _format_mysql_error_feedback(err_1054)

    class _FakeExplain(MySQLClient):
        def __init__(self, rows: list[list[str | None]]) -> None:
            super().__init__(MySQLTarget(Path("mysql"), "dw", "reader", "/tmp/dw.socket"))
            self._rows = rows

        def fetch(
            self,
            sql: str,
            *,
            timeout_seconds: float = 10,
            max_bytes: int = 2_000_000,
            preview_limit: int | None = None,
        ) -> MySQLRows:
            return MySQLRows(
                columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                rows=self._rows,
            )

    # 2-table MySQL 8 hash join (1.45B raw product) executes O(N+M) and should be allowed.
    hash_2_tbl = _FakeExplain(
        [
            ["1", "SIMPLE", "mit_student_directory", "ALL", None, "14637", "Using where"],
            [
                "1",
                "SIMPLE",
                "moira_list_detail",
                "ALL",
                None,
                "99156",
                "Using join buffer (hash join)",
            ],
        ]
    )
    assert check_mysql_explain(hash_2_tbl, "SELECT 1").safe

    # 3-table 407B runaway join must still be blocked even with hash join.
    runaway_3_tbl = _FakeExplain(
        [
            ["1", "SIMPLE", "moira_list_detail", "ALL", None, "99156", ""],
            ["1", "SIMPLE", "msd1", "ALL", None, "14637", "Using join buffer (hash join)"],
            ["1", "SIMPLE", "msd2", "ALL", None, "14637", "Using join buffer (hash join)"],
        ]
    )
    assert not check_mysql_explain(runaway_3_tbl, "SELECT 1").safe


def test_r11_mn_undirected_safety_and_cte_join_plausibility() -> None:
    catalog = _wide_enterprise_catalog()
    # Both directions present: N:1 safe (target_unique=True) and reversed 1:N (target_unique=False).
    rel_safe_fwd = Relationship(
        source_table="mit_student_directory",
        target_table="student_department",
        pairs=(("DEPARTMENT", "DEPARTMENT_CODE"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=True,
    )
    rel_safe_rev = Relationship(
        source_table="student_department",
        target_table="mit_student_directory",
        pairs=(("DEPARTMENT_CODE", "DEPARTMENT"),),
        evidence="profiled_candidate",
        samples=50,
        matched=50,
        target_unique=False,
    )
    preview = ResultPreview(columns=["DEPARTMENT_NAME", "cnt"], rows=[["EECS", "10"]])
    star_sql = (
        "SELECT sd.DEPARTMENT_NAME, COUNT(*) AS cnt "
        "FROM mit_student_directory msd "
        "JOIN student_department sd ON msd.DEPARTMENT = sd.DEPARTMENT_CODE "
        "GROUP BY sd.DEPARTMENT_NAME"
    )
    rep_star = analyze_execution_sanity(
        star_sql,
        preview,
        catalog,
        dialect="mysql",
        relationships=(rel_safe_fwd, rel_safe_rev),
    )
    assert "MN_JOIN_COUNT_FANOUT" not in {f.code for f in rep_star.findings}

    # CTE name = code mismatch must be caught.
    cte_bad_sql = (
        "WITH c1 AS (SELECT DEPARTMENT_NAME AS department_name FROM student_department), "
        "c2 AS (SELECT DEPARTMENT_CODE FROM student_department) "
        "SELECT c1.department_name FROM c1 JOIN c2 ON c1.department_name = c2.DEPARTMENT_CODE"
    )
    rep_cte = analyze_execution_sanity(cte_bad_sql, preview, catalog, dialect="mysql")
    assert "SUSPICIOUS_JOIN_KEY_MISMATCH" in {f.code for f in rep_cte.findings}

    # Unverified asymmetric entity-role key (MOIRA_LIST_KEY = MOIRA_LIST_OWNER_KEY) must be caught.
    asym_sql = (
        "SELECT ml.MOIRA_LIST_NAME FROM moira_list ml "
        "JOIN moira_list_detail mld ON ml.MOIRA_LIST_KEY = mld.MOIRA_LIST_OWNER_KEY"
    )
    rep_asym = analyze_execution_sanity(asym_sql, preview, catalog, dialect="mysql")
    assert "SUSPICIOUS_JOIN_KEY_MISMATCH" in {f.code for f in rep_asym.findings}


def test_r11_active_empty_and_null_column_diagnostics() -> None:
    catalog = _wide_enterprise_catalog()

    class _DiagClient(MySQLClient):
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
            if "WHERE LOWER(`DEPARTMENT_NAME`) = LOWER('Computer Science')" in sql:
                return MySQLRows(columns=["c"], rows=[["0"]])
            if "WHERE LOWER(`DEPARTMENT_NAME`) LIKE '%computer%'" in sql:
                return MySQLRows(
                    columns=["DEPARTMENT_NAME", "c"],
                    rows=[["Electrical Eng & Computer Sci", "2814"]],
                )
            if "SELECT COUNT(*) AS c FROM `step1`" in sql:
                return MySQLRows(columns=["c"], rows=[["120"]])
            if "SELECT COUNT(*) AS c FROM `step2`" in sql:
                return MySQLRows(columns=["c"], rows=[["0"]])
            if "SELECT DISTINCT `FULL_NAME` FROM `mit_student_directory`" in sql:
                return MySQLRows(columns=["FULL_NAME"], rows=[["Doe, Jane"], ["Smith, John"]])
            return MySQLRows(columns=[], rows=[])

    client = _DiagClient()
    empty_sql = (
        "WITH step1 AS (SELECT DEPARTMENT_NAME FROM student_department), "
        "step2 AS (SELECT DEPARTMENT_NAME FROM student_department "
        "WHERE DEPARTMENT_NAME = 'Computer Science') "
        "SELECT * FROM step2"
    )
    empty_notes = diagnose_empty_mysql_query(client, catalog, empty_sql)
    joined_empty = "\n".join(empty_notes)
    assert "Electrical Eng & Computer Sci" in joined_empty
    assert "step1=120, step2=0" in joined_empty

    null_notes = diagnose_null_columns_mysql(
        client,
        catalog,
        "SELECT msd.EMAIL_ADDRESS AS full_name FROM mit_student_directory msd",
        ("full_name",),
        ("mit_student_directory",),
    )
    assert null_notes and "mit_student_directory.FULL_NAME" in null_notes[0]


def test_r12_guided_join_repair_mirror_dedup_and_varchar_minmax() -> None:
    # 1. Guided join repair prints exact 2-hop catalog path when joining across asymmetric keys.
    catalog = _wide_enterprise_catalog()
    rel_list_detail = Relationship(
        source_table="moira_list_detail",
        target_table="moira_list",
        pairs=(("MOIRA_LIST_KEY", "MOIRA_LIST_KEY"),),
        evidence="observed_overlap",
        samples=50,
        matched=50,
        target_unique=False,
    )
    rel_detail_owner = Relationship(
        source_table="moira_list_detail",
        target_table="moira_list_owner",
        pairs=(("MOIRA_LIST_OWNER_KEY", "MOIRA_LIST_OWNER_KEY"),),
        evidence="observed_overlap",
        samples=50,
        matched=50,
        target_unique=False,
    )
    bad_join_sql = (
        "SELECT ml.MOIRA_LIST_NAME, mo.OWNER "
        "FROM moira_list ml "
        "JOIN moira_list_owner mo ON ml.MOIRA_LIST_KEY = mo.MOIRA_LIST_OWNER_KEY "
        "JOIN moira_list_detail mld ON ml.MOIRA_LIST_KEY = mld.MOIRA_LIST_KEY"
    )
    rep = analyze_execution_sanity(
        bad_join_sql,
        ResultPreview(columns=["MOIRA_LIST_NAME", "OWNER"], rows=[]),
        catalog,
        dialect="mysql",
        relationships=(rel_list_detail, rel_detail_owner),
    )
    assert "SUSPICIOUS_JOIN_KEY_MISMATCH" in {f.code for f in rep.findings}
    assert "moira_list_detail.MOIRA_LIST_OWNER_KEY = moira_list_owner.MOIRA_LIST_OWNER_KEY" in (
        rep.summary
    )

    # 2. Mirror prefix families (fac_* + fclt_*) deduplicate cleanly to 1 family.
    mirror_catalog = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="mirror-hash",
        tables=(
            TableInfo(
                name="fac_building",
                columns=(_col("FAC_BUILDING_KEY", pk=1), _col("BUILDING_NAME"), _col("FLOOR")),
            ),
            TableInfo(
                name="fac_rooms",
                columns=(_col("FAC_ROOM_KEY", pk=1), _col("BUILDING_KEY"), _col("AREA")),
            ),
            TableInfo(
                name="fclt_building",
                columns=(_col("FCLT_BUILDING_KEY", pk=1), _col("BUILDING_NAME"), _col("FLOOR")),
            ),
            TableInfo(
                name="fclt_rooms",
                columns=(_col("FCLT_ROOM_KEY", pk=1), _col("BUILDING_KEY"), _col("AREA")),
            ),
            TableInfo(name="other_dim", columns=(_col("OTHER_ID", pk=1), _col("LABEL"))),
        ),
    )
    deduped = deduplicate_mirror_table_families(
        mirror_catalog,
        ("fac_building", "fac_rooms", "fclt_building", "fclt_rooms", "other_dim"),
        "building names and room area",
    )
    assert len(deduped) == 3
    assert "other_dim" in deduped
    assert not ({"fac_building", "fclt_building"} <= set(deduped))

    # 3. Uncast MIN/MAX on VARCHAR numeric strings triggers LEXICOGRAPHIC_MIN_MAX_ON_VARCHAR.
    rep_mm = analyze_execution_sanity(
        "SELECT BUILDING_NAME, MAX(FLOOR) AS hi, MIN(FLOOR) AS lo "
        "FROM fac_building GROUP BY BUILDING_NAME",
        ResultPreview(
            columns=["BUILDING_NAME", "hi", "lo"],
            rows=[["B1", "9", "1"], ["B2", "7", "2"]],
        ),
        mirror_catalog,
        dialect="mysql",
        question="What are the highest and lowest floor number per building?",
    )
    assert "LEXICOGRAPHIC_MIN_MAX_ON_VARCHAR" in {f.code for f in rep_mm.findings}

    # Casted MAX/MIN passes cleanly with no warning.
    rep_cast = analyze_execution_sanity(
        "SELECT BUILDING_NAME, MAX(CAST(FLOOR AS SIGNED)) AS hi, "
        "MIN(CAST(FLOOR AS SIGNED)) AS lo FROM fac_building GROUP BY BUILDING_NAME",
        ResultPreview(
            columns=["BUILDING_NAME", "hi", "lo"],
            rows=[["B1", "10", "1"], ["B2", "7", "2"]],
        ),
        mirror_catalog,
        dialect="mysql",
        question="What are the highest and lowest floor number per building?",
    )
    assert "LEXICOGRAPHIC_MIN_MAX_ON_VARCHAR" not in {f.code for f in rep_cast.findings}

    # 4. Agentic input token budget stays 2300 within 4096 context for KV-cache repair headroom.
    settings = Settings(_env_file=None)
    assert settings.agentic_input_token_budget == 2300
    assert settings.agentic_input_token_budget + settings.agentic_output_token_budget + 256 <= 4096


def test_p1_p2_p3_rewriter_semantics_binding_explain_and_alignment() -> None:
    """Verify P1/P2/P3 rewriter, 1064 extraction, dedup, profiler, explain & output checks."""
    from agentic_text2sql.adapters.mysql import MySQLClient
    from agentic_text2sql.layer2_grounding.warehouse_ontology import steiner_join_subgraph
    from agentic_text2sql.layer2_grounding.warehouse_relations import Relationship
    from agentic_text2sql.layer4_validation.execution_sanity import analyze_execution_sanity
    from agentic_text2sql.layer4_validation.explain_guard import check_mysql_explain
    from agentic_text2sql.layer4_validation.mysql_binding import check_mysql_bindings
    from agentic_text2sql.layer4_validation.mysql_policy import parse_mysql_read
    from agentic_text2sql.layer4_validation.mysql_rewriter import sanitize_mysql_sql
    from agentic_text2sql.layer6_application.db_prober import profile_mysql_table_semantics

    # 1. MySQL 8 AST sanitizer: GROUP BY ROLLUP -> WITH ROLLUP, AS rank -> AS `rank`, || -> CONCAT.
    fixed_rollup, rw_rollup = sanitize_mysql_sql(
        "SELECT dept, yr, SUM(amt) AS total FROM sales GROUP BY ROLLUP(dept, yr)"
    )
    assert "WITH ROLLUP" in fixed_rollup.upper()
    assert "ROLLUP(" not in fixed_rollup.upper()
    assert "mysql_with_rollup" in rw_rollup

    fixed_rank, rw_rank = sanitize_mysql_sql("SELECT name, ROW_NUMBER() OVER () AS rank FROM t")
    assert "`rank`" in fixed_rank
    assert "quote_reserved_identifier" in rw_rank

    fixed_pipe, rw_pipe = sanitize_mysql_sql(
        "SELECT a || ' - ' || b AS full_label FROM t WHERE x = 1 OR y = 2"
    )
    assert "CONCAT(" in fixed_pipe.upper()
    assert "WHERE x = 1 OR y = 2" in fixed_pipe
    assert "mysql_pipe_to_concat" in rw_pipe

    # 2. Safe 1064 syntax near-token extraction.
    err_1064 = MySQLClient._parse_mysql_error(
        b"ERROR 1064 (42000) at line 1: You have an error in your SQL syntax; "
        b"check the manual that corresponds to your MySQL server version for the right "
        b"syntax to use near '(dept, yr)' at line 3"
    )
    assert err_1064.code == 1064
    assert err_1064.identifier == "near '(dept, yr)' (line 3)"

    # 3. Bidirectional undirected pair deduplication in Steiner graph.
    dedup_cat = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="dedup-hash",
        tables=(
            TableInfo(name="a_dim", columns=(_col("A_ID", pk=1), _col("A_NAME"))),
            TableInfo(name="b_fact", columns=(_col("B_ID", pk=1), _col("A_ID"), _col("A_CODE"))),
        ),
    )
    fwd = Relationship(
        source_table="a_dim",
        target_table="b_fact",
        pairs=(("A_ID", "A_ID"),),
        evidence="declared_fk",
        samples=10,
        matched=10,
        target_unique=True,
    )
    rev = Relationship(
        source_table="b_fact",
        target_table="a_dim",
        pairs=(("A_CODE", "A_ID"),),
        evidence="observed_overlap",
        samples=10,
        matched=4,
        target_unique=False,
    )
    plan = steiner_join_subgraph(
        dedup_cat,
        ("a_dim", "b_fact"),
        "names",
        evidence=WarehouseEvidence(
            catalog_hash="dedup-hash",
            snapshot_id="snap-1",
            domains=(),
            relationships=(rev, fwd),
            relation_probes=0,
            value_probes=0,
            failed_probes=0,
        ),
    )
    assert len(plan.edges) == 1
    assert plan.edges[0].evidence == "declared_fk"

    # 4. Catalog-wide owner + fuzzy similar-column hints in check_mysql_bindings.
    bind_cat = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="bind-hash",
        tables=(
            TableInfo(name="orders", columns=(_col("ORDER_ID", pk=1), _col("CUSTOMER_NAME"))),
            TableInfo(name="users", columns=(_col("USER_ID", pk=1), _col("EMAIL_ADDR"))),
        ),
    )
    tree = parse_mysql_read("SELECT o.ORDER_ID, o.CUST_NAME, o.EMAIL_ADDR FROM orders o")
    issues = check_mysql_bindings(tree, bind_cat)
    by_col = {i.column: i for i in issues}
    assert "CUSTOMER_NAME" in by_col["CUST_NAME"].similar_columns
    assert "users.EMAIL_ADDR" in by_col["EMAIL_ADDR"].catalog_owners

    # 5. Live table semantic profiler flags >90% NULL and pure-numeric VARCHAR columns.
    sem_cat = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="sem-hash",
        tables=(
            TableInfo(
                name="building_dim",
                columns=(
                    _col("BUILDING_KEY", pk=1),
                    _col("EMPTY_EXT"),
                    _col("FLOOR_STR"),
                ),
            ),
        ),
    )

    class _SemStub:
        def fetch(
            self, sql: str, *, timeout_seconds: float | None = None, max_bytes: int = 32_000
        ) -> ResultPreview:
            del timeout_seconds, max_bytes
            import re as _re

            cols = ["n", "p0", "d0", "p1", "d1", "p2", "d2"]
            vals = {"n": 100, "p0": 100, "d0": 0, "p1": 100, "d1": 0, "p2": 100, "d2": 0}
            m_empty = _re.search(r"`EMPTY_EXT`[^;]*?END\) AS (p\d+)", sql)
            m_floor = _re.search(r"`FLOOR_STR`[^;]*?REGEXP[^;]*?END\) AS (d\d+)", sql)
            if m_empty:
                vals[m_empty.group(1)] = 3
            if m_floor:
                vals[m_floor.group(1)] = 97
                vals["p" + m_floor.group(1)[1:]] = 98
            return ResultPreview(columns=cols, rows=[[vals[c] for c in cols]])

    notes = profile_mysql_table_semantics(_SemStub(), sem_cat, ("building_dim",))  # type: ignore[arg-type]
    joined = "\n".join(notes)
    assert "SPARSE_NULL_COLS" in joined and "EMPTY_EXT" in joined
    assert "NUMERIC_TEXT_COLS" in joined and "FLOOR_STR" in joined

    # 6. Explain guard blocks BNL and >2.5B 2-table hash join while permitting 1.45B hash join.
    class _ExplainStub:
        def __init__(self, rows: list[list[object]]) -> None:
            self._rows = rows

        def fetch(
            self, sql: str, *, timeout_seconds: float | None = None, max_bytes: int = 128_000
        ) -> ResultPreview:
            del sql, timeout_seconds, max_bytes
            return ResultPreview(
                columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                rows=self._rows,
            )

    bnl_rep = check_mysql_explain(
        _ExplainStub(  # type: ignore[arg-type]
            [
                [1, "SIMPLE", "a", "ALL", None, 20000, ""],
                [
                    1,
                    "SIMPLE",
                    "b",
                    "ALL",
                    None,
                    10000,
                    "Using join buffer (Block Nested Loop)",
                ],
            ]
        ),
        "SELECT 1",
    )
    assert not bnl_rep.safe

    mega_hash = check_mysql_explain(
        _ExplainStub(  # type: ignore[arg-type]
            [
                [1, "SIMPLE", "a", "ALL", None, 100000, ""],
                [1, "SIMPLE", "b", "ALL", None, 100000, "Using join buffer (hash join)"],
            ]
        ),
        "SELECT 1",
    )
    assert not mega_hash.safe

    # 7. Output alignment and ordering alignment guards.
    align_cat = CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="align-hash",
        tables=(
            TableInfo(
                name="warehouse_dim",
                columns=(_col("WAREHOUSE_KEY", pk=1), _col("WAREHOUSE_NAME"), _col("TOTAL_SQFT")),
            ),
        ),
    )
    rep_align = analyze_execution_sanity(
        "SELECT WAREHOUSE_KEY, WAREHOUSE_NAME, ROW_NUMBER() OVER (ORDER BY TOTAL_SQFT DESC) AS rn "
        "FROM warehouse_dim",
        ResultPreview(
            columns=["WAREHOUSE_KEY", "WAREHOUSE_NAME", "rn"],
            rows=[[1, "North", 1], [2, "South", 2]],
        ),
        align_cat,
        dialect="mysql",
        question="List the warehouse names in descending order of square footage.",
    )
    codes = {f.code for f in rep_align.findings}
    assert "LEAKED_INTERNAL_ALIAS" in codes
    assert "EXTRA_OUTPUT_COLUMN" in codes
    assert "MISSING_ORDER_BY" in codes

    rep_wrong_dir = analyze_execution_sanity(
        "SELECT WAREHOUSE_NAME FROM warehouse_dim ORDER BY WAREHOUSE_NAME DESC",
        ResultPreview(columns=["WAREHOUSE_NAME"], rows=[["South"], ["North"]]),
        align_cat,
        dialect="mysql",
        question="List warehouse names alphabetically.",
    )
    assert "WRONG_ORDER_DIRECTION" in {f.code for f in rep_wrong_dir.findings}
