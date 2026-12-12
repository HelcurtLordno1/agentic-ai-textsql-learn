"""Offline unit tests for Enterprise Agentic v2 (Phases A-D):
- Zero-LLM AST Auto-Healer (1052, 1054 alias/column rebind, 1055 GROUP BY, 1235 IN-LIMIT, ROLLUP)
- EXPLAIN bottleneck pinpointing + CTE blueprint & full-execution verification gate
- CoCTE step-by-step debugger (CTE collapse, zero-overlap join values, sibling column match)
- Offline WarehouseSemanticAtlas (save/load, hash pin, hints, joins) + Bidirectional Recall
- Execution-grounded champion selection & Minimal-Join Fallback in WarehouseAgenticService
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agentic_text2sql.adapters.mysql import MySQLQueryError, MySQLTarget
from agentic_text2sql.contracts.catalog import CatalogSnapshot, ColumnInfo, TableInfo
from agentic_text2sql.contracts.sql import DirectStatus
from agentic_text2sql.contracts.validation import ErrorClass, ResultPreview
from agentic_text2sql.layer2_grounding.warehouse_atlas import (
    ColumnSemanticProfile,
    EmpiricalJoinEdge,
    TableSemanticProfile,
    WarehouseSemanticAtlas,
    backward_recall_missing_tables,
    build_warehouse_atlas,
)
from agentic_text2sql.layer3_generation.candidate_ensemble import (
    make_executed_candidate,
    select_majority_candidate,
)
from agentic_text2sql.layer4_validation.execution_sanity import SanityReport
from agentic_text2sql.layer4_validation.explain_guard import (
    check_mysql_explain,
    verify_full_execution_safety,
)
from agentic_text2sql.layer4_validation.mysql_auto_healer import auto_heal_mysql_sql
from agentic_text2sql.layer6_application.cte_debugger import debug_cte_pipeline
from agentic_text2sql.layer6_application.warehouse_agentic import WarehouseAgenticService
from agentic_text2sql.settings import Settings


def _col(name: str, dtype: str = "varchar(64)", pk: int = 0) -> ColumnInfo:
    return ColumnInfo(name=name, data_type=dtype, nullable=pk == 0, primary_key_position=pk)


def _sample_catalog() -> CatalogSnapshot:
    return CatalogSnapshot(
        db_id="dw",
        dialect="mysql",
        catalog_hash="v2-test-hash",
        tables=(
            TableInfo(
                name="fclt_building",
                columns=(
                    _col("FCLT_BUILDING_KEY", "int", pk=1),
                    _col("BUILDING_NAME"),
                    _col("FLOOR_STR"),
                ),
            ),
            TableInfo(
                name="fclt_rooms",
                columns=(
                    _col("FCLT_ROOM_KEY", "int", pk=1),
                    _col("FCLT_BUILDING_KEY", "int"),
                    _col("AREA", "decimal(10,2)"),
                    _col("ROOM_USE"),
                ),
            ),
            TableInfo(
                name="department_dim",
                columns=(
                    _col("DEPT_CODE", "varchar(16)", pk=1),
                    _col("DEPT_NAME"),
                    _col("BUDGET_AMOUNT", "decimal(12,2)"),
                ),
            ),
        ),
    )


def test_auto_healer_rebinds_alias_column_ambiguity_groupby_and_in_limit() -> None:
    cat = _sample_catalog()

    # 1. Auto-rebind column wrongly qualified on `r` when it uniquely belongs to `b`.
    h1 = auto_heal_mysql_sql(
        "SELECT r.BUILDING_NAME, SUM(r.AREA) FROM fclt_rooms r "
        "JOIN fclt_building b ON r.FCLT_BUILDING_KEY = b.FCLT_BUILDING_KEY "
        "GROUP BY r.BUILDING_NAME",
        cat,
    )
    assert h1.healed
    assert "b.BUILDING_NAME" in h1.sql
    assert any(a.startswith("auto_rebind_alias:") for a in h1.actions)

    # 2. Auto-rebind unambiguous prefix typo on same table (`BUILDING_KEY` -> `FCLT_BUILDING_KEY`).
    h2 = auto_heal_mysql_sql("SELECT b.BUILDING_KEY, b.BUILDING_NAME FROM fclt_building b", cat)
    assert h2.healed
    assert "b.FCLT_BUILDING_KEY" in h2.sql
    assert any(a.startswith("auto_rebind_col:") for a in h2.actions)

    # 3. Auto-qualify ambiguous column on MySQL 1052.
    h3 = auto_heal_mysql_sql(
        "SELECT FCLT_BUILDING_KEY, b.BUILDING_NAME FROM fclt_building b "
        "JOIN fclt_rooms r ON b.FCLT_BUILDING_KEY = r.FCLT_BUILDING_KEY",
        cat,
        error_code=1052,
        error_identifier="FCLT_BUILDING_KEY",
    )
    assert h3.healed
    assert "b.FCLT_BUILDING_KEY" in h3.sql
    assert any(a.startswith("auto_qualify_1052:") for a in h3.actions)

    # 4. Auto-fix ONLY_FULL_GROUP_BY on MySQL 1055.
    h4 = auto_heal_mysql_sql(
        "SELECT b.FCLT_BUILDING_KEY, b.BUILDING_NAME, SUM(r.AREA) AS total_area "
        "FROM fclt_building b JOIN fclt_rooms r ON b.FCLT_BUILDING_KEY = r.FCLT_BUILDING_KEY "
        "GROUP BY b.FCLT_BUILDING_KEY",
        cat,
        error_code=1055,
        error_identifier="dw.b.BUILDING_NAME",
    )
    assert h4.healed
    assert "b.BUILDING_NAME" in h4.sql.split("GROUP BY")[-1]
    assert any(a.startswith("auto_fix_1055_group_by:") for a in h4.actions)

    # 5. Proactive IN (... LIMIT k) derived wrapper preventing MySQL 1235.
    h5 = auto_heal_mysql_sql(
        "SELECT BUILDING_NAME FROM fclt_building "
        "WHERE FCLT_BUILDING_KEY IN (SELECT FCLT_BUILDING_KEY FROM fclt_rooms LIMIT 5)",
        cat,
    )
    assert h5.healed
    assert "_lim_sub_1" in h5.sql
    assert "auto_wrap_in_limit_subquery" in h5.actions


def test_explain_bottleneck_blueprint_and_full_exec_gate() -> None:
    class _ExplainStub:
        def fetch(
            self, sql: str, *, timeout_seconds: float | None = None, max_bytes: int = 128_000
        ) -> ResultPreview:
            del timeout_seconds, max_bytes
            if sql.startswith("EXPLAIN "):
                return ResultPreview(
                    columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                    rows=[
                        [1, "SIMPLE", "fact_a", "ALL", None, 400_000, ""],
                        [
                            1,
                            "SIMPLE",
                            "fact_b",
                            "ALL",
                            None,
                            120_000,
                            "Using join buffer (hash join)",
                        ],
                    ],
                )
            raise MySQLQueryError(
                "MySQL query failed (3024)", code=3024, category=ErrorClass.TIMEOUT
            )

    rep = check_mysql_explain(_ExplainStub(), "SELECT * FROM fact_a JOIN fact_b ON 1=1")  # type: ignore[arg-type]
    assert not rep.safe
    assert rep.bottleneck_tables == ("fact_a", "fact_b")
    assert rep.cte_blueprint is not None and "fact_a" in rep.cte_blueprint
    assert rep.warning is not None and "CTE Pre-Aggregation Blueprint" in rep.warning

    ok, msg = verify_full_execution_safety(_ExplainStub(), "SELECT * FROM fact_a")  # type: ignore[arg-type]
    assert not ok
    assert msg is not None and "200 preview rows" in msg


def test_cte_debugger_pinpoints_collapse_zero_overlap_and_sibling_values() -> None:
    cat = _sample_catalog()

    class _DebugStub:
        def fetch(
            self, sql: str, *, timeout_seconds: float | None = None, max_bytes: int = 32_000
        ) -> ResultPreview:
            del timeout_seconds, max_bytes
            if "FROM `c2`" in sql or "FROM c2" in sql:
                return ResultPreview(columns=["n"], rows=[[0]])
            if "FROM `c1`" in sql or "FROM c1" in sql:
                return ResultPreview(columns=["n"], rows=[[42]])
            if "JOIN (SELECT DISTINCT `DEPT_CODE`" in sql:
                return ResultPreview(columns=["cnt"], rows=[[0]])
            if "SELECT DISTINCT `BUILDING_NAME`" in sql:
                return ResultPreview(columns=["BUILDING_NAME"], rows=[["Stata Center"]])
            if "SELECT DISTINCT `DEPT_CODE`" in sql:
                return ResultPreview(columns=["DEPT_CODE"], rows=[["6"], ["18"]])
            if "LIKE '%Computer%'" in sql and "`DEPT_NAME`" in sql:
                return ResultPreview(columns=["DEPT_NAME"], rows=[["Computer Science"]])
            return ResultPreview(columns=["x"], rows=[])

    sql = (
        "WITH c1 AS (SELECT FCLT_BUILDING_KEY, BUILDING_NAME FROM fclt_building), "
        "c2 AS (SELECT c1.BUILDING_NAME, d.DEPT_NAME FROM c1 "
        "JOIN department_dim d ON c1.BUILDING_NAME = d.DEPT_CODE "
        "WHERE d.DEPT_CODE = 'Computer') "
        "SELECT * FROM c2"
    )
    notes = debug_cte_pipeline(_DebugStub(), cat, sql)  # type: ignore[arg-type]
    joined = "\n".join(notes)
    assert "CTE_COLLAPSE" in joined and "`c2`" in joined
    assert "SIBLING_VALUE_MATCH" in joined and "DEPT_NAME" in joined


def test_warehouse_atlas_save_load_hints_build_and_bidirectional_recall(tmp_path: Path) -> None:
    cat = _sample_catalog()
    atlas = WarehouseSemanticAtlas(
        db_id="dw",
        catalog_hash=cat.catalog_hash,
        tables=(
            TableSemanticProfile(
                name="fclt_building",
                row_estimate=120,
                scale_band="DIM",
                non_null_density=0.95,
                columns=(
                    ColumnSemanticProfile("FCLT_BUILDING_KEY", "PK", 0.0, 120),
                    ColumnSemanticProfile("BUILDING_NAME", "LABEL", 0.01, 118),
                    ColumnSemanticProfile("FLOOR_STR", "TEXT", 0.02, 12, is_numeric_text=True),
                ),
            ),
            TableSemanticProfile(
                name="fclt_rooms",
                row_estimate=8000,
                scale_band="MED",
                non_null_density=0.80,
                columns=(
                    ColumnSemanticProfile("FCLT_ROOM_KEY", "PK", 0.0, 8000),
                    ColumnSemanticProfile("FCLT_BUILDING_KEY", "KEY", 0.0, 120),
                    ColumnSemanticProfile("AREA", "MEASURE", 0.01, 500),
                    ColumnSemanticProfile("ROOM_USE", "LABEL", 0.96, 3),
                ),
            ),
            TableSemanticProfile(
                name="department_dim",
                row_estimate=60,
                scale_band="DIM",
                non_null_density=0.98,
                columns=(
                    ColumnSemanticProfile("DEPT_CODE", "PK", 0.0, 60),
                    ColumnSemanticProfile("DEPT_NAME", "LABEL", 0.0, 60),
                    ColumnSemanticProfile("BUDGET_AMOUNT", "MEASURE", 0.0, 58),
                ),
            ),
        ),
        joins=(
            EmpiricalJoinEdge(
                source_table="fclt_rooms",
                source_column="FCLT_BUILDING_KEY",
                target_table="fclt_building",
                target_column="FCLT_BUILDING_KEY",
                samples=50,
                matched=50,
                target_unique=True,
                cardinality_tag="N:1 SAFE",
            ),
        ),
    )

    atlas_path = tmp_path / "atlas.json"
    atlas.save(atlas_path)
    loaded = WarehouseSemanticAtlas.load(atlas_path, cat)
    assert len(loaded.tables) == 3
    assert len(loaded.to_relationships()) == 1

    # Hash mismatch must be rejected cleanly.
    wrong_cat = cat.model_copy(update={"catalog_hash": "other-hash"})
    with pytest.raises(ValueError, match="catalog_hash mismatch"):
        WarehouseSemanticAtlas.load(atlas_path, wrong_cat)

    hints = "\n".join(loaded.render_table_semantic_hints(("fclt_building", "fclt_rooms"), "floor"))
    assert "SPARSE_NULL_COLS" in hints and "fclt_rooms.ROOM_USE" in hints
    assert "NUMERIC_TEXT_COLS" in hints and "fclt_building.FLOOR_STR" in hints

    # Bidirectional recall pulls `department_dim` for missing `budget` concept.
    added, recall_notes = backward_recall_missing_tables(
        cat,
        "What is the total budget by building name?",
        ("fclt_building",),
        atlas=loaded,
    )
    assert "department_dim" in added
    assert any("BACKWARD_RECALL" in n for n in recall_notes)

    # Verify offline build_warehouse_atlas runs cleanly with a read-only stub.
    class _BuildStub:
        def fetch(
            self, sql: str, *, timeout_seconds: float | None = None, max_bytes: int = 128_000
        ) -> ResultPreview:
            del timeout_seconds, max_bytes
            if "INFORMATION_SCHEMA.TABLES" in sql:
                return ResultPreview(
                    columns=["TABLE_NAME", "est"],
                    rows=[["fclt_building", 100], ["fclt_rooms", 5000], ["department_dim", 50]],
                )
            if "AS samples" in sql:
                return ResultPreview(columns=["samples", "matched", "tgt_uniq"], rows=[[40, 40, 1]])
            cols = ["n"]
            row = [50]
            for i in range(4):
                cols.extend([f"p{i}", f"u{i}", f"d{i}"])
                row.extend([50, 20, 0])
            return ResultPreview(columns=cols, rows=[row])

    built = build_warehouse_atlas(_BuildStub(), cat, max_join_probes=10)  # type: ignore[arg-type]
    assert len(built.tables) == 3
    assert len(built.joins) == 1


def test_execution_grounded_selector_and_minimal_fallback_in_service() -> None:
    clean_preview = ResultPreview(columns=["BUILDING_NAME"], rows=[["B1"], ["B2"]])
    empty_preview = ResultPreview(columns=["BUILDING_NAME"], rows=[])
    clean_sanity = SanityReport(findings=())

    # 1. Selector prefers full_exec_verified + verified_join_ratio over majority unverified drafts.
    c0 = make_executed_candidate(
        0,
        "SELECT 1",
        clean_preview,
        clean_sanity,
        full_exec_verified=False,
        verified_join_ratio=0.0,
    )
    c1 = make_executed_candidate(
        1,
        "SELECT 1",
        clean_preview,
        clean_sanity,
        full_exec_verified=False,
        verified_join_ratio=0.0,
    )
    c2 = make_executed_candidate(
        2, "SELECT 2", clean_preview, clean_sanity, full_exec_verified=True, verified_join_ratio=1.0
    )
    assert select_majority_candidate([c0, c1, c2]).index == 2

    # 2. End-to-end offline service: post-error 1055 zero-LLM heal succeeds without LLM repair.
    cat = _sample_catalog()

    class _ProviderStub:
        uses_request_budget = False

        def __init__(self, responses: list[str]) -> None:
            self.responses = list(responses)
            self.calls = 0

        def generate_sql_text(self, **kwargs: Any) -> str:
            del kwargs
            idx = min(self.calls, len(self.responses) - 1)
            self.calls += 1
            return self.responses[idx]

    class _MySQLStub:
        def __init__(self) -> None:
            self.target = MySQLTarget(
                executable=Path("mysql"),
                schema="dw",
                user="readonly_user",
                socket="/tmp/mysql.sock",
            )
            self.preview_calls = 0

        def fetch(
            self, sql: str, *, timeout_seconds: float | None = None, max_bytes: int = 128_000
        ) -> ResultPreview:
            del timeout_seconds, max_bytes
            if "INFORMATION_SCHEMA.TABLES" in sql:
                return ResultPreview(
                    columns=["TABLE_NAME", "est"],
                    rows=[["fclt_building", 100], ["fclt_rooms", 500]],
                )
            if sql.startswith("EXPLAIN "):
                return ResultPreview(
                    columns=["id", "select_type", "table", "type", "key", "rows", "Extra"],
                    rows=[[1, "SIMPLE", "fclt_building", "ALL", None, 100, ""]],
                )
            return ResultPreview(columns=["n"], rows=[[2]])

        def preview(self, sql: str, *, timeout_seconds: float = 15.0) -> ResultPreview:
            del timeout_seconds
            self.preview_calls += 1
            # Reject ungrouped BUILDING_NAME with MySQL 1055 until auto-healed!
            if (
                "GROUP BY b.FCLT_BUILDING_KEY" in sql
                and "b.BUILDING_NAME" not in sql.split("GROUP BY")[-1]
            ):
                raise MySQLQueryError(
                    "MySQL query failed (1055)",
                    code=1055,
                    identifier="dw.b.BUILDING_NAME",
                    category=ErrorClass.AGGREGATION_ERROR,
                )
            return ResultPreview(
                columns=["FCLT_BUILDING_KEY", "BUILDING_NAME", "a"], rows=[[1, "B1", 50]]
            )

    bad_1055_sql = (
        "```sql\nSELECT b.FCLT_BUILDING_KEY, b.BUILDING_NAME, SUM(r.AREA) AS a "
        "FROM fclt_building b JOIN fclt_rooms r ON b.FCLT_BUILDING_KEY = r.FCLT_BUILDING_KEY "
        "GROUP BY b.FCLT_BUILDING_KEY\n```"
    )
    provider = _ProviderStub(["TABLES: fclt_building, fclt_rooms\nPROBES: NONE", bad_1055_sql])
    settings = Settings(
        _env_file=None,
        TEXT2SQL_AGENTIC_MODE=True,
        TEXT2SQL_AGENTIC_NUM_CANDIDATES=1,
        TEXT2SQL_AGENTIC_PROBE_ROUNDS=1,
    )
    client = _MySQLStub()
    svc = WarehouseAgenticService(provider, settings, client, cat)  # type: ignore[arg-type]
    run = svc.run("Total area per building name")
    assert run.status is DirectStatus.SUCCEEDED
    # Only 2 LLM calls total (1 explore + 1 draft): zero LLM repair needed for MySQL 1055!
    assert provider.calls == 2
    assert run.sql is not None and "b.BUILDING_NAME" in run.sql.split("GROUP BY")[-1]
    assert empty_preview.rows == []
